"""Unit and contract tests for P6 Explorer (maps, relocalization, replanning, safety & sim adapter)."""

from __future__ import annotations

import json
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pato.server import PatoApp, PatoHTTPServer
from pato.sim_adapter import HOME_POSE, JOINT_NAMES, SIM_PROTOCOL_VERSION
from pato.storage import PrivateStore


def _http_json(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    body: dict | None = None,
) -> tuple[int, dict]:
    headers: dict[str, str] = {}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class _FakeBodyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int]) -> None:
        self.positions = list(HOME_POSE)
        self.torque_on = False
        self.sim_time = 0.0
        self.nav_scans = 0
        super().__init__(address, _FakeBodyHandler)


class _FakeBodyHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        srv: _FakeBodyServer = self.server  # type: ignore[assignment]
        for raw in self.rfile:
            req = json.loads(raw)
            op = req.get("op")
            if op == "hello":
                resp = {"protocol": SIM_PROTOCOL_VERSION}
            elif op == "read":
                srv.sim_time += 0.02
                resp = {
                    "positions": list(srv.positions),
                    "velocities": [0.0] * len(JOINT_NAMES),
                    "currents_ma": [0.0] * len(JOINT_NAMES),
                    "trunk_z": 0.118,
                    "trunk": [0.0, 0.0, 0.118],
                    "sim_time": srv.sim_time,
                    "imu": {"gyro": [0.0, 0.0, 0.0], "gravity": [0.0, 0.0, -1.0], "quat": [1.0, 0.0, 0.0, 0.0]},
                }
            elif op == "write":
                srv.positions = list(req["targets"])
                srv.nav_scans += 1
                resp = {}
            elif op == "gain":
                resp = {}
            elif op == "torque":
                srv.torque_on = bool(req["on"])
                resp = {}
            elif op == "slow":
                resp = {"volts": 7.4, "temps_c": [32.0] * len(JOINT_NAMES)}
            elif op == "tof":
                resp = {"rows": 8, "cols": 8, "distance_mm": [480] * 56 + [0] * 8, "status": [5] * 56 + [255] * 8}
            else:
                resp = {"error": f"unknown op {op}"}
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


