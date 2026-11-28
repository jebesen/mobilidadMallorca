"""Motor de rutas origen-destino (0, 1 y 2 transbordos) sobre GTFS unificado TIB + EMT Palma."""

from __future__ import annotations

import datetime as dt
import sqlite3
from bisect import bisect_left
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from gtfs_db import (
    WALK_SPEED_M_PER_MIN,
    format_seconds_hhmm,
    get_active_service_ids,
    haversine_meters,
)

TRANSFER_RADIUS_M = 400.0
MIN_TRANSFER_WAIT_SECS = 180  # 3 min mínimo de margen en transbordos
MAX_TRANSFER_WAIT_SECS = 3600  # 60 min máximo de espera en transbordo
MAX_SEARCH_HORIZON_SECS = 5 * 3600  # Buscar salidas hasta 5 h después de la hora elegida
TRANSFER_SCORE_PENALTY_SECS = 420  # Penalización de 7 min por transbordo al ordenar


@dataclass(frozen=True)
class StopNode:
    stop_id: str
    operator: str
    stop_code: str
    stop_name: str
    lat: float
    lon: float
    parent_station: str


@dataclass(frozen=True)
class StopEvent:
    trip_id: str
    operator: str
    route_id: str
    route_short_name: str
    route_long_name: str
    mode_key: str
    mode_label: str
    route_color: str
    route_text_color: str
    headsign: str
    stop_id: str
    stop_index: int
    arr_secs: int
    dep_secs: int
    pickup_type: int
    drop_off_type: int


def _mode_matches(mode_key: str, mode_filter: str) -> bool:
    if mode_filter == "all":
        return True
    if mode_filter == "bus":
        return mode_key in ("bus", "bus_demand")
    return mode_key == mode_filter


def _operator_matches(operator: str, operator_filter: str) -> bool:
    if operator_filter == "all":
        return True
    return operator.upper() == operator_filter.upper()


def _walk_seconds(distance_m: float) -> int:
    if distance_m <= 20.0:
        return 0
    return max(60, round(distance_m / WALK_SPEED_M_PER_MIN) * 60)


def _load_stops(conn: sqlite3.Connection) -> dict[str, StopNode]:
    rows = conn.execute(
        "SELECT stop_id, operator, stop_code, stop_name, stop_lat, stop_lon, parent_station FROM stops"
    ).fetchall()
    return {
        r["stop_id"]: StopNode(
            stop_id=r["stop_id"],
            operator=r["operator"],
            stop_code=r["stop_code"] or "",
            stop_name=r["stop_name"],
            lat=float(r["stop_lat"]),
            lon=float(r["stop_lon"]),
            parent_station=r["parent_station"] or "",
        )
        for r in rows
    }


def _find_stops_in_radius(
    stops: dict[str, StopNode],
    lat: float,
    lon: float,
    radius_m: int,
    operator_filter: str = "all",
) -> list[tuple[StopNode, float, int]]:
    """Devuelve [(StopNode, distance_m, walk_secs)] dentro del radio."""
    matches: list[tuple[StopNode, float, int]] = []
    for node in stops.values():
        if not _operator_matches(node.operator, operator_filter):
            continue
        dist = haversine_meters(lat, lon, node.lat, node.lon)
        if dist <= radius_m:
            matches.append((node, dist, _walk_seconds(dist)))
    matches.sort(key=lambda item: item[1])
    return matches


