"""P7 Autonomous Companion: energy policy, telemetry freshness, safe return-home retries, recovery, and docking honesty."""

from __future__ import annotations

import inspect
import json
import math
import threading
import time
import uuid
from typing import Any

from .adapters import TargetAdapter
from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .explorer import ExplorerEngine
from .storage import PrivateStore, default_repo_root, utc_now_iso

COMPANION_STATE_FILE = "state/companion.json"
EMPTY_VOLTS = 6.6
FULL_VOLTS = 8.2
DEPLETED_PCT = 2.0


def _is_finite(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, (int, float)) and math.isfinite(float(val))


def volts_to_percent(volts: float) -> float:
    """Convert NP-F550 2S pack voltage (6.6 V empty .. 8.2 V full under load) to percentage."""
    pct = ((float(volts) - EMPTY_VOLTS) / (FULL_VOLTS - EMPTY_VOLTS)) * 100.0
    return round(max(0.0, min(100.0, pct)), 1)


def percent_to_volts(percent: float) -> float:
    """Convert percentage back to nominal NP-F550 2S supply voltage."""
    clamped = max(0.0, min(100.0, float(percent)))
    return round(EMPTY_VOLTS + (clamped / 100.0) * (FULL_VOLTS - EMPTY_VOLTS), 3)


def _load_default_policy() -> dict[str, Any]:
    path = default_repo_root() / "examples" / "companion_energy_policy.json"
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "schema_version": "pato.energy_policy.v1",
        "battery_curve": {"empty_volts": EMPTY_VOLTS, "full_volts": FULL_VOLTS, "shutdown_volts": EMPTY_VOLTS},
        "low_battery_pct": 25.0,
        "critical_battery_pct": 15.0,
        "min_mission_reserve_pct": 12.0,
        "drain_pct_per_meter": 1.8,
        "drain_pct_per_minute": 1.2,
        "telemetry_freshness_ttl_s": 15.0,
        "max_return_home_retries": 2,
        "home_destination_id": "home",
        "docking": {"supported": False, "charging_telemetry_supported": False, "hardware_validated": False},
    }


