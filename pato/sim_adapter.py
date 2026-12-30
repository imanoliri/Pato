"""Stdlib-only adapter for upstream Microduck MuJoCo physics simulator (`duck-body`)."""

from __future__ import annotations

import json
import socket
import threading
from typing import Any

from .adapters import TargetAdapter, _cap

SIM_PROTOCOL_VERSION = 1

# Mirrors `duck_ipc_proto::JOINT_NAMES` and `microduck_rl/sim/body_server.py`.
JOINT_NAMES: tuple[str, ...] = (
    "left_hip_yaw",
    "left_hip_roll",
    "left_hip_pitch",
    "left_knee",
    "left_ankle",
    "neck_pitch",
    "head_pitch",
    "head_yaw",
    "head_roll",
    "mouth",
    "right_hip_yaw",
    "right_hip_roll",
    "right_hip_pitch",
    "right_knee",
    "right_ankle",
)

# Mirrors `HOME_POSE` from upstream `microduck_rl/sim/body_server.py` (right leg mirrored).
HOME_POSE: tuple[float, ...] = (
    0.0,
    -0.0873,
    -0.4579,
    -0.0049,
    0.4530,
    0.3491,
    0.3491,
    0.0,
    0.0,
    0.0,
    0.0,
    0.0873,
    0.4579,
    0.0049,
    -0.4530,
)

# Bounded neck/head/mouth offsets (radians) applied on top of HOME_POSE for expressive gestures.
_GESTURE_OFFSETS: dict[str, dict[str, float]] = {
    "idle": {},
    "wave": {"head_yaw": 0.42, "head_roll": 0.18, "neck_pitch": -0.10, "mouth": 0.15},
    "nod": {"head_pitch": -0.32, "neck_pitch": 0.12},
    "flap": {"head_roll": -0.22, "head_pitch": -0.18, "mouth": 0.25},
    "bow": {"neck_pitch": 0.35, "head_pitch": 0.20},
    "curious_tilt": {"head_roll": 0.28, "head_yaw": -0.25},
    "happy_hop": {"head_pitch": -0.25, "mouth": 0.30},
    "sleepy": {"neck_pitch": 0.25, "head_pitch": 0.30},
    "celebrate": {"head_pitch": -0.35, "head_yaw": 0.35, "mouth": 0.35},
    "listen": {"head_yaw": 0.20, "head_roll": 0.14},
    "stopped": {},
}

_EXPRESSION_MOUTH: dict[str, float] = {
    "calm": 0.0,
    "happy": 0.22,
    "excited": 0.35,
    "curious": 0.10,
    "whisper": 0.05,
    "surprised": 0.40,
    "listening": 0.08,
    "stopped": 0.0,
}

# Joint clamp limits (radians) for head/neck/mouth offsets to stay conservative in simulation.
_JOINT_CLAMP: dict[str, tuple[float, float]] = {
    "neck_pitch": (-0.6, 0.8),
    "head_pitch": (-0.6, 0.8),
    "head_yaw": (-0.8, 0.8),
    "head_roll": (-0.4, 0.4),
    "mouth": (0.0, 0.5),
}

DEFAULT_GAIN_KP = 200
TOF_STATUS_VALID = 5
TOF_STATUS_NO_TARGET = 255


def parse_sim_endpoint(endpoint: str) -> tuple[str, int]:
    """Parse ``host:port`` into ``(host, port)`` with strict validation."""
    raw = (endpoint or "").strip()
    if ":" not in raw:
        raise ValueError(f"Invalid simulator endpoint '{endpoint}'. Expected 'host:port'.")
    host, port_str = raw.rsplit(":", 1)
    host = host.strip("[] ")
    if not host:
        raise ValueError(f"Invalid simulator endpoint '{endpoint}': missing host.")
    port = int(port_str)
    if not (1 <= port <= 65535):
        raise ValueError(f"Invalid simulator port {port}. Expected 1..65535.")
    return host, port