def _build_transfer_neighbors(
    stops: dict[str, StopNode],
    max_dist_m: float = TRANSFER_RADIUS_M,
) -> dict[str, list[tuple[str, float, int]]]:
    """Construye vecinos peatonales (entre TIB y EMT también) mediante rejilla espacial."""
    neighbors: dict[str, list[tuple[str, float, int]]] = defaultdict(list)
    cell_size = 0.005  # ~550 m
    grid: dict[tuple[int, int], list[StopNode]] = defaultdict(list)

    for node in stops.values():
        neighbors[node.stop_id].append((node.stop_id, 0.0, MIN_TRANSFER_WAIT_SECS))
        cell = (int(node.lat / cell_size), int(node.lon / cell_size))
        grid[cell].append(node)

    for node in stops.values():
        cx = int(node.lat / cell_size)
        cy = int(node.lon / cell_size)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for other in grid.get((cx + dx, cy + dy), ()):
                    if other.stop_id <= node.stop_id:
                        continue
                    same_station = bool(
                        node.parent_station and node.parent_station == other.parent_station
                    )
                    dist = haversine_meters(node.lat, node.lon, other.lat, other.lon)
                    if dist <= max_dist_m or same_station:
                        buffer_secs = max(MIN_TRANSFER_WAIT_SECS, _walk_seconds(dist) + 120)
                        neighbors[node.stop_id].append((other.stop_id, dist, buffer_secs))
                        neighbors[other.stop_id].append((node.stop_id, dist, buffer_secs))

    return neighbors


def _load_active_schedule_window(
    conn: sqlite3.Connection,
    target_dt: dt.datetime,
    mode_filter: str,
    operator_filter: str,
) -> tuple[dict[str, list[StopEvent]], dict[str, list[StopEvent]], dict[str, list[int]]]:
    """Carga expediciones activas relevantes (día -1 nocturno, día 0 y día +1 si aplica)."""
    base_date = target_dt.date()
    day_offsets = [(-1, -86400), (0, 0)]
    if target_dt.hour >= 20:
        day_offsets.append((1, 86400))

    t0 = target_dt.hour * 3600 + target_dt.minute * 60 + target_dt.second
    max_relevant = t0 + MAX_SEARCH_HORIZON_SECS + MAX_TRANSFER_WAIT_SECS * 2 + 7200

    trip_sequences: dict[str, list[StopEvent]] = {}
    stop_departures: dict[str, list[StopEvent]] = defaultdict(list)

    for offset_days, shift_secs in day_offsets:
        service_date = base_date + dt.timedelta(days=offset_days)
        services = get_active_service_ids(conn, service_date)
        if not services:
            continue

        placeholders = ",".join("?" * len(services))
        rows = conn.execute(
            f"""
            SELECT
                st.trip_id,
                st.stop_id,
                st.arrival_secs,
                st.departure_secs,
                st.pickup_type,
                st.drop_off_type,
                t.operator,
                t.route_id,
                t.trip_headsign,
                r.route_short_name,
                r.route_long_name,
                r.mode_key,
                r.mode_label,
                r.route_color,
                r.route_text_color
            FROM stop_times st
            JOIN trips t ON t.trip_id = st.trip_id
            JOIN routes r ON r.route_id = t.route_id
            WHERE t.service_id IN ({placeholders})
            ORDER BY st.trip_id, st.stop_sequence ASC
            """,
            tuple(services),
        ).fetchall()

        grouped: dict[str, list[sqlite3.Row]] = defaultdict(list)
        for row in rows:
            if not _mode_matches(row["mode_key"], mode_filter):
                continue
            if not _operator_matches(row["operator"], operator_filter):
                continue
            if offset_days == -1 and row["departure_secs"] < 86400:
                continue
            grouped[row["trip_id"]].append(row)

        for trip_id, trip_rows in grouped.items():
            if len(trip_rows) < 2:
                continue
            first_dep = trip_rows[0]["departure_secs"] + shift_secs
            last_arr = (
                trip_rows[-1]["arrival_secs"]
                if trip_rows[-1]["arrival_secs"] is not None
                else trip_rows[-1]["departure_secs"]
            ) + shift_secs
            if last_arr < t0 or first_dep > max_relevant:
                continue

            day_trip_key = f"{trip_id}@{offset_days}"
            events: list[StopEvent] = []
            for idx, row in enumerate(trip_rows):
                arr_secs = (
                    row["arrival_secs"] if row["arrival_secs"] is not None else row["departure_secs"]
                ) + shift_secs
                dep_secs = row["departure_secs"] + shift_secs
                ev = StopEvent(
                    trip_id=day_trip_key,
                    operator=row["operator"],
                    route_id=row["route_id"],
                    route_short_name=row["route_short_name"],
                    route_long_name=row["route_long_name"],
                    mode_key=row["mode_key"],
                    mode_label=row["mode_label"],
                    route_color=row["route_color"],
                    route_text_color=row["route_text_color"],
                    headsign=row["trip_headsign"] or row["route_long_name"],
                    stop_id=row["stop_id"],
                    stop_index=idx,
                    arr_secs=arr_secs,
                    dep_secs=dep_secs,
                    pickup_type=row["pickup_type"],
                    drop_off_type=row["drop_off_type"],
                )
                events.append(ev)
                if ev.pickup_type != 1:
                    stop_departures[ev.stop_id].append(ev)
            trip_sequences[day_trip_key] = events

    stop_dep_times: dict[str, list[int]] = {}
    for stop_id, evs in stop_departures.items():
        evs.sort(key=lambda e: e.dep_secs)
        stop_dep_times[stop_id] = [e.dep_secs for e in evs]

    return trip_sequences, stop_departures, stop_dep_times


