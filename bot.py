import asyncio
import json
import logging
import os  # <-- ДОБАВЛЕНО для работы с переменными окружения
import aiohttp
import math
from aiogram import Bot, Dispatcher, types, F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ReplyKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardRemove
)
from aiogram.filters import Command, StateFilter

# Настройка логирования
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ==================== ИЗМЕНЕНО: чтение токенов из переменных окружения ====================
TG_TOKEN = os.environ.get("TG_TOKEN")
DGIS_API_KEY = os.environ.get("DGIS_API_KEY")
MOS_API_KEY = os.environ.get("MOS_API_KEY")

# Проверяем, что все ключи загружены (иначе бот не запустится)
if not all([TG_TOKEN, DGIS_API_KEY, MOS_API_KEY]):
    raise ValueError(
        "Не заданы переменные окружения: TG_TOKEN, DGIS_API_KEY, MOS_API_KEY\n"
        "Убедитесь, что они добавлены в настройках Railway (вкладка Variables)."
    )
# =========================================================================================

# ID datasets с ремонтами дорог
ROAD_REPAIR_DATASETS = [2527, 62461, 62501, 2855, 62801]

# Создаем папку для временных файлов
os.makedirs("data", exist_ok=True)

# Инициализация бота
bot = Bot(token=TG_TOKEN)
storage = MemoryStorage()
dp = Dispatcher(storage=storage)


# Состояния бота
class RouteStates(StatesGroup):
    waiting_for_route_type = State()
    waiting_for_start_point = State()
    waiting_for_end_point = State()


# Класс для работы с API data.mos.ru
class MoscowDataAPI:
    BASE_URL = "https://apidata.mos.ru/v1"

    def __init__(self, api_key: str):
        self.api_key = api_key

    async def get_road_repairs_geojson(self):
        """Получить ремонты в формате GeoJSON"""
        features = []
        async with aiohttp.ClientSession() as session:
            for dataset_id in ROAD_REPAIR_DATASETS:
                try:
                    url = f"{self.BASE_URL}/datasets/{dataset_id}/features"
                    params = {
                        'api_key': self.api_key,
                        '$top': 100
                    }
                    async with session.get(url, params=params) as response:
                        if response.status == 200:
                            data = await response.json()
                            if 'features' in data:
                                features.extend(data['features'])
                except Exception as e:
                    logger.error(f"Ошибка при получении GeoJSON dataset {dataset_id}: {e}")
        return {
            "type": "FeatureCollection",
            "features": features[:50]  # Ограничиваем для производительности
        }


# Класс для работы с Routing API 2GIS
class TwoGISRoutingAPI:
    BASE_URL = "https://routing.api.2gis.com/carrouting/6.0.0/global"

    def __init__(self, api_key: str):
        self.api_key = api_key

    async def get_route(self, start_coords, end_coords, route_type="car"):
        """
        Получает маршрут через Routing API 2GIS
        Args:
            start_coords: (lon, lat) начальная точка
            end_coords: (lon, lat) конечная точка
            route_type: 'car' или 'pedestrian'
        Returns:
            dict: данные маршрута или None при ошибке
        """
        try:
            start_lon, start_lat = start_coords
            end_lon, end_lat = end_coords
            # Определяем тип маршрута для API
            if route_type == "car":
                api_route_type = "driving"
            else:
                api_route_type = "walking"

            # Подготавливаем запрос
            url = f"{self.BASE_URL}?key={self.api_key}"
            headers = {"Content-Type": "application/json"}
            # Точки маршрута
            points = [
                {
                    "type": "walking",
                    "lon": start_lon,  ## x
                    "lat": start_lat  ## y
                },
                {
                    "type": "walking",
                    "lon": end_lon,  ## x
                    "lat": end_lat  ## y
                }
            ]
            # Тело запроса
            payload = {
                "points": points,
                "transport": api_route_type
            }
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=payload) as response:
                    if response.status == 200:
                        data = await response.json()
                        return data
                    else:
                        error_text = await response.text()
                        logger.error(f"Ошибка Routing API: {response.status} - {error_text}")
                        return None
        except Exception as e:
            logger.error(f"Ошибка получения маршрута: {e}")
            return None

    def extract_route_info(self, route_data):
        # Извлекает информацию о маршруте из ответа API
        # Returns:
        #    tuple: (geometry, distance, duration) или (None, 0, 0)
        try:
            if not route_data or 'result' not in route_data or not route_data['result']:
                return None, 0, 0
            route = route_data['result'][0]
            # Извлекаем геометрию маршрута
            geometry = None
            if 'geometry' in route:
                geometry = route['geometry']
            # Извлекаем дистанцию и время
            distance = route.get('total_distance', 0)
            duration = route.get('total_duration', 0)
            return geometry, distance, duration
        except Exception as e:
            logger.error(f"Ошибка извлечения информации о маршруте: {e}")
            return None, 0, 0


# Инициализация API
mos_api = MoscowDataAPI(MOS_API_KEY)
routing_api = TwoGISRoutingAPI(DGIS_API_KEY)


