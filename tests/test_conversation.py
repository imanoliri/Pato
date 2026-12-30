"""Unit and integration tests for P4.1 Conversation routing, isolation, stale rejection, and provider loss."""

from __future__ import annotations

import json
import os
import tempfile
import threading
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
        return err.code, json.loads(err.read().decode("utf-8"))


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

    def test_explicit_mic_mute_silence_and_deterministic_reply(self) -> None:
        st, sess = _req(self.port, "POST", "/api/conversation/sessions", self.tok_a, {"provider_id": "deterministic_local", "speed_scale": 0.05})
        self.assertEqual(st, 201)
        sid = sess["session"]["session_id"]
        self.assertFalse(sess["session"]["listening"])
        self.assertFalse(sess["session"]["persist_transcripts"])

        # Inactive mic rejects voice utterance
        st_inact, _ = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hello"})
        self.assertEqual(st_inact, 409)

        # Activate mic explicitly
        st_m, mic = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"listening": True})
        self.assertEqual(st_m, 200)
        self.assertTrue(mic["session"]["listening"])

        # Silence ignored cleanly
        st_sil, sil = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "   "})
        self.assertEqual(st_sil, 200)
        self.assertEqual(sil["status"], "ignored_silence")

        # Deterministic reply routed through Performer with latency measurement
        st_u, ures = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hello dragon", "stt_ms": 42})
        self.assertEqual(st_u, 202)
        self.assertEqual(ures["status"], "replied")
        self.assertIn("latency_ms", ures)
        self.assertEqual(ures["latency_ms"]["stt_ms"], 42)
        self.assertGreaterEqual(ures["latency_ms"]["total_turn_ms"], 42)

        # Mute blocks further utterances and turns listening off
        st_mute, muted = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"muted": True})
        self.assertEqual(st_mute, 200)
        self.assertFalse(muted["session"]["listening"])
        st_blk, _ = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "hi"})
        self.assertEqual(st_blk, 409)

        # Zero transcript files persisted in PATO_DATA_DIR
        self.assertFalse(any("transcript" in p.name for p in self.data_dir.rglob("*")))

    def test_external_isolation_and_stale_reply_rejected_after_stop(self) -> None:
        _, sres = _req(self.port, "POST", "/api/conversation/sessions", self.tok_a, {"provider_id": "external_agent", "speed_scale": 0.05})
        sid = sres["session"]["session_id"]

        # Unrelated client B cannot read or send to client A's session
        st_forb, _ = _req(self.port, "GET", f"/api/conversation/sessions/{sid}", self.tok_b)
        self.assertEqual(st_forb, 403)

        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok_a, {"listening": True})
        st_u, ures = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok_a, {"text": "Tell me a joke"})
        self.assertEqual(st_u, 202)
        turn_id = ures["turn_id"]
        old_epoch = ures["epoch"]

        # Client B cannot see conversation.utterance event
        _, b_ev = _req(self.port, "GET", "/api/events/recent", self.tok_b)
        self.assertFalse(any(e["type"] == "conversation.utterance" for e in b_ev["events"]))

        # Manual STOP invalidates pending reply
        _req(self.port, "POST", "/api/stop", self.tok_a, {"reason": "test_stop"})
        st_stale, err = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{sid}/reply",
            self.tok_a,
            {"turn_id": turn_id, "expected_epoch": old_epoch, "reply": {"text": "Too late!"}},
        )
        self.assertEqual(st_stale, 409)
        self.assertEqual(err["error"], "stale_reply")

    def test_provider_loss_quiet_exit_and_local_fallback(self) -> None:
        # Default: quiet_exit
        _, s1 = _req(self.port, "POST", "/api/conversation/sessions", self.tok_a, {"provider_id": "failing_test"})
        sid1 = s1["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid1}/mic", self.tok_a, {"listening": True})
        st1, r1 = _req(self.port, "POST", f"/api/conversation/sessions/{sid1}/utterance", self.tok_a, {"text": "hi"})
        self.assertEqual(st1, 200)
        self.assertEqual(r1["status"], "quiet_exit")

        # Explicit local_fallback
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


if __name__ == "__main__":
    unittest.main()