def _build_transit_leg_dict(
    trip_events: list[StopEvent],
    board_idx: int,
    alight_idx: int,
    stops: dict[str, StopNode],
) -> dict[str, Any]:
    board_ev = trip_events[board_idx]
    alight_ev = trip_events[alight_idx]
    path_stops = []
    for ev in trip_events[board_idx : alight_idx + 1]:
        node = stops.get(ev.stop_id)
        if node:
            path_stops.append(
                {
                    "stop_id": node.stop_id,
                    "operator": node.operator,
                    "stop_name": node.stop_name,
                    "lat": node.lat,
                    "lon": node.lon,
                    "time": format_seconds_hhmm(ev.dep_secs if ev.stop_index == board_idx else ev.arr_secs),
                }
            )

    duration_min = max(1, round((alight_ev.arr_secs - board_ev.dep_secs) / 60.0))
    from_node = stops[board_ev.stop_id]
    to_node = stops[alight_ev.stop_id]
    return {
        "type": "transit",
        "trip_id": board_ev.trip_id.split("@")[0],
        "operator": board_ev.operator,
        "route_id": board_ev.route_id,
        "route_short_name": board_ev.route_short_name,
        "route_long_name": board_ev.route_long_name,
        "mode_key": board_ev.mode_key,
        "mode_label": board_ev.mode_label,
        "route_color": board_ev.route_color,
        "route_text_color": board_ev.route_text_color,
        "headsign": board_ev.headsign,
        "from_stop": {
            "stop_id": from_node.stop_id,
            "operator": from_node.operator,
            "stop_code": from_node.stop_code,
            "stop_name": from_node.stop_name,
            "lat": from_node.lat,
            "lon": from_node.lon,
        },
        "to_stop": {
            "stop_id": to_node.stop_id,
            "operator": to_node.operator,
            "stop_code": to_node.stop_code,
            "stop_name": to_node.stop_name,
            "lat": to_node.lat,
            "lon": to_node.lon,
        },
        "departure_secs": board_ev.dep_secs,
        "arrival_secs": alight_ev.arr_secs,
        "departure_time": format_seconds_hhmm(board_ev.dep_secs),
        "arrival_time": format_seconds_hhmm(alight_ev.arr_secs),
        "duration_min": duration_min,
        "num_stops": alight_idx - board_idx,
        "stops_path": path_stops,
    }


def _build_walk_leg_dict(
    from_name: str,
    to_name: str,
    from_lat: float,
    from_lon: float,
    to_lat: float,
    to_lon: float,
    distance_m: float,
    start_secs: int,
    end_secs: int,
) -> dict[str, Any]:
    return {
        "type": "walk",
        "from_name": from_name,
        "to_name": to_name,
        "from_lat": from_lat,
        "from_lon": from_lon,
        "to_lat": to_lat,
        "to_lon": to_lon,
        "distance_m": round(distance_m),
        "duration_min": max(1, round((end_secs - start_secs) / 60.0)) if distance_m > 20 else 0,
        "start_time": format_seconds_hhmm(start_secs),
        "end_time": format_seconds_hhmm(end_secs),
    }


