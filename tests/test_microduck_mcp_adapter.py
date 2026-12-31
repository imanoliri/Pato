"""Unit & HTTP tests for MicroduckMcpSimAdapter and robot physics API routes."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from typing import Any

from pato.microduck_mcp_adapter import (
    MAX_LINEAR_VELOCITY,
    MAX_YAW_RATE,
    MicroduckMcpSimAdapter,
    resolve_microduck_sim_paths,
)
from pato.server import PatoApp, PatoHTTPServer

# Minimal valid 1x1 PNG bytes for mocked camera responses.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class FakeDuckSim:
    """In-memory mock of joeynyc/microduck-mcp's duck_sim.py JSON-RPC methods."""

    def __init__(self) -> None:
        self.x = 0.0
        self.y = 0.0
        self.yaw = 0.0
        self.mode = "standing"
        self.policy = "stand"
        self.fallen = False
        self.battery_v = 7.9
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.lock = threading.Lock()

    def rpc(self, method: str, params: dict[str, Any], _timeout: float) -> dict[str, Any]:
        with self.lock:
            self.calls.append((method, dict(params)))
            if method == "robot.health":
                pct = max(0.0, min(100.0, (self.battery_v - 6.6) / (8.2 - 6.6) * 100.0))
                return {
                    "healthy": not self.fallen,
                    "mode": self.mode,
                    "battery": {"volts": self.battery_v, "percent": round(pct, 1)},
                    "loop_hz": 50.0,
                    "policy": self.policy,
                    "policies": ["walk", "stand", "sitstand", "ground_pick", "kick_left", "kick_right", "roulade"],
                    "sim": True,
                }
            if method == "robot.state":
                return {
                    "t": 1.25,
                    "mode": self.mode,
                    "policy": self.policy,
                    "odometry": {"x_m": round(self.x, 4), "y_m": round(self.y, 4), "z_m": 0.125, "yaw_rad": round(self.yaw, 4)},
                    "safety": {"fallen": self.fallen, "limp": self.fallen, "busy": False},
                    "loop": {"hz": 50.0, "missed": 0},
                    "sim": True,
                }
            if method == "robot.move":
                vx = float(params.get("vx", 0.0))
                vyaw = float(params.get("vyaw", 0.0))
                self.x += vx * 0.1
                self.yaw += vyaw * 0.1
                self.mode = "walking"
                self.policy = "walk"
                return {"accepted": True, "sim": True}
            if method == "robot.stop":
                if not self.fallen and self.mode == "walking":
                    self.mode = "standing"
                    self.policy = "stand"
                return {"accepted": True, "sim": True}
            if method == "robot.do":
                skill = params.get("skill")
                if skill == "sit_toggle":
                    if self.mode == "sitting":
                        self.mode = "standing"
                        self.policy = "stand"
                    else:
                        self.mode = "sitting"
                        self.policy = "sit"
                return {"accepted": True, "skill": skill, "sim": True}
            if method == "robot.init":
                self.fallen = False
                self.mode = "standing"
                self.policy = "stand"
                return {"accepted": True, "sim": True}
            if method == "robot.head":
                return {"head": [params.get("neck_pitch", 0.0), params.get("head_pitch", 0.0), params.get("head_yaw", 0.0), params.get("head_roll", 0.0)], "sim": True}
            if method == "robot.sound":
                return {"accepted": True, "tag": params.get("tag"), "note": "no speaker in sim", "sim": True}
            if method == "sim.camera":
                return {
                    "png_base64": base64.b64encode(_TINY_PNG).decode("ascii"),
                    "width": int(params.get("width", 320)),
                    "height": int(params.get("height", 240)),
                    "view": str(params.get("view", "follow")),
                    "t": 1.25,
                    "sim": True,
                }
            if method == "sim.reset":
                self.x = self.y = self.yaw = 0.0
                self.fallen = False
                self.mode = "standing"
                self.policy = "stand"
                return {"reset": True, "sim": True}
            raise RuntimeError(f"Unexpected RPC method: {method}")


