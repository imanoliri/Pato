#!/usr/bin/env python3
"""Reproducible end-to-end live MuJoCo physics verification for Pato + microduck-mcp.

Boots an ephemeral standalone PatoHTTPServer (`target=simulator`,
`sim_backend=microduck-mcp`) against the pinned `joeynyc/microduck-mcp`
(`0.1.0@2cfc39c02fb2`) sidecar installed outside Git and exercises:
- standby peek without premature spawn
- capabilities honesty (`virtual` vs `simulated` vs `unavailable`)
- live MuJoCo wake, P1 Hello Pato, walk+turn, sit/stand/head/quack split
- headless camera PNG observation (still-frame snapshot, not live video)
- reactive closed-loop yaw adaptation from live odometry
- mid-walk AI-independent `/api/stop` cancel + `409 stale_epoch`
- failure recovery (`400` invalid behavior, `getup`, `reset`, follow-up walk)
- P2 Performer (#5), P3 Storyteller (#7), P4 Conversation (#6), P5 Playground (#9)
- `target=physical` fail-closed guards

Evidence class: `simulated` (CPU MuJoCo physics + ONNX policies; NOT physical hardware).
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from pato.microduck_mcp_adapter import PINNED_SIM_VERSION  # noqa: E402
from pato.server import PatoApp, PatoHTTPServer, create_server  # noqa: E402


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 180.0,
) -> tuple[int, dict[str, str], bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
    timeout: float = 180.0,
) -> tuple[int, dict[str, Any]]:
    st, _hdrs, raw = _http_raw(url, method=method, token=token, body=body, timeout=timeout)
    return st, json.loads(raw.decode("utf-8"))


def _wait_mission(base: str, token: str, mid: str, timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/missions/{mid}", token=token, timeout=10.0)
        if st == 200 and data["mission"]["status"] in ("completed", "cancelled", "stopped", "failed", "timed_out"):
            return data["mission"]
        time.sleep(0.08)
    raise TimeoutError(f"Mission {mid} did not reach terminal state within {timeout_s}s")


def _wait_story_state(base: str, token: str, sid: str, want: tuple[str, ...], timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/stories/sessions/{sid}", token=token, timeout=10.0)
        if st == 200 and data["session"]["state"] in want:
            return data["session"]
        time.sleep(0.08)
    raise TimeoutError(f"Story {sid} did not reach {want} within {timeout_s}s")


def _wait_idle(base: str, token: str, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/state", token=token, timeout=10.0)
        if st == 200 and not data.get("busy"):
            return
        time.sleep(0.08)
    raise TimeoutError("Arbitration did not return idle")


def _wait_robot_mode(base: str, token: str, want: tuple[str, ...], timeout_s: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/robot/state", token=token, timeout=10.0)
        if st == 200:
            last = data
            if data.get("robot_mode") in want:
                return data
        time.sleep(0.1)
    raise AssertionError(f"Robot mode did not reach {want} within {timeout_s}s (last={last.get('robot_mode')}, policy={last.get('policy')})")


def _check_physical_fail_closed() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="pato-phys-check-") as td:
        app = PatoApp(data_dir=Path(td) / "data", target="physical")
        srv = PatoHTTPServer(("127.0.0.1", 0), app)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            tok = app.auth.get_local_ui_token()
            _, caps = _http_json(f"{base}/api/capabilities", timeout=5.0)
            assert caps["mode"] == "unavailable", caps
            st_perf, _ = _http_json(
                f"{base}/api/performer/play",
                method="POST",
                token=tok,
                body={"script_id": "theatre_clockwork_duck"},
                timeout=5.0,
            )
            assert st_perf == 422, f"expected 422 performer on physical, got {st_perf}"
            st_walk, _ = _http_json(f"{base}/api/robot/walk", method="POST", token=tok, body={"vx": 0.1}, timeout=5.0)
            st_beh, _ = _http_json(f"{base}/api/robot/behavior", method="POST", token=tok, body={"action": "sit"}, timeout=5.0)
            st_cam, _, _ = _http_raw(f"{base}/api/simulator/camera", token=tok, timeout=5.0)
            assert (st_walk, st_beh, st_cam) == (503, 503, 503), (st_walk, st_beh, st_cam)
            st_ev, _ = _http_json(f"{base}/api/explorer/sim/event", method="POST", token=tok, body={"event": "bump"}, timeout=5.0)
            st_tel, _ = _http_json(f"{base}/api/companion/telemetry", method="POST", token=tok, body={"percent": 50}, timeout=5.0)
            assert (st_ev, st_tel) == (403, 403), (st_ev, st_tel)
            st_stop, stop_res = _http_json(f"{base}/api/stop", method="POST", token=tok, body={"reason": "phys_guard_test"}, timeout=5.0)
            assert st_stop == 200 and stop_res["stopped"] is True
            return {
                "ok": True,
                "mode": caps["mode"],
                "performer_status": st_perf,
                "robot_walk_status": st_walk,
                "robot_behavior_status": st_beh,
                "camera_status": st_cam,
                "sim_event_status": st_ev,
                "telemetry_inject_status": st_tel,
                "stop_status": st_stop,
            }
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)


def run_verify() -> dict[str, Any]:
    os.environ["PATO_QUIET"] = "1"
    os.environ.setdefault("MUJOCO_GL", "egl")
    os.environ.setdefault("PATO_MUJOCO_EGL_DEVICE_ID", os.environ.get("MUJOCO_EGL_DEVICE_ID", "1"))

    with tempfile.TemporaryDirectory(prefix="pato-mcp-verify-") as td:
        data_dir = Path(td) / "data"
        srv = create_server(
            host="127.0.0.1",
            port=0,
            data_dir=data_dir,
            target="simulator",
            sim_backend="microduck-mcp",
        )
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{port}"
        try:
            _, boot = _http_json(f"{base}/api/ui/bootstrap", timeout=5.0)
            token = boot["token"]

            # 1. Standby peek without spawning sidecar.
            st_peek, peek = _http_json(f"{base}/api/robot/state?peek=1", token=token, timeout=5.0)
            assert st_peek == 200 and peek["physics_available"] is True and peek["sidecar_state"] == "standby", peek

            # 2. Capabilities separation.
            st_cap, caps = _http_json(f"{base}/api/capabilities", timeout=5.0)
            assert st_cap == 200 and caps["evidence_class"] == "simulated", caps
            cmap = caps["capabilities"]
            for key in ("locomotion", "physical_skills", "camera", "gestures", "timed_scripts", "storyteller", "playground"):
                assert cmap[key]["mode"] == "simulated", f"{key}: {cmap[key]}"
            for key in ("speech", "sound_effects", "conversation_mic"):
                assert cmap[key]["mode"] == "virtual", f"{key}: {cmap[key]}"
            for key in ("navigation", "charging_telemetry", "automatic_docking"):
                assert cmap[key]["supported"] is False and cmap[key]["mode"] == "unavailable", f"{key}: {cmap[key]}"

            # Wake sidecar and measure cold startup.
            t0 = time.monotonic()
            st_wake, wake = _http_json(f"{base}/api/robot/state", token=token, timeout=200.0)
            cold_start_s = round(time.monotonic() - t0, 2)
            assert st_wake == 200 and wake["sidecar_state"] == "running", wake
            loop_hz = float(wake.get("loop_hz") or 0.0)
            assert loop_hz > 20.0, f"Unexpected low loop_hz: {loop_hz}"
            policies = list((wake.get("health") or {}).get("policies") or [])
            assert len(policies) >= 7, policies

            # 3. P1 Hello Pato on simulated target.
            st_h, hres = _http_json(
                f"{base}/api/missions/hello",
                method="POST",
                token=token,
                body={"text": "Hello from MuJoCo!", "duration_ms": 400},
                timeout=15.0,
            )
            assert st_h == 202, hres
            h_done = _wait_mission(base, token, hres["mission"]["mission_id"])
            assert h_done["status"] == "completed", h_done

            # 4. Walk + Turn.
            st_w, walk = _http_json(
                f"{base}/api/robot/walk",
                method="POST",
                token=token,
                body={"vx": 0.25, "vyaw": 0.4, "duration_s": 1.5},
                timeout=30.0,
            )
            assert st_w == 200 and walk["physics_executed"] is True and walk["evidence_class"] == "simulated", walk
            assert walk["delta_distance_m"] > 0.01, walk
            assert abs(walk["delta_yaw_rad"]) > 0.02, walk
            assert walk["fallen"] is False, walk
            odom_before_walk = walk["odometry_before"]
            odom_after_walk = walk["odometry_after"]

            # 5. Behaviors: sit, stand, head, quack (virtual split).
            # Let the 50 Hz EMA velocity filter settle to standing before sitting.
            _wait_robot_mode(base, token, ("standing",), timeout_s=4.0)
            st_sit, sit = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "sit"}, timeout=20.0)
            assert st_sit == 200 and sit["physics_executed"] is True, sit
            sit_state = _wait_robot_mode(base, token, ("sitting",), timeout_s=5.0)
            sit_z = float((sit_state.get("odometry") or {}).get("z_m") or 0.0)

            st_std, stand = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "stand"}, timeout=20.0)
            assert st_std == 200 and stand["physics_executed"] is True, stand
            post_stand = _wait_robot_mode(base, token, ("standing",), timeout_s=6.0)
            stand_z = float((post_stand.get("odometry") or {}).get("z_m") or 0.0)

            st_hd, head = _http_json(
                f"{base}/api/robot/behavior",
                method="POST",
                token=token,
                body={"action": "head", "neck_pitch": 0.15, "head_yaw": 0.3},
                timeout=15.0,
            )
            assert st_hd == 200 and head["physics_executed"] is True, head

            st_qk, quack = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "quack"}, timeout=15.0)
            assert st_qk == 200 and quack["physics_executed"] is False and quack["evidence_class"] == "virtual", quack

            # 6. Environment observation (headless PNG still frame).
            t_cam = time.monotonic()
            st_cam, cam_hdrs, cam_bytes = _http_raw(
                f"{base}/api/simulator/camera?view=follow&width=320&height=240",
                token=token,
                timeout=200.0,
            )
            cam_render_s = round(time.monotonic() - t_cam, 2)
            assert st_cam == 200 and cam_hdrs.get("Content-Type") == "image/png", (st_cam, cam_hdrs)
            assert cam_bytes[:8] == b"\x89PNG\r\n\x1a\n" and len(cam_bytes) > 5000, len(cam_bytes)

            # 7. Reactive adaptation: inspect live yaw and issue opposite counter-turn + center head.
            _, pre_react = _http_json(f"{base}/api/robot/state", token=token, timeout=15.0)
            yaw_obs = float((pre_react.get("odometry") or {}).get("yaw_rad") or 0.0)
            counter_vyaw = -0.5 if yaw_obs >= 0.0 else 0.5
            st_r, react = _http_json(
                f"{base}/api/robot/walk",
                method="POST",
                token=token,
                body={"vx": 0.0, "vyaw": counter_vyaw, "duration_s": 1.2},
                timeout=30.0,
            )
            assert st_r == 200 and react["physics_executed"] is True, react
            assert (counter_vyaw < 0 and react["delta_yaw_rad"] < 0) or (counter_vyaw > 0 and react["delta_yaw_rad"] > 0), react
            _http_json(
                f"{base}/api/robot/behavior",
                method="POST",
                token=token,
                body={"action": "head", "neck_pitch": 0.0, "head_pitch": 0.0, "head_yaw": 0.0, "head_roll": 0.0},
                timeout=15.0,
            )

            # 8. Stop/cancel mid-walk & stale epoch rejection.
            _, pre_stop_state = _http_json(f"{base}/api/state", token=token, timeout=5.0)
            epoch_before = pre_stop_state["stop_epoch"]
            walk_box: dict[str, Any] = {}

            def _long_walk() -> None:
                walk_box["res"] = _http_json(
                    f"{base}/api/robot/walk",
                    method="POST",
                    token=token,
                    body={"vx": 0.2, "duration_s": 4.0},
                    timeout=30.0,
                )

            wt = threading.Thread(target=_long_walk, daemon=True)
            wt.start()
            time.sleep(0.55)
            st_stp, stop_res = _http_json(f"{base}/api/stop", method="POST", token=token, body={"reason": "sim_verify_stop"}, timeout=10.0)
            wt.join(timeout=10.0)
            assert st_stp == 200 and stop_res["stopped"] is True, stop_res
            assert stop_res["adapter"]["sim_stopped"] is True, stop_res
            assert stop_res["stop_epoch"] > epoch_before, stop_res
            w_st, w_body = walk_box["res"]
            assert w_st == 200 and w_body["cancelled"] is True, walk_box["res"]

            st_stale, stale_res = _http_json(
                f"{base}/api/robot/walk",
                method="POST",
                token=token,
                body={"vx": 0.1, "duration_s": 0.3, "expected_epoch": epoch_before},
                timeout=10.0,
            )
            assert st_stale == 409 and stale_res["error"] == "stale_epoch", (st_stale, stale_res)

            # 9. Failure recovery: invalid behavior -> 400, getup + reset -> clean follow-up walk.
            st_bad, _ = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "backflip"}, timeout=10.0)
            assert st_bad == 400, st_bad
            st_gu, gu = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "getup"}, timeout=15.0)
            assert st_gu == 200 and gu["fallen"] is False, gu
            st_rst, rst = _http_json(f"{base}/api/robot/behavior", method="POST", token=token, body={"action": "reset"}, timeout=15.0)
            assert st_rst == 200 and rst["robot_mode"] == "standing", rst
            st_fw, fw = _http_json(f"{base}/api/robot/walk", method="POST", token=token, body={"vx": 0.2, "duration_s": 0.6}, timeout=20.0)
            assert st_fw == 200 and fw["physics_executed"] is True and fw["fallen"] is False, fw

            # 10. P2 Performer (#5) on simulated target.
            st_prev, prev = _http_json(f"{base}/api/performer/preview", method="POST", token=token, body={"script": _load_theatre_script()}, timeout=10.0)
            assert st_prev == 200 and prev["valid"] is True and prev["mode"] == "simulated", prev
            st_pl, pl = _http_json(
                f"{base}/api/performer/play",
                method="POST",
                token=token,
                body={"script_id": "theatre_clockwork_duck", "speed_scale": 0.1},
                timeout=15.0,
            )
            assert st_pl == 202, pl
            perf_done = _wait_mission(base, token, pl["mission"]["mission_id"], timeout_s=25.0)
            assert perf_done["status"] == "completed", perf_done
            assert perf_done["result"]["evidence_class"] == "simulated", perf_done
            assert perf_done["result"]["simulated_actions"] > 0, perf_done

            move_script = {
                "schema_version": "pato.script.v1",
                "script_id": "sim_move_check",
                "title": "Simulated Move Step",
                "steps": [
                    {"type": "move", "action": "step_forward", "vx": 0.25, "duration_ms": 900},
                    {"type": "speak", "text": "Step complete!", "gesture": "nod", "duration_ms": 300},
                ],
            }
            st_mv, mv = _http_json(f"{base}/api/performer/play", method="POST", token=token, body={"script": move_script, "speed_scale": 0.5}, timeout=15.0)
            assert st_mv == 202, mv
            mv_done = _wait_mission(base, token, mv["mission"]["mission_id"], timeout_s=25.0)
            assert mv_done["status"] == "completed" and mv_done["result"]["simulated_actions"] == 2, mv_done
            _, ev_data = _http_json(f"{base}/api/events/recent", token=token, timeout=10.0)
            move_evs = [e for e in ev_data["events"] if e.get("mission_id") == mv["mission"]["mission_id"] and (e.get("payload") or {}).get("action", {}).get("type") == "move"]
            assert move_evs and move_evs[0]["payload"]["action_result"]["physics_executed"] is True, move_evs
            move_delta_m = float(move_evs[0]["payload"]["action_result"]["delta_distance_m"])
            assert move_delta_m > 0.005, move_evs[0]

            # 11. P3 Storyteller (#7) on simulated target.
            st_ss, ss = _http_json(
                f"{base}/api/stories/start",
                method="POST",
                token=token,
                body={"story_id": "story_whispering_lantern_dragon", "speed_scale": 0.1},
                timeout=15.0,
            )
            assert st_ss == 202, ss
            story_sid = ss["session"]["story_session_id"]
            st_wait = _wait_story_state(base, token, story_sid, ("awaiting_choice",), timeout_s=20.0)
            orig_clue = st_wait["clue"]
            st_rp, rp = _http_json(f"{base}/api/stories/sessions/{story_sid}/repeat-clue", method="POST", token=token, body={}, timeout=10.0)
            assert st_rp == 202 and rp["session"]["clue"] == orig_clue, rp
            _wait_mission(base, token, rp["mission"]["mission_id"], timeout_s=15.0)
            st_ic, ic = _http_json(f"{base}/api/stories/sessions/{story_sid}/choose", method="POST", token=token, body={"choice_id": "nonexistent"}, timeout=10.0)
            assert st_ic == 400 and ic["error"] == "invalid_choice", (st_ic, ic)
            st_ch, ch = _http_json(f"{base}/api/stories/sessions/{story_sid}/choose", method="POST", token=token, body={"choice_id": "lantern_bridge"}, timeout=15.0)
            assert st_ch == 202, ch
            story_fin = _wait_story_state(base, token, story_sid, ("finished",), timeout_s=20.0)
            assert story_fin["current_chapter_id"] == "lantern_bridge", story_fin

            # 12. P4 Conversation (#6) on simulated target.
            st_cs, cs = _http_json(
                f"{base}/api/conversation/sessions",
                method="POST",
                token=token,
                body={"provider_id": "deterministic_local", "speed_scale": 0.1},
                timeout=10.0,
            )
            assert st_cs == 201 and cs["session"]["listening"] is False, cs
            cnv_sid = cs["session"]["session_id"]
            _http_json(f"{base}/api/conversation/sessions/{cnv_sid}/mic", method="POST", token=token, body={"listening": True}, timeout=10.0)
            st_ut, ut = _http_json(
                f"{base}/api/conversation/sessions/{cnv_sid}/utterance",
                method="POST",
                token=token,
                body={"text": "Hello duck friend!", "source": "voice"},
                timeout=15.0,
            )
            assert st_ut == 202 and ut["status"] == "replied", ut
            _wait_mission(base, token, ut["mission"]["mission_id"], timeout_s=15.0)
            st_fb, fb = _http_json(
                f"{base}/api/conversation/sessions/{cnv_sid}/utterance",
                method="POST",
                token=token,
                body={"text": ut["reply"]["text"], "source": "voice"},
                timeout=10.0,
            )
            assert st_fb == 200 and fb["status"] in ("ignored_feedback", "replied"), fb
            _, cnv_get = _http_json(f"{base}/api/conversation/sessions/{cnv_sid}", token=token, timeout=10.0)
            assert cnv_get["session"]["persist_transcripts"] is False and cnv_get["session"]["latency_stats"]["turns"] >= 1
            _http_json(f"{base}/api/conversation/sessions/{cnv_sid}/close", method="POST", token=token, body={}, timeout=10.0)

            # External agent stale reply after /api/stop.
            _, ex = _http_json(
                f"{base}/api/conversation/sessions",
                method="POST",
                token=token,
                body={"provider_id": "external_agent", "on_provider_error": "quiet_exit", "speed_scale": 0.1},
                timeout=10.0,
            )
            ex_sid = ex["session"]["session_id"]
            _, ex_ut = _http_json(
                f"{base}/api/conversation/sessions/{ex_sid}/utterance",
                method="POST",
                token=token,
                body={"text": "Tell me a fact", "explicit_text_turn": True},
                timeout=10.0,
            )
            assert ex_ut["status"] == "awaiting_external_reply", ex_ut
            _http_json(f"{base}/api/stop", method="POST", token=token, body={"reason": "conv_stop_test"}, timeout=10.0)
            st_sr, sr = _http_json(
                f"{base}/api/conversation/sessions/{ex_sid}/reply",
                method="POST",
                token=token,
                body={"turn_id": ex_ut["turn_id"], "text": "late reply", "expected_epoch": ex_ut["epoch"]},
                timeout=10.0,
            )
            assert st_sr == 409, (st_sr, sr)
            _http_json(f"{base}/api/conversation/sessions/{ex_sid}/close", method="POST", token=token, body={}, timeout=10.0)
            assert not any("transcript" in p.name.lower() for p in data_dir.rglob("*"))

            # 13. P5 Playground (#9) on simulated target (both built-in examples).
            _wait_idle(base, token)
            pg_results: dict[str, Any] = {}
            for aid in ("sunbeam_treasure_hunt", "cloud_spotter_lab"):
                st_pg, pg = _http_json(
                    f"{base}/api/playground/start",
                    method="POST",
                    token=token,
                    body={"activity_id": aid, "seed": 42, "speed_scale": 0.1},
                    timeout=15.0,
                )
                assert st_pg == 202 and pg["session"]["story_schema"] == "pato.story.v1", pg
                psid = pg["session"]["playground_session_id"]
                clue0 = pg["session"]["clue"]
                st_pgr, pgr = _http_json(f"{base}/api/playground/sessions/{psid}/repeat-clue", method="POST", token=token, body={}, timeout=10.0)
                assert st_pgr == 202 and pgr["session"]["clue"] == clue0, pgr
                st_hnt, hnt = _http_json(f"{base}/api/playground/sessions/{psid}/hint", method="POST", token=token, body={}, timeout=10.0)
                assert st_hnt == 202 and hnt["session"]["hints_used"] == 1, hnt
                _http_json(f"{base}/api/playground/sessions/{psid}/pause", method="POST", token=token, body={}, timeout=10.0)
                st_pp, _ = _http_json(f"{base}/api/playground/sessions/{psid}/repeat-clue", method="POST", token=token, body={}, timeout=10.0)
                assert st_pp == 409, st_pp
                _http_json(f"{base}/api/playground/sessions/{psid}/resume", method="POST", token=token, body={}, timeout=10.0)
                st_bad_r, _ = _http_json(
                    f"{base}/api/playground/sessions/{psid}/advance",
                    method="POST",
                    token=token,
                    body={"expected_round_index": 99},
                    timeout=10.0,
                )
                assert st_bad_r == 409, st_bad_r
                st_ig, ig = _http_json(
                    f"{base}/api/playground/sessions/{psid}/voice-cue",
                    method="POST",
                    token=token,
                    body={"text": "banana spaceship", "explicit_text_cue": True},
                    timeout=10.0,
                )
                assert st_ig == 200 and ig["status"] == "ignored_unrecognized", ig
                st_adv1, adv1 = _http_json(
                    f"{base}/api/playground/sessions/{psid}/advance",
                    method="POST",
                    token=token,
                    body={"idempotency_key": f"k1-{aid}"},
                    timeout=10.0,
                )
                assert st_adv1 == 202 and adv1["deduplicated"] is False, adv1
                st_dup, dup = _http_json(
                    f"{base}/api/playground/sessions/{psid}/advance",
                    method="POST",
                    token=token,
                    body={"idempotency_key": f"k1-{aid}"},
                    timeout=10.0,
                )
                assert st_dup == 200 and dup["deduplicated"] is True, dup
                st_ab, ab = _http_json(f"{base}/api/playground/sessions/{psid}/abandon", method="POST", token=token, body={}, timeout=10.0)
                assert st_ab == 200 and ab["session"]["state"] == "abandoned", ab
                pg_results[aid] = {"story_schema": pg["session"]["story_schema"], "chapters": pg["session"]["compiled_chapter_count"], "clue_repeated_exact": True, "abandoned_ok": True}

            assert not any("profile" in p.name.lower() for p in data_dir.rglob("*"))

            # 14. Physical target fail-closed check.
            phys_check = _check_physical_fail_closed()

            return {
                "ok": True,
                "evidence_class": "simulated",
                "backend": "microduck-mcp",
                "pinned_sim_version": PINNED_SIM_VERSION,
                "standby_peek_ok": True,
                "cold_start_s": cold_start_s,
                "loop_hz": round(loop_hz, 2),
                "policies": policies,
                "p1_hello": {"status": h_done["status"]},
                "walk_turn": {
                    "odometry_before": odom_before_walk,
                    "odometry_after": odom_after_walk,
                    "delta_distance_m": walk["delta_distance_m"],
                    "delta_yaw_rad": walk["delta_yaw_rad"],
                    "fallen": walk["fallen"],
                },
                "behaviors": {
                    "sit_mode": sit_state["robot_mode"],
                    "sit_z_m": sit_z,
                    "stand_mode": post_stand["robot_mode"],
                    "stand_z_m": stand_z,
                    "head_physics_executed": head["physics_executed"],
                    "quack_physics_executed": quack["physics_executed"],
                    "quack_evidence_class": quack["evidence_class"],
                },
                "camera": {
                    "view": "follow",
                    "width": 320,
                    "height": 240,
                    "png_bytes": len(cam_bytes),
                    "render_s": cam_render_s,
                },
                "reactive_adaptation": {
                    "observed_yaw_rad": yaw_obs,
                    "counter_vyaw": counter_vyaw,
                    "delta_yaw_rad": react["delta_yaw_rad"],
                },
                "stop_cancel": {
                    "cancelled": w_body["cancelled"],
                    "sim_stopped": stop_res["adapter"]["sim_stopped"],
                    "stale_epoch_409": True,
                },
                "recovery": {
                    "invalid_behavior_400": True,
                    "getup_fallen": gu["fallen"],
                    "reset_mode": rst["robot_mode"],
                    "followup_walk_ok": fw["ok"],
                },
                "p2_performer": {
                    "theatre_status": perf_done["status"],
                    "theatre_evidence_class": perf_done["result"]["evidence_class"],
                    "theatre_simulated_actions": perf_done["result"]["simulated_actions"],
                    "move_script_status": mv_done["status"],
                    "move_delta_distance_m": move_delta_m,
                },
                "p3_storyteller": {
                    "branch": story_fin["current_chapter_id"],
                    "state": story_fin["state"],
                    "clue_repeated_exact": True,
                    "invalid_choice_400": True,
                },
                "p4_conversation": {
                    "deterministic_replied": True,
                    "latency_turns": cnv_get["session"]["latency_stats"]["turns"],
                    "stale_reply_409": True,
                    "transcripts_persisted": False,
                },
                "p5_playground": {
                    "activities": pg_results,
                    "profiles_persisted": False,
                },
                "physical_fail_closed": phys_check,
            }
        finally:
            close_fn = getattr(srv.app.adapter, "close", None)
            if callable(close_fn):
                close_fn()
            srv.shutdown()
            srv.server_close()
            th.join(timeout=3.0)


def _load_theatre_script() -> dict[str, Any]:
    return json.loads((REPO_ROOT / "examples" / "theatre_clockwork_duck.json").read_text(encoding="utf-8"))


if __name__ == "__main__":
    print(json.dumps(run_verify(), indent=2))
