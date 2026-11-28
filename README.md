# Movilidad Mallorca · Transporte Público (TIB + EMT Palma)

Aplicación web local para consultar rutas origen-destino en transporte público de Mallorca (**las 3 mejores opciones**, combinando **TIB** y **EMT Palma** con o sin transbordos) y las **paradas más cercanas** a una dirección manual junto con sus horarios oficiales.

## Fuentes de datos oficiales

- **TIB (Consorci de Transports de Mallorca):** autobuses interurbanos, tren SFM y metro (`ctm-mallorca-es.zip`, licencia **CC-BY 4.0**).
- **EMT Palma:** autobuses urbanos de Palma y aeropuerto (`lineas-paradas-horarios-gtfs.zip`, Open Data EMT Palma, guardado como `data/emt-palma-gtfs.zip`). El feed define horarios por frecuencias y solo da tiempos en algunas paradas; el importador expande `frequencies.txt` en expediciones concretas e interpola los tiempos de las paradas intermedias usando `shape_dist_traveled`.
- **Taxi y Uber (estimación):** tarifa insular de taxi de Mallorca (Decreto 20/2025): tarifa 1 de lunes a viernes 07:00–21:00 (2,50 € + 1,20 €/km) y tarifa 2 en noches, fines de semana y festivos (2,85 € + 1,35 €/km), con suplemento de aeropuerto de 4,65 € y mínimo de 16,95 € desde el aeropuerto. La distancia por carretera se obtiene de OSRM (`router.project-osrm.org`); sin conexión se estima a partir de la distancia en línea recta. En Palma, Uber asigna taxis con licencia y taxímetro, así que se aplica el mismo precio, y la app incluye un enlace para pedir el Uber con origen y destino ya rellenados.
- **Geocodificación de direcciones:** OpenStreetMap Nominatim (acotado geográficamente a Mallorca), con entrada directa de coordenadas y autocompletado local con paradas TIB y EMT.

## Requisitos

- Python 3.10+ (probado con Python 3.14; **sin dependencias externas**, usa únicamente la biblioteca estándar de Python).

## Puesta en marcha

1. **Actualizar o reconstruir la base de datos GTFS (opcional, ya incluida en `data/`):**
   ```powershell
   python gtfs_db.py --refresh
   ```
   Si ya tienes los ZIP locales (`data/ctm-mallorca-es.zip` y `data/emt-palma-gtfs.zip`) y solo quieres regenerar SQLite:
   ```powershell
   python gtfs_db.py --rebuild
   ```

2. **Iniciar la aplicación web:**
   ```powershell
   python server.py --port 8000
   ```
   Después abre en tu navegador: `http://127.0.0.1:8000`

## Estructura del proyecto

- `gtfs_db.py`: descarga e importación de los feeds GTFS de TIB y EMT Palma a una única base SQLite (`data/mallorca_transit.sqlite`). Los identificadores llevan el prefijo del operador (`tib:`, `emt:`) para que no choquen entre sí. También calcula distancias Haversine y resuelve horarios, incluyendo las excepciones de `calendar_dates` y las salidas nocturnas `>= 24:00:00`.
- `routing.py`: planificador origen-destino con 0, 1 o 2 transbordos entre bus TIB, bus EMT, tren y metro, incluidos transbordos a pie entre paradas de distintos operadores a menos de 400 m. Elige las 3 mejores opciones según hora de llegada, número de transbordos y distancia a pie.
- `private_transport.py`: estimación de taxi y Uber (selección de tarifa, suplementos, distancia y tiempo por carretera, enlace de reserva de Uber).
- `geocode.py`: geocodificación de direcciones en Mallorca vía Nominatim, detección de coordenadas y respaldo local con paradas TIB y EMT.
- `server.py`: servidor HTTP y endpoints REST (`/api/health`, `/api/search`, `/api/route`, `/api/suggest`, `/api/stops/<id>/schedule`).
- `static/`: interfaz web responsive (`index.html`, `styles.css`, `app.js`) con mapa interactivo Leaflet y visor de horarios completos por parada.
- `tests/test_app.py`: pruebas unitarias y de integración.

## Filtros

- **Transporte:** todos, bus, tren o metro.
- **Operador:** TIB + EMT, solo TIB o solo EMT (`operator=all|tib|emt` en `/api/search` y `/api/route`).

## Vigencia de los datos

El feed de EMT Palma tiene un periodo de validez corto (ver `/api/health` → `feed.feeds`). Cuando caduque, ejecuta `python gtfs_db.py --refresh` para descargar los datos actualizados.

## Ejecutar pruebas

```powershell
python -m unittest discover -s tests -v
```
