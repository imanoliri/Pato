"""Unit and contract tests for P7 Autonomous Companion (energy policy, freshness, return-home retries, recovery & docking honesty)."""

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

from pato.companion import percent_to_volts, volts_to_percent
from pato.server import PatoApp, PatoHTTPServer
from pato.sim_adapter import HOME_POSE, JOINT_NAMES, SIM_PROTOCOL_VERSION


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
                    "trunk_z": 0.12,
                    "trunk": [0.0, 0.0, 0.12],
                    "sim_time": srv.sim_time,
                    "imu": {"gyro": [0.0, 0.0, 0.0], "gravity": [0.0, 0.0, -1.0], "quat": [1.0, 0.0, 0.0, 0.0]},
                }
            elif op == "write":
                srv.positions = list(req["targets"])
                resp = {}
            elif op == "gain":
                resp = {}
            elif op == "torque":
                srv.torque_on = bool(req["on"])
                resp = {}
            elif op == "slow":
                resp = {"volts": 7.4, "temps_c": [32.0] * len(JOINT_NAMES)}
            elif op == "tof":
                resp = {"rows": 8, "cols": 8, "distance_mm": [500] * 60 + [0] * 4, "status": [5] * 60 + [255] * 4}
            else:
                resp = {"error": f"unknown op {op}"}
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


