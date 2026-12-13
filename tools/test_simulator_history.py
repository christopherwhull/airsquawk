import importlib.util
import json
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch


spec = importlib.util.spec_from_file_location("piaware_simulator", Path(__file__).with_name("piaware-simulator.py"))
simulator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(simulator)


class SimulatorHistoryTests(unittest.TestCase):
    def setUp(self):
        self.sim = simulator.Simulation([], [], 41.0, -87.0)
        self.flight = SimpleNamespace(hex="a12345")
        self.flight.to_json = lambda: {"hex": self.flight.hex}
        self.sim.vfr_flights = [self.flight]

    def test_history_endpoints_and_snapshot_isolation(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), simulator.make_handler(self.sim, False))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)

        def get(path):
            conn.request("GET", path)
            response = conn.getresponse()
            return response.status, response.read()

        status, body = get("/data/receiver.json")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["history"], 0)
        self.assertEqual(get("/data/history_0.json")[0], 404)

        self.sim.record_history()
        self.flight.hex = "b12345"
        status, body = get("/data/history_0.json?test=1")
        self.assertEqual(status, 200)
        snapshot = json.loads(body)
        self.assertEqual(snapshot["aircraft"][0]["hex"], "a12345")
        self.assertTrue({"now", "messages", "aircraft", "sim_now", "sim_speed"} <= snapshot.keys())
        self.assertEqual(json.loads(get("/data/receiver.json")[1])["history"], 1)
        self.assertEqual(get("/data/history_1.json")[0], 404)
        self.assertEqual(get("/data/history_00.json")[0], 404)
        self.assertEqual(get("/data/history_9999.json")[0], 404)

    def test_history_rotates_after_120_snapshots(self):
        for i in range(121):
            self.flight.hex = f"{i:06x}"
            self.sim.record_history()
        self.assertEqual(json.loads(self.sim.receiver_json())["history"], 120)
        self.assertEqual(json.loads(self.sim.history_json(0))["aircraft"][0]["hex"], "000078")
        self.assertEqual(json.loads(self.sim.history_json(1))["aircraft"][0]["hex"], "000001")
        self.assertIsNone(self.sim.history_json(120))

    def test_collector_waits_30_wall_seconds_between_snapshots(self):
        stop = Mock()
        stop.wait.side_effect = [False, False, True]
        with patch.object(self.sim, "record_history") as record:
            self.sim.collect_history(stop)
        self.assertEqual(record.call_count, 2)
        self.assertEqual(stop.wait.call_args_list, [unittest.mock.call(30)] * 3)


if __name__ == "__main__":
    unittest.main()