def _assemble_itinerary(
    transit_segments: list[tuple[list[StopEvent], int, int]],
    orig_label: str,
    orig_lat: float,
    orig_lon: float,
    dest_label: str,
    dest_lat: float,
    dest_lon: float,
    orig_walk_info: tuple[float, int],
    dest_walk_info: tuple[float, int],
    transfer_walks: list[tuple[float, int]],
    stops: dict[str, StopNode],
    query_start_secs: int,
) -> dict[str, Any]:
    orig_dist_m, orig_walk_secs = orig_walk_info
    dest_dist_m, dest_walk_secs = dest_walk_info

    first_ev = transit_segments[0][0][transit_segments[0][1]]
    last_ev = transit_segments[-1][0][transit_segments[-1][2]]

    leave_origin_secs = max(query_start_secs, first_ev.dep_secs - orig_walk_secs)
    dest_arrival_secs = last_ev.arr_secs + dest_walk_secs

    legs: list[dict[str, Any]] = []
    first_stop = stops[first_ev.stop_id]
    if orig_dist_m > 20:
        legs.append(
            _build_walk_leg_dict(
                orig_label,
                first_stop.stop_name,
                orig_lat,
                orig_lon,
                first_stop.lat,
                first_stop.lon,
                orig_dist_m,
                leave_origin_secs,
                leave_origin_secs + orig_walk_secs,
            )
        )

    total_walk_m = orig_dist_m + dest_dist_m
    total_walk_secs = orig_walk_secs + dest_walk_secs

    for idx, (events, b_idx, a_idx) in enumerate(transit_segments):
        legs.append(_build_transit_leg_dict(events, b_idx, a_idx, stops))
        if idx < len(transit_segments) - 1:
            curr_stop = stops[events[a_idx].stop_id]
            next_ev = transit_segments[idx + 1][0][transit_segments[idx + 1][1]]
            next_stop = stops[next_ev.stop_id]
            t_dist_m, _ = transfer_walks[idx]
            t_walk_secs = _walk_seconds(t_dist_m)
            total_walk_m += t_dist_m
            total_walk_secs += t_walk_secs
            arr_t = events[a_idx].arr_secs
            legs.append(
                _build_walk_leg_dict(
                    curr_stop.stop_name,
                    next_stop.stop_name,
                    curr_stop.lat,
                    curr_stop.lon,
                    next_stop.lat,
                    next_stop.lon,
                    t_dist_m,
                    arr_t,
                    arr_t + max(60, t_walk_secs),
                )
            )

    last_stop = stops[last_ev.stop_id]
    if dest_dist_m > 20:
        legs.append(
            _build_walk_leg_dict(
                last_stop.stop_name,
                dest_label,
                last_stop.lat,
                last_stop.lon,
                dest_lat,
                dest_lon,
                dest_dist_m,
                last_ev.arr_secs,
                dest_arrival_secs,
            )
        )

    transfers = len(transit_segments) - 1
    total_duration_min = max(1, round((dest_arrival_secs - leave_origin_secs) / 60.0))
    wait_before_board_min = max(0, round((first_ev.dep_secs - query_start_secs - orig_walk_secs) / 60.0))
    score = (
        dest_arrival_secs
        + transfers * TRANSFER_SCORE_PENALTY_SECS
        + round(total_walk_secs * 0.4)
    )

    route_signature = tuple(
        (events[b_idx].operator, events[b_idx].route_short_name)
        for events, b_idx, _ in transit_segments
    )
    trip_signature = tuple(
        events[b_idx].trip_id for events, b_idx, _ in transit_segments
    )

    return {
        "_score": score,
        "_dest_arrival_secs": dest_arrival_secs,
        "_route_signature": route_signature,
        "_trip_signature": trip_signature,
        "departure_time": format_seconds_hhmm(leave_origin_secs),
        "first_boarding_time": format_seconds_hhmm(first_ev.dep_secs),
        "arrival_time": format_seconds_hhmm(dest_arrival_secs),
        "total_duration_min": total_duration_min,
        "wait_minutes": wait_before_board_min,
        "transfers": transfers,
        "walk_distance_m": round(total_walk_m),
        "walk_minutes": round(total_walk_secs / 60.0),
        "operators": list(dict.fromkeys(events[b_idx].operator for events, b_idx, _ in transit_segments)),
        "routes_summary": [f"{op} {short}" for op, short in route_signature],
        "legs": legs,
    }


