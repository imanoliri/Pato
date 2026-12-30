#!/usr/bin/env python3
"""Reproducible setup and minimal live probe for the upstream Microduck MuJoCo body server.

Fetches `pollen-robotics/microduck_rl` at a pinned commit into an external cache directory
(outside Git, respecting the CC-BY-NC-SA-4.0 license on .stl meshes), installs only CPU
`mujoco` + `numpy`, launches `body_server.py --scene scene_backlash.xml --keyframe SIT --headless`,
and probes connection, telemetry, one gesture command, mock audio separation, status updates,
cancellation (`torque: false`), and stale-epoch rejection through Pato's HTTP API.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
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

MICRODUCK_RL_REPO = "https://github.com/pollen-robotics/microduck_rl.git"
MICRODUCK_RL_SHA = "5cb94acc14fdaeca0e0e2b20e076b18761db0aaf"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _sanitize(text: str) -> str:
    home = str(Path.home())
    if home:
        text = text.replace(home, "$HOME")
    return text


def _ensure_sim_env(cache_dir: Path) -> tuple[Path, Path]:
    rl_dir = cache_dir / "microduck_rl"
    venv_py = cache_dir / "venv" / "bin" / "python"
    cache_dir.mkdir(parents=True, exist_ok=True)

    if not (rl_dir / ".git").exists():
        subprocess.check_call(["git", "init", str(rl_dir)])
        subprocess.check_call(["git", "-C", str(rl_dir), "remote", "add", "origin", MICRODUCK_RL_REPO])
        subprocess.check_call(["git", "-C", str(rl_dir), "fetch", "--depth", "1", "origin", MICRODUCK_RL_SHA])
        subprocess.check_call(["git", "-C", str(rl_dir), "checkout", "--detach", "FETCH_HEAD"])

    head = subprocess.check_output(["git", "-C", str(rl_dir), "rev-parse", "HEAD"], text=True).strip()
    if head != MICRODUCK_RL_SHA:
        subprocess.check_call(["git", "-C", str(rl_dir), "fetch", "--depth", "1", "origin", MICRODUCK_RL_SHA])
        subprocess.check_call(["git", "-C", str(rl_dir), "checkout", "--detach", MICRODUCK_RL_SHA])

    if not venv_py.exists():
        uv_bin = shutil.which("uv") or str(Path.home() / ".local" / "bin" / "uv")
        if not Path(uv_bin).exists():
            raise RuntimeError("uv not found on PATH; install uv or pass an existing --cache-dir with venv.")
        subprocess.check_call([uv_bin, "venv", "--python", "3.13", str(cache_dir / "venv")])
        subprocess.check_call([uv_bin, "pip", "install", "--python", str(venv_py), "mujoco", "numpy"])
    return rl_dir, venv_py


def _http_json(url: str, *, method: str = "GET", token: str | None = None, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers: dict[str, str] = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


def _wait_tcp(host: str, port: int, timeout_s: float = 15.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise TimeoutError(f"Simulator did not listen on {host}:{port} within {timeout_s}s")


def run_probe(cache_dir: Path, *, port: int = 0, skip_setup: bool = False) -> dict[str, Any]:
    if skip_setup:
        rl_dir = cache_dir / "microduck_rl"
        venv_py = cache_dir / "venv" / "bin" / "python"
    else:
        rl_dir, venv_py = _ensure_sim_env(cache_dir)

    versions = subprocess.check_output(
        [str(venv_py), "-c", "import json, mujoco, numpy; print(json.dumps({'mujoco': mujoco.__version__, 'numpy': numpy.__version__}))"],
        text=True,
    ).strip()
    pkg_versions = json.loads(versions)

    sim_port = port or _free_port()
    scene = rl_dir / "src" / "mjlab_microduck" / "robot" / "microduck" / "scene_backlash.xml"
    if not scene.exists():
        raise FileNotFoundError(f"Scene not found: {_sanitize(str(scene))}")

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
    startup_lines: list[str] = []
    try:
        _wait_tcp("127.0.0.1", sim_port, timeout_s=20.0)
        if proc.stdout is not None:
            for _ in range(2):
                line = proc.stdout.readline().strip()
                if line:
                    startup_lines.append(_sanitize(line))

        with tempfile.TemporaryDirectory(prefix="pato-sim-probe-") as tmpdir:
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
            initial_epoch = int(boot["stop_epoch"])

            caps_status, caps = _http_json(f"{base}/api/capabilities")
            assert caps_status == 200 and caps["evidence_class"] == "simulated"
            assert caps["capabilities"]["speech"]["mocked"] is True

            t0_status, t0 = _http_json(f"{base}/api/simulator/telemetry", token=token)
            assert t0_status == 200

            play_body = {
                "script": {
                    "schema_version": "pato.script.v1",
                    "title": "Simulator Probe Wave",
                    "steps": [
                        {"type": "gesture", "gesture": "wave", "expression": "happy", "duration_ms": 900},
                        {"type": "speak", "text": "Quack! Mock audio marker only.", "duration_ms": 600},
                        {"type": "wait", "duration_ms": 1500},
                    ],
                }
            }
            play_status, play = _http_json(f"{base}/api/performer/play", method="POST", token=token, body=play_body)
            assert play_status == 202, f"Expected 202, got {play_status}: {play}"
            mission_id = play["mission"]["mission_id"]

            time.sleep(0.55)
            _, state_mid = _http_json(f"{base}/api/state", token=token)
            _, t1 = _http_json(f"{base}/api/simulator/telemetry", token=token)
            _, recent = _http_json(f"{base}/api/events/recent", token=token)

            cancel_status, cancel = _http_json(f"{base}/api/missions/{mission_id}/cancel", method="POST", token=token)
            stop_status, stop = _http_json(f"{base}/api/stop", method="POST", token=token)
            assert cancel_status == 200 and stop_status == 200

            stale_status, stale = _http_json(
                f"{base}/api/missions/hello",
                method="POST",
                token=token,
                body={"text": "Should fail stale epoch", "expected_epoch": initial_epoch},
            )
            assert stale_status == 409 and stale.get("error") == "stale_epoch"

            delta_head_yaw = round(float(t1["joints"]["head_yaw"]) - float(t0["joints"]["head_yaw"]), 5)
            delta_neck_pitch = round(float(t1["joints"]["neck_pitch"]) - float(t0["joints"]["neck_pitch"]), 5)
            sim_dt = round(float(t1["sim_time"]) - float(t0["sim_time"]), 4)
            event_types = sorted({ev.get("type", "") for ev in recent.get("events", []) if ev.get("type")})

            return {
                "ok": True,
                "evidence_class": "simulated",
                "mock_audio": True,
                "upstream": {
                    "repo": MICRODUCK_RL_REPO,
                    "commit": MICRODUCK_RL_SHA,
                    "scene": "scene_backlash.xml",
                    "keyframe": "SIT",
                    "headless": True,
                    **pkg_versions,
                },
                "startup_log": startup_lines,
                "capabilities": {
                    "evidence_class": caps["evidence_class"],
                    "gestures": caps["capabilities"]["gestures"]["mode"],
                    "speech_supported": caps["capabilities"]["speech"]["supported"],
                    "speech_mocked": caps["capabilities"]["speech"]["mocked"],
                    "battery_mocked": caps["capabilities"]["battery_telemetry"]["mocked"],
                    "locomotion_mode": caps["capabilities"]["locomotion"]["mode"],
                },
                "telemetry_before": {
                    "sim_time": t0["sim_time"],
                    "trunk_z": round(float(t0["trunk_z"]), 5),
                    "head_yaw": t0["joints"]["head_yaw"],
                    "neck_pitch": t0["joints"]["neck_pitch"],
                    "tof": t0["tof"],
                    "slow_sensors_mocked": t0["slow_sensors"]["mocked"],
                },
                "telemetry_during": {
                    "sim_time": t1["sim_time"],
                    "sim_time_delta_s": sim_dt,
                    "trunk_z": round(float(t1["trunk_z"]), 5),
                    "head_yaw": t1["joints"]["head_yaw"],
                    "neck_pitch": t1["joints"]["neck_pitch"],
                    "head_yaw_delta_rad": delta_head_yaw,
                    "neck_pitch_delta_rad": delta_neck_pitch,
                    "tof": t1["tof"],
                },
                "mission": {
                    "mission_id": mission_id,
                    "status_mid_run": (state_mid.get("active_mission") or {}).get("status"),
                    "step_mid_run": (state_mid.get("active_mission") or {}).get("step"),
                    "events_observed": event_types,
                    "cancel_status": cancel["mission"]["status"],
                    "stop_epoch_before": initial_epoch,
                    "stop_epoch_after": stop["stop_epoch"],
                    "stop_torque_disabled": stop["adapter"]["torque_disabled"],
                    "stale_epoch_rejection_http": stale_status,
                    "stale_epoch_error": stale.get("error"),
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
    parser = argparse.ArgumentParser(description="Setup and probe upstream Microduck MuJoCo body server")
    default_cache = os.environ.get("PATO_SIM_CACHE") or str(Path.home() / ".cache" / "pato-sim")
    parser.add_argument("--cache-dir", type=Path, default=Path(default_cache))
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--skip-setup", action="store_true")
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args()

    report = run_probe(args.cache_dir, port=args.port, skip_setup=args.skip_setup)
    rendered = json.dumps(report, indent=2)
    if args.output_json:
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