def calculate_direct_distance(start_coords, end_coords):
    """Расчет расстояния по прямой (в метрах)"""
    # Радиус Земли в метрах
    R = 6371000
    lon1, lat1 = start_coords
    lon2, lat2 = end_coords
    # Преобразование в радианы
    lat1_rad = math.radians(lat1)
    lat2_rad = math.radians(lat2)
    delta_lat = math.radians(lat2 - lat1)
    delta_lon = math.radians(lon2 - lon1)
    # Формула гаверсинусов
    a = math.sin(delta_lat / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(delta_lon / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return R * c


def estimate_duration(distance_meters, route_type):
    """Оценка времени в пути (в секундах)"""
    if route_type == 'car':
        # Средняя скорость автомобиля в городе: 40 км/ч ≈ 11.1 м/с
        avg_speed = 11.1
    else:
        # Средняя скорость пешехода: 5 км/ч ≈ 1.39 м/с
        avg_speed = 1.39
    return distance_meters / avg_speed


def generate_unified_html(start_coords, end_coords, route_type, repairs_geojson, route_data=None):
    """
    Генерирует единый HTML файл с картой 2GIS и маршрутом
    """
    start_lon, start_lat = start_coords
    end_lon, end_lat = end_coords
    route_type_name = "автомобиль" if route_type == "car" else "пешком"
    # Подготавливаем данные
    repairs_json = json.dumps(repairs_geojson, ensure_ascii=False)
    # Извлекаем информацию о маршруте
    route_geometry = None
    route_distance = 0
    route_duration = 0
    if route_data:
        geometry, distance, duration = routing_api.extract_route_info(route_data)
        if geometry:
            route_geometry = json.dumps(geometry, ensure_ascii=False)
            route_distance = distance
            route_duration = duration
    # Расстояние по прямой как запасной вариант
    if route_distance == 0:
        route_distance = calculate_direct_distance(start_coords, end_coords)
        route_duration = estimate_duration(route_distance, route_type)
    # Форматируем расстояние и время
    distance_km = route_distance / 1000
    duration_min = int(route_duration // 60)
    html = f'''<!DOCTYPE html>
<html lang="ru">
<head>
   <meta charset="UTF-8">
   <meta name="viewport" content="width=device-width, initial-scale=1.0">
   <title>Маршрут с учетом ремонтов дорог - Москва</title>
   <style>
       * {{
           margin: 0;
           padding: 0;
           box-sizing: border-box;
       }}
       body {{
           font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif;
           background: #f5f5f5;
           min-height: 100vh;
           padding: 20px;
       }}
       .container {{
           max-width: 1200px;
           margin: 0 auto;
           background: white;
           border-radius: 15px;
           box-shadow: 0 5px 20px rgba(0,0,0,0.1);
           overflow: hidden;
       }}
       .header {{
           background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
           color: white;
           padding: 25px;
           text-align: center;
       }}
       .header h1 {{
           font-size: 28px;
           margin-bottom: 10px;
       }}
       .header p {{
           opacity: 0.9;
           font-size: 16px;
       }}
       .route-info {{
           padding: 20px;
           background: #f8f9fa;
           border-bottom: 2px solid #e9ecef;
       }}
       .info-grid {{
           display: grid;
           grid-template-columns: repeat(auto-fit, minmax(250px, 1fr));
           gap: 15px;
           margin-bottom: 20px;
       }}
       .info-card {{
           background: white;
           border-radius: 10px;
           padding: 20px;
           box-shadow: 0 3px 10px rgba(0,0,0,0.08);
       }}
       .info-card h3 {{
           color: #333;
           margin-bottom: 10px;
           font-size: 16px;
           display: flex;
           align-items: center;
           gap: 10px;
       }}
       .info-card h3 i {{
           color: #667eea;
       }}
       .info-card p {{
           color: #666;
           font-size: 14px;
           line-height: 1.5;
       }}
       .stats {{
           display: grid;
           grid-template-columns: repeat(3, 1fr);
           gap: 15px;
           text-align: center;
       }}
       .stat-item {{
           background: white;
           padding: 15px;
           border-radius: 10px;
           box-shadow: 0 3px 10px rgba(0,0,0,0.08);
       }}
       .stat-value {{
           font-size: 24px;
           font-weight: bold;
           color: #667eea;
           margin-bottom: 5px;
       }}
       .stat-label {{
           font-size: 12px;
           color: #666;
           text-transform: uppercase;
       }}
       .map-container {{
           height: 600px;
           position: relative;
           background: #e9ecef;
       }}
       #map {{
           width: 100%;
           height: 100%;
       }}
       .loading {{
           position: absolute;
           top: 0;
           left: 0;
           width: 100%;
           height: 100%;
           background: rgba(255,255,255,0.9);
           display: flex;
           flex-direction: column;
           justify-content: center;
           align-items: center;
           z-index: 1000;
       }}
       .loading-spinner {{
           border: 4px solid #f3f3f3;
           border-top: 4px solid #3498db;
           border-radius: 50%;
           width: 50px;
           height: 50px;
           animation: spin 1s linear infinite;
           margin-bottom: 15px;
       }}
       @keyframes spin {{
           0% {{ transform: rotate(0deg); }}
           100% {{ transform: rotate(360deg); }}
       }}
       .controls {{
           position: absolute;
           top: 20px;
           left: 20px;
           z-index: 1000;
           display: flex;
           flex-direction: column;
           gap: 10px;
       }}
       .control-btn {{
           background: white;
           border: none;
           padding: 10px 15px;
           border-radius: 8px;
           cursor: pointer;
           display: flex;
           align-items: center;
           font-weight: 600;
           box-shadow: 0 3px 10px rgba(0,0,0,0.2);
           transition: all 0.3s;
           font-size: 14px;
       }}
       .control-btn:hover {{
           transform: translateY(-2px);
           box-shadow: 0 5px 15px rgba(0,0,0,0.3);
       }}
       .control-btn i {{
           margin-right: 8px;
           font-size: 16px;
       }}
       .legend {{
           position: absolute;
           bottom: 20px;
           right: 20px;
           background: white;
           padding: 15px;
           border-radius: 10px;
           box-shadow: 0 5px 15px rgba(0,0,0,0.2);
           z-index: 1000;
       }}
       .legend-item {{
           display: flex;
           align-items: center;
           margin-bottom: 8px;
           font-size: 12px;
       }}
       .legend-color {{
           width: 20px;
           height: 20px;
           border-radius: 4px;
           margin-right: 10px;
       }}
       .legend-start {{ background: #4CAF50; }}
       .legend-end {{ background: #f44336; }}
       .legend-route {{ background: #2196F3; }}
       .legend-repair {{ background: #FF9800; }}
       .footer {{
           padding: 20px;
           text-align: center;
           background: #f8f9fa;
           color: #666;
           font-size: 14px;
           border-top: 1px solid #e9ecef;
       }}
       .repair-info {{
           margin-top: 20px;
           padding: 15px;
           background: #fff3cd;
           border-radius: 10px;
           border-left: 4px solid #ffc107;
       }}
       .repair-info h4 {{
           color: #856404;
           margin-bottom: 10px;
           display: flex;
           align-items: center;
           gap: 10px;
       }}
       .repair-count {{
           display: inline-block;
           background: #ffc107;
           color: #856404;
           padding: 2px 8px;
           border-radius: 10px;
           font-size: 12px;
           font-weight: bold;
       }}
       @media (max-width: 768px) {{
           .map-container {{
               height: 400px;
           }}
           .header h1 {{
               font-size: 22px;
           }}
           .stats {{
               grid-template-columns: 1fr;
           }}
           .legend {{
               bottom: 10px;
               right: 10px;
               padding: 10px;
               font-size: 11px;
           }}
           .controls {{
               top: 10px;
               left: 10px;
           }}
           .control-btn {{
               padding: 8px 12px;
               font-size: 12px;
           }}
       }}
   </style>
   <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css">
</head>
<body>
   <div class="container">
       <div class="header">
           <h1>🗺️ Маршрут по Москве</h1>
           <p>С учетом дорожных ремонтов • Тип: {route_type_name}</p>
       </div>
       <div class="route-info">
           <div class="info-grid">
               <div class="info-card">
                   <h3><i class="fas fa-map-marker-alt"></i> Старт</h3>
                   <p>Координаты: {start_lat:.6f}, {start_lon:.6f}</p>
               </div>
               <div class="info-card">
                   <h3><i class="fas fa-flag-checkered"></i> Финиш</h3>
                   <p>Координаты: {end_lat:.6f}, {end_lon:.6f}</p>
               </div>
               <div class="info-card">
                   <h3><i class="fas {'fa-car' if route_type == 'car' else 'fa-walking'}"></i> Тип маршрута</h3>
                   <p>{route_type_name.capitalize()}</p>
               </div>
           </div>
           <div class="stats">
               <div class="stat-item">
                   <div class="stat-value">{distance_km:.1f} км</div>
                   <div class="stat-label">Расстояние</div>
               </div>
               <div class="stat-item">
                   <div class="stat-value">{duration_min} мин</div>
                   <div class="stat-label">Время в пути</div>
               </div>
               <div class="stat-item">
                   <div class="stat-value">{len(repairs_geojson['features'])}</div>
                   <div class="stat-label">Участков ремонта</div>
               </div>
           </div>
           <div class="repair-info">
               <h4><i class="fas fa-road"></i> Информация о ремонтах <span class="repair-count">{len(repairs_geojson['features'])} участков</span></h4>
               <p>Красным цветом отмечены участки дорог, на которых проводятся ремонтные работы. Рекомендуется объезжать эти участки.</p>
           </div>
       </div>
       <div class="map-container">

           <div id="map"></div>
           <div class="controls">
               <button class="control-btn" onclick="zoomIn()">
                   <i class="fas fa-plus"></i> Увеличить
               </button>
               <button class="control-btn" onclick="zoomOut()">
                   <i class="fas fa-minus"></i> Уменьшить
               </button>
               <button class="control-btn" onclick="resetView()">
                   <i class="fas fa-sync-alt"></i> Сбросить вид
               </button>
               <button class="control-btn" onclick="toggleRepairs()" id="toggleRepairsBtn">
                   <i class="fas fa-road"></i> Скрыть ремонты
               </button>
           </div>
           <div class="legend">
               <div class="legend-item">
                   <div class="legend-color legend-start"></div>
                   <span>Старт</span>
               </div>
               <div class="legend-item">
                   <div class="legend-color legend-end"></div>
                   <span>Финиш</span>
               </div>
               <div class="legend-item">
                   <div class="legend-color legend-route"></div>
                   <span>Маршрут</span>
               </div>
               <div class="legend-item">
                   <div class="legend-color legend-repair"></div>
                   <span>Ремонт дороги</span>
               </div>
           </div>
       </div>
       <div class="footer">
           <p><i class="fas fa-info-circle"></i> Карта создана с использованием 2GIS API и данных data.mos.ru</p>
           <p>Информация о ремонтах обновляется ежедневно</p>
       </div>
   </div>
 <script src="https://mapgl.2gis.com/api/js/v1"></script>
 <script>
         const config = {{
           startPoint: [{start_lon}, {start_lat}],
           endPoint: [{end_lon}, {end_lat}],
           routeType: '{route_type}',
           dgisApiKey: '{DGIS_API_KEY}',
           repairsData: {repairs_json},
           routeGeometry: {route_geometry if route_geometry else 'null'},
           routeDistance: {route_distance},
           routeDuration: {route_duration},
           routeColor: '#2196F3',
           repairColor: '#FF9800',
           startColor: '#4CAF50',
           endColor: '#f44336'
       }};
       // Глобальные переменные

       let routeLine;
       let repairMarkers = [];
       let repairsVisible = true;
     const key = '{DGIS_API_KEY}';
     const directionsKey = '{DGIS_API_KEY}';
     const map = new mapgl.Map('map', {{center: [37.63, 55.76 ],
         zoom: 14.5,
         key,
     }});
     window.addEventListener('resize', () => map.invalidateSize());
     // Enable floor control on the right
     const floorControl = new mapgl.FloorControl(map, {{
         position: 'topRight',
     }});
     let showPoints = false;
     let showAlways = false;
     map.setStyleState({{
         showPoints,
         showAlways,
     }});
     // Add styles for points and segments
     map.once('styleload', () => {{
         const whiteLineStyle = {{
             width: 9,
             color: '#fff',
         }};
         const lineStyle = {{
             width: 5,
             color: ['match', ['get', 'index'], [-1], '#ccc', [0], '#22AB00', [1], '#ffc500', '#ff5100'],
         }};
         // Lines which are showing under houses
         const lineFilter = [
             'all',
             ['==', ['sourceAttr', 'foo'], 'bar'],
             ['==', ['get', 'type'], 'path'],
             ['==', ['global', 'showAlways'], false],
             [
                 'any',
                 ['==', ['get', 'floorId'], null],
                 ['in', ['get', 'floorId'], ['global', '_activeFloorIds']],
             ],
         ];
         map.addLayer(
             {{
                 id: 'my-line-white',
                 type: 'line',
                 filter: lineFilter,
                 style: whiteLineStyle,
             }},
             '344517',
         );
         map.addLayer(
             {{
                 id: 'my-line',
                 type: 'line',
                 filter: lineFilter,
                 style: lineStyle,
             }},
             '344517',
         );
         // Lines which are showing under houses
         const lineAboveFilter = [
             'all',
             ['==', ['sourceAttr', 'foo'], 'bar'],
             ['==', ['get', 'type'], 'path'],
             ['==', ['global', 'showAlways'], true],
         ];
         map.addLayer({{
             id: 'my-line-white-above',
             type: 'line',
             filter: lineAboveFilter,
             style: whiteLineStyle,
         }});
         map.addLayer({{
             id: 'my-line-above',
             type: 'line',
             filter: lineAboveFilter,
             style: lineStyle,
         }});
         map.addLayer({{
             id: 'my-point',
             type: 'point',
             filter: [
                 'all',
                 ['global', 'showPoints'],
                 ['==', ['sourceAttr', 'foo'], 'bar'],
                 ['==', ['get', 'type'], 'point'],
                 [
                     'any',
                     ['==', ['global', 'showAlways'], true],
                     ['==', ['get', 'floorId'], null],
                     ['in', ['get', 'floorId'], ['global', '_activeFloorIds']],
                 ],
             ],
             style: {{
                 iconImage: 'ent',
                 iconWidth: 15,
                 textFont: 'Noto_Sans',
                 textFontSize: 10,
                 textField: ['get', 'comment'],
                 iconPriority: 1000,
                 textPriority: 1000,
                 textHaloWidth: 1,
                 textHaloColor: '#fff',
                 allowOverlap: true,
             }},
         }});
         map.addLayer({{
             id: 'my-point-end',
             type: 'point',
             filter: ['all', ['==', ['sourceAttr', 'foo'], 'bar'], ['==', ['get', 'type'], 'end']],
             style: {{
                 iconImage: [
                     'match',
                     [
                         'any',
                         ['==', ['get', 'floorId'], null],
                         ['==', ['global', 'showAlways'], true],
                         ['in', ['get', 'floorId'], ['global', '_activeFloorIds']],
                     ],
                     [true],
                     'ent_i',
                     'ent',
                 ],
                 iconWidth: 30,
                 textFont: 'Noto_Sans_Semibold',
                 textFontSize: 14,
                 textField: ['get', 'comment'],
                 iconPriority: 2000,
                 textPriority: 2000,
                 textColor: '#fff',
                 textPlacement: 'centerCenter',
             }},
         }});
     }});
     const points = [
         {{
             type: 'pedo',
             x: {start_lon},
             y: {start_lat},
         }},
         {{
             type: 'pedo',
             x: {end_lon},
             y: {end_lat},
         }},
     ];
     fetchAndDrawRoute();
     addMarkers();
     addRepairs();

     function fetchAndDrawRoute() {{
         const query = {{
             type: 'shortest',
             points,
             use_indoor: true,
             options: [],
         }};
         return fetch(`https://catalog.api.2gis.ru/carrouting/6.0.0/global?key=${{directionsKey}}`, {{
             method: 'post',
             body: JSON.stringify(query),
         }})
             .then((r) => {{
                 if (r.status !== 200) {{
                     throw new Error(`HTTP code is ${{r.status}}`);
                 }}
                 return r.json();
             }})
             .then((r) => drawRoute(query.points, r.result && r.result[0]))
             .catch((reason) => console.error(reason));
     }}
     const geojsonSource = new mapgl.GeoJsonSource(map, {{
         data: {{
             type: 'FeatureCollection',
             features: [],
         }},
         attributes: {{
             foo: 'bar',
         }},
     }});
     function drawRoute(points, result) {{
         if (!result) {{
             return;
         }}
         const data = {{
             type: 'FeatureCollection',
             features: [
                 {{
                     type: 'Feature',
                     properties: {{
                         type: 'end',
                         comment: 'A',
                         floorId: points[0].floor_id,
                     }},
                     geometry: {{
                         type: 'Point',
                         coordinates: [points[0].x, points[0].y],
                     }},
                 }},
                 {{
                     type: 'Feature',
                     properties: {{
                         type: 'end',
                         comment: 'B',
                         floorId: points[1].floor_id,
                     }},
                     geometry: {{
                         type: 'Point',
                         coordinates: [points[1].x, points[1].y],
                     }},
                 }},
             ],
         }};
         let colorIndex = 0;
         let isFirstSegmentAdded = false;
         let lastPoint = {{
             coordinates: [points[0].x, points[0].y],
             floorId: points[0].floor_id,
         }};
         result.maneuvers.forEach((maneuver) => {{
             if (maneuver.outcoming_path && maneuver.outcoming_path.geometry.length) {{
                 const firstCoord = parserLineStringWKT(
                     maneuver.outcoming_path.geometry[0].selection,
                 )[0];
                 if (maneuver.comment) {{
                     data.features.push({{
                         type: 'Feature',
                         properties: {{
                             type: 'point',
                             comment: maneuver.comment,
                             floorId: maneuver.outcoming_path.floor_from,
                         }},
                         geometry: {{
                             type: 'Point',
                             coordinates: firstCoord,
                         }},
                     }});
                 }}
                 if (!isFirstSegmentAdded) {{
                     isFirstSegmentAdded = true;
                     data.features.push({{
                         type: 'Feature',
                         properties: {{
                             type: 'path',
                             index: -1,
                             floorId: maneuver.outcoming_path.floor_from,
                         }},
                         geometry: {{
                             type: 'LineString',
                             coordinates: [[points[0].x, points[0].y], firstCoord],
                         }},
                     }});
                 }}
                 maneuver.outcoming_path.geometry.forEach((geometry) => {{
                     const coordinates = parserLineStringWKT(geometry.selection);
                     data.features.push({{
                         type: 'Feature',
                         properties: {{
                             type: 'path',
                             index: colorIndex++ % 3,
                             floorId: maneuver.outcoming_path.floor_to,
                         }},
                         geometry: {{
                             type: 'LineString',
                             coordinates,
                         }},
                     }});
                     lastPoint = {{
                         coordinates: coordinates[coordinates.length - 1],
                         floorId: maneuver.outcoming_path.floor_to,
                     }};
                 }});
             }} else if (maneuver.comment) {{
                 data.features.push({{
                     type: 'Feature',
                     properties: {{
                         type: 'point',
                         comment: maneuver.comment,
                         floorId: lastPoint.floorId,
                     }},
                     geometry: {{
                         type: 'Point',
                         coordinates: lastPoint.coordinates,
                     }},
                 }});
             }}
         }});
         if (lastPoint) {{
             data.features.push({{
                 type: 'Feature',
                 properties: {{
                     type: 'path',
                     floorId: lastPoint.floorId,
                     index: -1,
                 }},
                 geometry: {{
                     type: 'LineString',
                     coordinates: [lastPoint.coordinates, [points[1].x, points[1].y]],
                 }},
             }});
         }}
         geojsonSource.setData(data);
     }}
     function parserLineStringWKT(wkt) {{
         return wkt
             .slice('LINESTRING('.length, -1)
             .split(',')
             .map((c) => c.trim().split(' ').map(Number));
     }}
    function addMarkers() {{
           try {{
               // Маркер старта
               new mapgl.Marker(map, {{
                   coordinates: config.startPoint,
       label: {{
       offset: [0, 25],
                 relativeAnchor: [0.5, 0],
                 image: {{
                     url: 'https://docs.2gis.com/img/mapgl/tooltip-top.svg',
                     size: [100, 50],
                     stretchX: [
                         [10, 40],
                         [60, 90],
                     ],
                     stretchY: [[20, 40]],
                     padding: [20, 10, 10, 10],
                 }},
           }}
               }});
               // Маркер финиша
               new mapgl.Marker(map, {{
                   coordinates: config.endPoint,
       label: {{
       offset: [0, 25],
                 relativeAnchor: [0.5, 0],
                 image: {{
                     url: 'https://docs.2gis.com/img/mapgl/tooltip-top.svg',
                     size: [100, 50],
                     stretchX: [
                         [10, 40],
                         [60, 90],
                     ],
                     stretchY: [[20, 40]],
                     padding: [20, 10, 10, 10],
                 }},
           }}
               }});
           }} catch (error) {{
               console.error('Ошибка добавления маркеров:', error);
           }}
       }}
       // Управление картой
       function zoomIn() {{
           if (!map) return;
           const currentZoom = map.getZoom();
           map.setZoom(currentZoom + 1);
       }}
       function zoomOut() {{
           if (!map) return;
           const currentZoom = map.getZoom();
           map.setZoom(currentZoom - 1);
       }}
       function resetView() {{
           if (!map) return;
           const center = [
               (config.startPoint[0] + config.endPoint[0]) / 2,
               (config.startPoint[1] + config.endPoint[1]) / 2
           ];
           map.setCenter(center);
           map.setZoom(13);
       }}
       function toggleRepairs() {{
           repairsVisible = !repairsVisible;
           repairMarkers.forEach(marker => {{
               if (repairsVisible) {{
                   marker.show();
               }} else {{
                   marker.hide();
               }}
           }});
           const btn = document.getElementById('toggleRepairsBtn');
           if (btn) {{
               if (repairsVisible) {{
                   btn.innerHTML = '<i class="fas fa-road"></i> Скрыть ремонты';
               }} else {{
                   btn.innerHTML = '<i class="fas fa-road"></i> Показать ремонты';
               }}
           }}
       }}
       // Добавление ремонтов на карту
       function addRepairs() {{
           if (!config.repairsData || !config.repairsData.features || config.repairsData.features.length === 0) {{
               return;
           }}
           // Очищаем старые маркеры
           repairMarkers.forEach(marker => marker.destroy());
           repairMarkers = [];
           // Создаем маркеры для каждого ремонта
           config.repairsData.features.forEach(feature => {{
               if (feature.geometry && feature.geometry.coordinates) {{
                   // Для LineString берем первую точку или центр
                   let coords;
                   if (feature.geometry.type === 'LineString' && feature.geometry.coordinates.length > 0) {{
                       // Берем среднюю точку линии
                       const lineCoords = feature.geometry.coordinates;
                       const midIndex = Math.floor(lineCoords.length / 2);
                       coords = lineCoords[midIndex];
                   }} else if (feature.geometry.type === 'Point') {{
                       coords = feature.geometry.coordinates;
                   }} else {{
                       return;
                   }}
                   try {{
                       const marker = new mapgl.Marker(map, {{
                           coordinates: coords,
                           icon: 'https://docs.2gis.com/img/mapgl/car.svg', // временная иконка
                           size: [24, 24],
                           offset: [0, -12]
                       }});
                       repairMarkers.push(marker);
                   }} catch (e) {{
                       console.error('Ошибка создания маркера ремонта:', e);
                   }}
               }}
           }});
       }}
   </script>
</body>
</html>'''
    return html


# Клавиатура для выбора типа маршрута
def get_route_type_keyboard():
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="🚗 На автомобиле", callback_data="route_car"),
            InlineKeyboardButton(text="🚶 Пешком", callback_data="route_walk")
        ],
        [InlineKeyboardButton(text="❌ Отмена", callback_data="cancel")]
    ])
    return keyboard


