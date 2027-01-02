"""Stdlib-only Pato adapter wrapping joeynyc/microduck-mcp's MuJoCo sidecar (`duck_sim.py`).

Spawns `sim/duck_sim.py` (JSON-RPC 2.0 over stdio speaking upstream `robotd`
`duck-ipc-proto`) as an isolated child process using the venv and assets installed
by `microduck-mcp setup-sim`. Zero hard dependency on MuJoCo/ONNX in Pato itself;
unit tests may inject an in-memory `rpc_call` callable.

Honest capability separation:
- `virtual`: browser SpeechSynthesis & Web Audio cues (MuJoCo sim has no speaker).
- `simulated`: CPU MuJoCo physics locomotion (`alpha_walking.onnx`), physical skills
  (`sit`, `stand`, `getup`, `pickup`, `kick_left`, `kick_right`, `roulade`),
  `robot.head` pose control, odometry/gravity/gyro telemetry, and headless rendered
  PNG camera views (`follow`, `front`, `side`, `top`, `head`).
- `unavailable`: markerless SLAM/`mapd` navigation, battery charging/docking telemetry,
  and physical hardware control.
"""

from __future__ import annotations

import atexit
import base64
import json
import math
import os
import queue
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .adapters import TargetAdapter, _cap

# Pinned reference version from imanoliri/Pato#30 evaluation.
PINNED_SIM_VERSION = "0.1.0@2cfc39c02fb2"

# Safety caps mirroring joeynyc/microduck-mcp/src/safety.ts.
MAX_LINEAR_VELOCITY = 0.25  # m/s
MAX_YAW_RATE = 1.0  # rad/s
MIN_WALK_DURATION_S = 0.2
MAX_WALK_DURATION_S = 6.0
MIN_BATTERY_FOR_MOTION = 0.15
WALK_TICK_S = 0.2
WALK_TTL_S = 0.45

VALID_CAMERA_VIEWS = ("follow", "front", "side", "top", "head")
VALID_BEHAVIORS = (
    "sit",
    "stand",
    "getup",
    "pickup",
    "kick_left",
    "kick_right",
    "roulade",
    "quack",
    "head",
    "reset",
)

# Conservative head joint bounds (radians) matching microduck-mcp / duck_control.
_HEAD_BOUNDS: dict[str, tuple[float, float]] = {
    "neck_pitch": (-0.6, 0.8),
    "head_pitch": (-0.6, 0.8),
    "head_yaw": (-0.8, 0.8),
    "head_roll": (-0.4, 0.4),
}

# Mapping expressive gesture cues to subtle MuJoCo head poses (distinct from PWA SVG animations).
_GESTURE_HEAD_MAP: dict[str, dict[str, float]] = {
    "idle": {"neck_pitch": 0.0, "head_pitch": 0.0, "head_yaw": 0.0, "head_roll": 0.0},
    "wave": {"neck_pitch": -0.08, "head_pitch": -0.05, "head_yaw": 0.35, "head_roll": 0.16},
    "nod": {"neck_pitch": 0.12, "head_pitch": -0.25, "head_yaw": 0.0, "head_roll": 0.0},
    "flap": {"neck_pitch": -0.10, "head_pitch": -0.16, "head_yaw": 0.0, "head_roll": -0.18},
    "bow": {"neck_pitch": 0.32, "head_pitch": 0.18, "head_yaw": 0.0, "head_roll": 0.0},
    "curious_tilt": {"neck_pitch": 0.05, "head_pitch": 0.04, "head_yaw": -0.24, "head_roll": 0.24},
    "happy_hop": {"neck_pitch": -0.12, "head_pitch": -0.22, "head_yaw": 0.0, "head_roll": 0.0},
    "sleepy": {"neck_pitch": 0.24, "head_pitch": 0.28, "head_yaw": 0.0, "head_roll": 0.0},
    "celebrate": {"neck_pitch": -0.14, "head_pitch": -0.28, "head_yaw": 0.30, "head_roll": 0.08},
    "listen": {"neck_pitch": 0.02, "head_pitch": 0.0, "head_yaw": 0.20, "head_roll": 0.14},
    "stopped": {"neck_pitch": 0.0, "head_pitch": 0.0, "head_yaw": 0.0, "head_roll": 0.0},
}


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(val)))


def _clamp_head(params: dict[str, Any]) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, (lo, hi) in _HEAD_BOUNDS.items():
        if key in params and params[key] is not None:
            v = float(params[key])
            if not math.isfinite(v):
                raise ValueError(f"Non-finite head value for {key}.")
            out[key] = _clamp(v, lo, hi)
    return out


