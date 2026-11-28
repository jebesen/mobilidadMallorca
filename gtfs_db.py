"""Importador y motor de consultas GTFS multi-operador (TIB Mallorca + EMT Palma)."""

from __future__ import annotations

import argparse
import contextlib
import csv
import datetime as dt
import io
import math
import os
import sqlite3
import urllib.request
import zipfile
from collections import defaultdict
from pathlib import Path
from typing import Any

DATA_DIR = Path(__file__).resolve().parent / "data"
TIB_GTFS_URL = "https://www.tib.org/documents/20124/478141/ctm-mallorca-es.zip"
EMT_GTFS_URL = "https://github.com/emtpalma/Open-Data/raw/master/lineas-paradas-horarios-gtfs.zip"

DEFAULT_TIB_ZIP = DATA_DIR / "ctm-mallorca-es.zip"
DEFAULT_EMT_ZIP = DATA_DIR / "emt-palma-gtfs.zip"
DEFAULT_ZIP_PATH = DEFAULT_TIB_ZIP
DEFAULT_DB_PATH = DATA_DIR / "mallorca_transit.sqlite"

EARTH_RADIUS_M = 6_371_000.0
WALK_SPEED_M_PER_MIN = 75.0  # ~4.5 km/h

ROUTE_TYPE_MAP = {
    "1": ("metro", "Metro"),
    "2": ("train", "Tren"),
    "3": ("bus", "Bus"),
    "715": ("bus_demand", "Bus a demanda"),
}


def gtfs_time_to_seconds(value: str) -> int | None:
    """Convierte HH:MM:SS (incluyendo >= 24:00:00) a segundos desde 00:00:00."""
    value = (value or "").strip()
    if not value:
        return None
    parts = value.split(":")
    if len(parts) != 3:
        return None
    try:
        hours, minutes, seconds = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None
    return hours * 3600 + minutes * 60 + seconds


def format_seconds_hhmm(total_seconds: int) -> str:
    """Formatea segundos GTFS como HH:MM (normalizando >= 24h a hora de reloj)."""
    normalized = total_seconds % 86400
    hours = normalized // 3600
    minutes = (normalized % 3600) // 60
    return f"{hours:02d}:{minutes:02d}"


def format_seconds_hhmmss(total_seconds: int) -> str:
    """Formatea segundos GTFS como HH:MM:SS preservando >= 24h."""
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def haversine_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calcula la distancia geodésica en metros entre dos coordenadas WGS84."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))


def classify_route_mode(route_type: str) -> tuple[str, str]:
    """Devuelve (clave_modo, etiqueta_es) para un route_type GTFS."""
    return ROUTE_TYPE_MAP.get(str(route_type or "").strip(), ("bus", "Bus"))


def download_gtfs_zip(zip_path: Path, url: str) -> Path:
    """Descarga un archivo GTFS oficial."""
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "MallorcaMobilitatApp/1.0 (+https://www.tib.org)"},
    )
    tmp_path = zip_path.with_suffix(".zip.tmp")
    with urllib.request.urlopen(req, timeout=60) as resp, open(tmp_path, "wb") as out:
        while chunk := resp.read(65536):
            out.write(chunk)
    os.replace(tmp_path, zip_path)
    return zip_path


def _read_gtfs_csv(zf: zipfile.ZipFile, filename: str) -> list[dict[str, str]]:
    if filename not in zf.namelist():
        return []
    raw = zf.read(filename).decode("utf-8-sig", errors="replace")
    return list(csv.DictReader(io.StringIO(raw)))


