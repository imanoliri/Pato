"""Target adapters and explicit capability reporting for virtual, simulator, and physical targets."""

from __future__ import annotations

import os
import threading
from abc import ABC, abstractmethod
from typing import Any


def _cap(
    supported: bool,
    mode: str,
    note: str = "",
    *,
    mocked: bool = False,
) -> dict[str, Any]:
    return {
        "supported": supported,
        "mode": mode,  # "virtual" | "simulated" | "physical" | "unavailable"
        "mocked": mocked,
        "note": note,
    }


class TargetAdapter(ABC):
    """Shared contract for Virtual Pato, physics simulator, and physical Microduck adapters."""

    target_id: str = "unknown"
    target_mode: str = "unavailable"

    @abstractmethod
    def describe_capabilities(self) -> dict[str, Any]:
        """Return explicit capability dictionary distinguishing virtual, simulated, and physical."""

    @abstractmethod
    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        """Execute a single normalized action on the target."""

    @abstractmethod
    def stop(self) -> dict[str, Any]:
        """Immediately halt active output/motion independent of any AI client."""


class VirtualAdapter(TargetAdapter):
    """Default browser/local-service target. Claims zero simulated or physical verification."""

    target_id = "virtual"
    target_mode = "virtual"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last_action: dict[str, Any] | None = None
        self._stop_count = 0

    def describe_capabilities(self) -> dict[str, Any]:
        return {
            "target": self.target_id,
            "mode": self.target_mode,
            "evidence_class": "virtual",
            "capabilities": {
                "speech": _cap(True, "virtual", "Browser SpeechSynthesis after user activation."),
                "gestures": _cap(True, "virtual", "Animated SVG Virtual Duck gestures."),
                "expressions": _cap(True, "virtual", "Animated SVG Virtual Duck expressions."),
                "sound_effects": _cap(True, "virtual", "Synthesized Web Audio cues."),
                "timed_scripts": _cap(True, "virtual", "Performer engine timed script playback."),
                "storyteller": _cap(True, "virtual", "Branching chapters with parent cue controls."),
                "conversation_mic": _cap(True, "virtual", "Explicit browser mic activation (optional)."),
                "conversation_provider": _cap(True, "virtual", "Pluggable local/external reply routing."),
                "playground": _cap(True, "virtual", "Reusable invitation/clue/offline-action flows."),
                "manual_stop": _cap(True, "virtual", "Immediate AI-independent stop endpoint and UI button."),
                "explorer_maps": _cap(True, "virtual", "Private maps, synthetic floorplan, A* planning, and markerless relocalization."),
                "energy_policy": _cap(True, "virtual", "Synthetic battery policy, freshness gating, return-home retries, and manual recovery.", mocked=True),
                "locomotion": _cap(False, "unavailable", "Not supported on virtual target; requires simulator or hardware."),
                "navigation": _cap(False, "unavailable", "Not supported on virtual target; pending P0/P6 discovery."),
                "camera": _cap(False, "unavailable", "No camera hardware attached to virtual target."),
                "battery_telemetry": _cap(False, "unavailable", "No physical battery on virtual target."),
                "charging_telemetry": _cap(False, "unavailable", "No charge-current or dock-contact sensor on virtual target."),
                "automatic_docking": _cap(False, "unavailable", "Docking hardware and charging telemetry are not verified or available."),
                "external_visuals": _cap(False, "unavailable", "Optional external projector/screen not connected."),
            },
            "unavailable_targets": {
                "simulator": "Physics simulator adapter not yet wired (tracked in P0 discovery #4).",
                "physical": "Physical Microduck adapter not yet wired (tracked in P0 discovery #4).",
            },
        }

    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._last_action = dict(action)
        return {"accepted": True, "mode": self.target_mode, "action": dict(action)}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            self._stop_count += 1
            self._last_action = {"type": "stop"}
            count = self._stop_count
        return {"stopped": True, "mode": self.target_mode, "stop_count": count}


class _UnavailableStubAdapter(TargetAdapter):
    def __init__(self, target_id: str, reason: str) -> None:
        self.target_id = target_id
        self.target_mode = "unavailable"
        self._reason = reason

    def describe_capabilities(self) -> dict[str, Any]:
        return {
            "target": self.target_id,
            "mode": "unavailable",
            "evidence_class": self.target_id,
            "capabilities": {
                "speech": _cap(False, "unavailable", self._reason),
                "gestures": _cap(False, "unavailable", self._reason),
                "expressions": _cap(False, "unavailable", self._reason),
                "sound_effects": _cap(False, "unavailable", self._reason),
                "timed_scripts": _cap(False, "unavailable", self._reason),
                "storyteller": _cap(False, "unavailable", self._reason),
                "conversation_mic": _cap(False, "unavailable", self._reason),
                "conversation_provider": _cap(False, "unavailable", self._reason),
                "playground": _cap(False, "unavailable", self._reason),
                "manual_stop": _cap(True, "virtual", "Local stop endpoint remains active even when target is unavailable."),
                "explorer_maps": _cap(False, "unavailable", self._reason),
                "energy_policy": _cap(False, "unavailable", self._reason),
                "locomotion": _cap(False, "unavailable", self._reason),
                "navigation": _cap(False, "unavailable", self._reason),
                "camera": _cap(False, "unavailable", self._reason),
                "battery_telemetry": _cap(False, "unavailable", self._reason),
                "charging_telemetry": _cap(False, "unavailable", self._reason),
                "automatic_docking": _cap(False, "unavailable", self._reason),
                "external_visuals": _cap(False, "unavailable", self._reason),
            },
        }

    def execute_action(self, action: dict[str, Any]) -> dict[str, Any]:
        return {"accepted": False, "mode": "unavailable", "error": self._reason}

    def stop(self) -> dict[str, Any]:
        return {"stopped": True, "mode": "unavailable", "note": self._reason}


def build_adapter(
    target: str,
    *,
    sim_endpoint: str | None = None,
    sim_backend: str | None = None,
) -> TargetAdapter:
    normalized = (target or "virtual").strip().lower()
    if normalized == "virtual":
        return VirtualAdapter()
    if normalized == "simulator":
        backend = (sim_backend or os.environ.get("PATO_SIM_BACKEND", "auto")).strip().lower()
        endpoint = (sim_endpoint or os.environ.get("PATO_SIM_ENDPOINT", "")).strip()
        if backend == "microduck-mcp" or endpoint.startswith("microduck-mcp://"):
            from .microduck_mcp_adapter import MicroduckMcpSimAdapter

            return MicroduckMcpSimAdapter()
        if endpoint:
            from .sim_adapter import MicroduckSimAdapter, parse_sim_endpoint

            host, port = parse_sim_endpoint(endpoint)
            return MicroduckSimAdapter(host, port)
        return _UnavailableStubAdapter(
            "simulator",
            "Physics simulator adapter is not yet enabled; pass --sim-backend microduck-mcp or --sim-endpoint host:port.",
        )
    if normalized == "physical":
        return _UnavailableStubAdapter(
            "physical",
            "Physical Microduck adapter is not yet enabled; see P0 discovery (#4).",
        )
    raise ValueError(f"Unknown target '{target}'. Expected one of: virtual, simulator, physical.")
