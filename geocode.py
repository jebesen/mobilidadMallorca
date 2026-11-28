"""Geocodificación de direcciones manuales en Mallorca (Nominatim + respaldo local con paradas TIB y EMT Palma)."""

from __future__ import annotations

import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from gtfs_db import search_stops_by_text

MALLORCA_BOUNDS = {
    "min_lat": 39.20,
    "max_lat": 40.05,
    "min_lon": 2.25,
    "max_lon": 3.55,
}

COORD_RE = re.compile(
    r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;\s]\s*(-?\d{1,3}(?:\.\d+)?)\s*$"
)

NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "MallorcaMobilitatTIB/1.0 (https://www.tib.org)"
CACHE_TTL_SECONDS = 3600

_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}


class GeocodingError(Exception):
    """Error controlado durante la geocodificación."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class GeocodeCandidate:
    display_name: str
    lat: float
    lon: float
    source: str
    kind: str = "address"

    def to_dict(self) -> dict[str, Any]:
        return {
            "display_name": self.display_name,
            "lat": self.lat,
            "lon": self.lon,
            "source": self.source,
            "kind": self.kind,
        }


def is_in_mallorca(lat: float, lon: float) -> bool:
    """Comprueba si unas coordenadas están dentro del ámbito de Mallorca."""
    return (
        MALLORCA_BOUNDS["min_lat"] <= lat <= MALLORCA_BOUNDS["max_lat"]
        and MALLORCA_BOUNDS["min_lon"] <= lon <= MALLORCA_BOUNDS["max_lon"]
    )


def parse_coordinates(query: str) -> tuple[float, float] | None:
    """Detecta si el usuario ha introducido latitud/longitud directamente."""
    match = COORD_RE.match(query or "")
    if not match:
        return None
    lat = float(match.group(1))
    lon = float(match.group(2))
    return lat, lon


def _query_nominatim(query: str, limit: int = 5) -> list[dict[str, Any]]:
    """Consulta Nominatim restringido al rectángulo geográfico de Mallorca."""
    normalized_key = f"{query.strip().lower()}|{limit}"
    now = time.time()
    cached = _CACHE.get(normalized_key)
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1]

    search_text = query.strip()
    if "mallorca" not in search_text.lower() and "balear" not in search_text.lower():
        search_text = f"{search_text}, Mallorca"

    params = urllib.parse.urlencode(
        {
            "q": search_text,
            "format": "jsonv2",
            "limit": str(limit),
            "countrycodes": "es",
            "viewbox": "2.25,40.05,3.55,39.20",
            "bounded": "1",
            "addressdetails": "1",
            "accept-language": "es,ca",
        }
    )
    req = urllib.request.Request(
        f"{NOMINATIM_URL}?{params}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    _CACHE[normalized_key] = (now, payload)
    return payload


def geocode_mallorca_address(
    query: str,
    conn: sqlite3.Connection | None = None,
    allow_network: bool = True,
) -> tuple[GeocodeCandidate, list[GeocodeCandidate]]:
    """Resuelve una dirección manual o coordenadas en Mallorca.

    Devuelve (candidato_principal, otros_candidatos).
    """
    cleaned = (query or "").strip()
    if not cleaned:
        raise GeocodingError("Introduce una dirección, municipio o coordenadas en Mallorca.", 400)

    coords = parse_coordinates(cleaned)
    if coords is not None:
        lat, lon = coords
        if not is_in_mallorca(lat, lon):
            raise GeocodingError(
                "Las coordenadas introducidas están fuera de Mallorca.", 400
            )
        primary = GeocodeCandidate(
            display_name=f"Coordenadas ({lat:.5f}, {lon:.5f})",
            lat=lat,
            lon=lon,
            source="coordinates",
            kind="coordinates",
        )
        return primary, []

    candidates: list[GeocodeCandidate] = []
    network_error: Exception | None = None

    if allow_network:
        try:
            raw_results = _query_nominatim(cleaned, limit=5)
            for item in raw_results:
                lat = float(item["lat"])
                lon = float(item["lon"])
                if not is_in_mallorca(lat, lon):
                    continue
                candidates.append(
                    GeocodeCandidate(
                        display_name=item.get("display_name", cleaned),
                        lat=lat,
                        lon=lon,
                        source="nominatim",
                        kind=item.get("type", "address"),
                    )
                )
        except Exception as exc:
            network_error = exc

    if candidates:
        return candidates[0], candidates[1:]

    # Respaldo local con paradas TIB y EMT Palma si Nominatim no devuelve resultado o no hay red
    if conn is not None:
        local_stops = search_stops_by_text(conn, cleaned, limit=5)
        for stop in local_stops:
            operator = (stop.get("operator") or "TIB").upper()
            candidates.append(
                GeocodeCandidate(
                    display_name=f"{stop['stop_name']} (Parada {operator})",
                    lat=float(stop["stop_lat"]),
                    lon=float(stop["stop_lon"]),
                    source="local_stop",
                    kind="stop",
                )
            )

    if candidates:
        return candidates[0], candidates[1:]

    if network_error is not None:
        raise GeocodingError(
            "No se pudo conectar con el servicio de geocodificación y no hubo coincidencia en paradas locales. "
            "Prueba con el nombre de una localidad o parada (TIB o EMT) o introduce coordenadas (ej. 39.575, 2.651).",
            503,
        )

    raise GeocodingError(
        f"No se encontró la dirección «{cleaned}» en Mallorca. Prueba añadiendo el municipio (ej. «Carrer Sant Miquel 30, Palma»).",
        404,
    )