def summarize_tof(frame: dict[str, Any]) -> dict[str, Any]:
    """Condense raw 8x8 VL53L5CX frame (`distance_mm` + `status`) into safe telemetry stats."""
    distances_mm = frame.get("distance_mm")
    distances_m = frame.get("distances_m") or frame.get("distances")
    statuses = frame.get("status") or frame.get("statuses") or []
    if distances_mm is not None:
        raw_dists = [float(d) / 1000.0 if isinstance(d, (int, float)) else None for d in distances_mm]
    elif distances_m is not None:
        raw_dists = [float(d) if isinstance(d, (int, float)) else None for d in distances_m]
    else:
        raw_dists = []

    valid_dists: list[float] = []
    no_target = 0
    invalid = 0
    total = max(len(raw_dists), len(statuses))
    for i in range(total):
        st = statuses[i] if i < len(statuses) else None
        dist = raw_dists[i] if i < len(raw_dists) else None
        if st == TOF_STATUS_VALID and dist is not None:
            valid_dists.append(dist)
        elif st == TOF_STATUS_NO_TARGET:
            no_target += 1
        elif st is not None:
            invalid += 1
        elif dist is not None and dist > 0:
            valid_dists.append(dist)
    return {
        "zone_count": total,
        "valid_zones": len(valid_dists),
        "no_target_zones": no_target,
        "other_status_zones": invalid,
        "min_distance_m": round(min(valid_dists), 4) if valid_dists else None,
        "max_distance_m": round(max(valid_dists), 4) if valid_dists else None,
    }


def _gesture_targets(gesture: str, expression: str = "calm") -> list[float]:
    targets = list(HOME_POSE)
    offsets = dict(_GESTURE_OFFSETS.get(gesture, {}))
    if "mouth" not in offsets and expression in _EXPRESSION_MOUTH:
        offsets["mouth"] = _EXPRESSION_MOUTH[expression]
    for name, delta in offsets.items():
        idx = JOINT_NAMES.index(name)
        val = targets[idx] + float(delta)
        lo, hi = _JOINT_CLAMP.get(name, (-1.0, 1.0))
        targets[idx] = max(lo, min(hi, val))
    return targets


