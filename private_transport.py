"""Estimación de opciones de transporte privado (taxi y Uber) en Mallorca.

Tarifas de referencia: tarifa única insular del taxi (Decreto 20/2025, BOIB 24/05/2025),
adoptada por Palma y la mayoría de municipios. Son valores orientativos: el importe final
lo marca siempre el taxímetro (tráfico, esperas y municipios no adheridos pueden variar).

En Palma, Uber solo intermedia taxis con licencia y taxímetro homologado, por lo que se
aplica la misma tarifa que a un taxi tomado en la calle.
"""

from __future__ import annotations

import datetime as dt
import json
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from gtfs_db import haversine_meters

# --- Tarifas taxi Mallorca (aprox. 2025-2026) ---
TARIFF_DAY = {"code": "1", "label": "Tarifa 1 (diurna laborable)", "flag_fall": 2.50, "per_km": 1.20}
TARIFF_NIGHT = {"code": "2", "label": "Tarifa 2 (nocturna, fin de semana y festivos)", "flag_fall": 2.85, "per_km": 1.35}
AIRPORT_SUPPLEMENT_EUR = 4.65
AIRPORT_MIN_FARE_EUR = 16.95
DAY_TARIFF_START_HOUR = 7
DAY_TARIFF_END_HOUR = 21

# Margen superior por tráfico y esperas (el taxímetro cobra tiempo parado)
TRAFFIC_MARGIN = 0.25

PALMA_AIRPORT = (39.5517, 2.7360)
AIRPORT_RADIUS_M = 1500.0

# Festivos de fecha fija en Illes Balears (los móviles, como Semana Santa, no se incluyen)
FIXED_HOLIDAYS = {
    (1, 1), (1, 6), (3, 1), (5, 1), (8, 15), (10, 12),
    (11, 1), (12, 6), (12, 8), (12, 25), (12, 26),
}

# Distancia por carretera estimada sin red: línea recta x factor de rodeo
ROAD_DETOUR_FACTOR = 1.35

OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
USER_AGENT = "MallorcaMobilitatApp/1.0"
CACHE_TTL_SECONDS = 1800
_ROUTE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


@dataclass
class RoadEstimate:
    distance_m: float
    duration_s: float
    source: str  # "osrm" | "estimate"


def is_near_airport(lat: float, lon: float) -> bool:
    return haversine_meters(lat, lon, *PALMA_AIRPORT) <= AIRPORT_RADIUS_M


def select_tariff(when: dt.datetime) -> dict[str, Any]:
    """Tarifa 1 de lunes a viernes 07:00-21:00 no festivo; tarifa 2 en el resto."""
    is_holiday = (when.month, when.day) in FIXED_HOLIDAYS
    is_weekend = when.weekday() >= 5
    is_day_hours = DAY_TARIFF_START_HOUR <= when.hour < DAY_TARIFF_END_HOUR
    if is_day_hours and not is_weekend and not is_holiday:
        return TARIFF_DAY
    return TARIFF_NIGHT


def _estimate_road_offline(lat1: float, lon1: float, lat2: float, lon2: float) -> RoadEstimate:
    straight = haversine_meters(lat1, lon1, lat2, lon2)
    road_m = straight * ROAD_DETOUR_FACTOR
    km = road_m / 1000.0
    # Velocidad media según tipo de trayecto: urbano corto, mixto, interurbano por autovía
    if km < 5:
        speed_kmh = 22.0
    elif km < 15:
        speed_kmh = 35.0
    elif km < 30:
        speed_kmh = 55.0
    else:
        speed_kmh = 70.0  # mayor parte por autovía (Ma-13, Ma-19...)
    duration_s = (km / speed_kmh) * 3600 + 120  # +2 min de recogida/maniobras
    return RoadEstimate(distance_m=road_m, duration_s=duration_s, source="estimate")