# Клавиатура для отправки локации
def get_location_keyboard():
    keyboard = ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📍 Отправить мою геолокацию", request_location=True)],
            [KeyboardButton(text="❌ Отмена")]
        ],
        resize_keyboard=True,
        one_time_keyboard=True
    )
    return keyboard


# Обработчик команды /start
@dp.message(Command("start"))
async def cmd_start(message: types.Message, state: FSMContext):
    await message.answer(
        "👋 <b>Привет! Я бот для построения маршрутов в Москве с учетом ремонтов дорог.</b>\n\n"
        "<i>Я использую актуальные данные о дорожных работах с портала открытых данных Москвы.</i>\n\n"
        "<b>Выберите тип маршрута:</b>",
        parse_mode="HTML",
        reply_markup=get_route_type_keyboard()
    )
    await state.set_state(RouteStates.waiting_for_route_type)


# Обработчик отмены
@dp.callback_query(F.data == "cancel")
async def cancel_handler(callback_query: types.CallbackQuery, state: FSMContext):
    await callback_query.answer()
    await state.clear()
    await callback_query.message.answer(
        "❌ Действие отменено. Для начала нового маршрута отправьте /start",
        reply_markup=ReplyKeyboardRemove()
    )


# Обработчик выбора типа маршрута
@dp.callback_query(RouteStates.waiting_for_route_type, F.data.in_(["route_car", "route_walk"]))
async def process_route_type(callback_query: types.CallbackQuery, state: FSMContext):
    await callback_query.answer()
    route_type = 'car' if callback_query.data == 'route_car' else 'walk'
    await state.update_data(route_type=route_type)
    await callback_query.message.answer(
        f"<b>Вы выбрали:</b> {'🚗 <b>На автомобиле</b>' if route_type == 'car' else '🚶 <b>Пешком</b>'}\n\n"
        "<b>Теперь укажите начальную точку маршрута:</b>\n"
        "• Отправьте адрес (например: <i>Красная площадь, Москва</i>)\n"
        "• Или нажмите кнопку ниже для отправки геолокации",
        parse_mode="HTML",
        reply_markup=get_location_keyboard()
    )
    await state.set_state(RouteStates.waiting_for_start_point)