class TestMicroduckMcpAdapter(unittest.TestCase):
    def test_resolve_paths_reads_assets_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mcp = root / "mcp"
            (mcp / "sim").mkdir(parents=True)
            manifest = {
                "sources": [
                    {"role": "scene", "repo": "org/microduck_rl", "rev": "abcdef123456", "dir": "robot/microduck", "entry": "scene.xml"},
                    {"role": "policies", "repo": "org/microduck", "rev": "1234567890ab", "dir": "policies"},
                ]
            }
            (mcp / "sim" / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
            paths = resolve_microduck_sim_paths(sim_home=root / "sim", mcp_dir=mcp)
            self.assertEqual(paths["scene_path"], root / "sim/assets/microduck_rl@abcdef1/robot/microduck/scene.xml")
            self.assertEqual(paths["policies_dir"], root / "sim/assets/microduck@1234567/policies")

    def test_capabilities_honestly_separate_virtual_simulated_unavailable(self) -> None:
        sim = FakeDuckSim()
        adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
        caps = adapter.describe_capabilities()
        self.assertEqual(caps["target"], "simulator")
        self.assertEqual(caps["evidence_class"], "simulated")
        self.assertEqual(caps["capabilities"]["locomotion"]["mode"], "simulated")
        self.assertEqual(caps["capabilities"]["camera"]["mode"], "simulated")
        self.assertEqual(caps["capabilities"]["speech"]["mode"], "virtual")
        self.assertFalse(caps["capabilities"]["navigation"]["supported"])
        self.assertFalse(caps["capabilities"]["automatic_docking"]["supported"])

    def test_walk_clamps_velocity_reports_odometry_and_stops(self) -> None:
        sim = FakeDuckSim()
        adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
        res = adapter.walk(vx=1.5, vy=0.0, vyaw=3.0, duration_s=0.45)
        self.assertTrue(res["physics_executed"])
        self.assertEqual(res["evidence_class"], "simulated")
        self.assertEqual(res["applied"]["vx"], MAX_LINEAR_VELOCITY)
        self.assertEqual(res["applied"]["vyaw"], MAX_YAW_RATE)
        self.assertIn("max_linear_velocity", res["limited_by"])
        self.assertIn("max_yaw_rate", res["limited_by"])
        self.assertGreater(res["delta_distance_m"], 0.0)
        self.assertGreater(res["delta_yaw_rad"], 0.0)
        self.assertEqual(res["robot_mode"], "standing")
        self.assertEqual(sim.calls[-2][0], "robot.stop")

    def test_walk_refuses_when_fallen_and_getup_recovers(self) -> None:
        sim = FakeDuckSim()
        sim.fallen = True
        adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
        with self.assertRaisesRegex(RuntimeError, "fallen"):
            adapter.walk(vx=0.2, duration_s=0.3)
        rec = adapter.behavior("getup")
        self.assertFalse(rec["fallen"])
        self.assertEqual(rec["robot_mode"], "standing")
        walk_res = adapter.walk(vx=0.2, duration_s=0.25)
        self.assertTrue(walk_res["ok"])

    def test_stop_cancels_active_walk(self) -> None:
        sim = FakeDuckSim()
        adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
        box: dict[str, Any] = {}

        def _run() -> None:
            box["res"] = adapter.walk(vx=0.2, duration_s=3.0)

        t = threading.Thread(target=_run)
        t.start()
        threading.Event().wait(0.15)
        stop_res = adapter.stop()
        t.join(timeout=2.0)
        self.assertTrue(stop_res["stopped"])
        self.assertTrue(box["res"]["cancelled"])

    def test_behaviors_and_camera_frame(self) -> None:
        sim = FakeDuckSim()
        adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
        sit = adapter.behavior("sit")
        self.assertEqual(sit["robot_mode"], "sitting")
        stand = adapter.behavior("stand")
        self.assertEqual(stand["robot_mode"], "standing")
        quack = adapter.behavior("quack")
        self.assertFalse(quack["physics_executed"])
        self.assertEqual(quack["evidence_class"], "virtual")
        frame = adapter.camera(view="front", width=320, height=240)
        self.assertEqual(frame["view"], "front")
        self.assertEqual(frame["png_bytes"], _TINY_PNG)
        with self.assertRaises(ValueError):
            adapter.camera(view="orbit")

    def test_telemetry_peek_standby_without_spawning(self) -> None:
        adapter = MicroduckMcpSimAdapter(idle_timeout_s=0)
        try:
            telem = adapter.telemetry(peek=True)
            self.assertTrue(telem["physics_available"])
            self.assertEqual(telem["sidecar_state"], "standby")
            self.assertIsNone(adapter._proc)
        finally:
            adapter.close()

    def test_http_routes_simulated_and_virtual_separation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1. Simulator-backed server.
            sim = FakeDuckSim()
            app = PatoApp(data_dir=Path(td) / "sim_data", target="virtual")
            app.adapter = MicroduckMcpSimAdapter(rpc_call=sim.rpc)
            app.arbitration.adapter = app.adapter
            tok = app.auth.create_token("lifeos-test", ["perform", "stop", "admin"])["token"]
            srv = PatoHTTPServer(("127.0.0.1", 0), app)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                hdrs = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
                conn = HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/robot/state", headers=hdrs)
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(data["physics_available"])
                self.assertEqual(data["backend"], "microduck-mcp")

                conn.request("GET", "/api/simulator/camera?view=follow&width=160&height=120", headers=hdrs)
                resp = conn.getresponse()
                raw_png = resp.read()
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.getheader("Content-Type"), "image/png")
                self.assertEqual(raw_png, _TINY_PNG)

                # Walk with stale epoch -> 409.
                conn.request("POST", "/api/robot/walk", json.dumps({"vx": 0.2, "duration_s": 0.3, "expected_epoch": 0}), headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 409)

                # Valid walk.
                conn.request("POST", "/api/robot/walk", json.dumps({"vx": 0.2, "duration_s": 0.3}), headers=hdrs)
                resp = conn.getresponse()
                wdata = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertTrue(wdata["physics_executed"])
                self.assertGreater(wdata["delta_distance_m"], 0.0)

                # Sit behavior.
                conn.request("POST", "/api/robot/behavior", json.dumps({"action": "sit"}), headers=hdrs)
                resp = conn.getresponse()
                bdata = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(bdata["robot_mode"], "sitting")
                conn.close()
            finally:
                srv.shutdown()
                srv.server_close()

            # 2. Pure virtual server reports honest 503 on physics endpoints.
            v_app = PatoApp(data_dir=Path(td) / "virt_data", target="virtual")
            v_tok = v_app.auth.create_token("virt-test", ["perform", "stop"])["token"]
            v_srv = PatoHTTPServer(("127.0.0.1", 0), v_app)
            v_port = v_srv.server_address[1]
            v_th = threading.Thread(target=v_srv.serve_forever, daemon=True)
            v_th.start()
            try:
                hdrs = {"Authorization": f"Bearer {v_tok}", "Content-Type": "application/json"}
                conn = HTTPConnection("127.0.0.1", v_port, timeout=5)
                conn.request("GET", "/api/robot/state", headers=hdrs)
                resp = conn.getresponse()
                sdata = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertFalse(sdata["physics_available"])

                conn.request("POST", "/api/robot/walk", json.dumps({"vx": 0.2}), headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 503)

                conn.request("GET", "/api/simulator/camera", headers=hdrs)
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 503)
                conn.close()
            finally:
                v_srv.shutdown()
                v_srv.server_close()


if __name__ == "__main__":
    unittest.main()
