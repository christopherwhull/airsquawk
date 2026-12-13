import importlib.util
import json
import collections
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("piaware_simulator", Path(__file__).with_name("piaware-simulator.py"))
simulator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(simulator)


class SquawkCommandTests(unittest.TestCase):
    def setUp(self):
        self.assigned = patch.object(simulator, "_assigned_squawks", {"1234", "2345"})
        self.assigned.start()
        self.events = patch.object(simulator, "_log_event")
        self.log_event = self.events.start()
        self.addCleanup(self.assigned.stop)
        self.addCleanup(self.events.stop)
        self.flight = SimpleNamespace(
            hex="a12345", flight="TEST1", squawk="1234", emergency="none",
            phase=simulator._CRUISE, _fp_cache={"squawk": "1234"}, _fp_cache_key="old",
        )
        self.flight.to_json = lambda: {"hex": self.flight.hex, "squawk": self.flight.squawk}
        self.sim = object.__new__(simulator.Simulation)
        self.sim.lock = threading.Lock()
        self.sim.ifr_flights = [self.flight]
        self.sim.vfr_flights = []
        self.sim._dep_queue = [SimpleNamespace(squawk="2345")]
        self.sim.total_messages = 0
        self.sim._emergency_acc = 0.0

    def test_command_updates_feed_and_records_change(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), simulator.make_handler(self.sim, False))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request("POST", "/data/squawk/A12345", "{}", {"Content-Type": "application/json"})
        response = conn.getresponse()
        result = json.loads(response.read())
        self.assertEqual(response.status, 200)
        self.assertEqual(result["from"], "1234")
        self.assertRegex(result["to"], r"^[0-7]{4}$")
        self.assertNotIn(result["to"], simulator.RESERVED_SQUAWKS | {"1234", "2345"})
        self.assertNotIn("1234", simulator._assigned_squawks)
        self.assertIn(result["to"], simulator._assigned_squawks)
        self.assertIsNone(self.flight._fp_cache)
        self.assertIsNone(self.flight._fp_cache_key)
        self.assertEqual(json.loads(self.sim.aircraft_json())["aircraft"][0]["squawk"], result["to"])
        self.log_event.assert_called_once_with(
            "squawk_change", self.flight, from_squawk="1234", to_squawk=result["to"]
        )
        conn.request("POST", "/data/squawk/missing", "{}", {"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 404)
        conn.request("POST", "/data/squawk/a12345", '{"code":"7700"}', {"Content-Type": "application/json"})
        response = conn.getresponse()
        response.read()
        self.assertEqual(response.status, 400)

    def test_rejects_emergency_landed_and_exhausted_without_changing_code(self):
        for phase, emergency, assigned in (
            (simulator._CRUISE, "general", {"1234"}),
            (simulator._LANDED, "none", {"1234"}),
            (simulator._CRUISE, "none", {f"{i:04o}" for i in range(0o10000)}),
        ):
            with self.subTest(phase=phase, emergency=emergency, count=len(assigned)):
                self.flight.phase = phase
                self.flight.emergency = emergency
                with patch.object(simulator, "_assigned_squawks", assigned):
                    result, error = self.sim.change_squawk(self.flight.hex)
                self.assertIsNone(result)
                self.assertTrue(error)
                self.assertEqual(self.flight.squawk, "1234")
        self.log_event.assert_not_called()

    def test_change_is_written_to_event_log(self):
        self.events.stop()
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "events.ndjson")
            with patch.object(simulator, "EVENTS_LOG", path), \
                    patch.object(simulator, "_EVENTS", collections.deque()):
                result, error = self.sim.change_squawk(self.flight.hex)
                self.assertIsNone(error)
                with open(path, encoding="utf-8") as event_file:
                    event = json.loads(event_file.readline())
                self.assertEqual(event["type"], "squawk_change")
                self.assertEqual((event["from_squawk"], event["to_squawk"]),
                                 ("1234", result["to"]))

    def test_procedure_boundaries_change_once_and_survive_restore(self):
        state = {
            "hex": "a12345", "flight": "TEST1", "squawk": "1234", "messages": 1,
            "center_lat": 41.0, "center_lon": -87.0,
            "dep_name": "TEST", "dst_name": "DEST",
            "dep_lat": 41.0, "dep_lon": -87.0, "dst_lat": 41.0, "dst_lon": -80.0,
            "lat": 41.0, "lon": -87.0, "alt": 10000, "target_alt": 20000,
            "gs": 300, "track": 90, "baro_rate": 0, "phase": simulator._CLIMB,
            "sid": "SID1", "star": "STAR1",
            "waypoints": [[41.0, -86.9], [41.0, -85.0], [41.0, -83.0]],
        }
        sid = [{"id": "SIDEND", "lat": 41.0, "lon": -86.9}]
        star = [{"id": "STARENTRY", "lat": 41.0, "lon": -83.0}]
        with patch.object(simulator, "_sid_waypoints_full", return_value=sid), \
                patch.object(simulator, "_star_waypoints_full", return_value=star):
            f = simulator.IFRFlight.from_state(state)
            self.sim.ifr_flights = [f]
            f.lat, f.lon = 41.0, -86.9
            previous = f.wpt_idx
            f._current_target()
            self.sim._procedure_squawk_changes(f, previous)
            sid_code = f.squawk
            self.assertNotEqual(sid_code, "1234")
            self.assertTrue(f._sid_squawk_changed)
            self.assertEqual(self.log_event.call_args.kwargs["reason"], "sid_exit")
            restored = simulator.IFRFlight.from_state(f.to_state())
            self.assertTrue(restored._sid_squawk_changed)
            self.assertFalse(restored._star_squawk_changed)
            self.sim.ifr_flights = [restored]
            restored.lat, restored.lon = 41.0, -83.0
            previous = restored.wpt_idx
            restored._current_target()
            self.sim._procedure_squawk_changes(restored, previous)
            self.assertNotEqual(restored.squawk, sid_code)
            self.assertTrue(restored._star_squawk_changed)
            self.assertEqual(self.log_event.call_args.kwargs["reason"], "star_entry")
            self.assertTrue(simulator.IFRFlight.from_state(restored.to_state())._star_squawk_changed)
            self.sim._procedure_squawk_changes(restored, 0)
            self.assertEqual(self.log_event.call_count, 2)
            restored.normal_squawk = restored.squawk
            restored.squawk, restored.emergency, restored.emergency_left = "7700", "general", 42
            restored = simulator.IFRFlight.from_state(restored.to_state())
            self.assertEqual((restored.squawk, restored.emergency, restored.emergency_left),
                             ("7700", "general", 42))
            self.assertIsNotNone(restored.normal_squawk)

    def test_scheduled_emergencies_last_one_simulated_minute(self):
        for code, emergency in simulator.SIM_EMERGENCY_CODES.items():
            with self.subTest(code=code):
                f = self.flight
                f.squawk, f.emergency, f.normal_squawk = "1234", "none", None
                f.phase = simulator._CRUISE
                f.lat, f.lon, f.dst_lat, f.dst_lon, f.gs = 41.0, -87.0, 41.0, -80.0, 300
                self.sim._emergency_acc = 0.0
                self.log_event.reset_mock()
                with patch.object(simulator, "_assigned_squawks", {"1234", "2345"}), \
                        patch.object(simulator.random, "choice",
                                     side_effect=lambda values: code if code in values else values[0]):
                    self.sim._update_emergencies(3599)
                    self.assertEqual(f.squawk, "1234")
                    self.sim._update_emergencies(1)
                    self.assertEqual((f.squawk, f.emergency, f.emergency_left),
                                     (code, emergency, 60.0))
                    self.assertIn("1234", simulator._assigned_squawks)
                    self.sim._update_emergencies(59)
                    self.assertEqual(f.squawk, code)
                    self.sim._update_emergencies(1)
                    self.assertNotIn(f.squawk, {"1234", "2345"} | simulator.RESERVED_SQUAWKS)
                    self.assertEqual((f.emergency, f.normal_squawk), ("none", None))
                    self.assertNotIn("1234", simulator._assigned_squawks)
                    self.assertEqual([call.kwargs["reason"] for call in self.log_event.call_args_list],
                                     ["emergency_start", "emergency_end"])

    def test_scheduled_emergency_waits_for_an_eligible_flight(self):
        self.sim.ifr_flights = []
        with patch("builtins.print"):
            self.sim._update_emergencies(3600)
        self.assertEqual(self.sim._emergency_acc, 3600)
        self.log_event.assert_not_called()

    def test_emergency_uses_previous_code_if_no_new_code_is_available(self):
        f = self.flight
        f.squawk, f.emergency, f.normal_squawk, f.emergency_left = "7700", "general", "1234", 1
        all_codes = {f"{i:04o}" for i in range(0o10000)}
        with patch.object(simulator, "_assigned_squawks", all_codes), patch("builtins.print") as warning:
            self.sim._update_emergencies(1)
        self.assertEqual((f.squawk, f.emergency, f.normal_squawk), ("1234", "none", None))
        warning.assert_called_once()
        self.assertEqual(self.log_event.call_args.kwargs["reason"], "emergency_end")

    def test_only_selected_vfr_flights_with_a_star_transition(self):
        pair = (("DEP", 41.0, -87.0), ("DEST", 41.0, -85.0))
        for value, stars, expected in ((0.19, [{"name": "STAR"}], True),
                                       (0.20, [{"name": "STAR"}], False),
                                       (0.0, [], False)):
            with self.subTest(value=value, stars=stars), \
                    patch.object(simulator, "AIRPORT_PAIRS", [pair]), \
                    patch.object(simulator, "SIDS_STARS", {"DEST": {"stars": stars}}), \
                    patch.object(simulator, "msa_for", return_value=2000), \
                    patch.object(simulator.random, "random", return_value=value):
                flight = simulator.VFRFlight("a12345", "N123", 41.0, -87.0)
                self.assertEqual(flight.ifr_transition_fraction is not None, expected)
                restored = simulator.VFRFlight.from_state(flight.to_state())
                self.assertEqual(restored.ifr_transition_fraction, flight.ifr_transition_fraction)

    def test_altitude_assignments_preserve_minimums_and_vfr_ceiling(self):
        self.assertEqual(simulator._vfr_altitude(5500), 5500)
        self.assertEqual(simulator._vfr_altitude(12001), 12500)
        self.assertEqual(simulator._vfr_altitude(17500), 17500)
        with self.assertRaises(ValueError):
            simulator._vfr_altitude(17501)
        self.assertEqual(simulator._ifr_altitude(5500), 6000)
        self.assertEqual(simulator._ifr_altitude(6000), 6000)
        self.assertEqual(simulator._ifr_altitude(41901), 42000)

    def test_vfr_ifr_and_cancellation_at_star_entry(self):
        state = {
            "hex": "a12345", "flight": "N123", "squawk": "1200", "messages": 1,
            "center_lat": 41.0, "center_lon": -87.0,
            "dep_name": "DEP", "dst_name": "DEST",
            "dep_lat": 41.0, "dep_lon": -87.0, "dst_lat": 41.0, "dst_lon": -80.0,
            "lat": 41.0, "lon": -86.0, "alt": 5000, "target_alt": 5000,
            "gs": 120, "track": 90, "baro_rate": 0, "phase": simulator._CRUISE,
            "category": "A1", "ifr_transition_fraction": 0.2,
        }
        star = [{"id": "ENTRY", "lat": 41.0, "lon": -85.0}]
        runway = {"id": "09", "lat": 41.0, "lon": -80.0, "hdg": 90, "crs": 90}
        vfr = simulator.VFRFlight.from_state(state)
        self.sim.vfr_flights = [vfr]
        self.sim.ifr_flights = []
        with patch.object(simulator, "_pick_star_by_direction", return_value=("STAR", None)), \
                patch.object(simulator, "_star_waypoints_full", return_value=star), \
                patch.object(simulator, "_sid_waypoints_full", return_value=[]), \
                patch.object(simulator, "_assign_landing_runway", return_value=runway), \
                patch.object(simulator, "_rwy_closed", return_value=False), \
                patch.object(simulator.random, "random", return_value=0.01):
            ifr = self.sim._vfr_to_ifr(vfr)
            self.assertTrue(ifr._from_vfr)
            self.assertEqual((ifr.star, ifr.category), ("STAR", "A1"))
            self.assertNotEqual(ifr.squawk, "1200")
            code = ifr.squawk
            self.sim.vfr_flights = []
            self.sim.ifr_flights = [ifr]
            ifr.lat, ifr.lon = 41.0, -85.0
            previous = ifr.wpt_idx
            ifr._current_target()
            self.sim._procedure_squawk_changes(ifr, previous)
            self.assertTrue(ifr._vfr_cancel_pending)
            self.assertEqual(ifr.squawk, code)
            saved = simulator.IFRFlight.from_state(ifr.to_state())
            self.assertTrue(saved._vfr_cancel_pending)
            with patch.object(simulator, "_assign_landing_runway", return_value=None):
                self.assertIsNone(self.sim._ifr_to_vfr(ifr))
                self.assertIn(code, simulator._assigned_squawks)
            cancelled = self.sim._ifr_to_vfr(ifr)
            self.assertEqual((cancelled.squawk, cancelled.direct_runway["id"]), ("1200", "09"))
            self.assertNotIn(code, simulator._assigned_squawks)
            cancelled = simulator.VFRFlight.from_state(cancelled.to_state())
            cancelled.step(10000)
            self.assertTrue(cancelled.landed)
            self.assertEqual((cancelled.lat, cancelled.lon), (runway["lat"], runway["lon"]))
            self.assertEqual([call.kwargs["reason"] for call in self.log_event.call_args_list],
                             ["vfr_to_ifr", "ifr_cancel"])

    def test_vfr_origin_flight_keeps_ifr_when_not_selected_for_cancellation(self):
        state = {
            "hex": "a12345", "flight": "N123", "squawk": "1234", "messages": 1,
            "center_lat": 41.0, "center_lon": -87.0,
            "dep_name": "DEP", "dst_name": "DEST",
            "dep_lat": 41.0, "dep_lon": -87.0, "dst_lat": 41.0, "dst_lon": -80.0,
            "lat": 41.0, "lon": -85.0, "alt": 5000, "target_alt": 5000,
            "gs": 120, "track": 90, "baro_rate": 0, "phase": simulator._CRUISE,
            "sid": None, "star": "STAR", "from_vfr": True,
            "waypoints": [[41.0, -85.0]],
        }
        star = [{"id": "ENTRY", "lat": 41.0, "lon": -85.0}]
        with patch.object(simulator, "_star_waypoints_full", return_value=star), \
                patch.object(simulator, "_sid_waypoints_full", return_value=[]), \
                patch.object(simulator.random, "random", return_value=0.05):
            f = simulator.IFRFlight.from_state(state)
            self.sim.ifr_flights = [f]
            f._current_target()
            self.sim._procedure_squawk_changes(f, 0)
            self.assertTrue(f._vfr_cancel_decided)
            self.assertFalse(f._vfr_cancel_pending)
            self.assertNotEqual(f.squawk, "1234")
            self.assertEqual(self.log_event.call_args.kwargs["reason"], "star_entry")

    def test_simulation_moves_flight_between_lists_at_each_transition(self):
        state = {
            "hex": "a12345", "flight": "N123", "squawk": "1200", "messages": 1,
            "center_lat": 41.0, "center_lon": -87.0,
            "dep_name": "DEP", "dst_name": "DEST",
            "dep_lat": 41.0, "dep_lon": -87.0, "dst_lat": 41.0, "dst_lon": -80.0,
            "lat": 41.0, "lon": -86.0, "alt": 5000, "target_alt": 5500,
            "gs": 120, "track": 90, "baro_rate": 0, "phase": simulator._CRUISE,
            "category": "A1", "ifr_transition_fraction": 0.1,
        }
        star = [{"id": "ENTRY", "lat": 41.0, "lon": -85.0}]
        runway = {"id": "09", "lat": 41.0, "lon": -80.0, "hdg": 90, "crs": 90}
        sim = simulator.Simulation([], [], 41.0, -87.0, vfr_per_minute=0, ifr_per_minute=0)
        sim.vfr_flights = [simulator.VFRFlight.from_state(state)]
        sim._active_hexes = {"a12345"}
        with patch.object(sim, "_arrival_spacing"), \
                patch.object(simulator, "msa_for", return_value=0), \
                patch.object(simulator, "_pick_star_by_direction", return_value=("STAR", None)), \
                patch.object(simulator, "_star_waypoints_full", return_value=star), \
                patch.object(simulator, "_sid_waypoints_full", return_value=[]), \
                patch.object(simulator, "_assign_landing_runway", return_value=runway), \
                patch.object(simulator, "_rwy_closed", return_value=False), \
                patch.object(simulator.random, "random", return_value=0.01):
            sim.step(1)
            self.assertEqual((len(sim.vfr_flights), len(sim.ifr_flights)), (0, 1))
            flight = sim.ifr_flights[0]
            self.assertEqual(flight.target_alt, 6000)
            flight.lat, flight.lon = star[0]["lat"], star[0]["lon"]
            sim.step(1)
            self.assertEqual((len(sim.vfr_flights), len(sim.ifr_flights)), (1, 0))
            self.assertEqual(sim.vfr_flights[0].squawk, "1200")
            self.assertEqual(sim.vfr_flights[0].direct_runway["id"], "09")

    def test_allocator_handles_exhaustion_and_finds_last_free_code(self):
        codes = {f"{i:04o}" for i in range(0o10000)}
        with patch.object(simulator, "_assigned_squawks", codes - {"1234"}), \
                patch.object(simulator.random, "choice", side_effect=lambda values: values[0]):
            self.assertEqual(simulator.allocate_squawk(), "1234")
            with self.assertRaises(simulator.SquawkAllocationError):
                simulator.allocate_squawk()

    def test_rejected_spawn_candidate_releases_its_code(self):
        self.sim.ga_fleet = []
        self.sim.airline_fleet = [("a12345", "TEST", None)]
        self.sim._active_hexes = set()
        self.sim.max_ifr = self.sim.max_flights = None
        self.sim.pub_proc_ratio = 1.0
        self.sim._ifr_spawned = self.sim._ifr_pub_proc = 0
        self.sim.lat, self.sim.lon = 41.0, -87.0
        first = SimpleNamespace(sid=None, star=None)
        first.release = unittest.mock.Mock()
        second = SimpleNamespace(sid="SID", star="STAR", hex="a12345", dep_name="TEST")
        with patch.object(simulator, "IFRFlight", side_effect=[first, second]), \
                patch.object(self.sim, "_release_departures"):
            self.sim._spawn_ifr()
        first.release.assert_called_once_with()
        self.assertIn(second, self.sim._dep_queue)


if __name__ == "__main__":
    unittest.main()
