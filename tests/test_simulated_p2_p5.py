"""Deterministic unit & HTTP integration tests for P2-P5 on Microduck MCP simulated target & physical fail-closed."""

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
from typing import Any

from pato.microduck_mcp_adapter import MicroduckMcpSimAdapter
from pato.server import PatoApp, PatoHTTPServer
from tests.test_microduck_mcp_adapter import FakeDuckSim


def _req(port: int, method: str, path: str, token: str | None, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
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


def _wait_mission(port: int, token: str, mid: str, timeout_s: float = 6.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _req(port, "GET", f"/api/missions/{mid}", token)
        if st == 200 and data["mission"]["status"] in ("completed", "cancelled", "stopped", "failed", "timed_out"):
            return data["mission"]
        time.sleep(0.04)
    raise AssertionError(f"Mission {mid} did not finish within {timeout_s}s")


def _wait_story_state(port: int, token: str, sid: str, want: tuple[str, ...], timeout_s: float = 6.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _req(port, "GET", f"/api/stories/sessions/{sid}", token)
        if st == 200 and data["session"]["state"] in want:
            return data["session"]
        time.sleep(0.04)
    raise AssertionError(f"Story {sid} did not reach {want}")


def _wait_idle(port: int, token: str, timeout_s: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _req(port, "GET", "/api/state", token)
        if st == 200 and not data.get("busy"):
            return
        time.sleep(0.03)
    raise AssertionError("Arbiter stayed busy")


class TestSimulatedP2ToP5(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "sim_data"
        self.sim = FakeDuckSim()
        self.app = PatoApp(data_dir=self.data_dir, target="virtual")
        self.app.adapter = MicroduckMcpSimAdapter(rpc_call=self.sim.rpc)
        self.app.arbitration.adapter = self.app.adapter
        self.app.performer.adapter = self.app.adapter
        self.app.explorer.adapter = self.app.adapter
        self.app.companion.adapter = self.app.adapter
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()
        self.tok = self.app.auth.get_local_ui_token()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _head_calls(self) -> int:
        return sum(1 for m, _ in self.sim.calls if m == "robot.head")

    def test_capabilities_and_walk_validation(self) -> None:
        st, caps = _req(self.port, "GET", "/api/capabilities", None)
        self.assertEqual(st, 200)
        self.assertEqual(caps["evidence_class"], "simulated")
        self.assertEqual(caps["capabilities"]["playground"]["mode"], "simulated")
        self.assertEqual(caps["capabilities"]["locomotion"]["mode"], "simulated")
        self.assertEqual(caps["capabilities"]["speech"]["mode"], "virtual")
        self.assertFalse(caps["capabilities"]["automatic_docking"]["supported"])

        # Boolean and non-finite walk inputs rejected with 400.
        for bad in ({"vx": True}, {"vyaw": False}, {"duration_s": True}):
            st_b, err = _req(self.port, "POST", "/api/robot/walk", self.tok, bad)
            self.assertEqual(st_b, 400, f"expected 400 for {bad}, got {st_b}: {err}")
        conn = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/robot/walk",
            data=b'{"vx": NaN}',
            headers={"Authorization": f"Bearer {self.tok}", "Content-Type": "application/json"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(conn, timeout=4)
        self.assertEqual(ctx.exception.code, 400)

        # Reactive turn based on observed odometry + stop/stale epoch + fallen recovery.
        st_w, w = _req(self.port, "POST", "/api/robot/walk", self.tok, {"vx": 0.25, "vyaw": 0.5, "duration_s": 0.4})
        self.assertEqual(st_w, 200)
        self.assertGreater(w["delta_yaw_rad"], 0.0)
        _, s = _req(self.port, "GET", "/api/robot/state", self.tok)
        counter_vyaw = -0.6 if s["odometry"]["yaw_rad"] >= 0 else 0.6
        st_r, rw = _req(self.port, "POST", "/api/robot/walk", self.tok, {"vx": 0.0, "vyaw": counter_vyaw, "duration_s": 0.4})
        self.assertEqual(st_r, 200)
        self.assertLess(rw["delta_yaw_rad"], 0.0)

        self.sim.fallen = True
        st_ref, _ = _req(self.port, "POST", "/api/robot/walk", self.tok, {"vx": 0.2, "duration_s": 0.3})
        self.assertEqual(st_ref, 409)
        st_gu, gu = _req(self.port, "POST", "/api/robot/behavior", self.tok, {"action": "getup"})
        self.assertEqual(st_gu, 200)
        self.assertFalse(gu["fallen"])

    def test_p2_performer_simulated_head_and_move(self) -> None:
        heads_before = self._head_calls()
        st, play = _req(
            self.port,
            "POST",
            "/api/performer/play",
            self.tok,
            {"script_id": "theatre_clockwork_duck", "speed_scale": 0.05},
        )
        self.assertEqual(st, 202)
        done = _wait_mission(self.port, self.tok, play["mission"]["mission_id"])
        self.assertEqual(done["status"], "completed")
        self.assertEqual(done["result"]["evidence_class"], "simulated")
        self.assertGreater(done["result"]["simulated_actions"], 0)
        self.assertGreater(self._head_calls(), heads_before)

        # Invalid numeric move param rejected pre-start.
        st_bad, _ = _req(
            self.port,
            "POST",
            "/api/performer/validate",
            self.tok,
            {"script": {"schema_version": "pato.script.v1", "title": "Bad Move", "steps": [{"type": "move", "vx": True, "duration_ms": 400}]}},
        )
        self.assertEqual(st_bad, 400)

        # Move step runs real adapter walk + skill behavior on simulated target.
        move_script = {
            "schema_version": "pato.script.v1",
            "script_id": "sim_move_and_sit",
            "title": "Sim Move & Sit",
            "steps": [
                {"type": "move", "action": "step_forward", "vx": 0.22, "duration_ms": 350},
                {"type": "move", "action": "sit", "duration_ms": 200},
                {"type": "move", "action": "stand", "duration_ms": 200},
            ],
        }
        st_mv, mv = _req(self.port, "POST", "/api/performer/play", self.tok, {"script": move_script, "speed_scale": 0.2})
        self.assertEqual(st_mv, 202)
        mv_done = _wait_mission(self.port, self.tok, mv["mission"]["mission_id"])
        self.assertEqual(mv_done["status"], "completed")
        self.assertEqual(mv_done["result"]["simulated_actions"], 3)
        self.assertTrue(any(m == "robot.move" for m, _ in self.sim.calls))
        self.assertTrue(any(m == "robot.do" and p.get("skill") == "sit_toggle" for m, p in self.sim.calls))

        # Pause/resume/stop/replay.
        long_script = {"schema_version": "pato.script.v1", "title": "Long", "steps": [{"type": "wait", "duration_ms": 500}, {"type": "speak", "text": "Hi", "gesture": "wave", "duration_ms": 400}]}
        _, lp = _req(self.port, "POST", "/api/performer/play", self.tok, {"script": long_script})
        lmid = lp["mission"]["mission_id"]
        st_p, _ = _req(self.port, "POST", f"/api/performer/missions/{lmid}/pause", self.tok, {})
        self.assertEqual(st_p, 200)
        st_res, _ = _req(self.port, "POST", f"/api/performer/missions/{lmid}/resume", self.tok, {})
        self.assertEqual(st_res, 200)
        st_stp, _ = _req(self.port, "POST", "/api/stop", self.tok, {"reason": "p2_stop"})
        self.assertEqual(st_stp, 200)
        st_rp, rp = _req(self.port, "POST", "/api/performer/replay", self.tok, {"speed_scale": 0.05})
        self.assertEqual(st_rp, 202)
        self.assertNotEqual(rp["mission"]["mission_id"], lmid)
        _wait_mission(self.port, self.tok, rp["mission"]["mission_id"])

    def test_p3_storyteller_simulated_both_branches(self) -> None:
        for branch in ("lantern_bridge", "star_meadow"):
            heads_before = self._head_calls()
            st, ss = _req(
                self.port,
                "POST",
                "/api/stories/start",
                self.tok,
                {"story_id": "story_whispering_lantern_dragon", "speed_scale": 0.05},
            )
            self.assertEqual(st, 202)
            sid = ss["session"]["story_session_id"]
            st_wait = _wait_story_state(self.port, self.tok, sid, ("awaiting_choice",))
            clue = st_wait["clue"]

            st_rp, rp = _req(self.port, "POST", f"/api/stories/sessions/{sid}/repeat-clue", self.tok, {})
            self.assertEqual(st_rp, 202)
            self.assertEqual(rp["session"]["clue"], clue)
            _wait_mission(self.port, self.tok, rp["mission"]["mission_id"])

            st_ic, ic = _req(self.port, "POST", f"/api/stories/sessions/{sid}/choose", self.tok, {"choice_id": "bad_branch"})
            self.assertEqual(st_ic, 400)
            self.assertEqual(ic["error"], "invalid_choice")

            st_ch, _ = _req(self.port, "POST", f"/api/stories/sessions/{sid}/choose", self.tok, {"choice_id": branch})
            self.assertEqual(st_ch, 202)
            fin = _wait_story_state(self.port, self.tok, sid, ("finished",))
            self.assertEqual(fin["current_chapter_id"], branch)
            self.assertGreater(self._head_calls(), heads_before)

    def test_p4_conversation_simulated_routing_and_guards(self) -> None:
        heads_before = self._head_calls()
        st, cs = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok,
            {"provider_id": "deterministic_local", "speed_scale": 0.05},
        )
        self.assertEqual(st, 201)
        self.assertFalse(cs["session"]["listening"])
        sid = cs["session"]["session_id"]
        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/mic", self.tok, {"listening": True})
        st_u, u = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok, {"text": "Hello Pato!"})
        self.assertEqual(st_u, 202)
        _wait_mission(self.port, self.tok, u["mission"]["mission_id"])
        self.assertGreater(self._head_calls(), heads_before)

        # Echo suppression
        st_fb, fb = _req(self.port, "POST", f"/api/conversation/sessions/{sid}/utterance", self.tok, {"text": u["reply"]["text"]})
        self.assertEqual(st_fb, 200)
        self.assertEqual(fb["status"], "ignored_feedback")
        _req(self.port, "POST", f"/api/conversation/sessions/{sid}/close", self.tok, {})

        # External agent stale reply after /api/stop & provider-loss local_fallback.
        _, ex = _req(
            self.port,
            "POST",
            "/api/conversation/sessions",
            self.tok,
            {"provider_id": "external_agent", "on_provider_error": "local_fallback", "speed_scale": 0.05},
        )
        ex_sid = ex["session"]["session_id"]
        _, ut = _req(self.port, "POST", f"/api/conversation/sessions/{ex_sid}/utterance", self.tok, {"text": "Hi", "explicit_text_turn": True})
        self.assertEqual(ut["status"], "awaiting_external_reply")
        st_pl, pl = _req(self.port, "POST", f"/api/conversation/sessions/{ex_sid}/provider-loss", self.tok, {"turn_id": ut["turn_id"]})
        self.assertEqual(st_pl, 202)
        self.assertEqual(pl["status"], "replied")
        _wait_mission(self.port, self.tok, pl["mission"]["mission_id"])

        _, ut2 = _req(self.port, "POST", f"/api/conversation/sessions/{ex_sid}/utterance", self.tok, {"text": "Again", "explicit_text_turn": True})
        _req(self.port, "POST", "/api/stop", self.tok, {"reason": "sim_conv_stop"})
        st_sr, _ = _req(
            self.port,
            "POST",
            f"/api/conversation/sessions/{ex_sid}/reply",
            self.tok,
            {"turn_id": ut2["turn_id"], "text": "too late", "expected_epoch": ut2["epoch"]},
        )
        self.assertEqual(st_sr, 409)
        self.assertFalse(any("transcript" in p.name.lower() for p in self.data_dir.rglob("*")))

    def test_p5_playground_simulated_activities_and_guards(self) -> None:
        for aid in ("sunbeam_treasure_hunt", "cloud_spotter_lab"):
            _wait_idle(self.port, self.tok)
            heads_before = self._head_calls()
            st, pg = _req(
                self.port,
                "POST",
                "/api/playground/start",
                self.tok,
                {"activity_id": aid, "seed": 7, "speed_scale": 0.05},
            )
            self.assertEqual(st, 202)
            self.assertEqual(pg["session"]["story_schema"], "pato.story.v1")
            sid = pg["session"]["playground_session_id"]
            clue0 = pg["session"]["clue"]
            st_r, rep = _req(self.port, "POST", f"/api/playground/sessions/{sid}/repeat-clue", self.tok, {})
            self.assertEqual(st_r, 202)
            self.assertEqual(rep["session"]["clue"], clue0)
            st_h, hnt = _req(self.port, "POST", f"/api/playground/sessions/{sid}/hint", self.tok, {})
            self.assertEqual(st_h, 202)
            self.assertEqual(hnt["session"]["hints_used"], 1)

            _req(self.port, "POST", f"/api/playground/sessions/{sid}/pause", self.tok, {})
            st_p, _ = _req(self.port, "POST", f"/api/playground/sessions/{sid}/hint", self.tok, {})
            self.assertEqual(st_p, 409)
            _req(self.port, "POST", f"/api/playground/sessions/{sid}/resume", self.tok, {})

            st_stale, _ = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"expected_round_index": 5})
            self.assertEqual(st_stale, 409)
            st_ig, ig = _req(self.port, "POST", f"/api/playground/sessions/{sid}/voice-cue", self.tok, {"text": "purple cactus", "explicit_text_cue": True})
            self.assertEqual(st_ig, 200)
            self.assertEqual(ig["status"], "ignored_unrecognized")

            st_a1, a1 = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "adv-1"})
            self.assertEqual(st_a1, 202)
            self.assertFalse(a1["deduplicated"])
            st_a2, a2 = _req(self.port, "POST", f"/api/playground/sessions/{sid}/advance", self.tok, {"idempotency_key": "adv-1"})
            self.assertEqual(st_a2, 200)
            self.assertTrue(a2["deduplicated"])

            st_ab, ab = _req(self.port, "POST", f"/api/playground/sessions/{sid}/abandon", self.tok, {})
            self.assertEqual(st_ab, 200)
            self.assertEqual(ab["session"]["state"], "abandoned")
            _wait_idle(self.port, self.tok)
            self.assertGreater(self._head_calls(), heads_before)

        self.assertFalse(any("profile" in p.name.lower() for p in self.data_dir.rglob("*")))


