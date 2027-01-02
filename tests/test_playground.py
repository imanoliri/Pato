"""Unit and integration tests for P5 Playground primitives, voice cues, configurability, and safety."""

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

from pato.providers import ConversationProvider, ProviderError
from pato.server import PatoApp, PatoHTTPServer


class _FailingCueProvider(ConversationProvider):
    provider_id = "failing_cue_provider"
    description = "Always fails for Playground provider-loss safety testing."
    requires_external = True

    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict) -> dict:
        raise ProviderError("cue provider offline")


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
        try:
            return err.code, json.loads(err.read().decode("utf-8"))
        finally:
            err.close()


class TestPlayground(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.app.conversation.providers["failing_cue_provider"] = _FailingCueProvider()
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

    def _wait_idle(self) -> None:
        deadline = time.time() + 2.0
        while time.time() < deadline:
            _, st_obj = _req(self.port, "GET", "/api/state", self.tok)
            if not st_obj["busy"]:
                return
            time.sleep(0.04)

    def test_two_synthetic_activities_repeat_hint_idempotency_and_zero_profiles(self) -> None:
        st, acts = _req(self.port, "GET", "/api/playground/activities", self.tok)
        self.assertEqual(st, 200)
        ids = {a["activity_id"] for a in acts["activities"]}
        self.assertIn("sunbeam_treasure_hunt", ids)
        self.assertIn("cloud_spotter_lab", ids)

        # 1. Sunbeam Treasure Hunt (compiled & validated against Storyteller schema)
        st_s, sres = _req(
            self.port,
            "POST",
            "/api/playground/start",
            self.tok,
            {"activity_id": "sunbeam_treasure_hunt", "seed": 42, "speed_scale": 0.05},
        )
        self.assertEqual(st_s, 202)
        sid = sres["session"]["playground_session_id"]
        self.assertEqual(sres["session"]["story_schema"], "pato.story.v1")
        self.assertEqual(sres["session"]["compiled_chapter_count"], 3)
        self.assertFalse(sres["session"]["voice_listening"])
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

        # Stale round index rejected cleanly
        st_stale_rd, err_rd = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/advance",
            self.tok,
            {"idempotency_key": "bad-rd", "expected_round_index": 1},
        )
        self.assertEqual(st_stale_rd, 409)
        self.assertEqual(err_rd["error"], "stale_reply")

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
        self._wait_idle()

        # 2. Cloud Spotter Discovery (reusing exact same primitives)
        st_c, cres = _req(
            self.port,
            "POST",
            "/api/playground/start",
            self.tok,
            {"activity_id": "cloud_spotter_lab", "seed": 7, "speed_scale": 0.05},
        )
        self.assertEqual(st_c, 202)
        csid = cres["session"]["playground_session_id"]

        # Pause rejects stale advance until resumed
        ps, pdata = _req(self.port, "POST", f"/api/playground/sessions/{csid}/pause", self.tok)
        self.assertEqual(ps, 200)
        self.assertEqual(pdata["session"]["state"], "paused")
        st_paused, err_paused = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{csid}/advance",
            self.tok,
            {"idempotency_key": "while-paused"},
        )
        self.assertEqual(st_paused, 409)
        self.assertEqual(err_paused["error"], "session_paused")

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

    def test_client_configurable_inline_activity_and_prompt_overrides(self) -> None:
        custom_activity = {
            "schema_version": "pato.activity.v1",
            "activity_id": "inline_leaf_match",
            "title": "Inline Leaf Match",
            "kind": "educational_lab",
            "invitation": "Let us find two leaves.",
            "rounds": [
                {
                    "round_id": "leaf_1",
                    "title": "Find a Leaf",
                    "clue": "Spot a small green leaf nearby.",
                    "offline_action": "Look away from the screen and pick one leaf.",
                    "hints": ["Check a potted plant or window box."],
                }
            ],
            "finish": "Great leaf science!",
        }
        st, res = _req(
            self.port,
            "POST",
            "/api/playground/start",
            self.tok,
            {
                "activity": custom_activity,
                "prompt_overrides": {"invitation": "Custom parent invitation!"},
                "speed_scale": 0.05,
            },
        )
        self.assertEqual(st, 202)
        self.assertEqual(res["session"]["activity_id"], "inline_leaf_match")
        self.assertEqual(res["session"]["story_schema"], "pato.story.v1")
        sid = res["session"]["playground_session_id"]

        # Prompt override did not pollute saved builtins
        st_orig, orig = _req(self.port, "GET", "/api/playground/activities/sunbeam_treasure_hunt", self.tok)
        self.assertEqual(st_orig, 200)
        self.assertIn("Sunbeam", orig["activity"]["invitation"])

        # Finish inline activity cleanly
        a_st, a_res = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "done-inline"})
        self.assertEqual(a_st, 202)
        self.assertEqual(a_res["session"]["state"], "finished")

    def test_optional_voice_cues_safety_provider_loss_and_global_stop(self) -> None:
        st, sres = _req(
            self.port,
            "POST",
            "/api/playground/start",
            self.tok,
            {
                "activity_id": "sunbeam_treasure_hunt",
                "seed": 11,
                "speed_scale": 0.05,
                "provider_id": "failing_cue_provider",
                "on_provider_error": "quiet_exit",
            },
        )
        self.assertEqual(st, 202)
        sid = sres["session"]["playground_session_id"]
        clue1 = sres["session"]["clue"]

        # Voice cues are off by default
        st_off, err_off = _req(self.port, "POST", f"/api/playground/sessions/{sid}/voice-cue", self.tok, {"text": "done"})
        self.assertEqual(st_off, 409)
        self.assertEqual(err_off["error"], "mic_inactive")

        # Activate explicitly
        st_v, vres = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice",
            self.tok,
            {"listening": True, "permission_state": "granted"},
        )
        self.assertEqual(st_v, 200)
        self.assertTrue(vres["session"]["voice_listening"])

        # Provider loss triggers ZERO surprise actions
        st_loss, loss_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "done", "idempotency_key": "vc-loss-1"},
        )
        self.assertEqual(st_loss, 200)
        self.assertEqual(loss_res["status"], "provider_unavailable_no_action")
        self.assertEqual(loss_res["session"]["round_index"], 0)
        self.assertEqual(loss_res["session"]["clue"], clue1)

        # Unrecognized voice phrase triggers ZERO surprise actions
        st_ign, ign_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "banana spaceship unicorn", "provider_id": "deterministic_local", "idempotency_key": "vc-ign"},
        )
        self.assertEqual(st_ign, 200)
        self.assertEqual(ign_res["status"], "ignored_unrecognized")
        self.assertEqual(ign_res["session"]["round_index"], 0)

        # Repeat & hint voice cues reuse primitives
        st_rep, rep_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "repeat clue", "provider_id": "deterministic_local", "idempotency_key": "vc-rep"},
        )
        self.assertEqual(st_rep, 202)
        self.assertEqual(rep_res["action"], "repeat_clue")
        self.assertEqual(rep_res["session"]["clue"], clue1)

        st_hint, hint_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "hint please", "provider_id": "deterministic_local", "idempotency_key": "vc-hint"},
        )
        self.assertEqual(st_hint, 202)
        self.assertEqual(hint_res["action"], "hint")
        self.assertEqual(hint_res["session"]["hints_used"], 1)

        # Advance voice cue + duplicate replay deduplicated
        st_adv, adv_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "done", "provider_id": "deterministic_local", "idempotency_key": "vc-adv-1", "expected_round_index": 0},
        )
        self.assertEqual(st_adv, 202)
        self.assertEqual(adv_res["action"], "advance")
        self.assertEqual(adv_res["session"]["round_index"], 1)

        st_dup, dup_res = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/voice-cue",
            self.tok,
            {"text": "done", "provider_id": "deterministic_local", "idempotency_key": "vc-adv-1", "expected_round_index": 1},
        )
        self.assertEqual(st_dup, 200)
        self.assertEqual(dup_res["status"], "deduplicated")
        self.assertEqual(dup_res["session"]["round_index"], 1)

        # Global STOP transitions active session to stopped and rejects stale inputs
        _req(self.port, "POST", "/api/stop", self.tok, {"reason": "test_stop"})
        st_after, after = _req(self.port, "GET", f"/api/playground/sessions/{sid}", self.tok)
        self.assertEqual(st_after, 200)
        self.assertEqual(after["session"]["state"], "stopped")
        self.assertFalse(after["session"]["voice_listening"])
        st_stale, _ = _req(
            self.port,
            "POST",
            f"/api/playground/sessions/{sid}/advance",
            self.tok,
            {"idempotency_key": "post-stop"},
        )
        self.assertEqual(st_stale, 409)


if __name__ == "__main__":
    unittest.main()