# Обработчик начальной точки (текст)
@dp.message(RouteStates.waiting_for_start_point, F.text)
async def process_start_point_text(message: types.Message, state: FSMContext):
    # Проверяем, не отмена ли
    if message.text in ["❌ Отмена", "Отмена"]:
        await state.clear()
        await message.answer(
            "❌ Действие отменено. Для начала нового маршрута отправьте /start",
            reply_markup=ReplyKeyboardRemove()
        )
        return
    await state.update_data(start_point=message.text)
    await message.answer(
        "✅ <b>Начальная точка сохранена!</b>\n\n"
        "<b>Теперь укажите конечную точку маршрута:</b>\n"
        "• Отправьте адрес\n"
        "• Или нажмите кнопку ниже для отправки геолокации",
        parse_mode="HTML",
        reply_markup=get_location_keyboard()
    )
    await state.set_state(RouteStates.waiting_for_end_point)


# Обработчик начальной точки (локация)
@dp.message(RouteStates.waiting_for_start_point, F.location)
async def process_start_point_location(message: types.Message, state: FSMContext):
    location = message.location
    coords = f"{location.latitude},{location.longitude}"
    await state.update_data(start_point=coords)
    await message.answer(
        "✅ <b>Начальная точка сохранена!</b>\n\n"
        "<b>Теперь укажите конечную точку маршрута:</b>\n"
        "• Отправьте адрес\n"
        "• Или нажмите кнопку ниже для отправки геолокации",
        parse_mode="HTML",
        reply_markup=get_location_keyboard()
    )
    await state.set_state(RouteStates.waiting_for_end_point)


