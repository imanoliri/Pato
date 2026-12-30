"""Unit and integration tests for P3.1 Storyteller engine and bounded story loader."""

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

from pato.arbitration import ArbitrationError
from pato.server import PatoApp, PatoHTTPServer
from pato.story_loader import import_story_from_url, parse_story_payload, validate_safe_url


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


class TestStoryteller(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.app = PatoApp(data_dir=Path(self._tmp.name) / "data", target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.tok = self.app.auth.create_token("story-parent", ["story", "perform", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _wait_state(self, sid: str, targets: set[str], timeout_s: float = 5.0) -> dict:
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            st, data = _req(self.port, "GET", f"/api/stories/sessions/{sid}", self.tok)
            self.assertEqual(st, 200)
            if data["session"]["state"] in targets:
                return data["session"]
            time.sleep(0.05)
        self.fail(f"Story session {sid} did not reach {targets}")

    def test_both_dragon_branches_clue_repeat_and_invalid_choice(self) -> None:
        st, list_res = _req(self.port, "GET", "/api/stories", self.tok)
        self.assertEqual(st, 200)
        self.assertTrue(any(s["story_id"] == "story_whispering_lantern_dragon" for s in list_res["stories"]))

        # Branch A: lantern_bridge
        st, start_a = _req(self.port, "POST", "/api/stories/start", self.tok, {"story_id": "story_whispering_lantern_dragon", "speed_scale": 0.05})
        self.assertEqual(st, 202)
        sid_a = start_a["session"]["story_session_id"]
        awaiting = self._wait_state(sid_a, {"awaiting_choice"})
        original_clue = awaiting["clue"]
        self.assertTrue(original_clue)

        # Invalid choice returns 400 and preserves state
        bad_st, bad = _req(self.port, "POST", f"/api/stories/sessions/{sid_a}/choose", self.tok, {"choice_id": "bogus"})
        self.assertEqual(bad_st, 400)
        self.assertEqual(bad["error"], "invalid_choice")

        # Repeat clue is deterministic without rerolling
        rst, rep = _req(self.port, "POST", f"/api/stories/sessions/{sid_a}/repeat-clue", self.tok)
        self.assertEqual(rst, 202)
        self.assertEqual(rep["session"]["clue"], original_clue)
        self.assertEqual(rep["session"]["repeat_count"], 1)
        time.sleep(0.25)

        cs, _ = _req(self.port, "POST", f"/api/stories/sessions/{sid_a}/choose", self.tok, {"choice_id": "lantern_bridge"})
        self.assertEqual(cs, 202)
        fin_a = self._wait_state(sid_a, {"finished"})
        self.assertEqual(fin_a["current_chapter_id"], "lantern_bridge")
        self.assertIn("Lantern", fin_a["offline_activity"]["title"])

        # Branch B: star_meadow
        st_b, start_b = _req(self.port, "POST", "/api/stories/start", self.tok, {"story_id": "story_whispering_lantern_dragon", "speed_scale": 0.05})
        self.assertEqual(st_b, 202)
        sid_b = start_b["session"]["story_session_id"]
        self._wait_state(sid_b, {"awaiting_choice"})
        _req(self.port, "POST", f"/api/stories/sessions/{sid_b}/choose", self.tok, {"choice_id": "star_meadow"})
        fin_b = self._wait_state(sid_b, {"finished"})
        self.assertEqual(fin_b["current_chapter_id"], "star_meadow")
        self.assertIn("Constellation", fin_b["offline_activity"]["title"])

    def test_choice_timeout_and_quiet_stop(self) -> None:
        st, start = _req(
            self.port,
            "POST",
            "/api/stories/start",
            self.tok,
            {"story_id": "story_whispering_lantern_dragon", "speed_scale": 0.05, "choice_timeout_ms": 2500},
        )
        self.assertEqual(st, 202)
        sid = start["session"]["story_session_id"]
        # speed_scale=0.05 * 2500ms -> ~0.2s timeout
        timed = self._wait_state(sid, {"paused_timeout"}, timeout_s=4.0)
        self.assertEqual(timed["state"], "paused_timeout")

        ss, stopped = _req(self.port, "POST", f"/api/stories/sessions/{sid}/stop", self.tok)
        self.assertEqual(ss, 200)
        self.assertEqual(stopped["session"]["state"], "stopped")

    def test_markdown_loader_ssrf_and_size_bounds(self) -> None:
        md = """
# Opening
[role: narrator] Once upon a pond.
[gesture: wave] Quack!
[clue] Look near the sunny rock.
[choice: go_end | Follow the rock -> ending]

# Ending
[offline] Find a smooth pebble together.
"""
        doc = parse_story_payload(md, fmt="text", title="Tiny Pond Tale")
        self.assertEqual(len(doc["chapters"]), 2)
        self.assertEqual(doc["chapters"][0]["choices"][0]["next_chapter"], "ending")
        self.assertIn("pebble", doc["chapters"][1]["offline_activity"]["prompt"])

        # SSRF blocks loopback and private IPs
        for bad_url in ("http://127.0.0.1/story.json", "http://10.0.0.5/story.json", "file:///etc/passwd"):
            with self.assertRaises(ArbitrationError):
                validate_safe_url(bad_url)

        # Safe URL fetch works via injected public resolver + fetcher
        imported = import_story_from_url(
            "https://example.org/story.json",
            resolver=lambda *_a: [(None, None, None, None, ("93.184.216.34", 443))],
            fetcher=lambda *_a: json.dumps(doc).encode("utf-8"),
        )
        self.assertEqual(imported["title"], "Tiny Pond Tale")

        # Oversized payload rejected
        with self.assertRaises(ArbitrationError) as ctx:
            parse_story_payload("x" * (300 * 1024), fmt="text")
        self.assertEqual(ctx.exception.status_code, 413)


if __name__ == "__main__":
    unittest.main()
