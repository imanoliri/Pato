"""Mission arbitration, monotonic stop epochs, restart reconciliation, and Hello Pato execution."""

from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from .adapters import TargetAdapter
from .events import EventBus
from .storage import PrivateStore, utc_now_iso

ACTIVE_STATES = frozenset({"running", "paused", "waiting_cue"})
TERMINAL_STATES = frozenset({"completed", "cancelled", "stopped", "failed", "timed_out", "interrupted"})
EPOCH_FILE = "state/epoch.json"
MISSIONS_FILE = "state/missions.json"
MAX_STORED_MISSIONS = 100


class ArbitrationError(RuntimeError):
    def __init__(self, status_code: int, error: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.details = details

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"error": self.error, "message": self.message}
        payload.update(self.details)
        return payload


class ArbitrationManager:
    """Single-output arbiter enforcing 409 busy conflicts, stop epochs, and zero stale replay."""

    def __init__(self, store: PrivateStore, event_bus: EventBus, adapter: TargetAdapter) -> None:
        self.store = store
        self.event_bus = event_bus
        self.adapter = adapter
        self._lock = threading.RLock()
        self._missions: dict[str, dict[str, Any]] = {}
        self._active_mission_id: str | None = None
        self._cancel_hooks: dict[str, Callable[[str], None]] = {}
        self._stop_listeners: list[Callable[[str], None]] = []
        self._workers: dict[str, threading.Thread] = {}
        self._stop_epoch = 0
        self._boot_reconcile()

    def _boot_reconcile(self) -> None:
        with self._lock:
            epoch_doc = self.store.read_json(EPOCH_FILE, default={"stop_epoch": 0})
            prev_epoch = int(epoch_doc.get("stop_epoch", 0)) if isinstance(epoch_doc, dict) else 0
            # Always advance epoch on boot so pre-restart clients cannot inject stale commands.
            self._stop_epoch = prev_epoch + 1
            self.store.write_json_atomic(
                EPOCH_FILE,
                {"stop_epoch": self._stop_epoch, "updated_at": utc_now_iso(), "reason": "service_boot"},
            )

            stored = self.store.read_json(MISSIONS_FILE, default={"missions": []})
            rows = stored.get("missions", []) if isinstance(stored, dict) else []
            interrupted_count = 0
            for rec in rows:
                if not isinstance(rec, dict) or "mission_id" not in rec:
                    continue
                if rec.get("status") in ACTIVE_STATES:
                    rec["status"] = "interrupted"
                    rec["reason"] = "service_restart_no_replay"
                    rec["ended_at"] = utc_now_iso()
                    rec["updated_at"] = rec["ended_at"]
                    interrupted_count += 1
                self._missions[rec["mission_id"]] = rec
            self._active_mission_id = None
            self._persist_missions()

        self.event_bus.publish(
            "system.ready",
            {
                "target": self.adapter.target_id,
                "mode": self.adapter.target_mode,
                "stop_epoch": self._stop_epoch,
                "interrupted_on_boot": interrupted_count,
                "stale_replay": False,
            },
            visibility="public",
            epoch=self._stop_epoch,
        )

    def _persist_epoch(self, reason: str) -> None:
        self.store.write_json_atomic(
            EPOCH_FILE,
            {"stop_epoch": self._stop_epoch, "updated_at": utc_now_iso(), "reason": reason},
        )

    def _persist_missions(self) -> None:
        ordered = sorted(self._missions.values(), key=lambda m: m.get("created_at", ""))
        if len(ordered) > MAX_STORED_MISSIONS:
            keep = ordered[-MAX_STORED_MISSIONS:]
            if self._active_mission_id and all(m["mission_id"] != self._active_mission_id for m in keep):
                active = self._missions.get(self._active_mission_id)
                if active:
                    keep.append(active)
            self._missions = {m["mission_id"]: m for m in keep}
            ordered = keep
        self.store.write_json_atomic(
            MISSIONS_FILE,
            {"schema_version": "pato.missions.v1", "missions": ordered},
        )

    @property
    def stop_epoch(self) -> int:
        with self._lock:
            return self._stop_epoch

    def current_state(self) -> dict[str, Any]:
        with self._lock:
            active = self._missions.get(self._active_mission_id) if self._active_mission_id else None
            return {
                "target": self.adapter.target_id,
                "mode": self.adapter.target_mode,
                "stop_epoch": self._stop_epoch,
                "busy": active is not None,
                "active_mission": dict(active) if active else None,
            }

    def check_epoch(self, expected_epoch: int | None) -> None:
        if expected_epoch is None:
            return
        with self._lock:
            if int(expected_epoch) != self._stop_epoch:
                raise ArbitrationError(
                    409,
                    "stale_epoch",
                    "Command rejected because stop/cancel epoch has advanced.",
                    expected_epoch=int(expected_epoch),
                    current_epoch=self._stop_epoch,
                )

    def acquire_mission(
        self,
        *,
        client_id: str,
        session_id: str | None,
        kind: str,
        title: str,
        payload: dict[str, Any] | None = None,
        expected_epoch: int | None = None,
        cancel_hook: Callable[[str], None] | None = None,
        visibility: str = "public",
    ) -> dict[str, Any]:
        with self._lock:
            self.check_epoch(expected_epoch)
            if self._active_mission_id:
                active = self._missions.get(self._active_mission_id)
                if active and active.get("status") in ACTIVE_STATES:
                    raise ArbitrationError(
                        409,
                        "busy",
                        "Another mission currently owns Pato output.",
                        active_mission_id=active["mission_id"],
                        owner_client=active["client_id"],
                        active_kind=active["kind"],
                        retryable=True,
                        stop_epoch=self._stop_epoch,
                    )
                self._active_mission_id = None

            mission_id = f"msn-{uuid.uuid4().hex[:10]}"
            now = utc_now_iso()
            mission: dict[str, Any] = {
                "mission_id": mission_id,
                "kind": kind,
                "title": title,
                "client_id": client_id,
                "session_id": session_id or f"ses-{uuid.uuid4().hex[:8]}",
                "target": self.adapter.target_id,
                "mode": self.adapter.target_mode,
                "status": "running",
                "progress": 0.0,
                "step": "started",
                "epoch": self._stop_epoch,
                "visibility": "public" if visibility == "public" else "session",
                "created_at": now,
                "updated_at": now,
                "ended_at": None,
                "reason": None,
                "result": None,
                "payload": dict(payload or {}),
            }
            self._missions[mission_id] = mission
            self._active_mission_id = mission_id
            if cancel_hook:
                self._cancel_hooks[mission_id] = cancel_hook
            self._persist_missions()
            snapshot = dict(mission)

        self.event_bus.publish(
            "mission.started",
            {
                "mission_id": snapshot["mission_id"],
                "kind": snapshot["kind"],
                "title": snapshot["title"],
                "status": snapshot["status"],
                "target": snapshot["target"],
                "mode": snapshot["mode"],
                "epoch": snapshot["epoch"],
            },
            client_id=snapshot["client_id"],
            session_id=snapshot["session_id"],
            mission_id=snapshot["mission_id"],
            visibility=snapshot["visibility"],
            epoch=snapshot["epoch"],
        )
        return snapshot

    def register_cancel_hook(self, mission_id: str, hook: Callable[[str], None]) -> None:
        with self._lock:
            self._cancel_hooks[mission_id] = hook

    def register_stop_listener(self, fn: Callable[[str], None]) -> None:
        with self._lock:
            self._stop_listeners.append(fn)

    def register_worker(self, mission_id: str, thread: threading.Thread) -> None:
        with self._lock:
            self._workers[mission_id] = thread

    def update_mission(
        self,
        mission_id: str,
        *,
        status: str | None = None,
        progress: float | None = None,
        step: str | None = None,
        reason: str | None = None,
        result: dict[str, Any] | None = None,
        event_type: str = "mission.progress",
        event_payload: dict[str, Any] | None = None,
        require_epoch: int | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            mission = self._missions.get(mission_id)
            if not mission:
                return None
            if require_epoch is not None and self._stop_epoch != require_epoch:
                return None
            if mission["status"] in TERMINAL_STATES and status != mission["status"]:
                return None
            if status is not None:
                mission["status"] = status
            if progress is not None:
                mission["progress"] = round(max(0.0, min(1.0, float(progress))), 3)
            if step is not None:
                mission["step"] = step
            if reason is not None:
                mission["reason"] = reason
            if result is not None:
                mission["result"] = dict(result)
            mission["updated_at"] = utc_now_iso()
            if mission["status"] in TERMINAL_STATES:
                mission["ended_at"] = mission["updated_at"]
                if self._active_mission_id == mission_id:
                    self._active_mission_id = None
                self._cancel_hooks.pop(mission_id, None)
                self._workers.pop(mission_id, None)
            self._persist_missions()
            snapshot = dict(mission)

        payload = {
            "mission_id": snapshot["mission_id"],
            "kind": snapshot["kind"],
            "status": snapshot["status"],
            "progress": snapshot["progress"],
            "step": snapshot["step"],
            "reason": snapshot["reason"],
            "result": snapshot["result"],
        }
        if event_payload:
            payload.update(event_payload)
        self.event_bus.publish(
            event_type,
            payload,
            client_id=snapshot["client_id"],
            session_id=snapshot["session_id"],
            mission_id=snapshot["mission_id"],
            visibility=snapshot["visibility"],
            epoch=snapshot["epoch"],
        )
        return snapshot

    def get_mission(self, mission_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        with self._lock:
            mission = self._missions.get(mission_id)
            if not mission:
                raise ArbitrationError(404, "not_found", f"Mission '{mission_id}' not found.")
            if not is_admin and mission["visibility"] != "public" and mission["client_id"] != client_id:
                raise ArbitrationError(403, "forbidden", "Mission belongs to another client session.")
            return dict(mission)

    def list_missions(self, *, client_id: str, is_admin: bool, limit: int = 25) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                dict(m)
                for m in self._missions.values()
                if is_admin or m["visibility"] == "public" or m["client_id"] == client_id
            ]
        items.sort(key=lambda m: m.get("created_at", ""), reverse=True)
        return items[: max(1, min(limit, 100))]

    def cancel_mission(self, mission_id: str, *, client_id: str, is_admin: bool, reason: str = "client_cancel") -> dict[str, Any]:
        hook: Callable[[str], None] | None = None
        with self._lock:
            mission = self._missions.get(mission_id)
            if not mission:
                raise ArbitrationError(404, "not_found", f"Mission '{mission_id}' not found.")
            if not is_admin and mission["client_id"] != client_id:
                raise ArbitrationError(403, "forbidden", "Cannot cancel another client's mission.")
            if mission["status"] in TERMINAL_STATES:
                return dict(mission)

            self._stop_epoch += 1
            self._persist_epoch(reason)
            hook = self._cancel_hooks.pop(mission_id, None)
            mission["status"] = "cancelled"
            mission["reason"] = reason
            mission["ended_at"] = utc_now_iso()
            mission["updated_at"] = mission["ended_at"]
            if self._active_mission_id == mission_id:
                self._active_mission_id = None
            self._workers.pop(mission_id, None)
            self._persist_missions()
            epoch = self._stop_epoch
            snapshot = dict(mission)

        if hook:
            try:
                hook(reason)
            except Exception:
                pass
        self.adapter.stop()
        self.event_bus.publish(
            "mission.cancelled",
            {
                "mission_id": snapshot["mission_id"],
                "status": "cancelled",
                "reason": reason,
                "stop_epoch": epoch,
            },
            client_id=snapshot["client_id"],
            session_id=snapshot["session_id"],
            mission_id=snapshot["mission_id"],
            visibility=snapshot["visibility"],
            epoch=epoch,
        )
        return snapshot

    def stop_all(self, *, actor_client_id: str, reason: str = "manual_stop") -> dict[str, Any]:
        """AI-independent immediate stop. Always succeeds and advances stop_epoch."""
        hooks: list[Callable[[str], None]] = []
        stopped_mission: dict[str, Any] | None = None
        with self._lock:
            self._stop_epoch += 1
            self._persist_epoch(reason)
            epoch = self._stop_epoch
            active_id = self._active_mission_id
            if active_id:
                mission = self._missions.get(active_id)
                if mission and mission["status"] in ACTIVE_STATES:
                    mission["status"] = "stopped"
                    mission["reason"] = reason
                    mission["ended_at"] = utc_now_iso()
                    mission["updated_at"] = mission["ended_at"]
                    stopped_mission = dict(mission)
            self._active_mission_id = None
            hooks = list(self._cancel_hooks.values())
            stop_listeners = list(self._stop_listeners)
            self._cancel_hooks.clear()
            self._workers.clear()
            self._persist_missions()

        for hook in hooks:
            try:
                hook(reason)
            except Exception:
                pass
        for listener in stop_listeners:
            try:
                listener(reason)
            except Exception:
                pass
        adapter_res = self.adapter.stop()

        if stopped_mission:
            self.event_bus.publish(
                "mission.stopped",
                {
                    "mission_id": stopped_mission["mission_id"],
                    "status": "stopped",
                    "reason": reason,
                    "actor": actor_client_id,
                    "stop_epoch": epoch,
                },
                client_id=stopped_mission["client_id"],
                session_id=stopped_mission["session_id"],
                mission_id=stopped_mission["mission_id"],
                visibility="public",
                epoch=epoch,
            )

        self.event_bus.publish(
            "system.stopped",
            {
                "actor": actor_client_id,
                "reason": reason,
                "stop_epoch": epoch,
                "stopped_mission_id": stopped_mission["mission_id"] if stopped_mission else None,
            },
            visibility="public",
            epoch=epoch,
        )
        return {
            "stopped": True,
            "stop_epoch": epoch,
            "reason": reason,
            "stopped_mission_id": stopped_mission["mission_id"] if stopped_mission else None,
            "adapter": adapter_res,
        }

    def start_hello_pato(
        self,
        *,
        client_id: str,
        session_id: str | None = None,
        text: str | None = None,
        gesture: str = "wave",
        expression: str = "happy",
        duration_ms: int = 2400,
        timeout_ms: int = 10000,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        message = (text or "Quack! Hello, I am Pato. Ready to play!").strip()[:400]
        dur_ms = max(150, min(int(duration_ms), 15000))
        to_ms = max(dur_ms + 250, min(int(timeout_ms), 30000))
        cancel_event = threading.Event()

        mission = self.acquire_mission(
            client_id=client_id,
            session_id=session_id,
            kind="hello_pato",
            title="Hello Pato",
            payload={
                "text": message,
                "gesture": gesture,
                "expression": expression,
                "duration_ms": dur_ms,
                "timeout_ms": to_ms,
            },
            expected_epoch=expected_epoch,
            cancel_hook=lambda _r: cancel_event.set(),
            visibility="public",
        )
        epoch = mission["epoch"]
        mid = mission["mission_id"]

        def _run() -> None:
            started = threading.Event()
            try:
                self.adapter.execute_action(
                    {
                        "type": "hello_pato",
                        "text": message,
                        "gesture": gesture,
                        "expression": expression,
                        "sound": "quack",
                        "duration_ms": dur_ms,
                    }
                )
                self.update_mission(
                    mid,
                    progress=0.25,
                    step="speaking",
                    require_epoch=epoch,
                    event_type="mission.progress",
                    event_payload={
                        "action": {
                            "type": "speak_and_gesture",
                            "text": message,
                            "gesture": gesture,
                            "expression": expression,
                            "sound": "quack",
                            "duration_ms": dur_ms,
                        }
                    },
                )
                elapsed_s = 0.0
                target_s = dur_ms / 1000.0
                timeout_s = to_ms / 1000.0
                tick_s = 0.05
                while elapsed_s < target_s:
                    if cancel_event.wait(tick_s):
                        return
                    elapsed_s += tick_s
                    if elapsed_s > timeout_s:
                        self.update_mission(
                            mid,
                            status="timed_out",
                            reason="timeout",
                            require_epoch=epoch,
                            event_type="mission.timed_out",
                        )
                        return
                    if not started.is_set() and elapsed_s >= target_s * 0.55:
                        started.set()
                        self.update_mission(
                            mid,
                            progress=0.7,
                            step="gesturing",
                            require_epoch=epoch,
                            event_type="mission.progress",
                            event_payload={
                                "action": {
                                    "type": "gesture",
                                    "gesture": gesture,
                                    "expression": expression,
                                }
                            },
                        )

                self.update_mission(
                    mid,
                    status="completed",
                    progress=1.0,
                    step="done",
                    result={
                        "evidence_class": self.adapter.target_mode,
                        "spoke": message,
                        "gesture": gesture,
                        "expression": expression,
                    },
                    require_epoch=epoch,
                    event_type="mission.completed",
                )
            except Exception as exc:
                self.update_mission(
                    mid,
                    status="failed",
                    reason=str(exc)[:200],
                    require_epoch=epoch,
                    event_type="mission.failed",
                )

        worker = threading.Thread(target=_run, name=f"pato-{mid}", daemon=True)
        self.register_worker(mid, worker)
        worker.start()
        return mission