# Обработчик конечной точки
@dp.message(RouteStates.waiting_for_end_point)
async def process_end_point(message: types.Message, state: FSMContext):
    # Проверяем, не отмена ли
    if message.text and message.text in ["❌ Отмена", "Отмена"]:
        await state.clear()
        await message.answer(
            "❌ Действие отменено. Для начала нового маршрута отправьте /start",
            reply_markup=ReplyKeyboardRemove()
        )
        return
    data = await state.get_data()
    route_type = data.get('route_type', 'car')
    start_point = data.get('start_point', '')
    if message.location:
        location = message.location
        end_point = f"{location.latitude},{location.longitude}"
    elif message.text:
        end_point = message.text
    else:
        await message.answer("Пожалуйста, отправьте адрес или геолокацию")
        return
    # Показываем сообщение о обработке
    processing_msg = await message.answer(
        "🔄 <b>Строю маршрут с учетом ремонтов дорог...</b>\n<i>Это может занять несколько секунд</i>",
        parse_mode="HTML")
    try:
        # Получаем координаты через геокодирование
        async with aiohttp.ClientSession() as session:
            # Геокодируем начальную точку
            start_coords = await geocode_address(start_point, session)
            if not start_coords:
                await processing_msg.delete()
                await message.answer(
                    "❌ <b>Не удалось определить координаты начальной точки</b>\nПопробуйте указать более точный адрес.",
                    parse_mode="HTML")
                return
            # Геокодируем конечную точку
            end_coords = await geocode_address(end_point, session)
            if not end_coords:
                await processing_msg.delete()
                await message.answer(
                    "❌ <b>Не удалось определить координаты конечной точки</b>\nПопробуйте указать более точный адрес.",
                    parse_mode="HTML")
                return
            # Получаем данные о ремонтах
            await processing_msg.edit_text("🔄 <b>Получаю информацию о ремонтах дорог...</b>", parse_mode="HTML")
            repairs_geojson = await mos_api.get_road_repairs_geojson()
            # Получаем маршрут через Routing API 2GIS
            await processing_msg.edit_text("🔄 <b>Строю оптимальный маршрут...</b>", parse_mode="HTML")
            route_data = await routing_api.get_route(start_coords, end_coords, route_type)
            # Генерируем единый HTML файл
            await processing_msg.edit_text("🔄 <b>Создаю интерактивную карту...</b>", parse_mode="HTML")
            html_content = generate_unified_html(
                start_coords,
                end_coords,
                route_type,
                repairs_geojson,
                route_data
            )
            # Сохраняем HTML во временный файл
            import uuid
            filename = f"data/route_map_{uuid.uuid4().hex}.html"
            with open(filename, 'w', encoding='utf-8') as f:
                f.write(html_content)
            # Отправляем HTML файл
            with open(filename, 'rb') as f:
                await message.answer_document(
                    types.BufferedInputFile(f.read(), filename='Маршрут_с_ремонтами.html'),
                    caption=f"🗺️ <b>Ваш маршрут готов!</b>\n\n"
                            f"<b>Тип:</b> {'🚗 Автомобиль' if route_type == 'car' else '🚶 Пешком'}\n"
                            f"<b>Особенность:</b> Учтены дорожные ремонты Москвы\n\n"
                            f"<i>Сохраните файл и откройте в браузере для просмотра интерактивной карты.</i>\n\n"
                            f"🚧 <b>Ремонты дорог отмечены на карте оранжевым цветом.</b>",
                    parse_mode="HTML"
                )
            # Удаляем временный файл
            try:
                os.remove(filename)
            except:
                pass
            # Прощаемся
            await message.answer(
                "✅ <b>Маршрут успешно построен!</b>\n\n"
                "Спасибо за использование бота! Для нового маршрута отправьте /start\n\n"
                "⚠️ <b>Важно:</b>\n"
                "• Будьте внимательны к дорожным знакам\n"
                "• Соблюдайте ПДД\n"
                "• Информация о ремонтах обновляется ежедневно\n\n"
                "<i>Удачной дороги!</i> 🛣️",
                parse_mode="HTML"
            )
    except Exception as e:
        logger.error(f"Ошибка построения маршрута: {e}")
        await message.answer(
            "❌ <b>Произошла ошибка при построении маршрута</b>\n\n"
            "Возможные причины:\n"
            "• Проблемы с доступом к API карт\n"
            "• Неверно указаны адреса\n"
            "• Временные технические проблемы\n\n"
            "Попробуйте еще раз отправить /start",
            parse_mode="HTML"
        )
    await state.clear()


