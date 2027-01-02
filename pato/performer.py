"""Performer engine: validated, versioned timed scripts executed independently of active clients."""

from __future__ import annotations

import json
import math
import threading
import time
from pathlib import Path
from typing import Any

from .adapters import TargetAdapter
from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .storage import PrivateStore, default_repo_root, utc_now_iso

SCRIPT_SCHEMA_VERSION = "pato.script.v1"
MAX_STEPS = 200
MAX_TEXT_LEN = 1000
MAX_DURATION_MS = 60000
MIN_DURATION_MS = 50

VALID_STEP_TYPES = frozenset({"speak", "gesture", "sound", "wait", "cue", "move", "visual"})
VALID_GESTURES = frozenset(
    {
        "idle",
        "wave",
        "nod",
        "flap",
        "bow",
        "curious_tilt",
        "happy_hop",
        "sleepy",
        "celebrate",
        "listen",
        "stopped",
    }
)
VALID_EXPRESSIONS = frozenset({"calm", "happy", "excited", "curious", "whisper", "surprised", "listening", "stopped"})
VALID_SOUNDS = frozenset({"quack", "chime", "sparkle", "drumroll", "gentle_bell"})


class ScriptValidationError(ArbitrationError):
    def __init__(self, status_code: int, error: str, message: str, errors: list[str] | None = None) -> None:
        super().__init__(status_code, error, message, validation_errors=errors or [])


