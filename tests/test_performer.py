"""Unit and integration tests for the P2.1 Performer engine."""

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

from pato.performer import ScriptValidationError, validate_script
from pato.server import PatoApp, PatoHTTPServer


def _req(port: int, method: str, path: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestPerformer(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.app = PatoApp(data_dir=Path(self._tmp.name) / "data", target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.tok_a = self.app.auth.create_token("perf-a", ["perform", "stop"])["token"]
        self.tok_b = self.app.auth.create_token("perf-b", ["perform", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def test_validation_rejects_unsafe_and_unsupported_actions(self) -> None:
        caps = self.app.adapter.describe_capabilities()
        with self.assertRaises(ScriptValidationError) as ctx:
            validate_script({"schema_version": "pato.script.v1", "title": "Bad", "steps": [{"type": "exec", "cmd": "rm"}]}, caps)
        self.assertEqual(ctx.exception.status_code, 400)

        with self.assertRaises(ScriptValidationError) as ctx2:
            validate_script({"schema_version": "pato.script.v1", "title": "Walk", "steps": [{"type": "move", "duration_ms": 500}]}, caps)
        self.assertEqual(ctx2.exception.status_code, 422)

        # Optional move is capability-gated and skipped safely
        ok = validate_script(
            {
                "schema_version": "pato.script.v1",
                "title": "Optional Move",
                "steps": [
                    {"type": "move", "optional": True, "duration_ms": 500},
                    {"type": "speak", "text": "Hello!", "duration_ms": 300},
                ],
            },
            caps,
        )
        self.assertTrue(ok["steps"][0]["skipped"])
        self.assertEqual(ok["estimated_duration_ms"], 300)

    def test_preview_play_autonomous_completion_and_missing_media(self) -> None:
        st, scripts = _req(self.port, "GET", "/api/performer/scripts", self.tok_a)
        self.assertEqual(st, 200)
        self.assertTrue(any(s["script_id"] == "theatre_clockwork_duck" for s in scripts["scripts"]))

        custom = {
            "schema_version": "pato.script.v1",
            "script_id": "missing_media_demo",
            "title": "Media Fallback Demo",
            "steps": [
                {"type": "sound", "media": "absent_chime.wav", "duration_ms": 100},
                {"type": "speak", "text": "Still going!", "gesture": "nod", "duration_ms": 150},
            ],
        }
        pst, prev = _req(self.port, "POST", "/api/performer/preview", self.tok_a, {"script": custom})
        self.assertEqual(pst, 200)
        self.assertTrue(prev["valid"])
        self.assertTrue(any("missing_media" in w for w in prev["warnings"]))

        st_play, play_res = _req(self.port, "POST", "/api/performer/play", self.tok_a, {"script": custom, "speed_scale": 0.2})
        self.assertEqual(st_play, 202)
        mid = play_res["mission"]["mission_id"]

        deadline = time.time() + 3.0
        status = ""
        while time.time() < deadline:
            _, ms = _req(self.port, "GET", f"/api/missions/{mid}", self.tok_a)
            status = ms["mission"]["status"]
            if status == "completed":
                break
            time.sleep(0.05)
        self.assertEqual(status, "completed")

    def test_pause_resume_stop_busy_and_replay(self) -> None:
        script = {
            "schema_version": "pato.script.v1",
            "script_id": "long_scene",
            "title": "Pause Test",
            "steps": [
                {"type": "wait", "duration_ms": 400},
                {"type": "speak", "text": "Part two", "gesture": "flap", "duration_ms": 400},
            ],
        }
        st, res = _req(self.port, "POST", "/api/performer/play", self.tok_a, {"script": script})
        self.assertEqual(st, 202)
        mid = res["mission"]["mission_id"]

        # Competing client blocked
        bst, busy = _req(self.port, "POST", "/api/performer/play", self.tok_b, {"script": script})
        self.assertEqual(bst, 409)
        self.assertEqual(busy["error"], "busy")

        # Pause & Resume
        ps, pdata = _req(self.port, "POST", f"/api/performer/missions/{mid}/pause", self.tok_a)
        self.assertEqual(ps, 200)
        self.assertEqual(pdata["mission"]["status"], "paused")

        rs, rdata = _req(self.port, "POST", f"/api/performer/missions/{mid}/resume", self.tok_a)
        self.assertEqual(rs, 200)
        self.assertEqual(rdata["mission"]["status"], "running")

        # Stop immediately interrupts
        ss, sdata = _req(self.port, "POST", "/api/stop", self.tok_b, {"reason": "test_stop"})
        self.assertEqual(ss, 200)
        self.assertEqual(sdata["stopped_mission_id"], mid)

        # Replay starts a brand new mission ID cleanly
        rps, rpdata = _req(self.port, "POST", "/api/performer/replay", self.tok_a, {"speed_scale": 0.1})
        self.assertEqual(rps, 202)
        self.assertNotEqual(rpdata["mission"]["mission_id"], mid)


if __name__ == "__main__":
    unittest.main()