class MicroduckBodyClient:
    """Thread-safe TCP NDJSON client speaking upstream `duck-body` PROTOCOL=1."""

    def __init__(self, host: str, port: int, *, timeout: float = 3.0) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._lock = threading.Lock()
        self._sock: socket.socket | None = None
        self._rfile: Any = None
        self._wfile: Any = None
        self.connected_protocol: int | None = None

    def _ensure_connected_locked(self) -> None:
        if self._sock is not None:
            return
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(self.timeout)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        rfile = sock.makefile("r", encoding="utf-8", newline="\n")
        wfile = sock.makefile("w", encoding="utf-8", newline="\n")
        try:
            reply = self._exchange_locked(rfile, wfile, {"op": "hello", "protocol": SIM_PROTOCOL_VERSION})
            proto = reply.get("protocol")
            if proto != SIM_PROTOCOL_VERSION:
                raise RuntimeError(f"Protocol mismatch: expected {SIM_PROTOCOL_VERSION}, got {proto!r}")
        except Exception:
            rfile.close()
            wfile.close()
            sock.close()
            raise
        self._sock = sock
        self._rfile = rfile
        self._wfile = wfile
        self.connected_protocol = int(proto)

    @staticmethod
    def _exchange_locked(rfile: Any, wfile: Any, payload: dict[str, Any]) -> dict[str, Any]:
        wfile.write(json.dumps(payload) + "\n")
        wfile.flush()
        raw = rfile.readline()
        if not raw:
            raise ConnectionError("Simulator closed TCP connection unexpectedly.")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise RuntimeError(f"Simulator returned non-object payload: {data!r}")
        if "error" in data:
            raise RuntimeError(f"Simulator error: {data['error']}")
        return data

    def _call(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._ensure_connected_locked()
            try:
                return self._exchange_locked(self._rfile, self._wfile, payload)
            except (OSError, ConnectionError):
                self._close_locked()
                raise

    def _close_locked(self) -> None:
        for handle in (self._rfile, self._wfile, self._sock):
            if handle is not None:
                try:
                    handle.close()
                except OSError:
                    pass
        self._rfile = None
        self._wfile = None
        self._sock = None
        self.connected_protocol = None

    def connect(self) -> dict[str, Any]:
        with self._lock:
            self._ensure_connected_locked()
            return {"connected": True, "protocol": self.connected_protocol, "endpoint": f"{self.host}:{self.port}"}

    def close(self) -> None:
        with self._lock:
            self._close_locked()

    def read(self) -> dict[str, Any]:
        return self._call({"op": "read"})

    def slow_sensors(self) -> dict[str, Any]:
        return self._call({"op": "slow"})

    def tof(self) -> dict[str, Any]:
        return self._call({"op": "tof"})

    def set_torque(self, on: bool) -> dict[str, Any]:
        return self._call({"op": "torque", "on": bool(on)})

    def set_gain(self, kp: int) -> dict[str, Any]:
        return self._call({"op": "gain", "kp": int(kp)})

    def write_targets(self, targets: list[float]) -> dict[str, Any]:
        if len(targets) != len(JOINT_NAMES):
            raise ValueError(f"Expected {len(JOINT_NAMES)} joint targets, got {len(targets)}.")
        return self._call({"op": "write", "targets": [float(v) for v in targets]})


class MicroduckSimAdapter(TargetAdapter):
    """Pato adapter backed by upstream Microduck MuJoCo `duck-body` over TCP NDJSON."""

    target_id = "simulator"
    target_mode = "simulated"

    def __init__(self, host: str, port: int, *, timeout: float = 3.0) -> None:
        self.client = MicroduckBodyClient(host, port, timeout=timeout)
        self.endpoint = f"{host}:{port}"
        self._lock = threading.Lock()
        self._stop_count = 0
        self._last_command: dict[str, Any] | None = None
        self._torque_enabled = False

    def describe_capabilities(self) -> dict[str, Any]:
        return {
            "target": self.target_id,
            "mode": self.target_mode,
            "evidence_class": "simulated",
            "endpoint": self.endpoint,
            "capabilities": {
                "speech": _cap(
                    False,
                    "unavailable",
                    "Mock audio only: MuJoCo duck-body has no speaker output (see upstream microduck#215).",
                    mocked=True,
                ),
                "gestures": _cap(True, "simulated", "Head/neck/mouth joint targets sent to MuJoCo duck-body."),
                "expressions": _cap(True, "simulated", "Mapped to bounded head/mouth joint offsets in MuJoCo."),
                "sound_effects": _cap(
                    False,
                    "unavailable",
                    "Mock audio only: MuJoCo duck-body has no audio synthesis.",
                    mocked=True,
                ),
                "timed_scripts": _cap(True, "simulated", "Performer gestures/waits run on MuJoCo; audio cues are mocked."),
                "storyteller": _cap(True, "simulated", "Motion cues run in MuJoCo; speech remains mock-only."),
                "conversation_mic": _cap(False, "unavailable", "No microphone hardware in MuJoCo duck-body."),
                "conversation_provider": _cap(True, "simulated", "Pluggable text reply routing; audio output is mocked."),
                "playground": _cap(True, "simulated", "Motion/cue flows runnable; audio remains mock-only."),
                "manual_stop": _cap(True, "simulated", "AI-independent stop disables simulated torque (limp safe-stop)."),
                "explorer_maps": _cap(
                    True,
                    "simulated",
                    "Planar map navigation coupled with MuJoCo duck-body head/ToF physics (not robotd --sim walking).",
                ),
                "energy_policy": _cap(
                    True,
                    "simulated",
                    "Simulated energy/recovery policy over mocked duck-body battery voltage (7.4 V constant).",
                    mocked=True,
                ),
                "depth_tof": _cap(True, "simulated", "Raycasted 8x8 VL53L5CX depth frame from MuJoCo tof site."),
                "telemetry": _cap(True, "simulated", "Joint angles, velocities, IMU, trunk_z, and sim_time from MuJoCo."),
                "locomotion": _cap(
                    False,
                    "unavailable",
                    "Full walking requires robotd --sim with ONNX velstand policy (not just duck-body).",
                ),
                "navigation": _cap(False, "unavailable", "Requires mapd/quack-nav stack on top of robotd --sim."),
                "camera": _cap(False, "unavailable", "Head camera opt-in via --cameras not wired in lightweight probe."),
                "battery_telemetry": _cap(
                    False,
                    "simulated",
                    "duck-body reports nominal mock constants (7.4 V, 32 C), not real battery physics.",
                    mocked=True,
                ),
                "charging_telemetry": _cap(
                    False,
                    "unavailable",
                    "No charge-current or dock-contact sensor in MuJoCo duck-body.",
                    mocked=True,
                ),
                "automatic_docking": _cap(False, "unavailable", "No docking hardware or charging sensor in MuJoCo duck-body."),
                "external_visuals": _cap(False, "unavailable", "No external screen attached to simulator target."),
            },
        }

    def telemetry(self) -> dict[str, Any]:
        sensors = self.client.read()
        slow = self.client.slow_sensors()
        tof_summary = summarize_tof(self.client.tof())
        positions = sensors.get("positions") or []
        joint_map = {
            JOINT_NAMES[i]: round(float(positions[i]), 5)
            for i in range(min(len(JOINT_NAMES), len(positions)))
        }
        return {
            "target": self.target_id,
            "mode": self.target_mode,
            "evidence_class": "simulated",
            "protocol": self.client.connected_protocol,
            "sim_time": sensors.get("sim_time"),
            "trunk_z": sensors.get("trunk_z"),
            "trunk": sensors.get("trunk"),
            "imu": sensors.get("imu"),
            "joints": joint_map,
            "tof": tof_summary,
            "slow_sensors": {"mocked": True, **slow},
        }

    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        atype = str(action.get("type") or "").strip().lower()
        if atype in ("speak", "sound"):
            with self._lock:
                self._last_command = {"type": atype, "mock_audio": True}
            return {
                "accepted": True,
                "mode": self.target_mode,
                "evidence_class": "simulated",
                "mocked": True,
                "mock_audio": True,
                "note": "Mock audio only; MuJoCo duck-body has no speaker output.",
            }
        if atype == "move":
            return {
                "accepted": False,
                "mode": "unavailable",
                "error": "locomotion_requires_robotd_sim",
                "note": "Full biped locomotion requires robotd --sim running velstand.onnx.",
            }
        if atype == "nav_scan":
            yaw_raw = float(action.get("head_yaw", 0.0))
            yaw_lo, yaw_hi = _JOINT_CLAMP["head_yaw"]
            yaw = max(yaw_lo, min(yaw_hi, yaw_raw))
            targets = list(HOME_POSE)
            targets[JOINT_NAMES.index("head_yaw")] = yaw
            self.client.set_torque(True)
            self.client.set_gain(DEFAULT_GAIN_KP)
            self.client.write_targets(targets)
            sensors = self.client.read()
            tof_summary = summarize_tof(self.client.tof())
            with self._lock:
                self._torque_enabled = True
                self._last_command = {"type": "nav_scan", "head_yaw": round(yaw, 4)}
            return {
                "accepted": True,
                "mode": self.target_mode,
                "evidence_class": "simulated",
                "head_yaw": round(yaw, 4),
                "sim_time": sensors.get("sim_time"),
                "trunk_z": sensors.get("trunk_z"),
                "tof": tof_summary,
            }
        if atype in ("gesture", "expression", "head_pose"):
            gesture = str(action.get("gesture") or "idle").strip()
            expression = str(action.get("expression") or "calm").strip()
            targets = _gesture_targets(gesture, expression)
            self.client.set_torque(True)
            self.client.set_gain(DEFAULT_GAIN_KP)
            self.client.write_targets(targets)
            with self._lock:
                self._torque_enabled = True
                self._last_command = {"type": atype, "gesture": gesture, "expression": expression}
            return {
                "accepted": True,
                "mode": self.target_mode,
                "evidence_class": "simulated",
                "gesture": gesture,
                "expression": expression,
                "torque_enabled": True,
                "head_targets": {name: round(targets[JOINT_NAMES.index(name)], 4) for name in _JOINT_CLAMP},
            }
        return {"accepted": True, "mode": self.target_mode, "evidence_class": "simulated", "type": atype}

    def stop(self) -> dict[str, Any]:
        torque_disabled = False
        error: str | None = None
        try:
            self.client.set_torque(False)
            torque_disabled = True
        except Exception as exc:  # Stop must never crash even if simulator disappeared.
            error = str(exc)
        with self._lock:
            self._stop_count += 1
            self._torque_enabled = False
            self._last_command = {"type": "stop"}
            count = self._stop_count
        payload: dict[str, Any] = {
            "stopped": True,
            "mode": self.target_mode,
            "evidence_class": "simulated",
            "torque_disabled": torque_disabled,
            "stop_count": count,
        }
        if error:
            payload["note"] = f"Simulator stop best-effort error: {error}"
        return payload