# Функция геокодирования через 2GIS
async def geocode_address(address, session):
    """Преобразует адрес в координаты (широта, долгота)"""
    try:
        # Если это координаты в формате "широта,долгота"
        if ',' in address and all(
                part.replace('.', '').replace('-', '').strip().isdigit() for part in address.split(',')):
            parts = [p.strip() for p in address.split(',')]
            if len(parts) >= 2:
                try:
                    lat = float(parts[0])
                    lon = float(parts[1])
                    return (lon, lat)
                except:
                    pass
        # Геокодирование через 2GIS API
        url = "https://catalog.api.2gis.com/3.0/items/geocode"
        params = {
            'q': address + ", Москва" if "Москва" not in address else address,
            'key': DGIS_API_KEY,
            'fields': 'items.point',
            'locale': 'ru_RU',
            'type': 'building,street,district,city'
        }
        async with session.get(url, params=params) as response:
            if response.status == 200:
                data = await response.json()
                if data.get('result') and data['result'].get('items'):
                    item = data['result']['items'][0]
                    if 'point' in item:
                        return (item['point']['lon'], item['point']['lat'])
            else:
                logger.error(f"Ошибка геокодирования 2GIS: {response.status}")
                return None
    except Exception as e:
        logger.error(f"Ошибка геокодирования {address}: {e}")
    return None


