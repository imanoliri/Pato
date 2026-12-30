"""Unit and integration tests for P5.1 Playground primitives."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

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


class TestPlayground(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.tok = self.app.auth.create_token("play-parent", ["playground", "story", "perform", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def test_two_synthetic_activities_repeat_hint_idempotency_and_zero_profiles(self) -> None:
        st, acts = _req(self.port, "GET", "/api/playground/activities", self.tok)
        self.assertEqual(st, 200)
        ids = {a["activity_id"] for a in acts["activities"]}
        self.assertIn("sunbeam_treasure_hunt", ids)
        self.assertIn("cloud_spotter_lab", ids)

        # 1. Sunbeam Treasure Hunt
        st_s, sres = _req(self.port, "POST", "/api/playground/start", self.tok, {"activity_id": "sunbeam_treasure_hunt", "seed": 42, "speed_scale": 0.05})
        self.assertEqual(st_s, 202)
        sid = sres["session"]["playground_session_id"]
        clue1 = sres["session"]["clue"]

        # Repeat clue never rerolls
        for _ in range(2):
            rs, rdata = _req(self.port, "POST", f"/api/playground/sessions/{sid}/repeat-clue", self.tok)
            self.assertEqual(rs, 202)
            self.assertEqual(rdata["session"]["clue"], clue1)

        # Optional hint does not advance round
        hs, hdata = _req(self.port, "POST", f"/api/playground/sessions/{sid}/hint", self.tok)
        self.assertEqual(hs, 202)
        self.assertEqual(hdata["session"]["round_index"], 0)
        self.assertEqual(hdata["session"]["hints_used"], 1)
        self.assertTrue(hdata["session"]["last_hint"])

        # Duplicate / rapid repeated advance input is deduplicated safely
        a1, d1 = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "tap-1"})
        self.assertEqual(a1, 202)
        self.assertFalse(d1["deduplicated"])
        self.assertEqual(d1["session"]["round_index"], 1)

        a2, d2 = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "tap-1"})
        self.assertEqual(a2, 200)
        self.assertTrue(d2["deduplicated"])
        self.assertEqual(d2["session"]["round_index"], 1)

        # Finish round 2
        a3, d3 = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "tap-2"})
        self.assertEqual(a3, 202)
        self.assertEqual(d3["session"]["state"], "finished")

        # Wait for the brief finish narration to release the output lock
        import time as _time
        deadline = _time.time() + 2.0
        while _time.time() < deadline:
            _, st_obj = _req(self.port, "GET", "/api/state", self.tok)
            if not st_obj["busy"]:
                break
            _time.sleep(0.05)

        # 2. Cloud Spotter Discovery (reusing exact same primitives)
        st_c, cres = _req(self.port, "POST", "/api/playground/start", self.tok, {"activity_id": "cloud_spotter_lab", "seed": 7, "speed_scale": 0.05})
        self.assertEqual(st_c, 202)
        csid = cres["session"]["playground_session_id"]

        # Pause, resume, quiet abandonment
        ps, pdata = _req(self.port, "POST", f"/api/playground/sessions/{csid}/pause", self.tok)
        self.assertEqual(ps, 200)
        self.assertEqual(pdata["session"]["state"], "paused")

        rs2, rdata2 = _req(self.port, "POST", f"/api/playground/sessions/{csid}/resume", self.tok)
        self.assertEqual(rs2, 200)
        self.assertEqual(rdata2["session"]["state"], "awaiting_action")

        ab, abdata = _req(self.port, "POST", f"/api/playground/sessions/{csid}/abandon", self.tok)
        self.assertEqual(ab, 200)
        self.assertEqual(abdata["session"]["state"], "abandoned")

        # Stale input after abandonment is rejected cleanly
        st_bad, _ = _req(self.port, "POST", f"/api/playground/sessions/{csid}/advance", self.tok, {"idempotency_key": "late"})
        self.assertEqual(st_bad, 409)

        # Zero personal profiles stored on disk
        self.assertFalse(any("profile" in p.name.lower() for p in self.data_dir.rglob("*")))


if __name__ == "__main__":
    unittest.main()
