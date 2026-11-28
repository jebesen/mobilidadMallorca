"""Pruebas unitarias y de integración para la app de movilidad Mallorca (TIB + EMT Palma)."""

from __future__ import annotations

import datetime as dt
import io
import json
import tempfile
import threading
import unittest
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from geocode import GeocodingError, geocode_mallorca_address, is_in_mallorca, parse_coordinates
from gtfs_db import (
    DEFAULT_DB_PATH,
    build_sqlite_from_gtfs,
    find_nearby_transit,
    get_active_service_ids,
    get_stop_daily_schedule,
    open_db,
)
from private_transport import (
    AIRPORT_MIN_FARE_EUR,
    AIRPORT_SUPPLEMENT_EUR,
    build_uber_link,
    estimate_taxi_fare,
    plan_private_options,
    select_tariff,
)
from routing import plan_top_routes
from server import create_server


def create_sample_gtfs_zip(zip_path: Path) -> None:
    """Genera un paquete GTFS mínimo para validar calendario, modos y medianoche."""
    files = {
        "feed_info.txt": (
            "feed_publisher_name,feed_publisher_url,feed_lang,feed_start_date,feed_end_date,feed_version,feed_contact_url\n"
            "CTMR4,http://www.tib.org,ca,20260101,20261231,test-1.0,https://www.tib.org\n"
        ),
        "agency.txt": (
            "agency_id,agency_name,agency_url,agency_timezone,agency_phone\n"
            "CTM,Consorci de Transports de Mallorca,http://www.tib.org,Europe/Madrid,971177777\n"
        ),
        "stops.txt": (
            "stop_id,stop_code,stop_name,stop_lat,stop_lon,zone_id,stop_url,parent_station,location_type\n"
            "S1,101,Estació Intermodal (bus),39.5762,2.6540,100,https://www.tib.org/101,,0\n"
            "S2,102,Estació Intermodal (tren),39.5765,2.6545,100,https://www.tib.org/102,,\n"
            "S_ELEV,999,Ascensor Planta -1,39.5763,2.6541,100,,,3\n"
            "S_FAR,103,Alcúdia Centre,39.8530,3.1210,200,,,0\n"
        ),
        "routes.txt": (
            "route_id,agency_id,route_short_name,route_long_name,route_type,route_url,route_color,route_text_color\n"
            "R_BUS,CTM,101,Andratx - Palma,3,https://www.tib.org/101,ea2423,ffffff\n"
            "R_TRN,CTM,T1,Palma - Inca,2,https://www.tib.org/T1,005192,ffffff\n"
        ),
        "calendar.txt": (
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "SVC_WEEK,1,1,1,1,1,0,0,20260101,20261231\n"
            "SVC_SAT,0,0,0,0,0,1,0,20260101,20261231\n"
        ),
        "calendar_dates.txt": (
            "service_id,date,exception_type\n"
            "SVC_WEEK,20261127,2\n"
            "SVC_SAT,20261127,1\n"
        ),
        "trips.txt": (
            "route_id,service_id,trip_id,trip_headsign,direction_id\n"
            "R_BUS,SVC_WEEK,T_DAY,Palma,0\n"
            "R_BUS,SVC_SAT,T_NIGHT,Palma Nocturn,0\n"
            "R_TRN,SVC_SAT,T_TRAIN,Inca,0\n"
        ),
        "stop_times.txt": (
            "trip_id,arrival_time,departure_time,stop_id,stop_sequence,pickup_type,drop_off_type\n"
            "T_DAY,12:00:00,12:00:00,S1,1,0,0\n"
            "T_NIGHT,24:30:00,24:30:00,S1,1,0,0\n"
            "T_TRAIN,12:15:00,12:15:00,S2,1,0,0\n"
            "T_DAY,12:45:00,12:45:00,S_FAR,1,0,0\n"
        ),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8"))
    zip_path.write_bytes(buf.getvalue())


class GtfsEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.zip_path = Path(self.tmp_dir.name) / "sample.zip"
        self.db_path = Path(self.tmp_dir.name) / "sample.sqlite"
        create_sample_gtfs_zip(self.zip_path)
        build_sqlite_from_gtfs(self.zip_path, self.db_path)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_filters_non_boarding_stops(self) -> None:
        with open_db(self.db_path) as conn:
            stop_ids = {r[0] for r in conn.execute("SELECT stop_id FROM stops")}
            self.assertEqual(stop_ids, {"S1", "S2", "S_FAR"})

    def test_calendar_and_exceptions(self) -> None:
        with open_db(self.db_path) as conn:
            # 2026-11-26 es jueves normal
            self.assertEqual(get_active_service_ids(conn, dt.date(2026, 11, 26)), {"SVC_WEEK"})
            # 2026-11-27 es viernes con excepción: quita SVC_WEEK y añade SVC_SAT
            self.assertEqual(get_active_service_ids(conn, dt.date(2026, 11, 27)), {"SVC_SAT"})

    def test_overnight_departure_from_previous_service_day(self) -> None:
        with open_db(self.db_path) as conn:
            # Sábado 2026-11-28 tiene SVC_SAT con T_NIGHT a las 24:30 -> domingo 00:30
            stops = find_nearby_transit(
                conn,
                lat=39.5762,
                lon=2.6540,
                radius_m=500,
                target_dt=dt.datetime(2026, 11, 29, 0, 15),
                window_mins=60,
            )
            self.assertEqual(stops[0]["stop_id"], "S1")
            deps = stops[0]["departures"]
            self.assertEqual(len(deps), 1)
            self.assertEqual(deps[0]["departure_time"], "00:30")
            self.assertEqual(deps[0]["minutes_until"], 15)

    def test_mode_filter_and_daily_schedule(self) -> None:
        with open_db(self.db_path) as conn:
            stops = find_nearby_transit(
                conn,
                lat=39.5762,
                lon=2.6540,
                radius_m=500,
                mode_filter="train",
                target_dt=dt.datetime(2026, 11, 28, 12, 0),
            )
            self.assertEqual([s["stop_id"] for s in stops], ["S2"])
            schedule = get_stop_daily_schedule(conn, "S2", dt.date(2026, 11, 28))
            assert schedule is not None
            self.assertEqual(len(schedule["departures"]), 1)
            self.assertEqual(schedule["departures"][0]["route_short_name"], "T1")

    def test_geocoding_coordinates_and_local_fallback(self) -> None:
        self.assertEqual(parse_coordinates("39.576, 2.654"), (39.576, 2.654))
        self.assertTrue(is_in_mallorca(39.576, 2.654))
        self.assertFalse(is_in_mallorca(40.4168, -3.7038))  # Madrid fuera de Mallorca

        with open_db(self.db_path) as conn:
            primary, _ = geocode_mallorca_address("Alcúdia", conn=conn, allow_network=False)
            self.assertEqual(primary.source, "local_stop")
            self.assertIn("(Parada TIB)", primary.display_name)
            self.assertAlmostEqual(primary.lat, 39.8530, places=3)

            with self.assertRaises(GeocodingError):
                geocode_mallorca_address("40.4168, -3.7038", conn=conn, allow_network=False)

    def test_http_server_endpoints(self) -> None:
        httpd = create_server(host="127.0.0.1", port=0, db_path=self.db_path, allow_geocode_network=False)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health") as resp:
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")
                self.assertEqual(health["feed"]["stops_count"], 3)

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/search?lat=39.5762&lon=2.6540&radius=500&date=2026-11-28&time=12:00"
            ) as resp:
                search_data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(search_data["stops"]), 2)
                self.assertEqual(search_data["stops"][0]["stop_id"], "S1")

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/stops/S2/schedule?date=2026-11-28"
            ) as resp:
                sched = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(sched["stop"]["stop_id"], "S2")
                self.assertEqual(len(sched["departures"]), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_frequencies_and_interpolation_for_emt(self) -> None:
        emt_zip = Path(self.tmp_dir.name) / "emt.zip"
        merged_db = Path(self.tmp_dir.name) / "merged.sqlite"
        files = {
            "agency.txt": "agency_id,agency_name,agency_url,agency_timezone,agency_phone\nEMT,EMT Palma,http://www.emtpalma.cat,Europe/Madrid,971214444\n",
            "stops.txt": (
                "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type\n"
                "E1,1,Plaça Espanya,39.5756,2.6545,0\n"
                "E2,2,Parada Intermedia,39.5620,2.6900,0\n"
                "E3,3,Aeroport,39.5487,2.7327,0\n"
            ),
            "routes.txt": (
                "route_id,agency_id,route_short_name,route_long_name,route_type,route_color,route_text_color\n"
                "LA1,EMT,A1,Aeroport - Palma,3,0072CE,FFFFFF\n"
            ),
            "calendar.txt": (
                "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                "ALL,1,1,1,1,1,1,1,20260101,20261231\n"
            ),
            "trips.txt": "route_id,service_id,trip_id,trip_headsign,direction_id\nLA1,ALL,TA1,Aeroport,0\n",
            "stop_times.txt": (
                "trip_id,arrival_time,departure_time,stop_id,stop_sequence,shape_dist_traveled\n"
                "TA1,08:00:00,08:00:00,E1,1,0.0\n"
                "TA1, , ,E2,2,5.0\n"
                "TA1,08:20:00,08:20:00,E3,3,10.0\n"
            ),
            "frequencies.txt": "trip_id,start_time,end_time,headway_secs,exact_times\nTA1,10:00:00,11:00:01,1800,1\n",
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in files.items():
                zf.writestr(name, content.encode("utf-8"))
        emt_zip.write_bytes(buf.getvalue())

        stats = build_sqlite_from_gtfs(
            db_path=merged_db,
            feeds=[("tib", "TIB", self.zip_path), ("emt", "EMT Palma", emt_zip)],
        )
        self.assertEqual(stats["operators"], ["EMT", "TIB"])
        with open_db(merged_db) as conn:
            # 10:00, 10:30, 11:00 => parada intermedia interpolada exactamente a mitad (+10m)
            stops = find_nearby_transit(
                conn,
                lat=39.5620,
                lon=2.6900,
                radius_m=200,
                operator_filter="emt",
                target_dt=dt.datetime(2026, 11, 28, 10, 0),
            )
            self.assertEqual(len(stops), 1)
            self.assertEqual([d["departure_time"] for d in stops[0]["departures"]], ["10:10", "10:40", "11:10"])

    def test_real_tib_database_queries(self) -> None:
        if not DEFAULT_DB_PATH.exists():
            self.skipTest("data/mallorca_transit.sqlite no existe")
        with open_db(DEFAULT_DB_PATH) as conn:
            # Coordenadas de Plaça d'Espanya, Palma
            stops = find_nearby_transit(
                conn,
                lat=39.5762,
                lon=2.6540,
                radius_m=600,
                target_dt=dt.datetime(2026, 11, 28, 11, 45),
            )
            self.assertGreater(len(stops), 0)
            stop_names = " ".join(s["stop_name"] for s in stops)
            self.assertIn("Estació Intermodal", stop_names)

            # Ruta real con origen Palma y destino Sóller (Top 3 opciones)
            plan = plan_top_routes(
                conn,
                orig_lat=39.5762,
                orig_lon=2.6540,
                orig_label="Plaça d'Espanya, Palma",
                dest_lat=39.7664,
                dest_lon=2.7153,
                dest_label="Sóller",
                target_dt=dt.datetime(2026, 11, 28, 11, 45),
                radius_m=1200,
                max_options=3,
            )
            self.assertGreater(len(plan["options"]), 0)
            self.assertLessEqual(len(plan["options"]), 3)
            self.assertEqual(plan["options"][0]["rank"], 1)

    def test_origin_destination_routing_and_api_route(self) -> None:
        with open_db(self.db_path) as conn:
            # En el fixture de muestra: S1 (bus) -> S2 (tren, ~54m) conecta hacia Inca o similar;
            # añadimos un segundo caso sobre la BD sintética: S1 -> S_FAR vía T_DAY
            plan = plan_top_routes(
                conn,
                orig_lat=39.5762,
                orig_lon=2.6540,
                orig_label="Origen",
                dest_lat=39.8530,
                dest_lon=3.1210,
                dest_label="Alcúdia",
                target_dt=dt.datetime(2026, 11, 26, 11, 30),
                radius_m=500,
                max_options=3,
            )
            self.assertEqual(len(plan["options"]), 1)
            opt = plan["options"][0]
            self.assertEqual(opt["transfers"], 0)
            self.assertEqual(opt["routes_summary"], ["TIB 101"])
            self.assertEqual(opt["arrival_time"], "12:45")

        httpd = create_server(host="127.0.0.1", port=0, db_path=self.db_path, allow_geocode_network=False)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            url = (
                f"http://127.0.0.1:{port}/api/route?"
                "orig_lat=39.5762&orig_lon=2.6540&dest_lat=39.8530&dest_lon=3.1210"
                "&date=2026-11-26&time=11:30&radius=500"
            )
            with urllib.request.urlopen(url) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(data["options"]), 1)
                self.assertEqual(data["options"][0]["arrival_time"], "12:45")
                kinds = [p["kind"] for p in data["private_options"]]
                self.assertEqual(kinds, ["taxi", "uber"])
                # Sin red: distancia estimada localmente
                self.assertEqual(data["private_options"][0]["distance_source"], "estimate")
                self.assertTrue(data["private_options"][1]["booking_url"].startswith("https://m.uber.com/ul/?"))
                self.assertIn("private_disclaimer", data)
                self.assertEqual(data["query_params"]["include"], ["private", "public"])

            # Solo taxi/Uber: no se calcula transporte público
            with urllib.request.urlopen(url + "&include=private") as resp:
                only_private = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(only_private["options"], [])
                self.assertEqual(len(only_private["private_options"]), 2)
                self.assertEqual(only_private["query_params"]["include"], ["private"])

            # Solo transporte público: sin opciones privadas
            with urllib.request.urlopen(url + "&include=public") as resp:
                only_public = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(only_public["options"]), 1)
                self.assertEqual(only_public["private_options"], [])

            # Valor inválido -> se calculan ambos
            with urllib.request.urlopen(url + "&include=avion") as resp:
                fallback = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(fallback["query_params"]["include"], ["private", "public"])
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_emt_stop_name_prefix_is_stripped(self) -> None:
        emt_zip = Path(self.tmp_dir.name) / "emt_names.zip"
        db = Path(self.tmp_dir.name) / "emt_names.sqlite"
        files = {
            "agency.txt": "agency_id,agency_name,agency_url,agency_timezone\nEMT,EMT Palma,http://www.emtpalma.cat,Europe/Madrid\n",
            "stops.txt": (
                "stop_id,stop_code,stop_name,stop_lat,stop_lon,location_type,parent_station\n"
                "1,1,1-Sindicat - Àrea d'intercanvi Sindicat,39.5716,2.6555,0, \n"
                "2,2,Sense prefix,39.5756,2.6545,0,\n"
            ),
            "routes.txt": "route_id,agency_id,route_short_name,route_long_name,route_type\nL1,EMT,1,Portopí - Sindicat,3\n",
            "calendar.txt": (
                "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
                "ALL,1,1,1,1,1,1,1,20260101,20261231\n"
            ),
            "trips.txt": "route_id,service_id,trip_id\nL1,ALL,T1\n",
            "stop_times.txt": (
                "trip_id,arrival_time,departure_time,stop_id,stop_sequence\n"
                "T1,08:00:00,08:00:00,1,1\n"
                "T1,08:05:00,08:05:00,2,2\n"
            ),
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in files.items():
                zf.writestr(name, content.encode("utf-8"))
        emt_zip.write_bytes(buf.getvalue())
        build_sqlite_from_gtfs(db_path=db, feeds=[("emt", "EMT Palma", emt_zip)])
        with open_db(db) as conn:
            names = dict(conn.execute("SELECT stop_id, stop_name FROM stops").fetchall())
            parents = {r[0] for r in conn.execute("SELECT parent_station FROM stops")}
        self.assertEqual(names["emt:1"], "Sindicat - Àrea d'intercanvi Sindicat")
        self.assertEqual(names["emt:2"], "Sense prefix")
        self.assertEqual(parents, {""})

    def test_real_emt_database_queries(self) -> None:
        if not DEFAULT_DB_PATH.exists():
            self.skipTest("data/mallorca_transit.sqlite no existe")
        with open_db(DEFAULT_DB_PATH) as conn:
            if not conn.execute("SELECT 1 FROM stops WHERE operator = 'EMT' LIMIT 1").fetchone():
                self.skipTest("La BD no contiene datos de EMT Palma")
            feed_end = conn.execute(
                "SELECT feed_end_date FROM feed_info WHERE operator = 'EMT'"
            ).fetchone()[0]
            # Lunes laborable dentro del periodo de vigencia del feed EMT
            target = dt.datetime(2026, 11, 30, 9, 0)
            if feed_end and target.strftime("%Y%m%d") > feed_end:
                self.skipTest("El feed EMT local ya no cubre la fecha de prueba")

            stops = find_nearby_transit(
                conn,
                lat=39.5762,
                lon=2.6540,
                radius_m=300,
                operator_filter="emt",
                target_dt=target,
            )
            self.assertGreater(len(stops), 0)
            self.assertTrue(all(s["operator"] == "EMT" for s in stops))
            self.assertTrue(any(s["departures"] for s in stops))

            # Plaça d'Espanya -> Aeroport solo con EMT (línea A1)
            plan = plan_top_routes(
                conn,
                orig_lat=39.5762,
                orig_lon=2.6540,
                orig_label="Plaça d'Espanya, Palma",
                dest_lat=39.5487,
                dest_lon=2.7327,
                dest_label="Aeroport",
                target_dt=target,
                operator_filter="emt",
            )
            self.assertGreater(len(plan["options"]), 0)
            for opt in plan["options"]:
                self.assertEqual(opt["operators"], ["EMT"])
            self.assertIn("EMT A1", plan["options"][0]["routes_summary"])


class PrivateTransportTests(unittest.TestCase):
    def test_tariff_selection(self) -> None:
        # Lunes 30/11/2026 a las 10:00 -> tarifa 1
        self.assertEqual(select_tariff(dt.datetime(2026, 11, 30, 10, 0))["code"], "1")
        # Mismo lunes a las 22:00 -> tarifa 2 (nocturna)
        self.assertEqual(select_tariff(dt.datetime(2026, 11, 30, 22, 0))["code"], "2")
        # Sábado 28/11/2026 -> tarifa 2
        self.assertEqual(select_tariff(dt.datetime(2026, 11, 28, 12, 0))["code"], "2")
        # Martes 08/12/2026 (Inmaculada, festivo) -> tarifa 2
        self.assertEqual(select_tariff(dt.datetime(2026, 12, 8, 12, 0))["code"], "2")

    def test_taxi_fare_day_and_night(self) -> None:
        day = estimate_taxi_fare(10_000, dt.datetime(2026, 11, 30, 10, 0))
        self.assertAlmostEqual(day["price_min_eur"], 2.50 + 10 * 1.20, places=2)
        self.assertGreater(day["price_max_eur"], day["price_min_eur"])
        night = estimate_taxi_fare(10_000, dt.datetime(2026, 11, 30, 23, 0))
        self.assertAlmostEqual(night["price_min_eur"], 2.85 + 10 * 1.35, places=2)

    def test_airport_supplement_and_minimum(self) -> None:
        to_airport = estimate_taxi_fare(10_000, dt.datetime(2026, 11, 30, 10, 0), airport_trip=True)
        self.assertAlmostEqual(
            to_airport["price_min_eur"], 2.50 + 12.0 + AIRPORT_SUPPLEMENT_EUR, places=2
        )
        short_from_airport = estimate_taxi_fare(
            2_000, dt.datetime(2026, 11, 30, 10, 0), airport_trip=True, from_airport=True
        )
        self.assertEqual(short_from_airport["price_min_eur"], AIRPORT_MIN_FARE_EUR)
        self.assertTrue(short_from_airport["airport_minimum_applied"])

    def test_plan_private_options_offline(self) -> None:
        plan = plan_private_options(
            39.5762, 2.6540, "Plaça d'Espanya",
            39.5487, 2.7327, "Aeroport",
            dt.datetime(2026, 11, 30, 10, 0),
            allow_network=False,
        )
        taxi, uber = plan["options"]
        self.assertEqual(taxi["distance_source"], "estimate")
        # Destino aeropuerto -> suplemento incluido
        self.assertEqual(taxi["supplements"][0]["amount_eur"], AIRPORT_SUPPLEMENT_EUR)
        # Uber en Mallorca usa taxis con taxímetro: mismo precio
        self.assertEqual(taxi["price_min_eur"], uber["price_min_eur"])
        self.assertGreater(taxi["duration_min"], 5)
        self.assertLess(taxi["duration_min"], 40)

    def test_uber_link_contains_coordinates(self) -> None:
        url = build_uber_link(39.5762, 2.654, "Origen", 39.5487, 2.7327, "Aeroport")
        parsed = urllib.parse.urlparse(url)
        query = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(query["pickup[latitude]"], ["39.576200"])
        self.assertEqual(query["dropoff[nickname]"], ["Aeroport"])


if __name__ == "__main__":
    unittest.main()