def plan_top_routes(
    conn: sqlite3.Connection,
    orig_lat: float,
    orig_lon: float,
    orig_label: str,
    dest_lat: float,
    dest_lon: float,
    dest_label: str,
    target_dt: dt.datetime,
    radius_m: int = 1200,
    mode_filter: str = "all",
    operator_filter: str = "all",
    max_options: int = 3,
) -> dict[str, Any]:
    """Calcula las mejores opciones de transporte público (TIB + EMT Palma) entre origen y destino."""
    stops = _load_stops(conn)
    orig_matches = _find_stops_in_radius(stops, orig_lat, orig_lon, radius_m, operator_filter=operator_filter)
    dest_matches = _find_stops_in_radius(stops, dest_lat, dest_lon, radius_m, operator_filter=operator_filter)

    direct_walk_m = round(haversine_meters(orig_lat, orig_lon, dest_lat, dest_lon))
    direct_walk_min = max(1, round(direct_walk_m / WALK_SPEED_M_PER_MIN))

    if not orig_matches or not dest_matches:
        return {
            "options": [],
            "direct_walk": {"distance_m": direct_walk_m, "duration_min": direct_walk_min},
            "origin_stops_count": len(orig_matches),
            "dest_stops_count": len(dest_matches),
        }

    orig_map = {node.stop_id: (dist, w_secs) for node, dist, w_secs in orig_matches}
    dest_map = {node.stop_id: (dist, w_secs) for node, dist, w_secs in dest_matches}

    trip_sequences, stop_departures, stop_dep_times = _load_active_schedule_window(
        conn, target_dt, mode_filter, operator_filter
    )
    transfer_neighbors = _build_transfer_neighbors(stops)

    t0 = target_dt.hour * 3600 + target_dt.minute * 60 + target_dt.second
    horizon = t0 + MAX_SEARCH_HORIZON_SECS

    candidates: list[dict[str, Any]] = []
    first_leg_landings: dict[tuple[str, str], tuple[int, list[StopEvent], int, int, tuple[float, int]]] = {}

    for orig_stop_id, orig_walk in orig_map.items():
        evs = stop_departures.get(orig_stop_id)
        if not evs:
            continue
        dep_times = stop_dep_times[orig_stop_id]
        earliest_board = t0 + orig_walk[1]
        pos = bisect_left(dep_times, earliest_board)
        seen_routes_for_transfer: dict[str, int] = defaultdict(int)

        while pos < len(evs) and evs[pos].dep_secs <= horizon:
            board_ev = evs[pos]
            pos += 1
            events = trip_sequences[board_ev.trip_id]
            b_idx = board_ev.stop_index

            for a_idx in range(b_idx + 1, len(events)):
                alight_ev = events[a_idx]
                if alight_ev.drop_off_type == 1:
                    continue

                if alight_ev.stop_id in dest_map:
                    candidates.append(
                        _assemble_itinerary(
                            [(events, b_idx, a_idx)],
                            orig_label,
                            orig_lat,
                            orig_lon,
                            dest_label,
                            dest_lat,
                            dest_lon,
                            orig_walk,
                            dest_map[alight_ev.stop_id],
                            [],
                            stops,
                            t0,
                        )
                    )

                if seen_routes_for_transfer[board_ev.route_id] < 2:
                    key = (alight_ev.stop_id, board_ev.route_id)
                    existing = first_leg_landings.get(key)
                    if existing is None or alight_ev.arr_secs < existing[0]:
                        first_leg_landings[key] = (
                            alight_ev.arr_secs,
                            events,
                            b_idx,
                            a_idx,
                            orig_walk,
                        )
            seen_routes_for_transfer[board_ev.route_id] += 1

    # 2) Búsqueda con 1 transbordo (incluyendo TIB <-> EMT Palma)
    second_leg_landings: dict[
        tuple[str, str],
        tuple[int, list[StopEvent], int, int, list[StopEvent], int, int, tuple[float, int], tuple[float, int]],
    ] = {}

    for (mid_stop_id, r1_id), (arr1, ev1, b1, a1, orig_walk) in first_leg_landings.items():
        for next_stop_id, t_dist_m, buffer_secs in transfer_neighbors.get(mid_stop_id, []):
            evs2 = stop_departures.get(next_stop_id)
            if not evs2:
                continue
            dep_times2 = stop_dep_times[next_stop_id]
            min_dep2 = arr1 + buffer_secs
            max_dep2 = arr1 + MAX_TRANSFER_WAIT_SECS
            pos2 = bisect_left(dep_times2, min_dep2)

            taken_routes2: set[str] = set()
            while pos2 < len(evs2) and evs2[pos2].dep_secs <= max_dep2:
                board2 = evs2[pos2]
                pos2 += 1
                if board2.route_id == r1_id or board2.route_id in taken_routes2:
                    continue
                taken_routes2.add(board2.route_id)

                events2 = trip_sequences[board2.trip_id]
                b2 = board2.stop_index
                for a2 in range(b2 + 1, len(events2)):
                    alight2 = events2[a2]
                    if alight2.drop_off_type == 1:
                        continue
                    if alight2.stop_id in dest_map:
                        candidates.append(
                            _assemble_itinerary(
                                [(ev1, b1, a1), (events2, b2, a2)],
                                orig_label,
                                orig_lat,
                                orig_lon,
                                dest_label,
                                dest_lat,
                                dest_lon,
                                orig_walk,
                                dest_map[alight2.stop_id],
                                [(t_dist_m, buffer_secs)],
                                stops,
                                t0,
                            )
                        )
                    key2 = (alight2.stop_id, board2.route_id)
                    existing2 = second_leg_landings.get(key2)
                    if existing2 is None or alight2.arr_secs < existing2[0]:
                        second_leg_landings[key2] = (
                            alight2.arr_secs,
                            ev1,
                            b1,
                            a1,
                            events2,
                            b2,
                            a2,
                            orig_walk,
                            (t_dist_m, buffer_secs),
                        )

    # 3) Búsqueda con 2 transbordos solo si aún faltan opciones
    if len({c["_route_signature"] for c in candidates}) < max_options:
        for (mid2_stop_id, r2_id), (arr2, ev1, b1, a1, ev2, b2, a2, orig_walk, tw1) in second_leg_landings.items():
            r1_id = ev1[b1].route_id
            for next_stop_id, t_dist2, buffer2 in transfer_neighbors.get(mid2_stop_id, []):
                evs3 = stop_departures.get(next_stop_id)
                if not evs3:
                    continue
                dep_times3 = stop_dep_times[next_stop_id]
                min_dep3 = arr2 + buffer2
                max_dep3 = arr2 + MAX_TRANSFER_WAIT_SECS
                pos3 = bisect_left(dep_times3, min_dep3)

                taken_routes3: set[str] = set()
                while pos3 < len(evs3) and evs3[pos3].dep_secs <= max_dep3:
                    board3 = evs3[pos3]
                    pos3 += 1
                    if board3.route_id in (r1_id, r2_id) or board3.route_id in taken_routes3:
                        continue
                    taken_routes3.add(board3.route_id)

                    events3 = trip_sequences[board3.trip_id]
                    b3 = board3.stop_index
                    for a3 in range(b3 + 1, len(events3)):
                        alight3 = events3[a3]
                        if alight3.drop_off_type == 1 or alight3.stop_id not in dest_map:
                            continue
                        candidates.append(
                            _assemble_itinerary(
                                [(ev1, b1, a1), (ev2, b2, a2), (events3, b3, a3)],
                                orig_label,
                                orig_lat,
                                orig_lon,
                                dest_label,
                                dest_lat,
                                dest_lon,
                                orig_walk,
                                dest_map[alight3.stop_id],
                                [tw1, (t_dist2, buffer2)],
                                stops,
                                t0,
                            )
                        )

    selected = _select_top_diverse_options(candidates, max_options=max_options)
    return {
        "options": selected,
        "direct_walk": {"distance_m": direct_walk_m, "duration_min": direct_walk_min},
        "origin_stops_count": len(orig_matches),
        "dest_stops_count": len(dest_matches),
    }