def _query_osrm(lat1: float, lon1: float, lat2: float, lon2: float) -> RoadEstimate | None:
    key = f"{lat1:.5f},{lon1:.5f};{lat2:.5f},{lon2:.5f}"
    now = time.time()
    cached = _ROUTE_CACHE.get(key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        data = cached[1]
    else:
        coords = f"{lon1:.6f},{lat1:.6f};{lon2:.6f},{lat2:.6f}"
        url = f"{OSRM_URL}/{coords}?" + urllib.parse.urlencode({"overview": "false"})
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        _ROUTE_CACHE[key] = (now, data)
    routes = data.get("routes") or []
    if data.get("code") != "Ok" or not routes:
        return None
    return RoadEstimate(
        distance_m=float(routes[0]["distance"]),
        duration_s=float(routes[0]["duration"]),
        source="osrm",
    )


def estimate_road(
    lat1: float, lon1: float, lat2: float, lon2: float, allow_network: bool = True
) -> RoadEstimate:
    """Distancia y tiempo por carretera (OSRM si hay red; estimación local si no)."""
    if allow_network:
        try:
            result = _query_osrm(lat1, lon1, lat2, lon2)
            if result is not None:
                return result
        except Exception:
            pass
    return _estimate_road_offline(lat1, lon1, lat2, lon2)


def estimate_taxi_fare(
    distance_m: float,
    when: dt.datetime,
    airport_trip: bool = False,
    from_airport: bool = False,
) -> dict[str, Any]:
    """Calcula un rango orientativo de precio de taxi con la tarifa insular."""
    tariff = select_tariff(when)
    km = distance_m / 1000.0
    base = tariff["flag_fall"] + km * tariff["per_km"]
    supplements = []
    if airport_trip:
        base += AIRPORT_SUPPLEMENT_EUR
        supplements.append({"label": "Suplemento aeropuerto", "amount_eur": AIRPORT_SUPPLEMENT_EUR})
    low = base
    high = base * (1 + TRAFFIC_MARGIN)
    minimum_applied = False
    if from_airport and low < AIRPORT_MIN_FARE_EUR:
        low = AIRPORT_MIN_FARE_EUR
        high = max(high, AIRPORT_MIN_FARE_EUR)
        minimum_applied = True
    return {
        "tariff_code": tariff["code"],
        "tariff_label": tariff["label"],
        "flag_fall_eur": tariff["flag_fall"],
        "per_km_eur": tariff["per_km"],
        "supplements": supplements,
        "airport_minimum_applied": minimum_applied,
        "price_min_eur": round(low, 2),
        "price_max_eur": round(high, 2),
    }


def build_uber_link(
    orig_lat: float, orig_lon: float, orig_label: str,
    dest_lat: float, dest_lon: float, dest_label: str,
) -> str:
    """Enlace universal de Uber que abre la app (o la web) con origen y destino rellenados."""
    params = {
        "action": "setPickup",
        "pickup[latitude]": f"{orig_lat:.6f}",
        "pickup[longitude]": f"{orig_lon:.6f}",
        "pickup[nickname]": orig_label[:80],
        "dropoff[latitude]": f"{dest_lat:.6f}",
        "dropoff[longitude]": f"{dest_lon:.6f}",
        "dropoff[nickname]": dest_label[:80],
    }
    return "https://m.uber.com/ul/?" + urllib.parse.urlencode(params)


def plan_private_options(
    orig_lat: float, orig_lon: float, orig_label: str,
    dest_lat: float, dest_lon: float, dest_label: str,
    target_dt: dt.datetime,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Devuelve las opciones de taxi y Uber con precio, distancia y duración estimados."""
    road = estimate_road(orig_lat, orig_lon, dest_lat, dest_lon, allow_network=allow_network)
    from_airport = is_near_airport(orig_lat, orig_lon)
    airport_trip = from_airport or is_near_airport(dest_lat, dest_lon)
    fare = estimate_taxi_fare(road.distance_m, target_dt, airport_trip=airport_trip, from_airport=from_airport)

    duration_min = max(1, round(road.duration_s / 60.0))
    arrival = target_dt + dt.timedelta(seconds=road.duration_s)
    common = {
        "distance_m": round(road.distance_m),
        "duration_min": duration_min,
        "departure_time": target_dt.strftime("%H:%M"),
        "arrival_time": arrival.strftime("%H:%M"),
        "distance_source": road.source,
        **fare,
    }

    options = [
        {
            "kind": "taxi",
            "label": "Taxi",
            "description": "Taxi con licencia: en parada, parado en la calle o por teléfono/app de radiotaxi.",
            **common,
        },
        {
            "kind": "uber",
            "label": "Uber",
            "description": "En Mallorca Uber asigna taxis con licencia y taxímetro: misma tarifa oficial que un taxi.",
            "booking_url": build_uber_link(orig_lat, orig_lon, orig_label, dest_lat, dest_lon, dest_label),
            **common,
        },
    ]
    return {
        "options": options,
        "disclaimer": (
            "Precios orientativos según la tarifa insular de taxi de Mallorca (Decreto 20/2025). "
            "El importe final lo indica el taxímetro; el tráfico y las esperas pueden encarecerlo."
        ),
    }