class CompanionEnergyManager:
    """Tracks battery freshness, gates/interrupts unsafe missions, runs bounded return-home retries, and stays honest on docking."""

    def __init__(
        self,
        store: PrivateStore,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        adapter: TargetAdapter,
        explorer: ExplorerEngine,
    ) -> None:
        self.store = store
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.adapter = adapter
        self.explorer = explorer
        self._lock = threading.RLock()

        self._policy = _load_default_policy()
        self._last_power_state = "normal"
        self._last_battery_level = "normal"
        self._battery_volts: float = 7.88
        self._battery_percent: float = 80.0
        self._battery_source: str = "virtual_synthetic"
        self._battery_mocked: bool = True
        self._telemetry_monotonic: float = time.monotonic()
        self._telemetry_updated_at: str = utc_now_iso()
        self._forced_stale: bool = False

        self._recovery_required: bool = False
        self._recovery_reason: str | None = None
        self._safe_parked: bool = False
        self._retries_used: int = 0
        self._last_recovery_at: str | None = None
        self._recovery_history: list[dict[str, Any]] = []

        self._jobs: dict[str, dict[str, Any]] = {}
        self._active_job_cancel: threading.Event | None = None
        self._active_job_id: str | None = None

        self._init_telemetry_for_target()
        self._load_state()
        self.arbitration.register_stop_listener(self._on_global_stop)

    def _evidence_class(self) -> str:
        return self.adapter.target_mode if self.adapter.target_mode in ("virtual", "simulated", "physical") else "unavailable"

    def _init_telemetry_for_target(self) -> None:
        if self.adapter.target_id == "physical":
            self._battery_volts = 0.0
            self._battery_percent = 0.0
            self._battery_source = "physical_unavailable"
            self._battery_mocked = False
            self._forced_stale = True
            return
        if self.adapter.target_id == "simulator":
            volts = 7.4
            telemetry_fn = getattr(self.adapter, "telemetry", None)
            if callable(telemetry_fn):
                try:
                    if "peek" in inspect.signature(telemetry_fn).parameters:
                        tel = telemetry_fn(peek=True)
                    else:
                        tel = telemetry_fn()
                    slow = tel.get("slow_sensors") or {}
                    health_batt = ((tel.get("health") or {}).get("battery")) or {}
                    if _is_finite(slow.get("volts")):
                        volts = float(slow["volts"])
                    elif _is_finite(health_batt.get("volts")):
                        volts = float(health_batt["volts"])
                    elif _is_finite(health_batt.get("percent")):
                        hpct = float(health_batt["percent"])
                        volts = percent_to_volts(hpct * 100.0 if hpct <= 1.5 else hpct)
                except Exception:
                    pass
            self._battery_volts = round(volts, 3)
            self._battery_percent = volts_to_percent(volts)
            self._battery_source = "simulator_mock"
            self._battery_mocked = True
            self._forced_stale = False
            return
        self._battery_volts = percent_to_volts(80.0)
        self._battery_percent = 80.0
        self._battery_source = "virtual_synthetic"
        self._battery_mocked = True
        self._forced_stale = False

    def _load_state(self) -> None:
        with self._lock:
            saved = self.store.read_json(COMPANION_STATE_FILE, default=None)
            if isinstance(saved, dict):
                self._recovery_required = bool(saved.get("recovery_required", False))
                self._recovery_reason = saved.get("recovery_reason")
                self._safe_parked = bool(saved.get("safe_parked", False))
                self._retries_used = int(saved.get("retries_used", 0))
                self._last_recovery_at = saved.get("last_recovery_at")
                hist = saved.get("recovery_history")
                if isinstance(hist, list):
                    self._recovery_history = hist[-20:]
            self._persist_state_locked()

    def _persist_state_locked(self) -> None:
        self.store.write_json_atomic(
            COMPANION_STATE_FILE,
            {
                "schema_version": "pato.companion_state.v1",
                "recovery_required": self._recovery_required,
                "recovery_reason": self._recovery_reason,
                "safe_parked": self._safe_parked,
                "retries_used": self._retries_used,
                "last_recovery_at": self._last_recovery_at,
                "recovery_history": self._recovery_history[-20:],
                "updated_at": utc_now_iso(),
            },
        )

    def _on_global_stop(self, reason: str) -> None:
        cancel_ev: threading.Event | None = None
        job_id: str | None = None
        with self._lock:
            cancel_ev = self._active_job_cancel
            job_id = self._active_job_id
            if job_id and job_id in self._jobs and self._jobs[job_id]["status"] in ("running", "retrying"):
                self._jobs[job_id]["status"] = "stopped"
                self._jobs[job_id]["reason"] = reason
                self._jobs[job_id]["ended_at"] = utc_now_iso()
            self._active_job_cancel = None
            self._active_job_id = None
        if cancel_ev is not None:
            cancel_ev.set()

    def _freshness_locked(self) -> dict[str, Any]:
        ttl = float(self._policy.get("telemetry_freshness_ttl_s", 15.0))
        age = max(0.0, time.monotonic() - self._telemetry_monotonic)
        fresh = (not self._forced_stale) and (age <= ttl)
        return {
            "fresh": fresh,
            "age_s": round(age, 2),
            "ttl_s": ttl,
            "updated_at": self._telemetry_updated_at,
        }

    def _battery_level_locked(self) -> str:
        crit = float(self._policy.get("critical_battery_pct", 15.0))
        low = float(self._policy.get("low_battery_pct", 25.0))
        if self._battery_percent <= crit or self._battery_volts <= EMPTY_VOLTS:
            return "critical"
        if self._battery_percent <= low:
            return "low"
        return "normal"

    def _power_state_locked(self, fresh: bool) -> str:
        if self._recovery_required:
            return "recovery_needed"
        if not fresh:
            return "telemetry_stale"
        return self._battery_level_locked()

    def get_docking_status(self) -> dict[str, Any]:
        """Return explicit upstream-grounded docking investigation and hardware validation gate."""
        return {
            "evidence_class": self._evidence_class(),
            "automatic_docking_supported": False,
            "charging_telemetry_supported": False,
            "hardware_evidence_verified": False,
            "upstream_reference": {
                "repo": "pollen-robotics/microduck",
                "pinned_commit": "40f02ee9a4d21d5dd97a4194ff83a688341cf137",
                "api_version": 79,
                "battery_model": "NP-F550 2S (6.6 V = 0%, 8.2 V = 100% under load via averaged servo supply register 144)",
                "empty_shutdown": "safety.battery_empty_shutdown at 6.6 V EMA (~10 s window)",
                "fuel_gauge_present": False,
                "charge_current_ipc_present": False,
                "dock_ipc_present": False,
                "microdock_note": "Upstream docs/design/robotd-design.md mentions MicroDock only as a seated-policy example ('scoot').",
            },
            "required_supervised_evidence": [
                "Verified physical dock hardware compatibility and unobstructed approach corridor",
                "Measured electrical contact stability across repeated supervised approaches",
                "Verified charging current / rising pack voltage confirming actual energy intake",
                "Verified safe abort and thermal monitoring with zero unattended overnight charging",
            ],
            "note": "Return Home means navigating to the named destination 'home'. It never claims docking or charging.",
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            freshness = self._freshness_locked()
            power_state = self._power_state_locked(freshness["fresh"])
            return {
                "evidence_class": self._evidence_class(),
                "battery": {
                    "volts": self._battery_volts,
                    "percent": self._battery_percent,
                    "source": self._battery_source,
                    "mocked": self._battery_mocked,
                    "charging_state": "unsupported",
                },
                "freshness": freshness,
                "power_state": power_state,
                "recovery_state": {
                    "required": self._recovery_required,
                    "reason": self._recovery_reason,
                    "retries_used": self._retries_used,
                    "max_retries": int(self._policy.get("max_return_home_retries", 2)),
                    "safe_parked": self._safe_parked,
                    "last_event_at": self._last_recovery_at,
                    "history": list(self._recovery_history[-10:]),
                },
                "home_destination_id": str(self._policy.get("home_destination_id", "home")),
                "docking": {
                    "supported": False,
                    "charging_telemetry_supported": False,
                    "hardware_validated": False,
                },
                "policy": dict(self._policy),
                "stop_epoch": self.arbitration.stop_epoch,
            }

    def check_mission_feasibility(
        self,
        *,
        kind: str = "navigate",
        destination_id: str | None = None,
        distance_m: float | None = None,
        duration_s: float = 0.0,
        is_return_home: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            freshness = self._freshness_locked()
            pct = self._battery_percent
            volts = self._battery_volts
            low = float(self._policy.get("low_battery_pct", 25.0))
            crit = float(self._policy.get("critical_battery_pct", 15.0))
            reserve = float(self._policy.get("min_mission_reserve_pct", 12.0))
            drain_m = float(self._policy.get("drain_pct_per_meter", 1.8))
            drain_min = float(self._policy.get("drain_pct_per_minute", 1.2))
            recovery_req = self._recovery_required
            recovery_reason = self._recovery_reason
            home_id = str(self._policy.get("home_destination_id", "home"))

        route_info = None
        if distance_m is None and destination_id:
            try:
                route_info = self.explorer.plan_route(destination_id=destination_id)
                distance_m = float(route_info.get("distance_m") or 0.0)
            except ArbitrationError:
                route_info = {"reachable": False, "blocked_reason": "destination_missing"}
                distance_m = 0.0

        est_dist = float(distance_m or 0.0)
        est_drain = round(est_dist * drain_m + (max(0.0, float(duration_s)) / 60.0) * drain_min, 2)
        projected = round(max(0.0, pct - est_drain), 2)

        def _resp(feasible: bool, reason: str, message: str) -> dict[str, Any]:
            return {
                "feasible": feasible,
                "reason": reason,
                "message": message,
                "kind": kind,
                "is_return_home": is_return_home,
                "destination_id": destination_id or (home_id if is_return_home else None),
                "battery_percent": pct,
                "battery_volts": volts,
                "estimated_distance_m": round(est_dist, 3),
                "estimated_drain_pct": est_drain,
                "projected_percent": projected,
                "reserve_pct": reserve,
                "telemetry_fresh": freshness["fresh"],
                "mocked": self._battery_mocked,
                "physical_charging": False,
                "docking_supported": False,
            }

        if recovery_req and not is_return_home:
            return _resp(False, "recovery_required", f"Manual recovery required before new missions ({recovery_reason or 'safe_parked'}).")
        if not freshness["fresh"]:
            return _resp(False, "telemetry_stale", "Battery telemetry is stale or unavailable; refusing mission.")
        if volts <= EMPTY_VOLTS or pct <= DEPLETED_PCT:
            return _resp(False, "battery_depleted_safe_park", "Battery is at depleted shutdown floor (<=6.6 V); safe park only.")
        if route_info is not None and not route_info.get("reachable", True):
            return _resp(False, "route_unreachable", f"Route to destination is unreachable ({route_info.get('blocked_reason')}).")
        if not is_return_home:
            if pct <= crit:
                return _resp(False, "battery_critical", f"Battery critical ({pct}%); only return-home or safe park allowed.")
            if pct <= low:
                return _resp(False, "battery_low", f"Battery low ({pct}%); non-essential missions rejected.")
            if projected < reserve:
                return _resp(
                    False,
                    "insufficient_energy_margin",
                    f"Projected remaining battery ({projected}%) falls below reserve ({reserve}%).",
                )
        return _resp(True, "ok", "Mission is energy-feasible." if not is_return_home else "Return-home destination run is permitted (charging unsupported).")

    def check_live_safety(self, *, is_return_home: bool = False) -> dict[str, Any]:
        """Lightweight safety check invoked inside the Explorer navigation loop."""
        with self._lock:
            freshness = self._freshness_locked()
            pct = self._battery_percent
            volts = self._battery_volts
            crit = float(self._policy.get("critical_battery_pct", 15.0))
        if not freshness["fresh"]:
            return {"safe": False, "reason": "telemetry_stale", "battery_percent": pct, "volts": volts}
        if volts <= EMPTY_VOLTS or pct <= DEPLETED_PCT:
            return {"safe": False, "reason": "battery_depleted_safe_park", "battery_percent": pct, "volts": volts}
        if not is_return_home and pct <= crit:
            return {"safe": False, "reason": "battery_critical", "battery_percent": pct, "volts": volts}
        return {"safe": True, "reason": "ok", "battery_percent": pct, "volts": volts}

    def update_telemetry(
        self,
        *,
        volts: float | None = None,
        percent: float | None = None,
        source: str | None = None,
        mocked: bool | None = None,
        stale: bool = False,
        age_override_s: float | None = None,
    ) -> dict[str, Any]:
        if self.adapter.target_id == "physical" and mocked is not False and source != "robot_health":
            raise ArbitrationError(403, "forbidden", "Synthetic battery injection is disabled on physical targets.")
        if volts is not None and (not _is_finite(volts) or float(volts) < 0.0):
            raise ArbitrationError(400, "invalid_telemetry", "volts must be a non-negative finite number.")
        if percent is not None and (not _is_finite(percent) or float(percent) < 0.0):
            raise ArbitrationError(400, "invalid_telemetry", "percent must be a non-negative finite number.")
        if age_override_s is not None and (not _is_finite(age_override_s) or float(age_override_s) < 0.0):
            raise ArbitrationError(400, "invalid_telemetry", "age_override_s must be a non-negative finite number.")
        with self._lock:
            if volts is not None:
                self._battery_volts = round(max(0.0, min(12.0, float(volts))), 3)
                self._battery_percent = volts_to_percent(self._battery_volts)
            elif percent is not None:
                self._battery_percent = round(max(0.0, min(100.0, float(percent))), 1)
                self._battery_volts = percent_to_volts(self._battery_percent)
            if source:
                self._battery_source = str(source)[:48]
            if mocked is not None:
                self._battery_mocked = bool(mocked)
            self._forced_stale = bool(stale)
            if age_override_s is not None:
                self._telemetry_monotonic = time.monotonic() - float(age_override_s)
            else:
                self._telemetry_monotonic = time.monotonic()
            self._telemetry_updated_at = utc_now_iso()

            freshness = self._freshness_locked()
            new_state = self._power_state_locked(freshness["fresh"])
            new_level = self._battery_level_locked()
            prev_level = self._last_battery_level
            self._last_power_state = new_state
            self._last_battery_level = new_level
            status_snap = self.get_status()

        self.event_bus.publish(
            "companion.telemetry.updated",
            {"battery": status_snap["battery"], "freshness": status_snap["freshness"], "power_state": new_state},
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        if not freshness["fresh"]:
            self.event_bus.publish(
                "companion.telemetry.stale",
                {"freshness": freshness},
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )
        elif new_level == "low" and prev_level != "low":
            self.event_bus.publish(
                "companion.battery.low",
                {"battery": status_snap["battery"]},
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )
        elif new_level == "critical" and prev_level != "critical":
            self.event_bus.publish(
                "companion.battery.critical",
                {"battery": status_snap["battery"]},
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )

        # Interrupt unsafe active Explorer missions immediately on critical/depleted/stale telemetry.
        exp_state = self.explorer.get_state()
        active_mid = exp_state.get("active_nav_mission_id")
        if active_mid:
            active_is_home = exp_state.get("active_nav_dest_id") == self._policy.get("home_destination_id", "home")
            live = self.check_live_safety(is_return_home=active_is_home)
            if not live["safe"]:
                self.explorer.interrupt_active(live["reason"])
                if active_is_home and live["reason"] in ("battery_depleted_safe_park", "telemetry_stale"):
                    self._mark_recovery_needed(live["reason"])
                self.event_bus.publish(
                    "companion.mission.interrupted",
                    {"mission_id": active_mid, "reason": live["reason"], "battery": status_snap["battery"]},
                    visibility="public",
                    epoch=self.arbitration.stop_epoch,
                    mission_id=active_mid,
                )
        return status_snap

    def _mark_recovery_needed(self, reason: str, *, retries_used: int | None = None) -> None:
        with self._lock:
            self._recovery_required = True
            self._recovery_reason = reason
            self._safe_parked = True
            if retries_used is not None:
                self._retries_used = retries_used
            self._last_recovery_at = utc_now_iso()
            self._recovery_history.append({"ts": self._last_recovery_at, "event": "recovery_required", "reason": reason})
            self._persist_state_locked()
        self.event_bus.publish(
            "companion.recovery.required",
            {"reason": reason, "safe_parked": True, "retries_used": self._retries_used},
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )

    def get_return_home_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                raise ArbitrationError(404, "not_found", f"Return-home job '{job_id}' not found.")
            return dict(job)

    def start_return_home(
        self,
        *,
        client_id: str,
        destination_id: str | None = None,
        expected_epoch: int | None = None,
        max_retries: int | None = None,
        retry_delay_ms: int = 120,
        timeout_ms: int = 20000,
        step_interval_ms: int = 40,
        heartbeat_timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        """Bounded return-home coordinator separating named destination arrival from physical charging."""
        self.arbitration.check_epoch(expected_epoch)
        dest_id = str(destination_id or self._policy.get("home_destination_id", "home")).strip()
        retries_cap = max(0, min(3, int(max_retries if max_retries is not None else self._policy.get("max_return_home_retries", 2))))
        delay_s = max(0.02, min(2.0, int(retry_delay_ms) / 1000.0))

        with self._lock:
            if self._active_job_id:
                active_job = self._jobs.get(self._active_job_id)
                if active_job and active_job.get("status") in ("running", "retrying"):
                    raise ArbitrationError(
                        409,
                        "busy",
                        "A return-home job is already active.",
                        active_job_id=self._active_job_id,
                    )
            freshness = self._freshness_locked()
            volts = self._battery_volts
            pct = self._battery_percent
        if not freshness["fresh"]:
            self._mark_recovery_needed("telemetry_stale", retries_used=0)
            raise ArbitrationError(409, "telemetry_stale", "Cannot start return-home with stale battery telemetry.")
        if volts <= EMPTY_VOLTS or pct <= DEPLETED_PCT:
            self._mark_recovery_needed("battery_depleted_safe_park", retries_used=0)
            raise ArbitrationError(409, "battery_depleted_safe_park", "Battery depleted (<=6.6 V); safe park requires manual recovery.")

        exp_state = self.explorer.get_state()
        if exp_state["localization_state"] not in ("localized", "bumped") or exp_state["confidence"] < 0.55:
            self._mark_recovery_needed("localization_lost", retries_used=0)
            raise ArbitrationError(409, "localization_lost", "Localization lost; zero blind return-home motion allowed. Manual recovery required.")

        if self.arbitration.current_state().get("busy"):
            raise ArbitrationError(409, "busy", "Another mission currently owns Pato output.")

        job_id = f"rh-{uuid.uuid4().hex[:8]}"
        cancel_ev = threading.Event()
        base_epoch = self.arbitration.stop_epoch
        job: dict[str, Any] = {
            "job_id": job_id,
            "destination_id": dest_id,
            "client_id": client_id,
            "status": "running",
            "attempt": 0,
            "max_retries": retries_cap,
            "retries_used": 0,
            "last_mission_id": None,
            "reason": None,
            "arrival_verified": False,
            "physical_charging": False,
            "docking_supported": False,
            "evidence_class": self._evidence_class(),
            "created_at": utc_now_iso(),
            "ended_at": None,
        }
        with self._lock:
            self._jobs[job_id] = job
            self._active_job_cancel = cancel_ev
            self._active_job_id = job_id
            self._retries_used = 0
            self._persist_state_locked()

        self.event_bus.publish(
            "companion.return_home.started",
            {"job_id": job_id, "destination_id": dest_id, "max_retries": retries_cap, "physical_charging": False},
            visibility="public",
            epoch=base_epoch,
        )

        def _coordinate() -> None:
            try:
                for attempt in range(retries_cap + 1):
                    if cancel_ev.is_set() or self.arbitration.stop_epoch != base_epoch:
                        with self._lock:
                            job["status"] = "stopped"
                            job["reason"] = "manual_stop"
                            job["ended_at"] = utc_now_iso()
                        return

                    with self._lock:
                        job["attempt"] = attempt + 1
                        job["retries_used"] = attempt
                        job["status"] = "retrying" if attempt > 0 else "running"
                        self._retries_used = attempt
                    if attempt > 0:
                        self.event_bus.publish(
                            "companion.return_home.retry",
                            {"job_id": job_id, "attempt": attempt + 1, "max_retries": retries_cap},
                            visibility="public",
                            epoch=base_epoch,
                        )

                    done_ev = threading.Event()
                    terminal_holder: dict[str, Any] = {}

                    def _on_done(m: dict[str, Any]) -> None:
                        terminal_holder["mission"] = m
                        done_ev.set()

                    try:
                        mission = self.explorer.navigate(
                            client_id=client_id,
                            destination_id=dest_id,
                            expected_epoch=base_epoch,
                            timeout_ms=timeout_ms,
                            step_interval_ms=step_interval_ms,
                            heartbeat_timeout_ms=heartbeat_timeout_ms,
                            is_return_home=True,
                            on_terminal=_on_done,
                        )
                        with self._lock:
                            job["last_mission_id"] = mission["mission_id"]
                    except ArbitrationError as exc:
                        reason = exc.error
                        if reason in ("localization_lost", "stale_epoch", "battery_depleted_safe_park", "telemetry_stale"):
                            with self._lock:
                                job["status"] = "stopped" if reason == "stale_epoch" else "failed"
                                job["reason"] = reason
                                job["ended_at"] = utc_now_iso()
                            if reason != "stale_epoch":
                                self._mark_recovery_needed(reason, retries_used=attempt)
                                self.event_bus.publish(
                                    "companion.return_home.failed",
                                    {"job_id": job_id, "reason": reason, "retries_used": attempt},
                                    visibility="public",
                                    epoch=base_epoch,
                                )
                            return
                        if attempt >= retries_cap:
                            final_reason = "unreachable_home" if reason in ("route_unreachable", "route_blocked") else reason
                            with self._lock:
                                job["status"] = "failed"
                                job["reason"] = final_reason
                                job["ended_at"] = utc_now_iso()
                            self._mark_recovery_needed(final_reason, retries_used=attempt)
                            self.event_bus.publish(
                                "companion.return_home.failed",
                                {"job_id": job_id, "reason": final_reason, "retries_used": attempt},
                                visibility="public",
                                epoch=base_epoch,
                            )
                            return
                        if cancel_ev.wait(delay_s):
                            with self._lock:
                                job["status"] = "stopped"
                                job["reason"] = "manual_stop"
                                job["ended_at"] = utc_now_iso()
                            return
                        continue

                    while not done_ev.wait(0.05):
                        if cancel_ev.is_set() or self.arbitration.stop_epoch != base_epoch:
                            with self._lock:
                                job["status"] = "stopped"
                                job["reason"] = "manual_stop"
                                job["ended_at"] = utc_now_iso()
                            return

                    final_m = terminal_holder.get("mission") or {}
                    status = final_m.get("status")
                    m_reason = final_m.get("reason") or ""
                    if status == "completed" and (final_m.get("result") or {}).get("arrival_verified"):
                        with self._lock:
                            job["status"] = "arrived_home"
                            job["arrival_verified"] = True
                            job["reason"] = "arrived_destination_only"
                            job["ended_at"] = utc_now_iso()
                            self._recovery_required = False
                            self._recovery_reason = None
                            self._safe_parked = False
                            self._persist_state_locked()
                        self.event_bus.publish(
                            "companion.return_home.arrived",
                            {
                                "job_id": job_id,
                                "destination_id": dest_id,
                                "arrival_verified": True,
                                "physical_charging": False,
                                "docking_supported": False,
                                "retries_used": attempt,
                            },
                            visibility="public",
                            epoch=base_epoch,
                        )
                        return

                    if status in ("stopped", "cancelled") or m_reason in ("manual_stop", "client_cancel", "pwa_manual_stop", "ui_nav_cancel"):
                        with self._lock:
                            job["status"] = "stopped"
                            job["reason"] = m_reason or "manual_stop"
                            job["ended_at"] = utc_now_iso()
                        return

                    if m_reason in ("localization_lost", "client_disconnected", "battery_depleted_safe_park", "telemetry_stale"):
                        with self._lock:
                            job["status"] = "failed"
                            job["reason"] = m_reason
                            job["ended_at"] = utc_now_iso()
                        self._mark_recovery_needed(m_reason, retries_used=attempt)
                        self.event_bus.publish(
                            "companion.return_home.failed",
                            {"job_id": job_id, "reason": m_reason, "retries_used": attempt},
                            visibility="public",
                            epoch=base_epoch,
                        )
                        return

                    if attempt >= retries_cap:
                        final_reason = "unreachable_home" if m_reason in ("route_blocked", "route_unreachable") else (m_reason or "return_home_failed")
                        with self._lock:
                            job["status"] = "failed"
                            job["reason"] = final_reason
                            job["ended_at"] = utc_now_iso()
                        self._mark_recovery_needed(final_reason, retries_used=attempt)
                        self.event_bus.publish(
                            "companion.return_home.failed",
                            {"job_id": job_id, "reason": final_reason, "retries_used": attempt},
                            visibility="public",
                            epoch=base_epoch,
                        )
                        return

                    if cancel_ev.wait(delay_s):
                        with self._lock:
                            job["status"] = "stopped"
                            job["reason"] = "manual_stop"
                            job["ended_at"] = utc_now_iso()
                        return
            finally:
                with self._lock:
                    if self._active_job_id == job_id:
                        self._active_job_id = None
                        self._active_job_cancel = None

        t = threading.Thread(target=_coordinate, name=f"pato-rh-{job_id}", daemon=True)
        t.start()
        return dict(job)

    def manual_recover(
        self,
        *,
        client_id: str,
        reason: str = "operator_manual_recovery",
        relocalize_pose: dict[str, Any] | None = None,
        battery_percent: float | None = None,
        battery_volts: float | None = None,
    ) -> dict[str, Any]:
        """Clear safe-park/recovery lockout after supervised human intervention."""
        if battery_volts is not None and (not _is_finite(battery_volts) or float(battery_volts) < 0.0):
            raise ArbitrationError(400, "invalid_telemetry", "battery_volts must be a non-negative finite number.")
        if battery_percent is not None and (not _is_finite(battery_percent) or float(battery_percent) < 0.0):
            raise ArbitrationError(400, "invalid_telemetry", "battery_percent must be a non-negative finite number.")
        if battery_volts is not None or battery_percent is not None:
            self.update_telemetry(volts=battery_volts, percent=battery_percent, stale=False)
        if isinstance(relocalize_pose, dict):
            self.explorer.relocalize(
                hint_x=relocalize_pose.get("x"),
                hint_y=relocalize_pose.get("y"),
                hint_yaw=relocalize_pose.get("yaw", 0.0),
                stops=2,
            )
        with self._lock:
            self._recovery_required = False
            self._recovery_reason = None
            self._safe_parked = False
            self._retries_used = 0
            self._last_recovery_at = utc_now_iso()
            self._recovery_history.append(
                {"ts": self._last_recovery_at, "event": "manual_recovered", "actor": client_id, "reason": str(reason)[:120]}
            )
            self._persist_state_locked()
            snap = self.get_status()

        self.event_bus.publish(
            "companion.recovered",
            {"actor": client_id, "reason": str(reason)[:120], "power_state": snap["power_state"]},
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        return snap