def _select_top_diverse_options(
    candidates: list[dict[str, Any]],
    max_options: int = 3,
) -> list[dict[str, Any]]:
    """Selecciona las 3 mejores opciones priorizando rapidez, pocos transbordos y diversidad de líneas."""
    if not candidates:
        return []

    candidates.sort(
        key=lambda c: (
            c["_score"],
            c["transfers"],
            c["total_duration_min"],
            c["walk_distance_m"],
        )
    )

    best_arrival = min(c["_dest_arrival_secs"] for c in candidates)
    direct_arrival_by_trip: dict[str, int] = {}
    for cand in candidates:
        if cand["transfers"] == 0:
            t0_id = cand["_trip_signature"][0]
            prev = direct_arrival_by_trip.get(t0_id)
            if prev is None or cand["_dest_arrival_secs"] < prev:
                direct_arrival_by_trip[t0_id] = cand["_dest_arrival_secs"]

    filtered_candidates: list[dict[str, Any]] = []
    for cand in candidates:
        if cand["transfers"] > 0:
            first_trip = cand["_trip_signature"][0]
            direct_arr = direct_arrival_by_trip.get(first_trip)
            if direct_arr is not None and direct_arr <= cand["_dest_arrival_secs"]:
                continue
        filtered_candidates.append(cand)

    chosen: list[dict[str, Any]] = []
    used_route_sigs: set[tuple[tuple[str, str], ...]] = set()
    used_trip_sigs: set[tuple[str, ...]] = set()

    for cand in filtered_candidates:
        if cand["_dest_arrival_secs"] - best_arrival > 5400 and chosen:
            continue
        r_sig = cand["_route_signature"]
        if r_sig in used_route_sigs:
            continue
        used_route_sigs.add(r_sig)
        used_trip_sigs.add(cand["_trip_signature"])
        chosen.append(cand)
        if len(chosen) >= max_options:
            break

    if len(chosen) < max_options:
        for cand in filtered_candidates:
            t_sig = cand["_trip_signature"]
            if t_sig in used_trip_sigs:
                continue
            used_trip_sigs.add(t_sig)
            chosen.append(cand)
            if len(chosen) >= max_options:
                break

    chosen.sort(key=lambda c: (c["_score"], c["_dest_arrival_secs"]))
    fastest_arr = min(c["_dest_arrival_secs"] for c in chosen)
    clean_options: list[dict[str, Any]] = []

    for idx, opt in enumerate(chosen, start=1):
        if idx == 1:
            badge = "Mejor opción"
        elif (
            opt["_dest_arrival_secs"] == fastest_arr
            and opt["_dest_arrival_secs"] < chosen[0]["_dest_arrival_secs"]
        ):
            badge = "Más rápida"
        elif opt["transfers"] == 0 and any(o["transfers"] > 0 for o in chosen):
            badge = "Directa"
        elif opt["_route_signature"] == chosen[0]["_route_signature"]:
            badge = "Siguiente salida"
        else:
            badge = f"Opción {idx}"

        cleaned = {k: v for k, v in opt.items() if not k.startswith("_")}
        cleaned["rank"] = idx
        cleaned["badge"] = badge
        clean_options.append(cleaned)

    return clean_options