@dp.message()
async def handle_other_messages(message: types.Message):
    await message.answer(
        "Для начала работы с ботом отправьте команду /start\n\n"
        "Я помогу построить маршрут с учетом ремонтов дорог Москвы.\n\n"
        "Доступные команды:\n"
        "/start - начать построение маршрута\n"
        "/help - помощь",
        parse_mode="HTML"
    )


@dp.message(Command("help"))
async def cmd_help(message: types.Message):
    await message.answer(
        "🤖 <b>Помощь по использованию бота:</b>\n\n"
        "Я помогаю строить маршруты в Москве с учетом дорожных ремонтов.\n\n"
        "<b>Как использовать:</b>\n"
        "1. Отправьте /start\n"
        "2. Выберите тип маршрута (автомобиль или пешком)\n"
        "3. Укажите начальную точку (адрес или геолокация)\n"
        "4. Укажите конечную точку\n"
        "5. Получите HTML файл с картой маршрута\n\n"
        "<b>Особенности:</b>\n"
        "• Используются данные о ремонтах с портала data.mos.ru\n"
        "• Карта создается с помощью 2GIS API и Routing API\n"
        "• Для просмотра маршрута откройте полученный файл в браузере\n\n"
        "<i>Для начала работы отправьте /start</i>",
        parse_mode="HTML"
    )


async def main():
    print("=" * 50)
    print("Telegram Route Bot запущен!")
    print("Функции:")
    print("• Построение маршрутов через 2GIS Routing API")
    print("• Учет ремонтов дорог из data.mos.ru")
    print("• Генерация интерактивных карт")
    print("Бот готов к работе...")
    print("=" * 50)
    await dp.start_polling(bot)


if __name__ == '__main__':
    asyncio.run(main())