"""Unit tests for the stdlib-only Microduck physics simulator adapter."""

from __future__ import annotations

import json
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pato.adapters import build_adapter
from pato.server import create_server
from pato.sim_adapter import HOME_POSE, JOINT_NAMES, MicroduckBodyClient, SIM_PROTOCOL_VERSION


class _FakeBodyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], *, protocol: int = SIM_PROTOCOL_VERSION) -> None:
        self.protocol = protocol
        self.positions = list(HOME_POSE)
        self.targets = list(HOME_POSE)
        self.torque_on = False
        self.kp = 200
        self.sim_time = 0.0
        self.ops: list[dict] = []
        super().__init__(address, _FakeBodyHandler)


class _FakeBodyHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        srv: _FakeBodyServer = self.server  # type: ignore[assignment]
        for raw in self.rfile:
            req = json.loads(raw)
            srv.ops.append(req)
            op = req.get("op")
            if op == "hello":
                if req.get("protocol") != srv.protocol:
                    resp = {"error": f"protocol mismatch: {req.get('protocol')}"}
                else:
                    resp = {"protocol": srv.protocol}
            elif op == "read":
                srv.sim_time += 0.02
                resp = {
                    "positions": list(srv.positions),
                    "velocities": [0.0] * len(JOINT_NAMES),
                    "currents_ma": [0.0] * len(JOINT_NAMES),
                    "trunk_z": 0.125,
                    "trunk": [0.0, 0.0, 0.125],
                    "sim_time": srv.sim_time,
                    "imu": {"gyro": [0.0, 0.0, 0.0], "gravity": [0.0, 0.0, -1.0], "quat": [1.0, 0.0, 0.0, 0.0]},
                }
            elif op == "write":
                srv.targets = list(req["targets"])
                srv.positions = list(req["targets"])
                resp = {}
            elif op == "gain":
                srv.kp = int(req["kp"])
                resp = {}
            elif op == "torque":
                srv.torque_on = bool(req["on"])
                resp = {}
            elif op == "slow":
                resp = {"volts": 7.4, "temps_c": [32.0] * len(JOINT_NAMES)}
            elif op == "tof":
                resp = {"rows": 8, "cols": 8, "distance_mm": [520] * 60 + [0] * 4, "status": [5] * 60 + [255] * 4}
            else:
                resp = {"error": f"unknown op {op}"}
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


class TestSimAdapter(unittest.TestCase):
    def test_default_simulator_without_endpoint_stays_unavailable_stub(self) -> None:
        adapter = build_adapter("simulator", sim_endpoint="")
        caps = adapter.describe_capabilities()
        self.assertEqual(caps["mode"], "unavailable")
        self.assertFalse(adapter.execute_action({"type": "gesture", "gesture": "wave"})["accepted"])

    def test_protocol_mismatch_rejected(self) -> None:
        fake = _FakeBodyServer(("127.0.0.1", 0), protocol=99)
        thread = threading.Thread(target=fake.serve_forever, daemon=True)
        thread.start()
        try:
            client = MicroduckBodyClient("127.0.0.1", fake.server_address[1])
            with self.assertRaises(RuntimeError):
                client.connect()
        finally:
            fake.shutdown()
            fake.server_close()
            thread.join(timeout=2.0)

    def test_end_to_end_command_telemetry_mock_audio_and_stop(self) -> None:
        fake = _FakeBodyServer(("127.0.0.1", 0))
        fake_thread = threading.Thread(target=fake.serve_forever, daemon=True)
        fake_thread.start()
        sim_port = fake.server_address[1]

        with tempfile.TemporaryDirectory() as tmpdir:
            srv = create_server(
                host="127.0.0.1",
                port=0,
                data_dir=Path(tmpdir) / "data",
                target="simulator",
                sim_endpoint=f"127.0.0.1:{sim_port}",
            )
            srv_thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            srv_thread.start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                def req(path: str, method: str = "GET", body: dict | None = None, token: str | None = None):
                    data = json.dumps(body).encode("utf-8") if body is not None else None
                    headers = {"Content-Type": "application/json"} if data else {}
                    if token:
                        headers["Authorization"] = f"Bearer {token}"
                    r = urllib.request.Request(f"{base}{path}", data=data, headers=headers, method=method)
                    try:
                        with urllib.request.urlopen(r, timeout=5.0) as resp:
                            return resp.status, json.loads(resp.read().decode("utf-8"))
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode("utf-8"))

                _, boot = req("/api/ui/bootstrap")
                token = boot["token"]
                epoch0 = boot["stop_epoch"]

                st, caps = req("/api/capabilities")
                self.assertEqual(st, 200)
                self.assertEqual(caps["evidence_class"], "simulated")
                self.assertTrue(caps["capabilities"]["gestures"]["supported"])
                self.assertEqual(caps["capabilities"]["gestures"]["mode"], "simulated")
                self.assertFalse(caps["capabilities"]["speech"]["supported"])
                self.assertTrue(caps["capabilities"]["speech"]["mocked"])
                self.assertTrue(caps["capabilities"]["battery_telemetry"]["mocked"])
                self.assertEqual(caps["capabilities"]["locomotion"]["mode"], "unavailable")

                st, t0 = req("/api/simulator/telemetry", token=token)
                self.assertEqual(st, 200)
                self.assertEqual(t0["tof"]["valid_zones"], 60)
                self.assertEqual(t0["tof"]["no_target_zones"], 4)
                self.assertEqual(t0["tof"]["min_distance_m"], 0.52)
                self.assertTrue(t0["slow_sensors"]["mocked"])

                st, play = req(
                    "/api/performer/play",
                    method="POST",
                    token=token,
                    body={
                        "script": {
                            "schema_version": "pato.script.v1",
                            "title": "Sim Test",
                            "steps": [
                                {"type": "gesture", "gesture": "wave", "expression": "happy", "duration_ms": 600},
                                {"type": "speak", "text": "Mock quack", "duration_ms": 600},
                            ],
                        }
                    },
                )
                self.assertEqual(st, 202)
                mid = play["mission"]["mission_id"]

                time.sleep(0.25)
                self.assertTrue(fake.torque_on)
                self.assertGreater(fake.positions[JOINT_NAMES.index("head_yaw")], 0.2)

                st, stopped = req("/api/stop", method="POST", token=token)
                self.assertEqual(st, 200)
                self.assertFalse(fake.torque_on)
                self.assertTrue(stopped["adapter"]["torque_disabled"])
                self.assertGreater(stopped["stop_epoch"], epoch0)

                st, stale = req(
                    "/api/missions/hello",
                    method="POST",
                    token=token,
                    body={"text": "Stale", "expected_epoch": epoch0},
                )
                self.assertEqual(st, 409)
                self.assertEqual(stale["error"], "stale_epoch")

                st, mission = req(f"/api/missions/{mid}", token=token)
                self.assertEqual(st, 200)
                self.assertIn(mission["mission"]["status"], ("stopped", "cancelled"))
            finally:
                if hasattr(srv.app.adapter, "client"):
                    srv.app.adapter.client.close()
                srv.shutdown()
                srv.server_close()
                srv_thread.join(timeout=2.0)
                fake.shutdown()
                fake.server_close()
                fake_thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