def resolve_microduck_sim_paths(
    *,
    sim_home: Path | str | None = None,
    mcp_dir: Path | str | None = None,
) -> dict[str, Path]:
    """Resolve venv Python, duck_sim.py, scene.xml, and policies directory from env + assets.json."""
    default_base = Path.home() / ".local" / "share" / "pato"
    resolved_home = Path(
        sim_home or os.environ.get("DUCK_SIM_HOME") or (default_base / "microduck-sim")
    ).expanduser()
    resolved_mcp = Path(
        mcp_dir or os.environ.get("PATO_MICRODUCK_MCP_DIR") or (default_base / "microduck-mcp")
    ).expanduser()

    python_bin = Path(
        os.environ.get("DUCK_SIM_PYTHON") or (resolved_home / ".venv" / "bin" / "python")
    )
    script_path = Path(
        os.environ.get("DUCK_SIM_SCRIPT") or (resolved_mcp / "sim" / "duck_sim.py")
    )

    scene_path = resolved_home / "assets" / "scene" / "scene.xml"
    policies_dir = resolved_home / "assets" / "policies"
    manifest_path = resolved_mcp / "sim" / "assets.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            for src in manifest.get("sources") or []:
                repo_name = str(src.get("repo") or "").split("/")[-1]
                rev = str(src.get("rev") or "")[:7]
                rel_dir = str(src.get("dir") or "")
                entry = str(src.get("entry") or "")
                base_dir = resolved_home / "assets" / f"{repo_name}@{rev}" / rel_dir
                if src.get("role") == "scene":
                    scene_path = base_dir / entry if entry else base_dir
                elif src.get("role") == "policies":
                    policies_dir = base_dir
        except (OSError, ValueError):
            pass

    if os.environ.get("DUCK_SIM_SCENE"):
        scene_path = Path(os.environ["DUCK_SIM_SCENE"])
    if os.environ.get("DUCK_SIM_POLICIES"):
        policies_dir = Path(os.environ["DUCK_SIM_POLICIES"])

    return {
        "sim_home": resolved_home,
        "mcp_dir": resolved_mcp,
        "python_bin": python_bin,
        "script_path": script_path,
        "scene_path": scene_path,
        "policies_dir": policies_dir,
    }


def _battery_fraction(health: dict[str, Any]) -> float:
    batt = health.get("battery") or {}
    pct = batt.get("percent")
    if isinstance(pct, (int, float)):
        return float(pct) / 100.0 if pct > 1.5 else float(pct)
    volts = batt.get("volts")
    if isinstance(volts, (int, float)):
        return _clamp((float(volts) - 6.6) / (8.2 - 6.6), 0.0, 1.0)
    return 1.0


def _odometry_delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, float]:
    ob = before.get("odometry") or {}
    oa = after.get("odometry") or {}
    dx = float(oa.get("x_m", 0.0)) - float(ob.get("x_m", 0.0))
    dy = float(oa.get("y_m", 0.0)) - float(ob.get("y_m", 0.0))
    dyaw = float(oa.get("yaw_rad", 0.0)) - float(ob.get("yaw_rad", 0.0))
    # Wrap yaw delta to [-pi, pi].
    dyaw = (dyaw + math.pi) % (2.0 * math.pi) - math.pi
    return {
        "dx_m": round(dx, 4),
        "dy_m": round(dy, 4),
        "delta_distance_m": round(math.hypot(dx, dy), 4),
        "delta_yaw_rad": round(dyaw, 4),
    }