class TestPhysicalTargetFailClosed(unittest.TestCase):
    def test_physical_target_refuses_unverified_execution_and_allows_stop(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        with tempfile.TemporaryDirectory() as td:
            app = PatoApp(data_dir=Path(td) / "phys_data", target="physical")
            srv = PatoHTTPServer(("127.0.0.1", 0), app)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            th.start()
            try:
                tok = app.auth.get_local_ui_token()
                st, caps = _req(port, "GET", "/api/capabilities", None)
                self.assertEqual(st, 200)
                self.assertEqual(caps["mode"], "unavailable")
                st_p, _ = _req(port, "POST", "/api/performer/play", tok, {"script_id": "theatre_clockwork_duck"})
                self.assertEqual(st_p, 422)
                st_w, _ = _req(port, "POST", "/api/robot/walk", tok, {"vx": 0.1})
                st_b, _ = _req(port, "POST", "/api/robot/behavior", tok, {"action": "sit"})
                self.assertEqual((st_w, st_b), (503, 503))
                st_ev, _ = _req(port, "POST", "/api/explorer/sim/event", tok, {"event": "bump"})
                st_tel, _ = _req(port, "POST", "/api/companion/telemetry", tok, {"percent": 50})
                self.assertEqual((st_ev, st_tel), (403, 403))
                st_s, s = _req(port, "POST", "/api/stop", tok, {"reason": "phys_stop"})
                self.assertEqual(st_s, 200)
                self.assertTrue(s["stopped"])
            finally:
                srv.shutdown()
                srv.server_close()
                th.join(timeout=3)


if __name__ == "__main__":
    unittest.main()