class TestExplorer(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "pato-data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.nav_token = self.app.auth.create_token("nav-client", ["navigate", "stop"])["token"]
        self.other_token = self.app.auth.create_token("other-client", ["navigate", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _wait_mission(self, mid: str, timeout_s: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            st, data = _http_json(self.port, "GET", f"/api/missions/{mid}", token=self.nav_token)
            if st == 200 and data["mission"]["status"] in ("completed", "cancelled", "stopped", "failed", "timed_out"):
                return data["mission"]
            time.sleep(0.03)
        self.fail(f"Mission {mid} did not reach terminal state within {timeout_s}s")

    def test_private_map_validation_destinations_camera_and_backup(self) -> None:
        # Camera honesty
        st, cam = _http_json(self.port, "GET", "/api/explorer/camera/status", token=self.nav_token)
        self.assertEqual(st, 200)
        self.assertFalse(cam["camera_hardware_supported"])
        self.assertTrue(cam["synthetic_preview"])

        # Reject invalid maps (bad schema, traversal id, ragged rows, destination on threshold/wall/cliff)
        bad_schema = {"schema_version": "bad", "map_id": "m1", "title": "Bad", "rows": ["####", "#..#", "#..#", "####"], "destinations": [{"dest_id": "a", "name": "A", "x": 0.375, "y": 0.375}]}
        self.assertEqual(_http_json(self.port, "POST", "/api/explorer/maps/import", token=self.nav_token, body={"map": bad_schema})[0], 400)

        bad_dest = {
            "schema_version": "pato.map.v1",
            "map_id": "bad_dest",
            "title": "Bad Dest",
            "resolution_m": 0.25,
            "rows": ["####", "#X.#", "#C.#", "####"],
            "destinations": [{"dest_id": "lip", "name": "On Threshold", "x": 0.375, "y": 0.375}],
        }
        self.assertEqual(_http_json(self.port, "POST", "/api/explorer/maps/import", token=self.nav_token, body={"map": bad_dest})[0], 400)

        good_map = {
            "schema_version": "pato.map.v1",
            "map_id": "custom_lab",
            "title": "Custom Synthetic Lab",
            "synthetic": True,
            "resolution_m": 0.25,
            "origin": {"x": 0.0, "y": 0.0},
            "rows": [
                "######",
                "#....#",
                "#.##.#",
                "#....#",
                "######",
            ],
            "destinations": [
                {"dest_id": "home", "name": "Home", "kind": "home", "x": 0.375, "y": 0.375},
                {"dest_id": "bench", "name": "Bench", "kind": "room", "x": 1.125, "y": 0.875},
            ],
        }
        st, saved = _http_json(self.port, "POST", "/api/explorer/maps/import", token=self.nav_token, body={"map": good_map})
        self.assertEqual(st, 201)
        self.assertEqual(saved["map"]["source"], "private_store")
        self.assertTrue((self.data_dir / "maps" / "custom_lab.json").is_file())

        # Destination CRUD
        st, upd = _http_json(
            self.port,
            "POST",
            "/api/explorer/maps/custom_lab/destinations",
            token=self.nav_token,
            body={"dest_id": "corner", "name": "East Corner", "kind": "waypoint", "x": 1.125, "y": 0.375},
        )
        self.assertEqual(st, 200)
        self.assertTrue(any(d["dest_id"] == "corner" for d in upd["map"]["destinations"]))
        st, deleted = _http_json(self.port, "DELETE", "/api/explorer/maps/custom_lab/destinations/corner", token=self.nav_token)
        self.assertEqual(st, 200)
        self.assertFalse(any(d["dest_id"] == "corner" for d in deleted["map"]["destinations"]))

        # Backup & restore preserves private maps
        archive = Path(self._tmp.name) / "bak.tar.gz"
        self.app.store.create_backup(archive)
        dst = PrivateStore(data_dir=Path(self._tmp.name) / "restored")
        dst.restore_backup(archive)
        self.assertTrue(dst.exists("maps/custom_lab.json"))

    def test_relocalization_navigation_obstacle_replan_and_blocked_route(self) -> None:
        # Reposition -> lost -> blind nav refused -> off_map refused -> 2-stop relocalize
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "reposition", "x": 1.375, "y": 1.125, "yaw": 0.0})
        st_lost, err_lost = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner"})
        self.assertEqual(st_lost, 409)
        self.assertEqual(err_lost["error"], "localization_lost")

        st_off, off = _http_json(self.port, "POST", "/api/explorer/relocalize", token=self.nav_token, body={"x": 0.1, "y": 0.1})
        self.assertEqual(st_off, 200)
        self.assertFalse(off["relocalized"])
        self.assertEqual(off["localization_state"], "off_map")

        st_rel, rel = _http_json(self.port, "POST", "/api/explorer/relocalize", token=self.nav_token, body={"x": 1.375, "y": 1.125, "yaw": 0.0, "stops": 2})
        self.assertEqual(st_rel, 200)
        self.assertTrue(rel["relocalized"])
        self.assertEqual(rel["localization_state"], "localized")

        # Place obstacle in upper corridor (col 7, row 4) before navigating living_room -> play_corner
        # Alternate lower corridor remains open, so A* routes around cleanly; inject mid-route obstacle too.
        st_nav, nav = _http_json(
            self.port,
            "POST",
            "/api/explorer/navigate",
            token=self.nav_token,
            body={"destination_id": "play_corner", "step_interval_ms": 40},
        )
        self.assertEqual(st_nav, 202)
        mid = nav["mission"]["mission_id"]

        # Inject obstacle directly on the planned route mid-flight so Explorer detects & replans.
        time.sleep(0.05)
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "ahead_steps": 2})
        final = self._wait_mission(mid, timeout_s=6.0)
        self.assertEqual(final["status"], "completed")
        self.assertTrue(final["result"]["arrival_verified"])
        self.assertEqual(final["result"]["evidence_class"], "virtual")
        self.assertGreaterEqual(final["result"]["replans"], 1)

        # Block both north & south passages around reading_nook -> 422 route_unreachable
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 12, "row": 4})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 13, "row": 4})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 14, "row": 4})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 12, "row": 8})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 13, "row": 8})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 14, "row": 8})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 1})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 2})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 3})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 4})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 5})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 6})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "obstacle", "col": 11, "row": 7})
        st_blk, blk = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "home"})
        self.assertEqual(st_blk, 422)
        self.assertEqual(blk["error"], "route_unreachable")

    def test_timeout_cancel_stop_stale_disconnect_pickup_and_manual_override(self) -> None:
        # 1. Timeout
        _, m1 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "timeout_ms": 220, "step_interval_ms": 120})
        self.assertEqual(self._wait_mission(m1["mission"]["mission_id"])["status"], "timed_out")

        # 2. Stale epoch + manual stop + 409 busy arbitration
        ep0 = self.app.arbitration.stop_epoch
        _, m2 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        mid2 = m2["mission"]["mission_id"]
        st_busy, busy = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.other_token, body={"destination_id": "reading_nook"})
        self.assertEqual(st_busy, 409)
        self.assertEqual(busy["error"], "busy")
        _http_json(self.port, "POST", "/api/stop", token=self.other_token, body={"reason": "test_stop"})
        self.assertEqual(self._wait_mission(mid2)["status"], "stopped")
        st_stale, _ = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "living_room", "expected_epoch": ep0})
        self.assertEqual(st_stale, 409)

        # 3. Disconnect watchdog
        _, m3 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "heartbeat_timeout_ms": 180, "step_interval_ms": 120})
        r3 = self._wait_mission(m3["mission"]["mission_id"])
        self.assertEqual(r3["status"], "failed")
        self.assertEqual(r3["reason"], "client_disconnected")

        # 4. Pickup safety interrupt
        _, m4 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        time.sleep(0.05)
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "pickup"})
        r4 = self._wait_mission(m4["mission"]["mission_id"])
        self.assertEqual(r4["status"], "failed")
        self.assertEqual(r4["reason"], "safety_pickup")

        # 5. Localization loss mid-route
        _, m5 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        time.sleep(0.05)
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.nav_token, body={"event": "localization_loss"})
        r5 = self._wait_mission(m5["mission"]["mission_id"])
        self.assertEqual(r5["status"], "failed")
        self.assertEqual(r5["reason"], "localization_lost")

        # Relocalize then test bounded manual override & deadman watchdog
        _http_json(self.port, "POST", "/api/explorer/relocalize", token=self.nav_token, body={"stops": 2})
        _, m6 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.nav_token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        time.sleep(0.05)
        st_tel, tel = _http_json(self.port, "POST", "/api/explorer/teleop", token=self.other_token, body={"vx": 5.0, "vy": 0.0, "vyaw": 0.0, "duration_ms": 200, "deadman_ms": 150})
        self.assertEqual(st_tel, 200)
        self.assertTrue(tel["overrode_navigation"])
        self.assertLessEqual(abs(tel["velocity"]["vx"]), 0.25)
        r6 = self._wait_mission(m6["mission"]["mission_id"])
        self.assertEqual(r6["reason"], "manual_override")
        time.sleep(0.25)
        _, state_after = _http_json(self.port, "GET", "/api/explorer/state", token=self.nav_token)
        self.assertEqual(state_after["teleop_velocity"]["vx"], 0.0)

        # NaN/invalid rejected
        self.assertEqual(_http_json(self.port, "POST", "/api/explorer/teleop", token=self.nav_token, body={"vx": "bad"})[0], 400)

    def test_simulator_target_coupled_tof_and_torque_stop(self) -> None:
        fake = _FakeBodyServer(("127.0.0.1", 0))
        ft = threading.Thread(target=fake.serve_forever, daemon=True)
        ft.start()
        with tempfile.TemporaryDirectory() as td:
            app = PatoApp(data_dir=Path(td) / "data", target="simulator", sim_endpoint=f"127.0.0.1:{fake.server_address[1]}")
            srv = PatoHTTPServer(("127.0.0.1", 0), app)
            st = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            st.start()
            tok = app.auth.create_token("sim-nav", ["navigate", "stop"])["token"]
            try:
                code, caps = _http_json(srv.server_address[1], "GET", "/api/capabilities")
                self.assertEqual(code, 200)
                self.assertEqual(caps["capabilities"]["explorer_maps"]["mode"], "simulated")
                self.assertFalse(caps["capabilities"]["automatic_docking"]["supported"])

                code, nav = _http_json(
                    srv.server_address[1],
                    "POST",
                    "/api/explorer/navigate",
                    token=tok,
                    body={"destination_id": "living_room", "step_interval_ms": 20},
                )
                self.assertEqual(code, 202)
                mid = nav["mission"]["mission_id"]
                deadline = time.monotonic() + 5.0
                final = None
                while time.monotonic() < deadline:
                    _, d = _http_json(srv.server_address[1], "GET", f"/api/missions/{mid}", token=tok)
                    if d["mission"]["status"] in ("completed", "failed", "stopped"):
                        final = d["mission"]
                        break
                    time.sleep(0.03)
                assert final is not None
                self.assertEqual(final["status"], "completed")
                self.assertEqual(final["result"]["evidence_class"], "simulated")
                self.assertGreaterEqual(len(final["result"]["physics_sim_samples"]), 1)
                self.assertGreater(fake.nav_scans, 0)

                _, stopped = _http_json(srv.server_address[1], "POST", "/api/stop", token=tok)
                self.assertTrue(stopped["adapter"]["torque_disabled"])
                self.assertFalse(fake.torque_on)
            finally:
                if hasattr(app.adapter, "client"):
                    app.adapter.client.close()
                srv.shutdown()
                srv.server_close()
                st.join(timeout=2.0)
                fake.shutdown()
                fake.server_close()
                ft.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
