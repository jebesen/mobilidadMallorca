"""Servidor HTTP para la aplicación de movilidad de Mallorca (TIB + EMT Palma)."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import mimetypes
import re
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from geocode import GeocodingError, geocode_mallorca_address, is_in_mallorca
from gtfs_db import (
    DEFAULT_DB_PATH,
    ensure_database,
    find_nearby_transit,
    get_feed_stats,
    get_stop_daily_schedule,
    open_db,
    search_stops_by_text,
)
from private_transport import plan_private_options
from routing import plan_top_routes

STATIC_DIR = Path(__file__).resolve().parent / "static"

QUICK_PRESETS = [
    {"label": "Plaça d'Espanya, Palma", "query": "Plaça d'Espanya, Palma", "lat": 39.5762, "lon": 2.6540},
    {"label": "Aeroport de Palma", "query": "Aeroport de Palma de Mallorca", "lat": 39.5487, "lon": 2.7327},
    {"label": "Alcúdia (Port)", "query": "Port d'Alcúdia, Mallorca", "lat": 39.8404, "lon": 3.1337},
    {"label": "Sóller (Plaça Constitució)", "query": "Plaça Constitució, Sóller", "lat": 39.7664, "lon": 2.7153},
    {"label": "Manacor (Centre)", "query": "Manacor, Mallorca", "lat": 39.5696, "lon": 3.2096},
    {"label": "Inca (Estació)", "query": "Inca Estació, Mallorca", "lat": 39.7192, "lon": 2.9125},
]


def parse_target_datetime(date_str: str | None, time_str: str | None) -> dt.datetime:
    """Interpreta fecha y hora de la petición con valores por defecto locales."""
    now = dt.datetime.now()
    if date_str:
        target_date = dt.date.fromisoformat(date_str.strip())
    else:
        target_date = now.date()

    if time_str:
        parts = time_str.strip().split(":")
        hour = int(parts[0])
        minute = int(parts[1]) if len(parts) > 1 else 0
        target_time = dt.time(hour=hour, minute=minute)
    else:
        target_time = dt.time(hour=now.hour, minute=now.minute)

    return dt.datetime.combine(target_date, target_time)


VALID_INCLUDE = ("public", "private")


def parse_include(raw: str | None) -> set[str]:
    """Interpreta qué tipos de transporte calcular (public, private). Por defecto, ambos."""
    if not raw:
        return set(VALID_INCLUDE)
    chosen = {part.strip().lower() for part in raw.split(",")} & set(VALID_INCLUDE)
    return chosen or set(VALID_INCLUDE)


def clamp_int(raw: str | None, default: int, minimum: int, maximum: int) -> int:
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(minimum, min(maximum, value))


class TransitHTTPHandler(BaseHTTPRequestHandler):
    """Manejador HTTP para API JSON y archivos estáticos."""

    db_path: Path = DEFAULT_DB_PATH
    allow_geocode_network: bool = True

    def log_message(self, format: str, *args: Any) -> None:
        # Log compacto por consola
        print(f"[{self.log_date_time_string()}] {format % args}")

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, file_path: Path) -> None:
        if not file_path.exists() or not file_path.is_file():
            self._send_json({"error": "Archivo no encontrado"}, status=404)
            return
        mime_type, _ = mimetypes.guess_type(str(file_path))
        if mime_type is None:
            mime_type = "application/octet-stream"
        if mime_type.startswith("text/") or mime_type in ("application/javascript", "application/json"):
            mime_type = f"{mime_type}; charset=utf-8"
        data = file_path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        params = urllib.parse.parse_qs(parsed.query)

        if path == "/api/health":
            self._handle_health()
            return
        if path == "/api/search":
            self._handle_search(params)
            return
        if path == "/api/route":
            self._handle_route(params)
            return
        if path == "/api/suggest":
            self._handle_suggest(params)
            return

        schedule_match = re.match(r"^/api/stops/([^/]+)/schedule$", path)
        if schedule_match:
            stop_id = urllib.parse.unquote(schedule_match.group(1))
            self._handle_stop_schedule(stop_id, params)
            return

        # Archivos estáticos
        if path in ("/", "/index.html"):
            self._send_file(STATIC_DIR / "index.html")
            return

        rel = path.lstrip("/")
        candidate = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() in candidate.parents and candidate.is_file():
            self._send_file(candidate)
            return

        self._send_json({"error": "Ruta no encontrada"}, status=404)

    def _handle_health(self) -> None:
        with open_db(self.db_path) as conn:
            stats = get_feed_stats(conn)
        self._send_json({"status": "ok", "feed": stats, "presets": QUICK_PRESETS})

    def _handle_suggest(self, params: dict[str, list[str]]) -> None:
        query = (params.get("q", [""])[0] or "").strip()
        with open_db(self.db_path) as conn:
            stops = search_stops_by_text(conn, query, limit=8) if len(query) >= 2 else []
        self._send_json({"query": query, "stops": stops, "presets": QUICK_PRESETS})

    def _resolve_location(
        self,
        conn: Any,
        query: str,
        lat_raw: str | None,
        lon_raw: str | None,
        role_label: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Resuelve coordenadas directas o geocodifica una dirección en Mallorca."""
        if lat_raw is not None and lon_raw is not None:
            try:
                lat = float(lat_raw)
                lon = float(lon_raw)
            except ValueError as exc:
                raise GeocodingError(f"Coordenadas inválidas para {role_label}.", 400) from exc
            if not is_in_mallorca(lat, lon):
                raise GeocodingError(f"La ubicación de {role_label} está fuera de Mallorca.", 400)
            return (
                {
                    "display_name": query or f"{role_label.capitalize()} ({lat:.5f}, {lon:.5f})",
                    "lat": lat,
                    "lon": lon,
                    "source": "coordinates",
                    "kind": "coordinates",
                },
                [],
            )

        primary, others = geocode_mallorca_address(
            query,
            conn=conn,
            allow_network=self.allow_geocode_network,
        )
        return primary.to_dict(), [c.to_dict() for c in others]

    def _handle_search(self, params: dict[str, list[str]]) -> None:
        query = (params.get("q", [""])[0] or "").strip()
        lat_raw = params.get("lat", [None])[0]
        lon_raw = params.get("lon", [None])[0]
        radius_m = clamp_int(params.get("radius", [None])[0], default=1000, minimum=150, maximum=5000)
        limit = clamp_int(params.get("limit", [None])[0], default=12, minimum=1, maximum=30)
        window_mins = clamp_int(params.get("window", [None])[0], default=180, minimum=30, maximum=720)
        mode_filter = (params.get("mode", ["all"])[0] or "all").strip().lower()
        if mode_filter not in ("all", "bus", "train", "metro"):
            mode_filter = "all"
        operator_filter = (params.get("operator", ["all"])[0] or "all").strip().lower()
        if operator_filter not in ("all", "tib", "emt"):
            operator_filter = "all"

        try:
            target_dt = parse_target_datetime(
                params.get("date", [None])[0],
                params.get("time", [None])[0],
            )
        except ValueError:
            self._send_json({"error": "Formato de fecha u hora inválido (usa YYYY-MM-DD y HH:MM)."}, status=400)
            return

        with open_db(self.db_path) as conn:
            try:
                location, alternatives = self._resolve_location(conn, query, lat_raw, lon_raw, "origen")
            except GeocodingError as exc:
                self._send_json({"error": str(exc)}, status=exc.status_code)
                return

            stops = find_nearby_transit(
                conn,
                lat=location["lat"],
                lon=location["lon"],
                radius_m=radius_m,
                limit=limit,
                mode_filter=mode_filter,
                operator_filter=operator_filter,
                target_dt=target_dt,
                window_mins=window_mins,
            )

        self._send_json(
            {
                "location": location,
                "alternatives": alternatives,
                "query_params": {
                    "radius_m": radius_m,
                    "mode": mode_filter,
                    "operator": operator_filter,
                    "date": target_dt.date().isoformat(),
                    "time": target_dt.strftime("%H:%M"),
                    "window_mins": window_mins,
                },
                "stops": stops,
            }
        )

    def _handle_route(self, params: dict[str, list[str]]) -> None:
        orig_q = (params.get("orig_q", [""])[0] or "").strip()
        orig_lat = params.get("orig_lat", [None])[0]
        orig_lon = params.get("orig_lon", [None])[0]
        dest_q = (params.get("dest_q", [""])[0] or "").strip()
        dest_lat = params.get("dest_lat", [None])[0]
        dest_lon = params.get("dest_lon", [None])[0]

        radius_m = clamp_int(params.get("radius", [None])[0], default=1200, minimum=200, maximum=5000)
        max_options = clamp_int(params.get("max_options", [None])[0], default=3, minimum=1, maximum=5)
        mode_filter = (params.get("mode", ["all"])[0] or "all").strip().lower()
        if mode_filter not in ("all", "bus", "train", "metro"):
            mode_filter = "all"
        operator_filter = (params.get("operator", ["all"])[0] or "all").strip().lower()
        if operator_filter not in ("all", "tib", "emt"):
            operator_filter = "all"
        include = parse_include(params.get("include", [None])[0])

        try:
            target_dt = parse_target_datetime(
                params.get("date", [None])[0],
                params.get("time", [None])[0],
            )
        except ValueError:
            self._send_json({"error": "Formato de fecha u hora inválido (usa YYYY-MM-DD y HH:MM)."}, status=400)
            return

        with open_db(self.db_path) as conn:
            try:
                origin, orig_alts = self._resolve_location(conn, orig_q, orig_lat, orig_lon, "origen")
                destination, dest_alts = self._resolve_location(conn, dest_q, dest_lat, dest_lon, "destino")
            except GeocodingError as exc:
                self._send_json({"error": str(exc)}, status=exc.status_code)
                return

            plan: dict[str, Any] = {"options": []}
            if "public" in include:
                plan = plan_top_routes(
                    conn,
                    orig_lat=origin["lat"],
                    orig_lon=origin["lon"],
                    orig_label=origin["display_name"],
                    dest_lat=destination["lat"],
                    dest_lon=destination["lon"],
                    dest_label=destination["display_name"],
                    target_dt=target_dt,
                    radius_m=radius_m,
                    mode_filter=mode_filter,
                    operator_filter=operator_filter,
                    max_options=max_options,
                )

        private: dict[str, Any] = {"options": [], "disclaimer": ""}
        if "private" in include:
            private = plan_private_options(
                orig_lat=origin["lat"],
                orig_lon=origin["lon"],
                orig_label=origin["display_name"],
                dest_lat=destination["lat"],
                dest_lon=destination["lon"],
                dest_label=destination["display_name"],
                target_dt=target_dt,
                allow_network=self.allow_geocode_network,
            )

        self._send_json(
            {
                "origin": origin,
                "origin_alternatives": orig_alts,
                "destination": destination,
                "destination_alternatives": dest_alts,
                "query_params": {
                    "radius_m": radius_m,
                    "mode": mode_filter,
                    "operator": operator_filter,
                    "date": target_dt.date().isoformat(),
                    "time": target_dt.strftime("%H:%M"),
                    "include": sorted(include),
                },
                **plan,
                "private_options": private["options"],
                "private_disclaimer": private["disclaimer"],
            }
        )

    def _handle_stop_schedule(self, stop_id: str, params: dict[str, list[str]]) -> None:
        date_raw = params.get("date", [None])[0]
        route_id = params.get("route_id", [None])[0]
        try:
            service_date = dt.date.fromisoformat(date_raw.strip()) if date_raw else dt.date.today()
        except ValueError:
            self._send_json({"error": "Fecha inválida (usa YYYY-MM-DD)."}, status=400)
            return

        with open_db(self.db_path) as conn:
            schedule = get_stop_daily_schedule(conn, stop_id, service_date, route_id=route_id)
        if schedule is None:
            self._send_json({"error": "Parada no encontrada."}, status=404)
            return
        self._send_json(schedule)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: Path = DEFAULT_DB_PATH,
    allow_geocode_network: bool = True,
) -> ThreadingHTTPServer:
    """Crea una instancia configurada del servidor HTTP."""
    ensure_database(db_path=db_path, allow_download=False)

    class ConfiguredHandler(TransitHTTPHandler):
        pass

    ConfiguredHandler.db_path = db_path
    ConfiguredHandler.allow_geocode_network = allow_geocode_network
    return ThreadingHTTPServer((host, port), ConfiguredHandler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Servidor web de movilidad Mallorca (TIB + EMT Palma)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    server = create_server(host=args.host, port=args.port)
    print(f"Servidor Movilidad Mallorca (TIB + EMT) activo en http://{args.host}:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nDeteniendo servidor...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