def _is_safe_media_name(name: str) -> bool:
    clean = (name or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean.startswith("."):
        return False
    return all(ch.isalnum() or ch in ("-", "_", ".") for ch in clean)


def _clamp_voice(raw: Any, errors: list[str], idx: int) -> dict[str, Any]:
    if raw is None:
        return {"pitch": 1.08, "rate": 1.0, "lang": "en-US"}
    if not isinstance(raw, dict):
        errors.append(f"step[{idx}].voice must be an object")
        return {"pitch": 1.08, "rate": 1.0, "lang": "en-US"}
    pitch = raw.get("pitch", 1.08)
    rate = raw.get("rate", 1.0)
    lang = str(raw.get("lang", "en-US"))[:20]
    try:
        pitch_f = float(pitch)
        if not (0.5 <= pitch_f <= 2.0):
            errors.append(f"step[{idx}].voice.pitch must be between 0.5 and 2.0")
            pitch_f = 1.08
    except (TypeError, ValueError):
        errors.append(f"step[{idx}].voice.pitch must be numeric")
        pitch_f = 1.08
    try:
        rate_f = float(rate)
        if not (0.5 <= rate_f <= 2.0):
            errors.append(f"step[{idx}].voice.rate must be between 0.5 and 2.0")
            rate_f = 1.0
    except (TypeError, ValueError):
        errors.append(f"step[{idx}].voice.rate must be numeric")
        rate_f = 1.0
    return {"pitch": round(pitch_f, 2), "rate": round(rate_f, 2), "lang": lang}


def validate_script(
    script: Any,
    capabilities: dict[str, Any] | None = None,
    *,
    store: PrivateStore | None = None,
) -> dict[str, Any]:
    """Validate and normalize a ``pato.script.v1`` document before execution."""
    if not isinstance(script, dict):
        raise ScriptValidationError(400, "invalid_script", "Script must be a JSON object.")

    errors: list[str] = []
    unsupported_required: list[str] = []
    warnings: list[str] = []

    if script.get("schema_version") != SCRIPT_SCHEMA_VERSION:
        errors.append(f"schema_version must be '{SCRIPT_SCHEMA_VERSION}'")

    title = str(script.get("title") or "").strip()
    if not title or len(title) > 120:
        errors.append("title must be a non-empty string (<= 120 chars)")

    raw_steps = script.get("steps")
    if not isinstance(raw_steps, list) or not (1 <= len(raw_steps) <= MAX_STEPS):
        errors.append(f"steps must be a list with 1..{MAX_STEPS} entries")
        raw_steps = []

    cap_map = (capabilities or {}).get("capabilities", {}) if isinstance(capabilities, dict) else {}
    if isinstance(capabilities, dict) and cap_map.get("timed_scripts", {}).get("supported") is False:
        raise ScriptValidationError(
            422,
            "capability_unsupported",
            "Script execution is unavailable on the active target.",
            errors=["target does not support timed_scripts"],
        )
    can_move = bool(cap_map.get("locomotion", {}).get("supported", False))
    can_visual = bool(cap_map.get("external_visuals", {}).get("supported", False))

    normalized_steps: list[dict[str, Any]] = []
    total_ms = 0

    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            errors.append(f"step[{idx}] must be an object")
            continue
        stype = str(step.get("type") or "").strip().lower()
        if stype not in VALID_STEP_TYPES:
            errors.append(f"step[{idx}].type '{stype}' is not allowed")
            continue

        optional = bool(step.get("optional", False))
        raw_dur = step.get("duration_ms", 1200 if stype in ("speak", "gesture") else 500)
        try:
            dur_ms = int(raw_dur)
            if not (MIN_DURATION_MS <= dur_ms <= MAX_DURATION_MS):
                errors.append(f"step[{idx}].duration_ms must be between {MIN_DURATION_MS} and {MAX_DURATION_MS}")
                dur_ms = 500
        except (TypeError, ValueError):
            errors.append(f"step[{idx}].duration_ms must be an integer")
            dur_ms = 500

        norm: dict[str, Any] = {
            "index": idx,
            "type": stype,
            "duration_ms": dur_ms,
            "optional": optional,
            "skipped": False,
        }

        if stype == "speak":
            text = str(step.get("text") or "").strip()
            if not text or len(text) > MAX_TEXT_LEN:
                errors.append(f"step[{idx}].text must be non-empty (<= {MAX_TEXT_LEN} chars)")
            norm["text"] = text
            norm["voice"] = _clamp_voice(step.get("voice"), errors, idx)
            if "gesture" in step:
                g = str(step["gesture"]).strip()
                if g not in VALID_GESTURES:
                    errors.append(f"step[{idx}].gesture '{g}' is invalid")
                norm["gesture"] = g
            if "expression" in step:
                ex = str(step["expression"]).strip()
                if ex not in VALID_EXPRESSIONS:
                    errors.append(f"step[{idx}].expression '{ex}' is invalid")
                norm["expression"] = ex
            if "role" in step:
                norm["role"] = str(step["role"])[:40]
            if "sound" in step and step["sound"]:
                snd = str(step["sound"]).strip()
                if snd not in VALID_SOUNDS:
                    errors.append(f"step[{idx}].sound '{snd}' is invalid")
                norm["sound"] = snd

        elif stype == "gesture":
            g = str(step.get("gesture") or "").strip()
            if g not in VALID_GESTURES:
                errors.append(f"step[{idx}].gesture '{g}' is invalid")
            norm["gesture"] = g
            ex = str(step.get("expression") or "happy").strip()
            if ex not in VALID_EXPRESSIONS:
                errors.append(f"step[{idx}].expression '{ex}' is invalid")
            norm["expression"] = ex

        elif stype == "sound":
            snd = str(step.get("sound") or "").strip()
            media = str(step.get("media") or "").strip()
            if not snd and not media:
                errors.append(f"step[{idx}] sound requires 'sound' cue or 'media' filename")
            if snd:
                if snd not in VALID_SOUNDS:
                    errors.append(f"step[{idx}].sound '{snd}' is invalid")
                norm["sound"] = snd
            if media:
                if not _is_safe_media_name(media):
                    errors.append(f"step[{idx}].media '{media}' is unsafe")
                else:
                    norm["media"] = media
                    if store and not store.exists(f"media/{media}"):
                        warnings.append(f"step[{idx}]: missing_media '{media}' (will warn and continue)")

        elif stype == "wait":
            pass

        elif stype == "cue":
            cue_id = str(step.get("cue_id") or f"cue-{idx}").strip()
            if not cue_id or len(cue_id) > 64:
                errors.append(f"step[{idx}].cue_id invalid")
            norm["cue_id"] = cue_id
            norm["prompt"] = str(step.get("prompt") or "Ready to continue?")[:300]
            norm["timeout_ms"] = max(100, min(int(step.get("timeout_ms", 30000)), 120000))

        elif stype == "move":
            if not can_move:
                if optional:
                    norm["skipped"] = True
                    warnings.append(f"step[{idx}]: optional move skipped (locomotion unavailable)")
                else:
                    unsupported_required.append(f"step[{idx}]: move requires capability 'locomotion'")
            norm["action"] = str(step.get("action") or "step")[:40]
            for axis in ("vx", "vy", "vyaw"):
                if axis in step and step[axis] is not None:
                    raw_val = step[axis]
                    if isinstance(raw_val, bool):
                        errors.append(f"step[{idx}].{axis} must be a finite number")
                        continue
                    try:
                        val_f = float(raw_val)
                    except (TypeError, ValueError):
                        errors.append(f"step[{idx}].{axis} must be a finite number")
                        continue
                    if not math.isfinite(val_f):
                        errors.append(f"step[{idx}].{axis} must be a finite number")
                        continue
                    norm[axis] = val_f

        elif stype == "visual":
            media = str(step.get("media") or "").strip()
            if media and not _is_safe_media_name(media):
                errors.append(f"step[{idx}].media '{media}' is unsafe")
            if not can_visual:
                if optional:
                    norm["skipped"] = True
                    warnings.append(f"step[{idx}]: optional visual skipped (external_visuals unavailable)")
                else:
                    unsupported_required.append(f"step[{idx}]: visual requires capability 'external_visuals'")
            norm["media"] = media

        if not norm["skipped"]:
            total_ms += dur_ms
        normalized_steps.append(norm)

    if errors:
        raise ScriptValidationError(400, "invalid_script", "Script validation failed.", errors=errors)
    if unsupported_required:
        raise ScriptValidationError(
            422,
            "capability_unsupported",
            "Script requires capabilities unavailable on the active target.",
            errors=unsupported_required,
        )

    return {
        "schema_version": SCRIPT_SCHEMA_VERSION,
        "script_id": str(script.get("script_id") or "inline")[:80],
        "title": title,
        "description": str(script.get("description") or "")[:300],
        "steps": normalized_steps,
        "estimated_duration_ms": total_ms,
        "warnings": warnings,
    }


class _ActivePerformance:
    def __init__(self, script: dict[str, Any], mission_id: str, epoch: int) -> None:
        self.script = script
        self.mission_id = mission_id
        self.epoch = epoch
        self.cancel_event = threading.Event()
        self.resume_event = threading.Event()
        self.resume_event.set()
        self.cue_event = threading.Event()
        self.cue_value: str | None = None
        self.paused = False
        self.waiting_cue_id: str | None = None
        self.current_step_index = 0


class PerformerEngine:
    """Executes validated timed scripts with pause, resume, replay, cues, and instant stop."""

    def __init__(
        self,
        store: PrivateStore,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        adapter: TargetAdapter,
        *,
        examples_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.adapter = adapter
        self.examples_dir = (examples_dir or (default_repo_root() / "examples")).resolve()
        self._lock = threading.RLock()
        self._performances: dict[str, _ActivePerformance] = {}
        self._last_script_by_client: dict[str, dict[str, Any]] = {}

    def _load_builtins(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not self.examples_dir.is_dir():
            return out
        for path in sorted(self.examples_dir.glob("theatre_*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                sid = str(data.get("script_id") or path.stem)
                data["source"] = "builtin_synthetic"
                out[sid] = data
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def list_scripts(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for sid, doc in self._load_builtins().items():
            items.append(
                {
                    "script_id": sid,
                    "title": doc.get("title", sid),
                    "description": doc.get("description", ""),
                    "step_count": len(doc.get("steps", [])),
                    "source": "builtin_synthetic",
                }
            )
        for sid in self.store.list_json_dir("scripts"):
            doc = self.store.read_json(f"scripts/{sid}.json", default=None)
            if isinstance(doc, dict):
                items.append(
                    {
                        "script_id": sid,
                        "title": doc.get("title", sid),
                        "description": doc.get("description", ""),
                        "step_count": len(doc.get("steps", [])),
                        "source": "private_store",
                    }
                )
        return items

    def get_script(self, script_id: str) -> dict[str, Any]:
        builtins = self._load_builtins()
        if script_id in builtins:
            return builtins[script_id]
        clean = self.store.validate_id(script_id, "script_id")
        doc = self.store.read_json(f"scripts/{clean}.json", default=None)
        if not isinstance(doc, dict):
            raise ArbitrationError(404, "not_found", f"Script '{script_id}' not found.")
        doc["source"] = "private_store"
        return doc

    def save_script(self, script: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_script(script, self.adapter.describe_capabilities(), store=self.store)
        sid = self.store.validate_id(normalized["script_id"] if normalized["script_id"] != "inline" else f"scr-{int(time.time())}", "script_id")
        normalized["script_id"] = sid
        normalized["saved_at"] = utc_now_iso()
        self.store.write_json_atomic(f"scripts/{sid}.json", normalized)
        return normalized

    def preview(self, script: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_script(script, self.adapter.describe_capabilities(), store=self.store)
        return {
            "valid": True,
            "target": self.adapter.target_id,
            "mode": self.adapter.target_mode,
            "script": normalized,
            "warnings": normalized["warnings"],
            "estimated_duration_ms": normalized["estimated_duration_ms"],
        }

    def play(
        self,
        *,
        script: dict[str, Any] | None = None,
        script_id: str | None = None,
        client_id: str,
        session_id: str | None = None,
        expected_epoch: int | None = None,
        speed_scale: float = 1.0,
        visibility: str = "public",
    ) -> dict[str, Any]:
        raw = script if script is not None else self.get_script(script_id or "")
        normalized = validate_script(raw, self.adapter.describe_capabilities(), store=self.store)
        scale = max(0.05, min(float(speed_scale), 2.0))

        holder: dict[str, _ActivePerformance] = {}

        def _on_cancel(_reason: str) -> None:
            perf = holder.get("perf")
            if perf:
                perf.cancel_event.set()
                perf.resume_event.set()
                perf.cue_event.set()

        mission = self.arbitration.acquire_mission(
            client_id=client_id,
            session_id=session_id,
            kind="performance",
            title=normalized["title"],
            payload={"script_id": normalized["script_id"], "step_count": len(normalized["steps"])},
            expected_epoch=expected_epoch,
            cancel_hook=_on_cancel,
            visibility=visibility,
        )
        mid = mission["mission_id"]
        epoch = mission["epoch"]
        perf = _ActivePerformance(normalized, mid, epoch)
        holder["perf"] = perf
        with self._lock:
            self._performances[mid] = perf
            self._last_script_by_client[client_id] = normalized

        def _sleep_responsive(duration_ms: int) -> bool:
            remaining = max(0.01, (duration_ms * scale) / 1000.0)
            while remaining > 0:
                if perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                    return False
                while not perf.resume_event.is_set():
                    if perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                        return False
                    perf.resume_event.wait(0.05)
                chunk = min(remaining, 0.05)
                if perf.cancel_event.wait(chunk):
                    return False
                remaining -= chunk
            return True

        def _run() -> None:
            steps = normalized["steps"]
            total = len(steps)
            skipped = 0
            simulated_actions = 0
            virtual_actions = 0
            warnings = list(normalized["warnings"])
            try:
                for i, step in enumerate(steps):
                    if perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                        return
                    while not perf.resume_event.is_set():
                        if perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                            return
                        perf.resume_event.wait(0.05)

                    perf.current_step_index = i
                    progress = round(i / max(1, total), 3)

                    if step.get("skipped"):
                        skipped += 1
                        self.event_bus.publish(
                            "performer.step.skipped",
                            {"mission_id": mid, "step_index": i, "type": step["type"], "reason": "capability_unavailable"},
                            client_id=client_id,
                            session_id=mission["session_id"],
                            mission_id=mid,
                            visibility=visibility,
                            epoch=epoch,
                        )
                        continue

                    if step["type"] == "sound" and step.get("media"):
                        if not self.store.exists(f"media/{step['media']}"):
                            msg = f"missing_media:{step['media']}"
                            warnings.append(msg)
                            self.event_bus.publish(
                                "performer.warning",
                                {"mission_id": mid, "step_index": i, "reason": "missing_media", "media": step["media"]},
                                client_id=client_id,
                                session_id=mission["session_id"],
                                mission_id=mid,
                                visibility=visibility,
                                epoch=epoch,
                            )
                            if not step.get("sound"):
                                continue

                    if step["type"] == "cue":
                        perf.cue_event.clear()
                        perf.waiting_cue_id = step["cue_id"]
                        self.arbitration.update_mission(
                            mid,
                            status="waiting_cue",
                            progress=progress,
                            step=f"cue:{step['cue_id']}",
                            require_epoch=epoch,
                            event_type="mission.progress",
                            event_payload={"cue": {"cue_id": step["cue_id"], "prompt": step["prompt"]}},
                        )
                        wait_s = max(0.1, (step["timeout_ms"] * scale) / 1000.0)
                        deadline = time.monotonic() + wait_s
                        while not perf.cue_event.is_set():
                            if perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                                return
                            if time.monotonic() >= deadline:
                                self.arbitration.update_mission(
                                    mid,
                                    status="timed_out",
                                    reason="cue_timeout",
                                    require_epoch=epoch,
                                    event_type="mission.timed_out",
                                )
                                return
                            perf.cue_event.wait(0.05)
                        perf.waiting_cue_id = None
                        self.arbitration.update_mission(
                            mid,
                            status="running",
                            progress=progress,
                            step=f"cue_received:{step['cue_id']}",
                            require_epoch=epoch,
                        )
                        continue

                    exec_step = dict(step)
                    if step["type"] == "move":
                        exec_step["_cancel_event"] = perf.cancel_event
                    action_res = self.adapter.execute_action(exec_step)
                    if not isinstance(action_res, dict):
                        action_res = {"accepted": True, "mode": self.adapter.target_mode}
                    ev_class = str(action_res.get("evidence_class") or self.adapter.target_mode)
                    if ev_class == "simulated" and action_res.get("accepted", True):
                        simulated_actions += 1
                    else:
                        virtual_actions += 1
                    self.arbitration.update_mission(
                        mid,
                        status="running",
                        progress=progress,
                        step=f"{step['type']}:{i + 1}/{total}",
                        require_epoch=epoch,
                        event_type="mission.progress",
                        event_payload={
                            "step_index": i,
                            "step_total": total,
                            "action": step,
                            "action_result": action_res,
                        },
                    )
                    if step["type"] == "move" and action_res.get("physics_executed"):
                        if action_res.get("cancelled") or perf.cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                            return
                        continue
                    if not _sleep_responsive(step["duration_ms"]):
                        return

                self.arbitration.update_mission(
                    mid,
                    status="completed",
                    progress=1.0,
                    step="done",
                    result={
                        "evidence_class": self.adapter.target_mode,
                        "script_id": normalized["script_id"],
                        "steps_executed": total - skipped,
                        "steps_skipped": skipped,
                        "simulated_actions": simulated_actions,
                        "virtual_actions": virtual_actions,
                        "warnings": warnings,
                    },
                    require_epoch=epoch,
                    event_type="mission.completed",
                )
            except Exception as exc:
                self.arbitration.update_mission(
                    mid,
                    status="failed",
                    reason=str(exc)[:200],
                    require_epoch=epoch,
                    event_type="mission.failed",
                )
            finally:
                with self._lock:
                    self._performances.pop(mid, None)

        thread = threading.Thread(target=_run, name=f"pato-perf-{mid}", daemon=True)
        self.arbitration.register_worker(mid, thread)
        thread.start()
        return mission

    def _get_perf_for_caller(self, mission_id: str, client_id: str, is_admin: bool) -> _ActivePerformance:
        mission = self.arbitration.get_mission(mission_id, client_id=client_id, is_admin=is_admin)
        if not is_admin and mission["client_id"] != client_id:
            raise ArbitrationError(403, "forbidden", "Cannot control another client's performance.")
        with self._lock:
            perf = self._performances.get(mission_id)
        if not perf:
            raise ArbitrationError(409, "not_active", "Performance is no longer active.")
        return perf

    def pause(self, mission_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        perf = self._get_perf_for_caller(mission_id, client_id, is_admin)
        perf.paused = True
        perf.resume_event.clear()
        updated = self.arbitration.update_mission(
            mission_id,
            status="paused",
            step="paused",
            require_epoch=perf.epoch,
            event_type="mission.paused",
        )
        return updated or {"mission_id": mission_id, "status": "paused"}

    def resume(self, mission_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        perf = self._get_perf_for_caller(mission_id, client_id, is_admin)
        perf.paused = False
        perf.resume_event.set()
        updated = self.arbitration.update_mission(
            mission_id,
            status="running",
            step="resumed",
            require_epoch=perf.epoch,
            event_type="mission.resumed",
        )
        return updated or {"mission_id": mission_id, "status": "running"}

    def submit_cue(self, mission_id: str, *, client_id: str, is_admin: bool, value: str = "ok") -> dict[str, Any]:
        perf = self._get_perf_for_caller(mission_id, client_id, is_admin)
        if not perf.waiting_cue_id:
            raise ArbitrationError(409, "no_pending_cue", "Performance is not waiting for a cue.")
        perf.cue_value = str(value)[:80]
        perf.cue_event.set()
        return {"mission_id": mission_id, "cue_accepted": True, "cue_value": perf.cue_value}

    def replay(
        self,
        *,
        script_id: str | None = None,
        client_id: str,
        session_id: str | None = None,
        speed_scale: float = 1.0,
    ) -> dict[str, Any]:
        if script_id:
            return self.play(script_id=script_id, client_id=client_id, session_id=session_id, speed_scale=speed_scale)
        with self._lock:
            last = self._last_script_by_client.get(client_id)
        if not last:
            raise ArbitrationError(404, "no_previous_script", "No previous performance found to replay.")
        # Always starts fresh mission ID at current epoch; never replays paused/stale motion.
        return self.play(script=last, client_id=client_id, session_id=session_id, speed_scale=speed_scale)