class TestCompanion(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "pato-data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.token = self.app.auth.create_token("comp-client", ["navigate", "companion", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _wait_job(self, job_id: str, timeout_s: float = 6.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            st, data = _http_json(self.port, "GET", f"/api/companion/return-home/{job_id}", token=self.token)
            if st == 200 and data["job"]["status"] in ("arrived_home", "failed", "stopped"):
                return data["job"]
            time.sleep(0.03)
        self.fail(f"Return-home job {job_id} did not finish within {timeout_s}s")

    def _wait_mission(self, mid: str, timeout_s: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            st, data = _http_json(self.port, "GET", f"/api/missions/{mid}", token=self.token)
            if st == 200 and data["mission"]["status"] in ("completed", "cancelled", "stopped", "failed", "timed_out"):
                return data["mission"]
            time.sleep(0.03)
        self.fail(f"Mission {mid} did not finish within {timeout_s}s")

    def test_voltage_curve_and_docking_honesty(self) -> None:
        self.assertEqual(volts_to_percent(6.6), 0.0)
        self.assertEqual(volts_to_percent(8.2), 100.0)
        self.assertAlmostEqual(percent_to_volts(50.0), 7.4, places=2)

        st, dock = _http_json(self.port, "GET", "/api/companion/docking", token=self.token)
        self.assertEqual(st, 200)
        self.assertFalse(dock["automatic_docking_supported"])
        self.assertFalse(dock["charging_telemetry_supported"])
        self.assertFalse(dock["hardware_evidence_verified"])
        self.assertEqual(dock["upstream_reference"]["pinned_commit"], "40f02ee9a4d21d5dd97a4194ff83a688341cf137")

        st, caps = _http_json(self.port, "GET", "/api/capabilities")
        self.assertEqual(st, 200)
        self.assertFalse(caps["capabilities"]["automatic_docking"]["supported"])
        self.assertFalse(caps["capabilities"]["charging_telemetry"]["supported"])

    def test_feasibility_rejections_and_live_mission_interruption(self) -> None:
        # Low battery rejects non-essential nav
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 20.0})
        st_low, err_low = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.token, body={"destination_id": "play_corner"})
        self.assertEqual(st_low, 422)
        self.assertEqual(err_low["error"], "battery_low")

        # Stale telemetry rejects nav
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 80.0, "stale": True})
        st_stale, err_stale = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.token, body={"destination_id": "play_corner"})
        self.assertEqual(st_stale, 409)
        self.assertEqual(err_stale["error"], "telemetry_stale")

        # Insufficient energy margin check
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 27.0, "stale": False})
        _, f_margin = _http_json(self.port, "POST", "/api/companion/feasibility", token=self.token, body={"distance_m": 12.0})
        self.assertFalse(f_margin["feasible"])
        self.assertEqual(f_margin["reason"], "insufficient_energy_margin")

        # Critical drop mid-navigation interrupts active mission immediately
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 80.0, "stale": False})
        st_nav, nav = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        self.assertEqual(st_nav, 202)
        mid = nav["mission"]["mission_id"]
        time.sleep(0.05)
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 10.0, "stale": False})
        final = self._wait_mission(mid)
        self.assertEqual(final["status"], "failed")
        self.assertEqual(final["reason"], "battery_critical")

        # Stale drop mid-navigation interrupts too
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 80.0, "stale": False})
        _, nav2 = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.token, body={"destination_id": "play_corner", "step_interval_ms": 100})
        mid2 = nav2["mission"]["mission_id"]
        time.sleep(0.05)
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"stale": True})
        final2 = self._wait_mission(mid2)
        self.assertEqual(final2["status"], "failed")
        self.assertEqual(final2["reason"], "telemetry_stale")

    def test_low_battery_return_home_arrival_and_no_charging_claim(self) -> None:
        # Move to play_corner first, then drop battery to low (20%) and return home.
        _http_json(self.port, "POST", "/api/explorer/relocalize", token=self.token, body={"x": 3.125, "y": 1.125, "yaw": 0.0, "stops": 2})
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 20.0, "stale": False})
        st, rh = _http_json(self.port, "POST", "/api/companion/return-home", token=self.token, body={"step_interval_ms": 20})
        self.assertEqual(st, 202)
        job = self._wait_job(rh["job"]["job_id"])
        self.assertEqual(job["status"], "arrived_home")
        self.assertTrue(job["arrival_verified"])
        self.assertFalse(job["physical_charging"])
        self.assertFalse(job["docking_supported"])

    def test_unreachable_home_bounded_retries_and_manual_recovery(self) -> None:
        _http_json(self.port, "POST", "/api/explorer/relocalize", token=self.token, body={"x": 3.125, "y": 1.125, "yaw": 0.0, "stops": 2})
        # Seal east room completely
        for col, row in [(12, 4), (13, 4), (14, 4), (12, 8), (13, 8), (14, 8), (11, 1), (11, 2), (11, 3), (11, 4), (11, 5), (11, 6), (11, 7)]:
            _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.token, body={"event": "obstacle", "col": col, "row": row})
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 20.0, "stale": False})
        st, rh = _http_json(
            self.port,
            "POST",
            "/api/companion/return-home",
            token=self.token,
            body={"max_retries": 2, "retry_delay_ms": 30, "step_interval_ms": 20},
        )
        self.assertEqual(st, 202)
        job = self._wait_job(rh["job"]["job_id"])
        self.assertEqual(job["status"], "failed")
        self.assertEqual(job["reason"], "unreachable_home")
        self.assertEqual(job["retries_used"], 2)

        # Recovery lockout blocks normal missions until manual recovery
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"percent": 80.0, "stale": False})
        st_blk, blk = _http_json(self.port, "POST", "/api/explorer/navigate", token=self.token, body={"destination_id": "living_room"})
        self.assertEqual(st_blk, 409)
        self.assertEqual(blk["error"], "recovery_required")

        # Manual recovery clears lockout and persists state
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.token, body={"event": "clear_obstacles"})
        st_rec, rec = _http_json(
            self.port,
            "POST",
            "/api/companion/recover",
            token=self.token,
            body={"reason": "moved_manually", "battery_percent": 85.0},
        )
        self.assertEqual(st_rec, 200)
        self.assertFalse(rec["recovery_state"]["required"])
        self.assertTrue((self.data_dir / "state" / "companion.json").is_file())

    def test_lost_localization_depleted_and_manual_stop_during_return_home(self) -> None:
        # Depleted floor (<=6.6 V)
        _http_json(self.port, "POST", "/api/companion/telemetry", token=self.token, body={"volts": 6.5, "stale": False})
        st_dep, dep = _http_json(self.port, "POST", "/api/companion/return-home", token=self.token)
        self.assertEqual(st_dep, 409)
        self.assertEqual(dep["error"], "battery_depleted_safe_park")

        # Recover & test localization loss refusal
        _http_json(self.port, "POST", "/api/companion/recover", token=self.token, body={"battery_percent": 80.0})
        _http_json(self.port, "POST", "/api/explorer/sim/event", token=self.token, body={"event": "localization_loss"})
        st_lost, lost = _http_json(self.port, "POST", "/api/companion/return-home", token=self.token)
        self.assertEqual(st_lost, 409)
        self.assertEqual(lost["error"], "localization_lost")

        # Recover, move out, start return-home, then manual stop -> zero retry
        _http_json(self.port, "POST", "/api/companion/recover", token=self.token, body={"battery_percent": 22.0, "relocalize_pose": {"x": 3.125, "y": 1.125, "yaw": 0.0}})
        _, rh = _http_json(self.port, "POST", "/api/companion/return-home", token=self.token, body={"step_interval_ms": 120, "max_retries": 2})
        time.sleep(0.06)
        _http_json(self.port, "POST", "/api/stop", token=self.token, body={"reason": "manual_stop"})
        job = self._wait_job(rh["job"]["job_id"])
        self.assertEqual(job["status"], "stopped")
        self.assertEqual(job["retries_used"], 0)

    def test_simulator_target_energy_interruption_disables_torque(self) -> None:
        fake = _FakeBodyServer(("127.0.0.1", 0))
        ft = threading.Thread(target=fake.serve_forever, daemon=True)
        ft.start()
        with tempfile.TemporaryDirectory() as td:
            app = PatoApp(data_dir=Path(td) / "data", target="simulator", sim_endpoint=f"127.0.0.1:{fake.server_address[1]}")
            srv = PatoHTTPServer(("127.0.0.1", 0), app)
            st = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
            st.start()
            tok = app.auth.create_token("sim-comp", ["navigate", "companion", "stop"])["token"]
            try:
                _, caps = _http_json(srv.server_address[1], "GET", "/api/capabilities")
                self.assertTrue(caps["capabilities"]["energy_policy"]["mocked"])
                self.assertFalse(caps["capabilities"]["automatic_docking"]["supported"])
                _http_json(srv.server_address[1], "POST", "/api/companion/telemetry", token=tok, body={"percent": 80.0})
                _, nav = _http_json(srv.server_address[1], "POST", "/api/explorer/navigate", token=tok, body={"destination_id": "play_corner", "step_interval_ms": 100})
                time.sleep(0.06)
                _http_json(srv.server_address[1], "POST", "/api/companion/telemetry", token=tok, body={"percent": 10.0})
                time.sleep(0.15)
                _, stopped = _http_json(srv.server_address[1], "POST", "/api/stop", token=tok)
                self.assertTrue(stopped["adapter"]["torque_disabled"])
                self.assertFalse(fake.torque_on)
                _, m = _http_json(srv.server_address[1], "GET", f"/api/missions/{nav['mission']['mission_id']}", token=tok)
                self.assertIn(m["mission"]["status"], ("failed", "stopped"))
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
