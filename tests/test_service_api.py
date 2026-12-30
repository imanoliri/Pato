"""Contract and integration tests for the standalone Pato HTTP/SSE service."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from pato.server import PatoApp, PatoHTTPServer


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


class TestServiceAPI(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "pato-data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.ui_token = self.app.auth.get_local_ui_token()
        self.client_a = self.app.auth.create_token("client-a", ["perform", "stop"])["token"]
        self.client_b = self.app.auth.create_token("client-b", ["perform", "stop"])["token"]
        self.readonly = self.app.auth.create_token("viewer", ["story"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def test_health_and_capabilities(self) -> None:
        st, health = _http_json(self.port, "GET", "/api/health")
        self.assertEqual(st, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["target"], "virtual")
        self.assertFalse(health["requires_llm"])

        st, caps = _http_json(self.port, "GET", "/api/capabilities")
        self.assertEqual(st, 200)
        self.assertEqual(caps["evidence_class"], "virtual")
        self.assertTrue(caps["capabilities"]["speech"]["supported"])
        self.assertEqual(caps["capabilities"]["speech"]["mode"], "virtual")
        self.assertFalse(caps["capabilities"]["locomotion"]["supported"])
        self.assertEqual(caps["capabilities"]["locomotion"]["mode"], "unavailable")
        self.assertFalse(caps["capabilities"]["camera"]["supported"])

    def test_auth_and_scope_enforcement(self) -> None:
        st, _ = _http_json(self.port, "GET", "/api/state")
        self.assertEqual(st, 401)
        st, _ = _http_json(self.port, "GET", "/api/state", token="wrong-token")
        self.assertEqual(st, 401)
        st, sess = _http_json(self.port, "GET", "/api/auth/session", token=self.client_a)
        self.assertEqual(st, 200)
        self.assertEqual(sess["client_id"], "client-a")
        self.assertNotIn("token", sess)

        st, err = _http_json(self.port, "POST", "/api/missions/hello", token=self.readonly, body={})
        self.assertEqual(st, 403)
        self.assertEqual(err["error"], "forbidden")

    def test_hello_lifecycle_and_busy_arbitration(self) -> None:
        st, res = _http_json(
            self.port,
            "POST",
            "/api/missions/hello",
            token=self.client_a,
            body={"text": "Quack test", "gesture": "wave", "duration_ms": 600},
        )
        self.assertEqual(st, 202)
        mid = res["mission"]["mission_id"]

        # Competing client gets clear 409 busy
        st2, busy = _http_json(
            self.port,
            "POST",
            "/api/missions/hello",
            token=self.client_b,
            body={"duration_ms": 300},
        )
        self.assertEqual(st2, 409)
        self.assertEqual(busy["error"], "busy")
        self.assertEqual(busy["active_mission_id"], mid)
        self.assertEqual(busy["owner_client"], "client-a")

        # Wait for completion
        deadline = time.time() + 3.0
        status = ""
        while time.time() < deadline:
            _, data = _http_json(self.port, "GET", f"/api/missions/{mid}", token=self.client_a)
            status = data["mission"]["status"]
            if status == "completed":
                break
            time.sleep(0.05)
        self.assertEqual(status, "completed")

    def test_manual_stop_and_stale_epoch_rejection(self) -> None:
        epoch_before = self.app.arbitration.stop_epoch
        st, res = _http_json(
            self.port,
            "POST",
            "/api/missions/hello",
            token=self.client_a,
            body={"duration_ms": 5000},
        )
        self.assertEqual(st, 202)
        mid = res["mission"]["mission_id"]

        # Immediate manual stop succeeds independent of mission owner
        st_stop, stop_res = _http_json(
            self.port,
            "POST",
            "/api/stop",
            token=self.client_b,
            body={"reason": "parent_manual_stop"},
        )
        self.assertEqual(st_stop, 200)
        self.assertTrue(stop_res["stopped"])
        self.assertEqual(stop_res["stopped_mission_id"], mid)
        self.assertGreater(stop_res["stop_epoch"], epoch_before)

        _, m_after = _http_json(self.port, "GET", f"/api/missions/{mid}", token=self.client_a)
        self.assertEqual(m_after["mission"]["status"], "stopped")

        # Stale epoch command is rejected
        st_stale, stale_err = _http_json(
            self.port,
            "POST",
            "/api/missions/hello",
            token=self.client_a,
            body={"expected_epoch": epoch_before, "duration_ms": 200},
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(stale_err["error"], "stale_epoch")

    def test_session_event_isolation(self) -> None:
        self.app.event_bus.publish(
            "private.secret",
            {"note": "alpha only"},
            client_id="client-a",
            session_id="ses-a",
            visibility="session",
        )
        self.app.event_bus.publish(
            "public.notice",
            {"note": "everyone"},
            visibility="public",
        )
        _, a_events = _http_json(self.port, "GET", "/api/events/recent", token=self.client_a)
        _, b_events = _http_json(self.port, "GET", "/api/events/recent", token=self.client_b)
        a_types = [e["type"] for e in a_events["events"]]
        b_types = [e["type"] for e in b_events["events"]]
        self.assertIn("private.secret", a_types)
        self.assertIn("public.notice", a_types)
        self.assertNotIn("private.secret", b_types)
        self.assertIn("public.notice", b_types)

    def test_sse_stream_and_no_command_replay(self) -> None:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/events?token={self.client_a}",
            headers={"Last-Event-ID": "1"},
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            chunk = resp.readline() + resp.readline() + resp.readline() + resp.readline()
            text = chunk.decode("utf-8")
            self.assertIn("connection.ready", text)
            self.assertIn('"command_replay":false', text.replace(" ", ""))

    def test_restart_reconciles_active_missions_without_replay(self) -> None:
        # Simulate an active mission persisted before crash/restart
        self.app.store.write_json_atomic(
            "state/missions.json",
            {
                "schema_version": "pato.missions.v1",
                "missions": [
                    {
                        "mission_id": "msn-stale-boot",
                        "kind": "hello_pato",
                        "title": "Interrupted",
                        "client_id": "client-a",
                        "session_id": "ses-old",
                        "target": "virtual",
                        "mode": "virtual",
                        "status": "running",
                        "progress": 0.4,
                        "step": "speaking",
                        "epoch": 1,
                        "visibility": "public",
                        "created_at": "2026-12-30T00:00:00Z",
                        "updated_at": "2026-12-30T00:00:00Z",
                        "ended_at": None,
                        "reason": None,
                        "result": None,
                        "payload": {},
                    }
                ],
            },
        )
        restarted = PatoApp(data_dir=self.data_dir, target="virtual")
        state = restarted.arbitration.current_state()
        self.assertFalse(state["busy"])
        self.assertIsNone(state["active_mission"])
        mission = restarted.arbitration.get_mission("msn-stale-boot", client_id="client-a", is_admin=False)
        self.assertEqual(mission["status"], "interrupted")
        self.assertEqual(mission["reason"], "service_restart_no_replay")


if __name__ == "__main__":
    unittest.main()