def _interpolate_trip_stop_times(
    raw_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rellena tiempos vacíos entre puntos horarios conocidos (como en EMT Palma)."""
    n = len(raw_rows)
    if n == 0:
        return []

    known_indices = [i for i, r in enumerate(raw_rows) if r["dep_secs"] is not None or r["arr_secs"] is not None]
    if not known_indices:
        return []

    # Aseguramos arr/dep en los índices conocidos
    for idx in known_indices:
        r = raw_rows[idx]
        if r["arr_secs"] is None:
            r["arr_secs"] = r["dep_secs"]
        if r["dep_secs"] is None:
            r["dep_secs"] = r["arr_secs"]

    # Rellenar extremos si faltasen
    first_k = known_indices[0]
    for i in range(0, first_k):
        raw_rows[i]["arr_secs"] = raw_rows[first_k]["arr_secs"]
        raw_rows[i]["dep_secs"] = raw_rows[first_k]["dep_secs"]
    last_k = known_indices[-1]
    for i in range(last_k + 1, n):
        raw_rows[i]["arr_secs"] = raw_rows[last_k]["arr_secs"]
        raw_rows[i]["dep_secs"] = raw_rows[last_k]["dep_secs"]

    # Interpolación entre pares consecutivos de puntos horarios conocidos
    for k_pos in range(len(known_indices) - 1):
        i_start = known_indices[k_pos]
        i_end = known_indices[k_pos + 1]
        if i_end - i_start <= 1:
            continue

        t_start = raw_rows[i_start]["dep_secs"]
        t_end = raw_rows[i_end]["arr_secs"]

        # Usamos shape_dist_traveled si es monótona y válida; si no, índice relativo
        d_start = raw_rows[i_start]["shape_dist"]
        d_end = raw_rows[i_end]["shape_dist"]
        use_dist = (
            d_start is not None
            and d_end is not None
            and d_end > d_start
            and all(raw_rows[m]["shape_dist"] is not None for m in range(i_start + 1, i_end))
        )

        for m in range(i_start + 1, i_end):
            if use_dist:
                frac = (raw_rows[m]["shape_dist"] - d_start) / (d_end - d_start)
            else:
                frac = (m - i_start) / (i_end - i_start)
            frac = max(0.0, min(1.0, frac))
            est = int(round(t_start + frac * (t_end - t_start)))
            raw_rows[m]["arr_secs"] = est
            raw_rows[m]["dep_secs"] = est

    return raw_rows


def _import_single_feed(
    conn: sqlite3.Connection,
    zip_path: Path,
    operator_code: str,
    operator_label: str,
) -> None:
    """Importa un paquete GTFS ZIP en las tablas unificadas con soporte de frequencies.txt."""
    prefix = f"{operator_code}:" if operator_code else ""
    op_tag = operator_code.upper() if operator_code else "TIB"

    with zipfile.ZipFile(zip_path, "r") as zf:
        feed_rows = _read_gtfs_csv(zf, "feed_info.txt")
        if feed_rows:
            conn.executemany(
                "INSERT INTO feed_info VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        op_tag,
                        r.get("feed_publisher_name", operator_label),
                        r.get("feed_publisher_url", ""),
                        r.get("feed_lang", ""),
                        r.get("feed_start_date", ""),
                        r.get("feed_end_date", ""),
                        r.get("feed_version", ""),
                        r.get("feed_contact_url", ""),
                    )
                    for r in feed_rows
                ],
            )
        else:
            # Feeds como EMT Palma no incluyen feed_info.txt; usamos rango de calendar.txt
            cal_preview = _read_gtfs_csv(zf, "calendar.txt")
            min_start = min((r["start_date"] for r in cal_preview), default="")
            max_end = max((r["end_date"] for r in cal_preview), default="")
            conn.execute(
                "INSERT INTO feed_info VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    op_tag,
                    operator_label,
                    "",
                    "es",
                    min_start,
                    max_end,
                    "open-data",
                    "",
                ),
            )

        agency_rows = _read_gtfs_csv(zf, "agency.txt")
        conn.executemany(
            "INSERT OR REPLACE INTO agency VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    f"{prefix}{r['agency_id']}",
                    op_tag,
                    r.get("agency_name", operator_label),
                    r.get("agency_url", ""),
                    r.get("agency_timezone", ""),
                    r.get("agency_phone", ""),
                )
                for r in agency_rows
            ],
        )

        stop_rows = _read_gtfs_csv(zf, "stops.txt")
        boarding_stops = []
        for r in stop_rows:
            loc_type = (r.get("location_type") or "").strip()
            if loc_type not in ("", "0"):
                continue
            try:
                lat = float(r["stop_lat"])
                lon = float(r["stop_lon"])
            except (KeyError, ValueError):
                continue
            parent = (r.get("parent_station") or "").strip()
            stop_code = (r.get("stop_code") or "").strip()
            stop_name = (r.get("stop_name") or "").strip()
            # EMT Palma antepone el código al nombre ("1-Sindicat - ..."); ya lo mostramos aparte
            if stop_code and stop_name.startswith(f"{stop_code}-"):
                stop_name = stop_name[len(stop_code) + 1 :].strip() or stop_name
            boarding_stops.append(
                (
                    f"{prefix}{r['stop_id']}",
                    op_tag,
                    stop_code,
                    stop_name,
                    lat,
                    lon,
                    (r.get("zone_id") or "").strip(),
                    (r.get("stop_url") or "").strip(),
                    f"{prefix}{parent}" if parent else "",
                    loc_type or "0",
                )
            )
        conn.executemany(
            "INSERT OR REPLACE INTO stops VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            boarding_stops,
        )

        route_rows = _read_gtfs_csv(zf, "routes.txt")
        parsed_routes = []
        for r in route_rows:
            mode_key, mode_label = classify_route_mode(r.get("route_type", "3"))
            color = (r.get("route_color") or "ea2423").strip().lstrip("#") or "ea2423"
            text_color = (r.get("route_text_color") or "ffffff").strip().lstrip("#") or "ffffff"
            agency_id = (r.get("agency_id") or "").strip()
            parsed_routes.append(
                (
                    f"{prefix}{r['route_id']}",
                    op_tag,
                    f"{prefix}{agency_id}" if agency_id else "",
                    (r.get("route_short_name") or "").strip(),
                    (r.get("route_long_name") or "").strip(),
                    (r.get("route_type") or "3").strip(),
                    mode_key,
                    mode_label,
                    (r.get("route_url") or "").strip(),
                    f"#{color}",
                    f"#{text_color}",
                )
            )
        conn.executemany(
            "INSERT OR REPLACE INTO routes VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            parsed_routes,
        )

        cal_rows = _read_gtfs_csv(zf, "calendar.txt")
        conn.executemany(
            "INSERT OR REPLACE INTO calendar VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    f"{prefix}{r['service_id']}",
                    int(r["monday"]),
                    int(r["tuesday"]),
                    int(r["wednesday"]),
                    int(r["thursday"]),
                    int(r["friday"]),
                    int(r["saturday"]),
                    int(r["sunday"]),
                    r["start_date"],
                    r["end_date"],
                )
                for r in cal_rows
            ],
        )

        cal_date_rows = _read_gtfs_csv(zf, "calendar_dates.txt")
        conn.executemany(
            "INSERT OR REPLACE INTO calendar_dates VALUES (?, ?, ?)",
            [
                (f"{prefix}{r['service_id']}", r["date"], int(r["exception_type"]))
                for r in cal_date_rows
            ],
        )

        freq_rows = _read_gtfs_csv(zf, "frequencies.txt")
        freqs_by_trip: dict[str, list[tuple[int, int, int]]] = defaultdict(list)
        for fr in freq_rows:
            start_s = gtfs_time_to_seconds(fr.get("start_time", ""))
            end_s = gtfs_time_to_seconds(fr.get("end_time", ""))
            try:
                headway_s = int(fr.get("headway_secs", "0"))
            except ValueError:
                headway_s = 0
            if start_s is not None and end_s is not None and headway_s > 0:
                freqs_by_trip[fr["trip_id"]].append((start_s, end_s, headway_s))

        trip_rows = _read_gtfs_csv(zf, "trips.txt")
        trips_meta = {r["trip_id"]: r for r in trip_rows}

        # Leemos y agrupamos stop_times por trip_id para interpolar y expandir frequencies
        stop_times_by_trip: dict[str, list[dict[str, Any]]] = defaultdict(list)
        if "stop_times.txt" in zf.namelist():
            with zf.open("stop_times.txt", "r") as raw_stream:
                text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8-sig", errors="replace")
                reader = csv.DictReader(text_stream)
                for r in reader:
                    dist_raw = (r.get("shape_dist_traveled") or "").strip()
                    try:
                        shape_dist = float(dist_raw) if dist_raw else None
                    except ValueError:
                        shape_dist = None
                    stop_times_by_trip[r["trip_id"]].append(
                        {
                            "stop_id": f"{prefix}{r['stop_id']}",
                            "arr_secs": gtfs_time_to_seconds(r.get("arrival_time", "")),
                            "dep_secs": gtfs_time_to_seconds(r.get("departure_time", "")),
                            "stop_sequence": int(r.get("stop_sequence") or 0),
                            "pickup_type": int(r.get("pickup_type") or 0),
                            "drop_off_type": int(r.get("drop_off_type") or 0),
                            "shape_dist": shape_dist,
                        }
                    )

        trips_batch: list[tuple[Any, ...]] = []
        st_batch: list[tuple[Any, ...]] = []

        def flush_batches() -> None:
            if trips_batch:
                conn.executemany(
                    "INSERT OR REPLACE INTO trips VALUES (?, ?, ?, ?, ?, ?)",
                    trips_batch,
                )
                trips_batch.clear()
            if st_batch:
                conn.executemany(
                    "INSERT INTO stop_times VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    st_batch,
                )
                st_batch.clear()

        for raw_trip_id, t_meta in trips_meta.items():
            raw_sts = stop_times_by_trip.get(raw_trip_id, [])
            if not raw_sts:
                continue
            raw_sts.sort(key=lambda x: x["stop_sequence"])
            template_sts = _interpolate_trip_stop_times(raw_sts)
            if not template_sts:
                continue

            base_dep = template_sts[0]["dep_secs"]
            route_id = f"{prefix}{t_meta['route_id']}"
            service_id = f"{prefix}{t_meta['service_id']}"
            headsign = (t_meta.get("trip_headsign") or "").strip()
            direction_id = (t_meta.get("direction_id") or "").strip()

            freq_windows = freqs_by_trip.get(raw_trip_id)
            if not freq_windows:
                full_tid = f"{prefix}{raw_trip_id}"
                trips_batch.append((full_tid, op_tag, route_id, service_id, headsign, direction_id))
                for st in template_sts:
                    st_batch.append(
                        (
                            full_tid,
                            st["stop_id"],
                            st["arr_secs"],
                            st["dep_secs"],
                            format_seconds_hhmmss(st["arr_secs"]),
                            format_seconds_hhmmss(st["dep_secs"]),
                            st["stop_sequence"],
                            st["pickup_type"],
                            st["drop_off_type"],
                        )
                    )
            else:
                seen_deps: set[int] = set()
                instance_idx = 0
                for start_s, end_s, headway_s in sorted(freq_windows):
                    curr_dep = start_s
                    while curr_dep < end_s:
                        if curr_dep not in seen_deps:
                            seen_deps.add(curr_dep)
                            delta = curr_dep - base_dep
                            inst_tid = f"{prefix}{raw_trip_id}#f{instance_idx}"
                            instance_idx += 1
                            trips_batch.append(
                                (inst_tid, op_tag, route_id, service_id, headsign, direction_id)
                            )
                            for st in template_sts:
                                arr_v = st["arr_secs"] + delta
                                dep_v = st["dep_secs"] + delta
                                st_batch.append(
                                    (
                                        inst_tid,
                                        st["stop_id"],
                                        arr_v,
                                        dep_v,
                                        format_seconds_hhmmss(arr_v),
                                        format_seconds_hhmmss(dep_v),
                                        st["stop_sequence"],
                                        st["pickup_type"],
                                        st["drop_off_type"],
                                    )
                                )
                        curr_dep += headway_s

            if len(st_batch) >= 15_000:
                flush_batches()

        flush_batches()


def build_sqlite_from_gtfs(
    zip_path: Path | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    feeds: list[tuple[str, str, Path]] | None = None,
) -> dict[str, Any]:
    """Importa uno o varios paquetes GTFS ZIP a una base de datos SQLite unificada."""
    if feeds is None:
        if zip_path is not None:
            feeds = [("", "Consorci de Transports de Mallorca", zip_path)]
        else:
            feeds = []
            if DEFAULT_TIB_ZIP.exists():
                feeds.append(("tib", "TIB Mallorca", DEFAULT_TIB_ZIP))
            if DEFAULT_EMT_ZIP.exists():
                feeds.append(("emt", "EMT Palma", DEFAULT_EMT_ZIP))

    if not feeds:
        raise FileNotFoundError("No hay ningún archivo GTFS disponible para importar.")
    for _, _, zp in feeds:
        if not zp.exists():
            raise FileNotFoundError(f"No se encontró el fichero GTFS: {zp}")

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_suffix(".sqlite.tmp")
    if tmp_db.exists():
        tmp_db.unlink()

    conn = sqlite3.connect(tmp_db)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.executescript(
            """
            CREATE TABLE feed_info (
                operator TEXT NOT NULL,
                feed_publisher_name TEXT,
                feed_publisher_url TEXT,
                feed_lang TEXT,
                feed_start_date TEXT,
                feed_end_date TEXT,
                feed_version TEXT,
                feed_contact_url TEXT
            );
            CREATE TABLE agency (
                agency_id TEXT PRIMARY KEY,
                operator TEXT NOT NULL,
                agency_name TEXT,
                agency_url TEXT,
                agency_timezone TEXT,
                agency_phone TEXT
            );
            CREATE TABLE stops (
                stop_id TEXT PRIMARY KEY,
                operator TEXT NOT NULL,
                stop_code TEXT,
                stop_name TEXT NOT NULL,
                stop_lat REAL NOT NULL,
                stop_lon REAL NOT NULL,
                zone_id TEXT,
                stop_url TEXT,
                parent_station TEXT,
                location_type TEXT
            );
            CREATE TABLE routes (
                route_id TEXT PRIMARY KEY,
                operator TEXT NOT NULL,
                agency_id TEXT,
                route_short_name TEXT,
                route_long_name TEXT,
                route_type TEXT,
                mode_key TEXT,
                mode_label TEXT,
                route_url TEXT,
                route_color TEXT,
                route_text_color TEXT
            );
            CREATE TABLE calendar (
                service_id TEXT PRIMARY KEY,
                monday INTEGER NOT NULL,
                tuesday INTEGER NOT NULL,
                wednesday INTEGER NOT NULL,
                thursday INTEGER NOT NULL,
                friday INTEGER NOT NULL,
                saturday INTEGER NOT NULL,
                sunday INTEGER NOT NULL,
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL
            );
            CREATE TABLE calendar_dates (
                service_id TEXT NOT NULL,
                date TEXT NOT NULL,
                exception_type INTEGER NOT NULL,
                PRIMARY KEY (service_id, date)
            );
            CREATE TABLE trips (
                trip_id TEXT PRIMARY KEY,
                operator TEXT NOT NULL,
                route_id TEXT NOT NULL,
                service_id TEXT NOT NULL,
                trip_headsign TEXT,
                direction_id TEXT
            );
            CREATE TABLE stop_times (
                trip_id TEXT NOT NULL,
                stop_id TEXT NOT NULL,
                arrival_secs INTEGER,
                departure_secs INTEGER,
                arrival_time TEXT,
                departure_time TEXT,
                stop_sequence INTEGER NOT NULL,
                pickup_type INTEGER DEFAULT 0,
                drop_off_type INTEGER DEFAULT 0
            );
            CREATE TABLE stop_routes (
                stop_id TEXT NOT NULL,
                route_id TEXT NOT NULL,
                PRIMARY KEY (stop_id, route_id)
            );
            """
        )

        for op_code, op_label, zp in feeds:
            _import_single_feed(conn, zp, op_code, op_label)

        conn.executescript(
            """
            INSERT OR IGNORE INTO stop_routes (stop_id, route_id)
            SELECT DISTINCT st.stop_id, t.route_id
            FROM stop_times st
            JOIN trips t ON t.trip_id = st.trip_id;

            CREATE INDEX idx_stops_lat_lon ON stops (stop_lat, stop_lon);
            CREATE INDEX idx_stops_name ON stops (stop_name);
            CREATE INDEX idx_stops_op ON stops (operator);
            CREATE INDEX idx_trips_service ON trips (service_id, route_id);
            CREATE INDEX idx_stop_times_stop_dep ON stop_times (stop_id, departure_secs);
            CREATE INDEX idx_stop_times_trip ON stop_times (trip_id);
            CREATE INDEX idx_stop_routes_stop ON stop_routes (stop_id);
            """
        )
        conn.commit()
        stats = get_feed_stats(conn)
    finally:
        conn.close()

    os.replace(tmp_db, db_path)
    return stats


@contextlib.contextmanager
def open_db(db_path: Path = DEFAULT_DB_PATH) -> Any:
    """Abre y cierra automáticamente la conexión SQLite."""
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def ensure_database(
    zip_path: Path | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    allow_download: bool = False,
) -> Path:
    """Garantiza que exista la BD SQLite unificada, construyéndola si hace falta."""
    if db_path.exists():
        return db_path
    if allow_download:
        if not DEFAULT_TIB_ZIP.exists():
            download_gtfs_zip(DEFAULT_TIB_ZIP, TIB_GTFS_URL)
        if not DEFAULT_EMT_ZIP.exists():
            download_gtfs_zip(DEFAULT_EMT_ZIP, EMT_GTFS_URL)
    build_sqlite_from_gtfs(zip_path=zip_path, db_path=db_path)
    return db_path


def get_feed_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    """Devuelve metadatos y contadores de los feeds GTFS importados."""
    feed_rows = [dict(r) for r in conn.execute("SELECT * FROM feed_info").fetchall()]
    stops_count = conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0]
    routes_count = conn.execute("SELECT COUNT(*) FROM routes").fetchone()[0]
    trips_count = conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
    operators = [
        r[0] for r in conn.execute("SELECT DISTINCT operator FROM stops ORDER BY operator").fetchall()
    ]
    tib_feed = next((f for f in feed_rows if f["operator"] == "TIB"), feed_rows[0] if feed_rows else None)
    return {
        "publisher": "TIB + EMT Palma" if len(operators) > 1 else (tib_feed["feed_publisher_name"] if tib_feed else "TIB"),
        "operators": operators,
        "feeds": feed_rows,
        "version": tib_feed["feed_version"] if tib_feed else "",
        "start_date": tib_feed["feed_start_date"] if tib_feed else "",
        "end_date": tib_feed["feed_end_date"] if tib_feed else "",
        "stops_count": stops_count,
        "routes_count": routes_count,
        "trips_count": trips_count,
    }


def get_active_service_ids(conn: sqlite3.Connection, service_date: dt.date) -> set[str]:
    """Obtiene los service_id activos para una fecha concreta aplicando calendar y calendar_dates."""
    yyyymmdd = service_date.strftime("%Y%m%d")
    weekday_cols = [
        "monday",
        "tuesday",
        "wednesday",
        "thursday",
        "friday",
        "saturday",
        "sunday",
    ]
    day_col = weekday_cols[service_date.weekday()]

    active = {
        row[0]
        for row in conn.execute(
            f"""
            SELECT service_id
            FROM calendar
            WHERE {day_col} = 1
              AND start_date <= ?
              AND end_date >= ?
            """,
            (yyyymmdd, yyyymmdd),
        )
    }

    for row in conn.execute(
        "SELECT service_id, exception_type FROM calendar_dates WHERE date = ?",
        (yyyymmdd,),
    ):
        if row[1] == 1:
            active.add(row[0])
        elif row[1] == 2:
            active.discard(row[0])

    return active


def _mode_matches(mode_key: str, mode_filter: str | None) -> bool:
    if not mode_filter or mode_filter == "all":
        return True
    if mode_filter == "bus":
        return mode_key in ("bus", "bus_demand")
    return mode_key == mode_filter


def _operator_matches(operator: str, operator_filter: str | None) -> bool:
    if not operator_filter or operator_filter == "all":
        return True
    return operator.upper() == operator_filter.upper()


def _query_stop_departures(
    conn: sqlite3.Connection,
    stop_id: str,
    target_dt: dt.datetime,
    window_mins: int = 180,
    limit: int = 12,
    mode_filter: str | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Consulta salidas próximas desde target_dt; si no hay en la ventana, devuelve las siguientes del día."""
    current_secs = target_dt.hour * 3600 + target_dt.minute * 60 + target_dt.second
    end_secs = current_secs + window_mins * 60

    today_date = target_dt.date()
    yesterday_date = today_date - dt.timedelta(days=1)
    today_services = get_active_service_ids(conn, today_date)
    yesterday_services = get_active_service_ids(conn, yesterday_date)

    rows = conn.execute(
        """
        SELECT
            st.departure_secs,
            st.departure_time,
            st.pickup_type,
            t.trip_id,
            t.service_id,
            t.trip_headsign,
            t.direction_id,
            r.route_id,
            r.operator,
            r.route_short_name,
            r.route_long_name,
            r.mode_key,
            r.mode_label,
            r.route_color,
            r.route_text_color,
            r.route_url
        FROM stop_times st
        JOIN trips t ON t.trip_id = st.trip_id
        JOIN routes r ON r.route_id = t.route_id
        WHERE st.stop_id = ?
          AND st.pickup_type != 1
        ORDER BY st.departure_secs ASC
        """,
        (stop_id,),
    ).fetchall()

    candidates: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        if not _mode_matches(row["mode_key"], mode_filter):
            continue
        dep_secs = row["departure_secs"]
        sid = row["service_id"]

        if sid in today_services and dep_secs >= current_secs:
            candidates.append((dep_secs, dict(row)))

        if sid in yesterday_services and dep_secs >= 86400:
            shifted_secs = dep_secs - 86400
            if shifted_secs >= current_secs:
                item = dict(row)
                item["is_overnight_from_previous_day"] = True
                candidates.append((shifted_secs, item))

    candidates.sort(key=lambda pair: (pair[0], pair[1]["route_short_name"]))

    within_window = [
        _format_departure_item(eff_secs, current_secs, item)
        for eff_secs, item in candidates
        if eff_secs <= end_secs
    ]
    if within_window:
        return within_window[:limit], False

    later_today = [
        _format_departure_item(eff_secs, current_secs, item)
        for eff_secs, item in candidates
    ]
    return later_today[:limit], bool(later_today)


def _format_departure_item(
    effective_secs: int,
    current_secs: int,
    row: dict[str, Any],
) -> dict[str, Any]:
    diff_mins = max(0, round((effective_secs - current_secs) / 60.0))
    return {
        "trip_id": row["trip_id"],
        "route_id": row["route_id"],
        "operator": row["operator"],
        "route_short_name": row["route_short_name"],
        "route_long_name": row["route_long_name"],
        "mode_key": row["mode_key"],
        "mode_label": row["mode_label"],
        "route_color": row["route_color"],
        "route_text_color": row["route_text_color"],
        "route_url": row["route_url"],
        "headsign": row["trip_headsign"] or row["route_long_name"],
        "departure_time": format_seconds_hhmm(effective_secs),
        "raw_departure_time": row["departure_time"],
        "minutes_until": diff_mins,
    }


def find_nearby_transit(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_m: int = 1000,
    limit: int = 12,
    mode_filter: str = "all",
    operator_filter: str = "all",
    target_dt: dt.datetime | None = None,
    window_mins: int = 180,
) -> list[dict[str, Any]]:
    """Busca paradas cercanas (TIB + EMT Palma) ordenadas por distancia y sus próximos horarios."""
    if target_dt is None:
        target_dt = dt.datetime.now()

    lat_delta = radius_m / 111_320.0
    cos_lat = max(0.2, math.cos(math.radians(lat)))
    lon_delta = radius_m / (111_320.0 * cos_lat)

    stop_rows = conn.execute(
        """
        SELECT stop_id, operator, stop_code, stop_name, stop_lat, stop_lon, zone_id, stop_url
        FROM stops
        WHERE stop_lat BETWEEN ? AND ?
          AND stop_lon BETWEEN ? AND ?
        """,
        (lat - lat_delta, lat + lat_delta, lon - lon_delta, lon + lon_delta),
    ).fetchall()

    nearby: list[tuple[float, sqlite3.Row]] = []
    for row in stop_rows:
        if not _operator_matches(row["operator"], operator_filter):
            continue
        dist = haversine_meters(lat, lon, row["stop_lat"], row["stop_lon"])
        if dist <= radius_m:
            nearby.append((dist, row))

    nearby.sort(key=lambda item: item[0])

    results: list[dict[str, Any]] = []
    for dist, stop_row in nearby:
        routes_rows = conn.execute(
            """
            SELECT r.route_id, r.operator, r.route_short_name, r.route_long_name, r.mode_key,
                   r.mode_label, r.route_color, r.route_text_color, r.route_url
            FROM stop_routes sr
            JOIN routes r ON r.route_id = sr.route_id
            WHERE sr.stop_id = ?
            ORDER BY r.mode_key DESC, r.route_short_name ASC
            """,
            (stop_row["stop_id"],),
        ).fetchall()

        routes = [dict(r) for r in routes_rows if _mode_matches(r["mode_key"], mode_filter)]
        if mode_filter != "all" and not routes:
            continue

        departures, outside_window = _query_stop_departures(
            conn,
            stop_row["stop_id"],
            target_dt=target_dt,
            window_mins=window_mins,
            limit=10,
            mode_filter=mode_filter,
        )

        results.append(
            {
                "stop_id": stop_row["stop_id"],
                "operator": stop_row["operator"],
                "stop_code": stop_row["stop_code"],
                "stop_name": stop_row["stop_name"],
                "lat": stop_row["stop_lat"],
                "lon": stop_row["stop_lon"],
                "zone_id": stop_row["zone_id"],
                "stop_url": stop_row["stop_url"],
                "distance_m": round(dist),
                "walk_minutes": max(1, round(dist / WALK_SPEED_M_PER_MIN)),
                "routes": routes,
                "departures": departures,
                "departures_outside_window": outside_window,
            }
        )
        if len(results) >= limit:
            break

    return results


def get_stop_daily_schedule(
    conn: sqlite3.Connection,
    stop_id: str,
    service_date: dt.date,
    route_id: str | None = None,
) -> dict[str, Any] | None:
    """Devuelve toda la programación del día para una parada concreta."""
    stop = conn.execute(
        "SELECT stop_id, operator, stop_code, stop_name, stop_lat, stop_lon, stop_url FROM stops WHERE stop_id = ?",
        (stop_id,),
    ).fetchone()
    if not stop:
        return None

    active_services = get_active_service_ids(conn, service_date)
    query = """
        SELECT
            st.departure_secs,
            st.departure_time,
            t.trip_id,
            t.service_id,
            t.trip_headsign,
            r.route_id,
            r.operator,
            r.route_short_name,
            r.route_long_name,
            r.mode_key,
            r.mode_label,
            r.route_color,
            r.route_text_color
        FROM stop_times st
        JOIN trips t ON t.trip_id = st.trip_id
        JOIN routes r ON r.route_id = t.route_id
        WHERE st.stop_id = ?
          AND st.pickup_type != 1
    """
    params: list[Any] = [stop_id]
    if route_id:
        query += " AND r.route_id = ?"
        params.append(route_id)
    query += " ORDER BY st.departure_secs ASC"

    departures = []
    for row in conn.execute(query, params):
        if row["service_id"] not in active_services:
            continue
        departures.append(
            {
                "departure_time": format_seconds_hhmm(row["departure_secs"]),
                "raw_departure_time": row["departure_time"],
                "after_midnight": row["departure_secs"] >= 86400,
                "route_id": row["route_id"],
                "operator": row["operator"],
                "route_short_name": row["route_short_name"],
                "route_long_name": row["route_long_name"],
                "mode_key": row["mode_key"],
                "mode_label": row["mode_label"],
                "route_color": row["route_color"],
                "route_text_color": row["route_text_color"],
                "headsign": row["trip_headsign"] or row["route_long_name"],
            }
        )

    routes = [
        dict(r)
        for r in conn.execute(
            """
            SELECT r.route_id, r.operator, r.route_short_name, r.route_long_name, r.mode_key,
                   r.mode_label, r.route_color, r.route_text_color
            FROM stop_routes sr
            JOIN routes r ON r.route_id = sr.route_id
            WHERE sr.stop_id = ?
            ORDER BY r.route_short_name ASC
            """,
            (stop_id,),
        )
    ]

    return {
        "stop": dict(stop),
        "date": service_date.isoformat(),
        "routes": routes,
        "departures": departures,
    }


def search_stops_by_text(
    conn: sqlite3.Connection,
    query: str,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Busca paradas por nombre o código para sugerencias o respaldo sin conexión."""
    cleaned = (query or "").strip()
    if not cleaned:
        return []
    pattern = f"%{cleaned}%"
    rows = conn.execute(
        """
        SELECT stop_id, operator, stop_code, stop_name, stop_lat, stop_lon, stop_url
        FROM stops
        WHERE stop_name LIKE ? OR stop_code LIKE ?
        ORDER BY
            CASE WHEN stop_code = ? THEN 0
                 WHEN stop_name LIKE ? THEN 1
                 ELSE 2 END,
            stop_name ASC
        LIMIT ?
        """,
        (pattern, pattern, cleaned, f"{cleaned}%", limit),
    ).fetchall()
    return [dict(r) for r in rows]


def main() -> None:
    parser = argparse.ArgumentParser(description="Gestor GTFS TIB Mallorca + EMT Palma")
    parser.add_argument("--refresh", action="store_true", help="Descarga GTFS oficiales (TIB y EMT Palma) y reconstruye SQLite")
    parser.add_argument("--rebuild", action="store_true", help="Reconstruye SQLite desde los ZIP locales")
    args = parser.parse_args()

    if args.refresh:
        print(f"Descargando GTFS TIB desde {TIB_GTFS_URL}...")
        download_gtfs_zip(DEFAULT_TIB_ZIP, TIB_GTFS_URL)
        print(f"Descargando GTFS EMT Palma desde {EMT_GTFS_URL}...")
        download_gtfs_zip(DEFAULT_EMT_ZIP, EMT_GTFS_URL)
        stats = build_sqlite_from_gtfs(db_path=DEFAULT_DB_PATH)
        print("Base de datos unificada actualizada:", stats)
    elif args.rebuild or not DEFAULT_DB_PATH.exists():
        stats = build_sqlite_from_gtfs(db_path=DEFAULT_DB_PATH)
        print("Base de datos unificada construida:", stats)
    else:
        with open_db(DEFAULT_DB_PATH) as conn:
            print("Base de datos existente:", get_feed_stats(conn))


if __name__ == "__main__":
    main()
