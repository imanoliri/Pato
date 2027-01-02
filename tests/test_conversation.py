"""Unit and integration tests for P4 Conversation routing, interruption, echo suppression, isolation, and recovery."""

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


class _FailingProvider(ConversationProvider):
    provider_id = "failing_test"
    description = "Always fails for provider-loss testing."
    requires_external = True

    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict) -> dict:
        raise ProviderError("upstream offline")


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


class TestConversation(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.app.conversation.providers["failing_test"] = _FailingProvider()
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.tok_a = self.app.auth.create_token("conv-a", ["conversation", "perform", "stop"])["token"]
        self.tok_b = self.app.auth.create_token("conv-b", ["conversation", "perform", "stop"])["token"]

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def test_explicit_mic_mute_silence_permission_denied_and_deterministic_reply(self) -> None:
        st, sess = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok_a,
            {"provider_id": "deterministic_local", "speed_scale": 0.05, "channel": "pwa"},
        )
        self.assertEqual(st, 201)
        sid = sess["session"]["session_id"]
        self.assertEqual(sess["session"]["channel"], "pwa")
        self.assertFalse(sess["session"]["listening"])
        self.assertFalse(sess["session"]["persist_transcripts"])

        # Inactive mic rejects voice utterance
        st_inact, _ = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hello"})
        self.assertEqual(st_inact, 409)

        # Denied microphone permission forces listening=False while explicit text turn still works
        st_den, den = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/mic",
            self.tok_a,
            {"listening": True, "permission_state": "denied"},
        )
        self.assertEqual(st_den, 200)
        self.assertEqual(den["session"]["permission_state"], "denied")
        self.assertFalse(den["session"]["listening"])

        st_txt, txt_res = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/utterance",
            self.tok_a,
            {"text": "hello", "explicit_text_turn": True, "source": "text"},
        )
        self.assertEqual(st_txt, 202)
        self.assertEqual(txt_res["channel"], "pwa")

        # Wait briefly for fast reply mission to finish
        time.sleep(0.2)

        # Grant mic permission and activate explicitly
        st_m, mic = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/mic",
            self.tok_a,
            {"listening": True, "permission_state": "granted"},
        )
        self.assertEqual(st_m, 200)
        self.assertTrue(mic["session"]["listening"])
        self.assertEqual(mic["session"]["permission_state"], "granted")

        # Silence ignored cleanly
        st_sil, sil = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "   "})
        self.assertEqual(st_sil, 200)
        self.assertEqual(sil["status"], "ignored_silence")

        # Deterministic reply routed through Performer with latency stats
        st_u, ures = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/utterance",
            self.tok_a,
            {"text": "hello dragon", "stt_ms": 42},
        )
        self.assertEqual(st_u, 202)
        self.assertEqual(ures["status"], "replied")
        self.assertEqual(ures["channel"], "pwa")
        self.assertIn("latency_ms", ures)
        self.assertEqual(ures["latency_ms"]["stt_ms"], 42)
        self.assertGreaterEqual(ures["latency_ms"]["total_turn_ms"], 42)

        # Check latency stats summary on session
        st_g, gres = _req(self.port, "GET", f"/api/conversation/sessions/{sid}", self.tok_a)
        self.assertEqual(st_g, 200)
        self.assertEqual(gres["session"]["latency_stats"]["turns"], 2)

        # Mute blocks further utterances and turns listening off
        st_mute, muted = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"muted": True})
        self.assertEqual(st_mute, 200)
        self.assertFalse(muted["session"]["listening"])
        st_blk, _ = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hi"})
        self.assertEqual(st_blk, 409)

        # Zero transcript files persisted in PATO_DATA_DIR
        self.assertFalse(any("transcript" in p.name for p in self.data_dir.rglob("*")))

    def test_feedback_echo_suppression_and_interruption_barge_in(self) -> None:
        _, sres = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok_a,
            {"provider_id": "deterministic_local", "speed_scale": 1.0, "channel": "room-mic"},
        )
        sid = sres["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"listening": True, "permission_state": "granted"})

        # Trigger spoken reply
        st1, r1 = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hello"})
        self.assertEqual(st1, 202)
        first_mid = r1["mission"]["mission_id"]

        # Acoustic feedback echo of Pato's own reply is suppressed
        st_echo, echo = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/utterance",
            self.tok_a,
            {"text": "Hello there! It is nice to talk with you.", "source": "voice"},
        )
        self.assertEqual(st_echo, 200)
        self.assertEqual(echo["status"], "ignored_feedback")

        # Real barge-in interruption cancels prior active reply and speaks the new reply
        st2, r2 = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/utterance",
            self.tok_a,
            {"text": "tell me about a dragon", "source": "voice", "interrupt": True},
        )
        self.assertEqual(st2, 202)
        self.assertNotEqual(r2["mission"]["mission_id"], first_mid)

        _, evs = _req(self.port, "GET", "/api/events/recent", self.tok_a)
        ev_types = {e["type"] for e in evs["events"]}
        self.assertIn("conversation.feedback_ignored", ev_types)
        self.assertIn("conversation.interrupted", ev_types)

        # Global STOP resets listening and clears active mission
        _req(self.port, "POST", "/api/stop", self.tok_a, {"reason": "test_global_stop"})
        _, after_stop = _req(self.port, "GET", f"/api/conversation/sessions/{sid}", self.tok_a)
        self.assertFalse(after_stop["session"]["listening"])
        self.assertIsNone(after_stop["session"]["active_turn_id"])

    def test_external_isolation_latency_disconnect_and_stale_reply(self) -> None:
        _, sres = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok_a,
            {"provider_id": "external_agent", "speed_scale": 0.05, "channel": "superpato"},
        )
        sid = sres["session"]["session_id"]

        # Unrelated client B cannot read or send to client A's session
        st_forb, _ = _req(self.port, "GET", f"/api/conversation/sessions/{sid}", self.tok_b)
        self.assertEqual(st_forb, 403)

        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"listening": True})
        st_u, ures = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/utterance",
            self.tok_a,
            {"text": "Tell me a joke", "stt_ms": 15},
        )
        self.assertEqual(st_u, 202)
        self.assertEqual(ures["channel"], "superpato")
        turn_id = ures["turn_id"]
        old_epoch = ures["epoch"]

        # Client B cannot see conversation.utterance event
        _, b_ev = _req(self.port, "GET", "/api/events/recent", self.tok_b)
        self.assertFalse(any(e["type"] == "conversation.utterance" for e in b_ev["events"]))

        # Measure real external reply latency
        time.sleep(0.06)
        st_rep, rep = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/reply",
            self.tok_a,
            {"turn_id": turn_id, "expected_epoch": old_epoch, "reply": {"text": "Quack joke!"}},
        )
        self.assertEqual(st_rep, 202)
        self.assertEqual(rep["latency_ms"]["stt_ms"], 15)
        self.assertGreaterEqual(rep["latency_ms"]["provider_ms"], 40)
        self.assertGreaterEqual(rep["latency_ms"]["total_turn_ms"], 55)

        # Disconnect cancels output, disables mic, and rejects late replies
        st_u2, ures2 = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "Still there?"})
        self.assertEqual(st_u2, 202)
        st_disc, disc = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/disconnect", self.tok_a, {"reason": "network_drop"})
        self.assertEqual(st_disc, 200)
        self.assertTrue(disc["session"]["disconnected"])
        self.assertFalse(disc["session"]["listening"])

        st_late, late_err = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/reply",
            self.tok_a,
            {"turn_id": ures2["turn_id"], "expected_epoch": ures2["epoch"], "reply": {"text": "Too late!"}},
        )
        self.assertEqual(st_late, 409)
        self.assertEqual(late_err["error"], "stale_reply")

        # Global STOP invalidates pending reply as well
        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"listening": True})
        _, ures3 = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "One more"})
        _req(self.port, "POST", "/api/stop", self.tok_a, {"reason": "test_stop"})
        st_stale, err = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/reply",
            self.tok_a,
            {"turn_id": ures3["turn_id"], "expected_epoch": ures3["epoch"], "reply": {"text": "Too late!"}},
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(err["error"], "stale_reply")

    def test_provider_loss_quiet_exit_and_local_fallback_sync_and_external(self) -> None:
        # 1. Sync failing provider default: quiet_exit
        _, s1 = _req(self.port, "POST", "/api/conversation/sessions", self.tok_a, {"provider_id": "failing_test"})
        sid1 = s1["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid1}/mic", self.tok_a, {"listening": True})
        st1, r1 = _req(self.port, "POST", f"/api/conversation/sessions/{sid1}/utterance", self.tok_a, {"text": "hi"})
        self.assertEqual(st1, 200)
        self.assertEqual(r1["status"], "quiet_exit")

        # 2. Sync failing provider with explicit local_fallback
        _, s2 = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok_a,
            {"provider_id": "failing_test", "on_provider_error": "local_fallback", "speed_scale": 0.05},
        )
        sid2 = s2["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid2}/mic", self.tok_a, {"listening": True})
        st2, r2 = _req(self.port, "POST", f"/api/conversation/sessions/{sid2}/utterance", self.tok_a, {"text": "hello"})
        self.assertEqual(st2, 202)
        self.assertTrue(r2["reply"]["fallback_used"])
        time.sleep(0.2)

        # 3. External agent explicit provider-loss: quiet_exit
        _, s3 = _req(self.port, "POST", "/api/conversation/sessions", self.tok_a, {"provider_id": "external_agent"})
        sid3 = s3["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid3}/mic", self.tok_a, {"listening": True})
        _, u3 = _req(self.port, "POST", f"/api/conversation/sessions/{sid3}/utterance", self.tok_a, {"text": "hello external"})
        st3, r3 = _req(self.port, "POST", f"/api/conversation/sessions/{sid3}/provider-loss", self.tok_a, {"turn_id": u3["turn_id"]})
        self.assertEqual(st3, 200)
        self.assertEqual(r3["status"], "quiet_exit")

        # 4. External agent explicit provider-loss: local_fallback
        _, s4 = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok_a,
            {"provider_id": "external_agent", "on_provider_error": "local_fallback", "speed_scale": 0.05},
        )
        sid4 = s4["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid4}/mic", self.tok_a, {"listening": True})
        _, u4 = _req(self.port, "POST", f"/api/conversation/sessions/{sid4}/utterance", self.tok_a, {"text": "hello dragon"})
        st4, r4 = _req(self.port, "POST", f"/api/conversation/sessions/{sid4}/provider-loss", self.tok_a, {"turn_id": u4["turn_id"]})
        self.assertEqual(st4, 202)
        self.assertTrue(r4["reply"]["fallback_used"])


if __name__ == "__main__":
    unittest.main()