class MicroduckMcpSimAdapter(TargetAdapter):
    """Pato TargetAdapter driving `joeynyc/microduck-mcp`'s headless CPU-MuJoCo sidecar."""

    target_id = "simulator"
    target_mode = "simulated"
    backend = "microduck-mcp"

    def __init__(
        self,
        *,
        sim_home: Path | str | None = None,
        mcp_dir: Path | str | None = None,
        mujoco_gl: str | None = None,
        ready_timeout_s: float = 180.0,
        call_timeout_s: float = 15.0,
        idle_timeout_s: float | None = None,
        rpc_call: Callable[[str, dict[str, Any], float], dict[str, Any]] | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        self.paths = resolve_microduck_sim_paths(sim_home=sim_home, mcp_dir=mcp_dir)
        self.mujoco_gl = (mujoco_gl or os.environ.get("PATO_MUJOCO_GL") or os.environ.get("MUJOCO_GL") or "egl").strip()
        self.ready_timeout_s = max(5.0, float(ready_timeout_s))
        self.call_timeout_s = max(1.0, float(call_timeout_s))
        if idle_timeout_s is None:
            raw_idle = os.environ.get("PATO_SIM_IDLE_TIMEOUT_S", "300").strip()
            try:
                self.idle_timeout_s = max(0.0, float(raw_idle))
            except ValueError:
                self.idle_timeout_s = 300.0
        else:
            self.idle_timeout_s = max(0.0, float(idle_timeout_s))
        self._injected_rpc = rpc_call
        self._extra_args = list(extra_args or [])

        self._proc_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self._proc: subprocess.Popen[str] | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._reaper_thread: threading.Thread | None = None
        self._reaper_stop = threading.Event()
        self._last_used_monotonic = 0.0
        self._pending: dict[int, queue.Queue[dict[str, Any]]] = {}
        self._next_id = 1
        self._ready_event = threading.Event()
        self._ready_error: str | None = None
        self._last_stderr: list[str] = []
        self._closed = False

        self._stop_count = 0
        self._active_cancel: threading.Event | None = None
        self._last_telemetry: dict[str, Any] | None = None
        self._last_action: dict[str, Any] | None = None

        if self._injected_rpc is None:
            atexit.register(self.close)
            if self.idle_timeout_s > 0:
                self._reaper_thread = threading.Thread(
                    target=self._idle_reap_loop,
                    daemon=True,
                    name="pato-duck-sim-reaper",
                )
                self._reaper_thread.start()

    # --- Process & JSON-RPC lifecycle ---

    def _spawn_env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["DUCK_SIM_SCENE"] = str(self.paths["scene_path"])
        env["DUCK_SIM_POLICIES"] = str(self.paths["policies_dir"])
        if self.mujoco_gl:
            env["MUJOCO_GL"] = self.mujoco_gl
        egl_dev = os.environ.get("PATO_MUJOCO_EGL_DEVICE_ID", "").strip()
        if egl_dev:
            env["MUJOCO_EGL_DEVICE_ID"] = egl_dev
        if env.get("PATO_LIBGL_ALWAYS_SOFTWARE") == "1":
            env["LIBGL_ALWAYS_SOFTWARE"] = "1"
        return env

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None and self._ready_event.is_set():
            return
        self._stop_proc_locked()

        py = self.paths["python_bin"]
        script = self.paths["script_path"]
        scene = self.paths["scene_path"]
        policies = self.paths["policies_dir"]
        if not py.is_file():
            raise RuntimeError(f"microduck-mcp sim python not found at {py}; run setup-sim first.")
        if not script.is_file():
            raise RuntimeError(f"microduck-mcp sidecar script not found at {script}.")
        if not scene.is_file():
            raise RuntimeError(f"microduck-mcp MuJoCo scene not found at {scene}.")
        if not policies.is_dir():
            raise RuntimeError(f"microduck-mcp ONNX policies dir not found at {policies}.")

        self._ready_event.clear()
        self._ready_error = None
        self._last_stderr = []
        self._closed = False

        cmd = [str(py), str(script), *self._extra_args]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            bufsize=1,
            env=self._spawn_env(),
        )
        self._proc = proc
        self._last_used_monotonic = time.monotonic()
        self._reader_thread = threading.Thread(target=self._read_stdout, args=(proc,), daemon=True, name="pato-duck-sim-out")
        self._stderr_thread = threading.Thread(target=self._read_stderr, args=(proc,), daemon=True, name="pato-duck-sim-err")
        self._reader_thread.start()
        self._stderr_thread.start()

        if not self._ready_event.wait(timeout=self.ready_timeout_s):
            tail = " | ".join(self._last_stderr[-5:])
            self._stop_proc_locked()
            raise RuntimeError(f"microduck-mcp sidecar did not emit sim.ready within {self.ready_timeout_s:.0f}s ({tail})")
        if self._ready_error:
            err = self._ready_error
            self._stop_proc_locked()
            raise RuntimeError(f"microduck-mcp sidecar failed to start: {err}")

    def _read_stdout(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                raw = line.strip()
                if not raw:
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if "method" in msg and "id" not in msg:
                    method = msg.get("method")
                    if method == "sim.ready":
                        self._ready_event.set()
                    elif method == "sim.error":
                        params = msg.get("params") or {}
                        self._ready_error = str(params.get("message") or "sim error")
                        self._ready_event.set()
                    continue
                rid = msg.get("id")
                if rid is not None:
                    with self._pending_lock:
                        waiter = self._pending.pop(int(rid), None)
                    if waiter is not None:
                        waiter.put(msg)
        finally:
            self._fail_pending("microduck-mcp sidecar stdout closed")
            if not self._ready_event.is_set():
                tail = " | ".join(self._last_stderr[-5:])
                self._ready_error = tail or "sidecar exited before sim.ready"
                self._ready_event.set()

    def _read_stderr(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            txt = line.strip()
            if txt:
                self._last_stderr.append(txt[:240])
                if len(self._last_stderr) > 30:
                    self._last_stderr.pop(0)

    def _fail_pending(self, reason: str) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for waiter in pending:
            waiter.put({"error": {"code": -32099, "message": reason}})

    def _stop_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except (OSError, subprocess.TimeoutExpired):
                try:
                    proc.kill()
                except OSError:
                    pass
        self._fail_pending("microduck-mcp sidecar stopped")

    def is_running(self) -> bool:
        """Return True when the MuJoCo sidecar subprocess (or injected RPC) is live."""
        if self._injected_rpc is not None:
            return True
        proc = self._proc
        return bool(proc is not None and proc.poll() is None and self._ready_event.is_set())

    def _idle_reap_loop(self) -> None:
        while not self._reaper_stop.wait(timeout=min(30.0, max(1.0, self.idle_timeout_s / 4.0))):
            if self._closed or self.idle_timeout_s <= 0:
                continue
            with self._state_lock:
                busy = self._active_cancel is not None
                idle_for = time.monotonic() - self._last_used_monotonic
            if busy or idle_for < self.idle_timeout_s:
                continue
            with self._proc_lock:
                if self._proc is not None and self._proc.poll() is None:
                    self._stop_proc_locked()

    def close(self) -> None:
        """Stop the sidecar cleanly."""
        self._closed = True
        self._reaper_stop.set()
        with self._state_lock:
            if self._active_cancel is not None:
                self._active_cancel.set()
        with self._proc_lock:
            self._stop_proc_locked()

    def warmup_async(self) -> None:
        """Start the MuJoCo sidecar in a background daemon thread so /api/health answers immediately."""
        def _warm() -> None:
            try:
                self._rpc("robot.health", timeout_s=self.ready_timeout_s)
            except Exception:
                pass
        threading.Thread(target=_warm, daemon=True, name="pato-duck-sim-warmup").start()

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout_s: float | None = None) -> dict[str, Any]:
        eff_timeout = self.call_timeout_s if timeout_s is None else float(timeout_s)
        clean_params = dict(params or {})
        with self._state_lock:
            self._last_used_monotonic = time.monotonic()
        if self._injected_rpc is not None:
            res = self._injected_rpc(method, clean_params, eff_timeout)
            return res if isinstance(res, dict) else {"result": res}

        last_exc: Exception | None = None
        for attempt in range(2):
            with self._proc_lock:
                self._start_locked()
                proc = self._proc
            if proc is None or proc.stdin is None:
                raise RuntimeError("microduck-mcp sidecar is not running.")
            waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
            with self._pending_lock:
                rid = self._next_id
                self._next_id += 1
                self._pending[rid] = waiter
            req = {"jsonrpc": "2.0", "id": rid, "method": method, "params": clean_params}
            try:
                with self._write_lock:
                    proc.stdin.write(json.dumps(req) + "\n")
                    proc.stdin.flush()
            except (OSError, ValueError) as exc:
                with self._pending_lock:
                    self._pending.pop(rid, None)
                last_exc = exc
                if attempt == 0 and not self._closed:
                    continue
                raise RuntimeError(f"Failed sending {method} to microduck-mcp sidecar: {exc}") from exc

            try:
                reply = waiter.get(timeout=eff_timeout)
            except queue.Empty as exc:
                with self._pending_lock:
                    self._pending.pop(rid, None)
                raise TimeoutError(f"microduck-mcp call {method} timed out after {eff_timeout:.1f}s") from exc

            if "error" in reply and reply["error"]:
                err = reply["error"]
                if isinstance(err, dict):
                    code = err.get("code")
                    msg = str(err.get("message") or "RPC error")
                    if code == -32099 and attempt == 0 and not self._closed:
                        last_exc = RuntimeError(msg)
                        continue
                    raise RuntimeError(msg)
                raise RuntimeError(str(err))
            result = reply.get("result")
            return result if isinstance(result, dict) else {"result": result}

        raise RuntimeError(f"microduck-mcp call {method} failed: {last_exc}")

    # --- TargetAdapter interface ---

    def describe_capabilities(self) -> dict[str, Any]:
        return {
            "target": self.target_id,
            "mode": self.target_mode,
            "backend": self.backend,
            "sim_version": PINNED_SIM_VERSION,
            "evidence_class": "simulated",
            "capabilities": {
                "locomotion": _cap(
                    True,
                    "simulated",
                    "MuJoCo CPU physics walking via Pollen alpha_walking/alpha_stand ONNX policies (microduck-mcp).",
                ),
                "physical_skills": _cap(
                    True,
                    "simulated",
                    "MuJoCo physics skills: sit, stand, getup, pickup, kick_left, kick_right, roulade.",
                ),
                "camera": _cap(
                    True,
                    "simulated",
                    "MuJoCo headless renderer: follow, front, side, top, head PNG frames.",
                ),
                "gestures": _cap(
                    True,
                    "simulated",
                    "MuJoCo robot.head pose control (distinct from animated SVG PWA gestures).",
                ),
                "expressions": _cap(
                    True,
                    "simulated",
                    "Mapped to bounded MuJoCo robot.head pose offsets; PWA shows full SVG expressions.",
                ),
                "speech": _cap(
                    True,
                    "virtual",
                    "Browser SpeechSynthesis in PWA; MuJoCo sim has no speaker output.",
                ),
                "sound_effects": _cap(
                    True,
                    "virtual",
                    "Browser Web Audio cues in PWA; MuJoCo sim has no audio output.",
                ),
                "timed_scripts": _cap(
                    True,
                    "simulated",
                    "Performer drives MuJoCo head poses; audio remains virtual.",
                ),
                "storyteller": _cap(
                    True,
                    "simulated",
                    "Storyteller chapters cue MuJoCo head poses; speech remains virtual.",
                ),
                "conversation_mic": _cap(True, "virtual", "Explicit browser mic activation (optional)."),
                "conversation_provider": _cap(
                    True,
                    "virtual",
                    "Pluggable local/external reply routing; Performer-routed reply gestures drive MuJoCo head poses while mic/speaker audio remains virtual.",
                ),
                "playground": _cap(
                    True,
                    "simulated",
                    "Playground invitation/clue flows cue MuJoCo head poses via Storyteller + Performer; speech/sound remain virtual.",
                ),
                "manual_stop": _cap(
                    True,
                    "simulated",
                    "Immediate AI-independent Stop cancels active walk loop and sends robot.stop to MuJoCo.",
                ),
                "explorer_maps": _cap(
                    True,
                    "virtual",
                    "Private maps, synthetic floorplan, A* planning (separate from MuJoCo odometry).",
                    mocked=True,
                ),
                "energy_policy": _cap(
                    True,
                    "simulated",
                    "Battery voltage reported by MuJoCo sim config (constant mock 7.9V unless overridden).",
                    mocked=True,
                ),
                "navigation": _cap(
                    False,
                    "unavailable",
                    "Velocity/odometry locomotion works in sim; markerless SLAM/mapd is not in microduck-mcp.",
                ),
                "battery_telemetry": _cap(
                    True,
                    "simulated",
                    "Simulated voltage/percent from duck_sim.py (not physical battery telemetry).",
                    mocked=True,
                ),
                "charging_telemetry": _cap(
                    False,
                    "unavailable",
                    "No charge-current or dock-contact sensor in microduck-mcp.",
                ),
                "automatic_docking": _cap(
                    False,
                    "unavailable",
                    "Docking hardware and charging telemetry are unavailable.",
                ),
                "external_visuals": _cap(False, "unavailable", "Optional external projector/screen not connected."),
            },
            "unavailable_targets": {
                "physical": "Physical Microduck hardware is not attached; sim evidence does not prove hardware readiness.",
            },
            "safety_limits": {
                "max_linear_velocity_m_s": MAX_LINEAR_VELOCITY,
                "max_yaw_rate_rad_s": MAX_YAW_RATE,
                "max_walk_duration_s": MAX_WALK_DURATION_S,
                "min_battery_for_motion": MIN_BATTERY_FOR_MOTION,
            },
        }

    def telemetry(self, *, peek: bool = False) -> dict[str, Any]:
        """Return live MuJoCo health + state telemetry.

        When ``peek=True`` and the sidecar is in standby (not spawned / idle-reaped),
        return immediately with ``sidecar_state: "standby"`` and last cached values
        so background dashboard polls never spawn an ~800 MiB MuJoCo process.
        """
        if peek and self._injected_rpc is None and not self.is_running():
            with self._state_lock:
                cached = dict(self._last_telemetry) if isinstance(self._last_telemetry, dict) else {}
            return {
                "ok": True,
                "target": self.target_id,
                "mode": self.target_mode,
                "backend": self.backend,
                "sim_version": PINNED_SIM_VERSION,
                "evidence_class": "simulated",
                "physics_available": True,
                "sidecar_state": "standby",
                "idle_timeout_s": self.idle_timeout_s,
                "odometry": cached.get("odometry") or {},
                "policy": cached.get("policy") or "",
                "robot_mode": cached.get("robot_mode") or "standby",
                "fallen": bool(cached.get("fallen", False)),
                "busy": False,
                "loop_hz": None,
                "note": "MuJoCo sidecar is in memory-saving standby; wakes on demand on physics or camera request.",
            }
        health = self._rpc("robot.health")
        state = self._rpc("robot.state")
        out = {
            "ok": True,
            "target": self.target_id,
            "mode": self.target_mode,
            "backend": self.backend,
            "sim_version": PINNED_SIM_VERSION,
            "evidence_class": "simulated",
            "physics_available": True,
            "sidecar_state": "running",
            "idle_timeout_s": self.idle_timeout_s,
            "health": health,
            "state": state,
            "odometry": state.get("odometry") or {},
            "policy": state.get("policy") or health.get("policy") or "",
            "robot_mode": state.get("mode") or health.get("mode") or "",
            "fallen": bool((state.get("safety") or {}).get("fallen", False)),
            "busy": bool((state.get("safety") or {}).get("busy", False)),
            "loop_hz": (state.get("loop") or {}).get("hz") or health.get("loop_hz"),
        }
        with self._state_lock:
            self._last_telemetry = out
        return out

    def camera(self, *, view: str = "follow", width: int = 320, height: int = 240, distance: float = 0.8) -> dict[str, Any]:
        """Render one headless PNG frame from MuJoCo (`follow|front|side|top|head`)."""
        clean_view = str(view or "follow").strip().lower()
        if clean_view not in VALID_CAMERA_VIEWS:
            raise ValueError(f"Invalid camera view '{view}'. Expected one of: {', '.join(VALID_CAMERA_VIEWS)}.")
        w = max(64, min(640, int(width)))
        h = max(48, min(480, int(height)))
        dist = _clamp(float(distance), 0.3, 3.0)
        res = self._rpc(
            "sim.camera",
            {"view": clean_view, "width": w, "height": h, "distance": dist},
            timeout_s=max(self.call_timeout_s, 180.0),
        )
        b64 = str(res.get("png_base64") or "")
        png_bytes = base64.b64decode(b64) if b64 else b""
        return {
            "png_bytes": png_bytes,
            "png_base64": b64,
            "width": int(res.get("width") or w),
            "height": int(res.get("height") or h),
            "view": str(res.get("view") or clean_view),
            "t": res.get("t"),
            "sim": True,
            "backend": self.backend,
            "evidence_class": "simulated",
        }

    def walk(
        self,
        *,
        vx: float = 0.0,
        vy: float = 0.0,
        vyaw: float = 0.0,
        duration_s: float = 1.5,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded, cancellable velocity walk in MuJoCo physics."""
        req_vx = float(vx)
        req_vy = float(vy)
        req_vyaw = float(vyaw)
        req_dur = float(duration_s)
        if not all(math.isfinite(x) for x in (req_vx, req_vy, req_vyaw, req_dur)):
            raise ValueError("Walk parameters must be finite numbers.")

        clamped_vx = _clamp(req_vx, -MAX_LINEAR_VELOCITY, MAX_LINEAR_VELOCITY)
        clamped_vy = _clamp(req_vy, -MAX_LINEAR_VELOCITY, MAX_LINEAR_VELOCITY)
        clamped_vyaw = _clamp(req_vyaw, -MAX_YAW_RATE, MAX_YAW_RATE)
        clamped_dur = _clamp(req_dur, MIN_WALK_DURATION_S, MAX_WALK_DURATION_S)
        limited_by: list[str] = []
        if clamped_vx != req_vx or clamped_vy != req_vy:
            limited_by.append("max_linear_velocity")
        if clamped_vyaw != req_vyaw:
            limited_by.append("max_yaw_rate")
        if clamped_dur != req_dur:
            limited_by.append("duration_bounds")

        health = self._rpc("robot.health")
        if _battery_fraction(health) < MIN_BATTERY_FOR_MOTION:
            raise RuntimeError(f"Motion refused: battery below {int(MIN_BATTERY_FOR_MOTION * 100)}% safety floor.")
        before = self._rpc("robot.state")
        if bool((before.get("safety") or {}).get("fallen", False)):
            raise RuntimeError("Robot is fallen (limp). Run behavior 'getup' to stand it upright before walking.")

        ev = cancel_event or threading.Event()
        with self._state_lock:
            self._active_cancel = ev
            self._last_action = {"type": "walk", "vx": clamped_vx, "vy": clamped_vy, "vyaw": clamped_vyaw, "duration_s": clamped_dur}

        cancelled = False
        ticks = 0
        deadline = time.monotonic() + clamped_dur
        try:
            while True:
                if ev.is_set():
                    cancelled = True
                    break
                remain = deadline - time.monotonic()
                if remain <= 0:
                    break
                ttl = min(WALK_TTL_S, max(0.2, remain + 0.15))
                self._rpc("robot.move", {"vx": clamped_vx, "vy": clamped_vy, "vyaw": clamped_vyaw, "ttl_s": ttl})
                ticks += 1
                if ev.wait(timeout=min(WALK_TICK_S, max(0.02, remain))):
                    cancelled = True
                    break
        finally:
            try:
                self._rpc("robot.stop", {})
            except Exception:
                pass
            with self._state_lock:
                if self._active_cancel is ev:
                    self._active_cancel = None

        after = self._rpc("robot.state")
        delta = _odometry_delta(before, after)
        return {
            "ok": True,
            "physics_executed": True,
            "evidence_class": "simulated",
            "backend": self.backend,
            "requested": {"vx": req_vx, "vy": req_vy, "vyaw": req_vyaw, "duration_s": req_dur},
            "applied": {"vx": clamped_vx, "vy": clamped_vy, "vyaw": clamped_vyaw, "duration_s": round(clamped_dur, 3)},
            "limited_by": limited_by,
            "ticks_sent": ticks,
            "cancelled": cancelled,
            "odometry_before": before.get("odometry") or {},
            "odometry_after": after.get("odometry") or {},
            **delta,
            "robot_mode": after.get("mode") or "",
            "policy": after.get("policy") or "",
            "fallen": bool((after.get("safety") or {}).get("fallen", False)),
            "state": after,
        }

    def behavior(self, action: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Execute a discrete physical skill or head/reset command in MuJoCo physics."""
        act = str(action or "").strip().lower()
        p = dict(params or {})
        if act not in VALID_BEHAVIORS:
            raise ValueError(f"Unknown behavior '{action}'. Expected one of: {', '.join(VALID_BEHAVIORS)}.")

        note = ""
        res: dict[str, Any] = {}
        with self._state_lock:
            self._last_action = {"type": "behavior", "action": act}

        if act == "sit":
            st = self._rpc("robot.state")
            if st.get("mode") == "sitting":
                note = "already sitting"
            else:
                res = self._rpc("robot.do", {"skill": "sit_toggle"})
                note = "sit"
        elif act == "stand":
            st = self._rpc("robot.state")
            if bool((st.get("safety") or {}).get("fallen", False)):
                raise RuntimeError("Robot is fallen (limp). Run behavior 'getup' to recover.")
            if st.get("mode") == "sitting":
                res = self._rpc("robot.do", {"skill": "sit_toggle"})
                note = "stand"
            else:
                note = "already standing"
        elif act == "getup":
            res = self._rpc("robot.init", {})
            note = "set upright in place in simulation"
        elif act == "pickup":
            res = self._rpc("robot.do", {"skill": "ground_pick"})
        elif act in ("kick_left", "kick_right", "roulade"):
            res = self._rpc("robot.do", {"skill": act})
        elif act == "quack":
            res = self._rpc("robot.sound", {"tag": "quack"})
            note = "No speaker in MuJoCo sim; PWA handles virtual sound."
        elif act == "head":
            head_vals = _clamp_head(p)
            if not head_vals:
                head_vals = {"neck_pitch": 0.0, "head_pitch": 0.0, "head_yaw": 0.0, "head_roll": 0.0}
            res = self._rpc("robot.head", head_vals)
        elif act == "reset":
            res = self._rpc("sim.reset", {})

        after = self._rpc("robot.state")
        return {
            "ok": True,
            "action": act,
            "physics_executed": act != "quack",
            "evidence_class": "virtual" if act == "quack" else "simulated",
            "backend": self.backend,
            "result": res,
            **({"note": note} if note else {}),
            "robot_mode": after.get("mode") or "",
            "policy": after.get("policy") or "",
            "fallen": bool((after.get("safety") or {}).get("fallen", False)),
            "odometry": after.get("odometry") or {},
            "state": after,
        }

    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Map Performer/Storyteller/Playground/Hello cues to bounded MuJoCo head poses, skills, or walks."""
        atype = str(action.get("type") or "")
        if atype == "move":
            act = str(action.get("action") or "step").strip().lower()
            cancel_ev = action.get("_cancel_event")
            if not isinstance(cancel_ev, threading.Event):
                cancel_ev = None
            try:
                if act in ("sit", "stand", "getup", "pickup", "kick_left", "kick_right", "roulade"):
                    res = self.behavior(act)
                    return {
                        "accepted": True,
                        "mode": self.target_mode,
                        "evidence_class": "simulated",
                        "backend": self.backend,
                        "action": act,
                        "physics_executed": bool(res.get("physics_executed", True)),
                        "robot_mode": res.get("robot_mode"),
                        "policy": res.get("policy"),
                    }
                preset_map = {
                    "step": (0.18, 0.0, 0.0),
                    "step_forward": (0.18, 0.0, 0.0),
                    "forward": (0.18, 0.0, 0.0),
                    "step_back": (-0.15, 0.0, 0.0),
                    "backward": (-0.15, 0.0, 0.0),
                    "turn_left": (0.0, 0.0, 0.6),
                    "turn_right": (0.0, 0.0, -0.6),
                }
                base_vx, base_vy, base_vyaw = preset_map.get(act, (0.18, 0.0, 0.0))
                vx = float(action["vx"]) if action.get("vx") is not None else base_vx
                vy = float(action["vy"]) if action.get("vy") is not None else base_vy
                vyaw = float(action["vyaw"]) if action.get("vyaw") is not None else base_vyaw
                dur_s = _clamp(float(action.get("duration_ms", 800)) / 1000.0, MIN_WALK_DURATION_S, MAX_WALK_DURATION_S)
                res = self.walk(vx=vx, vy=vy, vyaw=vyaw, duration_s=dur_s, cancel_event=cancel_ev)
                return {
                    "accepted": True,
                    "mode": self.target_mode,
                    "evidence_class": "simulated",
                    "backend": self.backend,
                    "action": act,
                    "physics_executed": True,
                    "delta_distance_m": res.get("delta_distance_m"),
                    "delta_yaw_rad": res.get("delta_yaw_rad"),
                    "cancelled": bool(res.get("cancelled", False)),
                    "robot_mode": res.get("robot_mode"),
                    "policy": res.get("policy"),
                }
            except Exception as exc:
                return {
                    "accepted": False,
                    "mode": self.target_mode,
                    "evidence_class": "simulated",
                    "backend": self.backend,
                    "action": act,
                    "error": str(exc),
                }

        gesture = str(action.get("gesture") or "")
        head_pose = _GESTURE_HEAD_MAP.get(gesture)
        if head_pose is None and atype != "head":
            return {"accepted": True, "mode": self.target_mode, "evidence_class": "virtual", "note": "No physical motion mapped for cue."}
        try:
            pose = _clamp_head(action) if atype == "head" else head_pose or _GESTURE_HEAD_MAP["idle"]
            res = self._rpc("robot.head", pose)
            return {
                "accepted": True,
                "mode": self.target_mode,
                "evidence_class": "simulated",
                "backend": self.backend,
                "head": res.get("head"),
                "gesture": gesture or "head",
            }
        except Exception as exc:  # Keep non-motion story beats alive if sim briefly busy/fallen.
            return {
                "accepted": False,
                "mode": self.target_mode,
                "evidence_class": "simulated",
                "error": str(exc),
            }

    def stop(self) -> dict[str, Any]:
        """Immediately halt any active walk loop and send robot.stop to MuJoCo."""
        with self._state_lock:
            self._stop_count += 1
            count = self._stop_count
            cancel_ev = self._active_cancel
            self._last_action = {"type": "stop"}
        if cancel_ev is not None:
            cancel_ev.set()

        stopped_upstream = False
        err: str | None = None
        try:
            if self._injected_rpc is not None or (self._proc is not None and self._proc.poll() is None):
                self._rpc("robot.stop", {}, timeout_s=2.0)
                stopped_upstream = True
        except Exception as exc:
            err = str(exc)

        payload: dict[str, Any] = {
            "stopped": True,
            "mode": self.target_mode,
            "backend": self.backend,
            "evidence_class": "simulated",
            "sim_stopped": stopped_upstream,
            "stop_count": count,
        }
        if err:
            payload["note"] = f"Simulator stop best-effort error: {err}"
        return payload
