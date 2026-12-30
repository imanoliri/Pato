#!/usr/bin/env python3
"""Physics-simulated end-to-end verification for P6 Explorer and P7 Autonomous Companion.

Launches the pinned upstream Microduck MuJoCo `duck-body` server (`PROTOCOL = 1`) from
`$PATO_SIM_CACHE` (outside Git, respecting CC-BY-NC-SA-4.0 .stl meshes) and exercises
Explorer + Companion through Pato's HTTP API in `target=simulator` mode.

Evidence class: `simulated` (MuJoCo `duck-body` head/ToF physics + planar twin base;
NOT full `robotd --sim` bipedal walking and NOT physical hardware).
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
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

from pato.server import create_server  # noqa: E402
from scripts.sim_probe import MICRODUCK_RL_SHA, _ensure_sim_env, _free_port, _wait_tcp  # noqa: E402


def _http_json(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _wait_mission(base: str, token: str, mid: str, timeout_s: float = 12.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/missions/{mid}", token=token)
        if st == 200 and data["mission"]["status"] in ("completed", "cancelled", "stopped", "failed", "timed_out"):
            return data["mission"]
        time.sleep(0.05)
    raise TimeoutError(f"Mission {mid} timed out")


def _wait_job(base: str, token: str, job_id: str, timeout_s: float = 12.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        st, data = _http_json(f"{base}/api/companion/return-home/{job_id}", token=token)
        if st == 200 and data["job"]["status"] in ("arrived_home", "failed", "stopped"):
            return data["job"]
        time.sleep(0.05)
    raise TimeoutError(f"Return-home job {job_id} timed out")


def run_verify(cache_dir: Path, *, skip_setup: bool = False) -> dict[str, Any]:
    if skip_setup:
        rl_dir = cache_dir / "microduck_rl"
        venv_py = cache_dir / "venv" / "bin" / "python"
    else:
        rl_dir, venv_py = _ensure_sim_env(cache_dir)

    sim_port = _free_port()
    scene = rl_dir / "src" / "mjlab_microduck" / "robot" / "microduck" / "scene_backlash.xml"
    if not scene.exists():
        raise FileNotFoundError("scene_backlash.xml missing in simulator cache")

    env = os.environ.copy()
    env["PYTHONPATH"] = str(rl_dir / "src")
    proc = subprocess.Popen(
        [
            str(venv_py),
            "-m",
            "mjlab_microduck.sim.body_server",
            "--scene",
            str(scene),
            "--keyframe",
            "SIT",
            "--headless",
            "--host",
            "127.0.0.1",
            "--port",
            str(sim_port),
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    pato_server = None
    pato_thread = None
    try:
        _wait_tcp("127.0.0.1", sim_port, timeout_s=20.0)
        with tempfile.TemporaryDirectory(prefix="pato-p6p7-sim-") as tmpdir:
            pato_port = _free_port()
            pato_server = create_server(
                host="127.0.0.1",
                port=pato_port,
                data_dir=Path(tmpdir) / "data",
                target="simulator",
                sim_endpoint=f"127.0.0.1:{sim_port}",
            )
            pato_thread = threading.Thread(target=pato_server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
            pato_thread.start()
            base = f"http://127.0.0.1:{pato_port}"
            _, boot = _http_json(f"{base}/api/ui/bootstrap")
            token = boot["token"]

            _, caps = _http_json(f"{base}/api/capabilities")
            assert caps["evidence_class"] == "simulated"
            assert caps["capabilities"]["explorer_maps"]["mode"] == "simulated"
            assert caps["capabilities"]["automatic_docking"]["supported"] is False

            # 1. Explorer: relocalize, navigate living_room -> play_corner with dynamic obstacle replan
            _http_json(f"{base}/api/companion/telemetry", method="POST", token=token, body={"percent": 80.0})
            _http_json(f"{base}/api/explorer/relocalize", method="POST", token=token, body={"x": 1.375, "y": 1.125, "yaw": 0.0, "stops": 2})
            st_n, nav = _http_json(f"{base}/api/explorer/navigate", method="POST", token=token, body={"destination_id": "play_corner", "step_interval_ms": 60})
            assert st_n == 202
            mid = nav["mission"]["mission_id"]
            time.sleep(0.08)
            _http_json(f"{base}/api/explorer/sim/event", method="POST", token=token, body={"event": "obstacle", "ahead_steps": 2})
            nav_done = _wait_mission(base, token, mid)
            assert nav_done["status"] == "completed" and nav_done["result"]["arrival_verified"] is True
            assert nav_done["result"]["replans"] >= 1
            assert len(nav_done["result"]["physics_sim_samples"]) >= 1

            # 2. Explorer safety: manual override + localization loss + relocalize + stop/stale epoch
            _http_json(f"{base}/api/explorer/sim/event", method="POST", token=token, body={"event": "clear_obstacles"})
            _, nav_ov = _http_json(f"{base}/api/explorer/navigate", method="POST", token=token, body={"destination_id": "reading_nook", "step_interval_ms": 100})
            time.sleep(0.05)
            _, tel = _http_json(f"{base}/api/explorer/teleop", method="POST", token=token, body={"vx": 0.5, "duration_ms": 200, "deadman_ms": 200})
            assert tel["overrode_navigation"] is True
            ov_done = _wait_mission(base, token, nav_ov["mission"]["mission_id"])
            assert ov_done["reason"] == "manual_override"

            ep0 = pato_server.app.arbitration.stop_epoch
            _, stop_res = _http_json(f"{base}/api/stop", method="POST", token=token)
            assert stop_res["adapter"]["torque_disabled"] is True
            st_stale, _ = _http_json(f"{base}/api/explorer/navigate", method="POST", token=token, body={"destination_id": "home", "expected_epoch": ep0})
            assert st_stale == 409

            # 3. Companion: low battery rejects normal mission, allows return_home (no charging claim)
            _http_json(f"{base}/api/explorer/relocalize", method="POST", token=token, body={"x": 3.125, "y": 1.125, "yaw": 0.0, "stops": 2})
            _http_json(f"{base}/api/companion/telemetry", method="POST", token=token, body={"percent": 20.0})
            st_rej, rej = _http_json(f"{base}/api/explorer/navigate", method="POST", token=token, body={"destination_id": "reading_nook"})
            assert st_rej == 422 and rej["error"] == "battery_low"
            st_rh, rh = _http_json(f"{base}/api/companion/return-home", method="POST", token=token, body={"step_interval_ms": 40})
            assert st_rh == 202
            rh_done = _wait_job(base, token, rh["job"]["job_id"])
            assert rh_done["status"] == "arrived_home" and rh_done["physical_charging"] is False

            # 4. Companion: unreachable home bounded retries + manual recovery + docking honesty
            _http_json(f"{base}/api/explorer/relocalize", method="POST", token=token, body={"x": 3.125, "y": 1.125, "yaw": 0.0, "stops": 2})
            for col, row in [(12, 4), (13, 4), (14, 4), (12, 8), (13, 8), (14, 8), (11, 1), (11, 2), (11, 3), (11, 4), (11, 5), (11, 6), (11, 7)]:
                _http_json(f"{base}/api/explorer/sim/event", method="POST", token=token, body={"event": "obstacle", "col": col, "row": row})
            _, rh_fail = _http_json(f"{base}/api/companion/return-home", method="POST", token=token, body={"max_retries": 2, "retry_delay_ms": 30, "step_interval_ms": 30})
            rh_fail_done = _wait_job(base, token, rh_fail["job"]["job_id"])
            assert rh_fail_done["status"] == "failed" and rh_fail_done["reason"] == "unreachable_home" and rh_fail_done["retries_used"] == 2

            _, rec = _http_json(f"{base}/api/companion/recover", method="POST", token=token, body={"reason": "sim_manual_recovery", "battery_percent": 80.0})
            assert rec["recovery_state"]["required"] is False
            _, dock = _http_json(f"{base}/api/companion/docking", token=token)
            assert dock["automatic_docking_supported"] is False and dock["charging_telemetry_supported"] is False

            return {
                "ok": True,
                "evidence_class": "simulated",
                "upstream_commit": MICRODUCK_RL_SHA,
                "explorer": {
                    "arrival_verified": True,
                    "replans": nav_done["result"]["replans"],
                    "physics_sim_samples": len(nav_done["result"]["physics_sim_samples"]),
                    "last_sim_time": nav_done["result"]["physics_sim_samples"][-1]["sim_time"],
                    "manual_override_ok": True,
                    "torque_disabled_on_stop": True,
                    "stale_epoch_rejected_409": True,
                },
                "companion": {
                    "low_battery_rejected_422": True,
                    "return_home_arrived_verified": True,
                    "physical_charging": False,
                    "unreachable_home_retries_used": rh_fail_done["retries_used"],
                    "manual_recovery_ok": True,
                    "automatic_docking_supported": dock["automatic_docking_supported"],
                    "charging_telemetry_supported": dock["charging_telemetry_supported"],
                },
            }
    finally:
        if pato_server is not None:
            if hasattr(pato_server.app.adapter, "client"):
                pato_server.app.adapter.client.close()
            pato_server.shutdown()
            pato_server.server_close()
        if pato_thread is not None:
            pato_thread.join(timeout=2.0)
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> int:
    parser = argparse.ArgumentParser()
    default_cache = os.environ.get("PATO_SIM_CACHE") or str(Path.home() / ".cache" / "pato-sim")
    parser.add_argument("--cache-dir", type=Path, default=Path(default_cache))
    parser.add_argument("--skip-setup", action="store_true")
    args = parser.parse_args()
    print(json.dumps(run_verify(args.cache_dir, skip_setup=args.skip_setup), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
