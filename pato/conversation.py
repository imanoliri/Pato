"""Session-scoped conversation routing with explicit mic activation & zero passive retention."""

from __future__ import annotations

import re
import threading
import time
import uuid
from typing import Any

from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .performer import PerformerEngine, SCRIPT_SCHEMA_VERSION, VALID_EXPRESSIONS, VALID_GESTURES, VALID_SOUNDS
from .providers import ConversationProvider, DeterministicLocalProvider, ProviderError, default_providers
from .storage import utc_now_iso

_VALID_PERMISSION_STATES = ("unknown", "granted", "denied", "unavailable")
_TOKEN_RE = re.compile(r"[a-z0-9]+")


def _norm_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _looks_like_feedback_echo(utterance: str, reply_text: str) -> bool:
    """Detect acoustic feedback where the duck's mic hears its own recent spoken reply."""
    u_tokens = _norm_tokens(utterance)
    r_tokens = _norm_tokens(reply_text)
    if not u_tokens or not r_tokens:
        return False
    u_norm = " ".join(u_tokens)
    r_norm = " ".join(r_tokens)
    if u_norm in r_norm:
        return True
    overlap = sum(1 for t in u_tokens if t in set(r_tokens))
    return (overlap / len(u_tokens)) >= 0.6


class ConversationManager:
    """Routes explicit voice/text utterances through pluggable providers and Performer."""

    def __init__(
        self,
        performer: PerformerEngine,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        *,
        providers: dict[str, ConversationProvider] | None = None,
    ) -> None:
        self.performer = performer
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.providers = dict(providers) if providers is not None else default_providers()
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self.arbitration.register_stop_listener(self._on_global_stop)

    def _on_global_stop(self, reason: str) -> None:
        snapshots: list[tuple[str, str, dict[str, Any]]] = []
        epoch = self.arbitration.stop_epoch
        with self._lock:
            for s in self._sessions.values():
                if s["closed"]:
                    continue
                s["listening"] = False
                s["active_turn_id"] = None
                s["active_turn_started_mono"] = None
                s["active_turn_stt_ms"] = 0
                s["active_turn_text"] = ""
                s["active_mission_id"] = None
                s["speaking"] = False
                snapshots.append((s["owner_client_id"], s["session_id"], self._public(s)))
        for owner_client_id, session_id, snap in snapshots:
            self.event_bus.publish(
                "conversation.mic.state",
                {**snap, "stop_reason": reason},
                client_id=owner_client_id,
                session_id=session_id,
                visibility="session",
                epoch=epoch,
            )

    def list_providers(self) -> list[dict[str, Any]]:
        return [p.describe() for p in self.providers.values()]

    def create_session(
        self,
        *,
        client_id: str,
        provider_id: str = "deterministic_local",
        on_provider_error: str = "quiet_exit",
        speed_scale: float = 1.0,
        channel: str = "default",
        provider_timeout_ms: int = 8000,
    ) -> dict[str, Any]:
        if provider_id not in self.providers:
            raise ArbitrationError(400, "unknown_provider", f"Unknown provider '{provider_id}'.")
        policy = "local_fallback" if on_provider_error == "local_fallback" else "quiet_exit"
        clean_channel = (channel or "default").strip()[:48] or "default"
        timeout_ms = max(200, min(int(provider_timeout_ms), 30000))
        session_id = f"cnv-{uuid.uuid4().hex[:8]}"
        session: dict[str, Any] = {
            "session_id": session_id,
            "owner_client_id": client_id,
            "provider_id": provider_id,
            "on_provider_error": policy,
            "channel": clean_channel,
            "provider_timeout_ms": timeout_ms,
            "listening": False,
            "muted": False,
            "closed": False,
            "disconnected": False,
            "permission_state": "unknown",
            "speaking": False,
            "active_mission_id": None,
            "active_turn_id": None,
            "active_turn_started_mono": None,
            "active_turn_stt_ms": 0,
            "active_turn_text": "",
            "last_reply_text": "",
            "last_reply_ts_mono": 0.0,
            "epoch": self.arbitration.stop_epoch,
            "speed_scale": max(0.05, min(float(speed_scale), 2.0)),
            "persist_transcripts": False,  # Zero passive recording or default retention
            "last_latency_ms": None,
            "latency_samples": [],
            "created_at": utc_now_iso(),
        }
        with self._lock:
            self._sessions[session_id] = session
        self.event_bus.publish(
            "conversation.session.started",
            self._public(session),
            client_id=client_id,
            session_id=session_id,
            visibility="session",
            epoch=session["epoch"],
        )
        return self._public(session)

    def _is_active_session_mission(self, s: dict[str, Any]) -> bool:
        mid = s.get("active_mission_id")
        if not mid:
            return False
        active = self.arbitration.current_state().get("active_mission")
        return bool(active and active.get("mission_id") == mid)

    def _latency_stats(self, s: dict[str, Any]) -> dict[str, Any]:
        samples = s["latency_samples"]
        if not samples:
            return {"turns": 0, "last_ms": None, "avg_total_ms": None, "max_total_ms": None}
        totals = [int(item["total_turn_ms"]) for item in samples]
        return {
            "turns": len(samples),
            "last_ms": samples[-1],
            "avg_total_ms": int(round(sum(totals) / len(totals))),
            "max_total_ms": max(totals),
        }

    def _public(self, s: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": s["session_id"],
            "provider_id": s["provider_id"],
            "on_provider_error": s["on_provider_error"],
            "channel": s["channel"],
            "provider_timeout_ms": s["provider_timeout_ms"],
            "listening": s["listening"],
            "muted": s["muted"],
            "closed": s["closed"],
            "disconnected": s["disconnected"],
            "permission_state": s["permission_state"],
            "speaking": self._is_active_session_mission(s),
            "active_turn_id": s["active_turn_id"],
            "active_mission_id": s["active_mission_id"],
            "epoch": s["epoch"],
            "persist_transcripts": False,
            "last_latency_ms": s["last_latency_ms"],
            "latency_stats": self._latency_stats(s),
        }

    def _get_owned(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(session_id)
        if not s:
            raise ArbitrationError(404, "not_found", f"Conversation session '{session_id}' not found.")
        if not is_admin and s["owner_client_id"] != client_id:
            raise ArbitrationError(403, "forbidden", "Conversation session belongs to another client.")
        return s

    def get_session(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            return self._public(s)

    def set_mic(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        listening: bool | None = None,
        muted: bool | None = None,
        permission_state: str | None = None,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["closed"]:
                raise ArbitrationError(409, "session_closed", "Conversation session is closed.")
            if permission_state is not None:
                norm_perm = str(permission_state).strip().lower()
                if norm_perm in _VALID_PERMISSION_STATES:
                    s["permission_state"] = norm_perm
                    if norm_perm in ("denied", "unavailable"):
                        s["listening"] = False
            if muted is not None:
                s["muted"] = bool(muted)
                if s["muted"]:
                    s["listening"] = False
            if listening is not None:
                if s["muted"] or s["permission_state"] in ("denied", "unavailable"):
                    s["listening"] = False
                else:
                    s["listening"] = bool(listening)
                    if s["listening"]:
                        s["disconnected"] = False
            snap = self._public(s)
        self.event_bus.publish(
            "conversation.mic.state",
            snap,
            client_id=s["owner_client_id"],
            session_id=session_id,
            visibility="session",
            epoch=self.arbitration.stop_epoch,
        )
        return snap

    def _speak_reply_via_performer(
        self,
        s: dict[str, Any],
        turn_id: str,
        reply: dict[str, Any],
        latency_ms: dict[str, int],
    ) -> dict[str, Any]:
        gesture = str(reply.get("gesture") or "nod")
        if gesture not in VALID_GESTURES:
            gesture = "nod"
        expression = str(reply.get("expression") or "happy")
        if expression not in VALID_EXPRESSIONS:
            expression = "happy"
        sound = str(reply.get("sound") or "").strip()
        if sound and sound not in VALID_SOUNDS:
            sound = ""
        text = str(reply.get("text") or "").strip()[:500]
        voice = reply.get("voice") if isinstance(reply.get("voice"), dict) else {"pitch": 1.18, "rate": 1.0, "lang": "en-US"}

        step: dict[str, Any] = {
            "type": "speak",
            "role": "pato",
            "text": text,
            "gesture": gesture,
            "expression": expression,
            "voice": voice,
            "duration_ms": 1800,
        }
        if sound:
            step["sound"] = sound

        script = {
            "schema_version": SCRIPT_SCHEMA_VERSION,
            "script_id": f"conv_{turn_id}",
            "title": "Conversation Reply",
            "steps": [step],
        }
        mission = self.performer.play(
            script=script,
            client_id=s["owner_client_id"],
            session_id=s["session_id"],
            expected_epoch=s["epoch"],
            speed_scale=s["speed_scale"],
            visibility="session",
        )
        with self._lock:
            s["last_latency_ms"] = latency_ms
            s["latency_samples"].append(dict(latency_ms))
            if len(s["latency_samples"]) > 20:
                s["latency_samples"] = s["latency_samples"][-20:]
            s["active_mission_id"] = mission["mission_id"]
            s["speaking"] = True
            s["last_reply_text"] = text
            s["last_reply_ts_mono"] = time.monotonic()
            channel = s["channel"]
        self.event_bus.publish(
            "conversation.reply",
            {
                "session_id": s["session_id"],
                "turn_id": turn_id,
                "channel": channel,
                "text": text,
                "gesture": gesture,
                "expression": expression,
                "sound": sound or None,
                "latency_ms": latency_ms,
                "mission_id": mission["mission_id"],
            },
            client_id=s["owner_client_id"],
            session_id=s["session_id"],
            mission_id=mission["mission_id"],
            visibility="session",
            epoch=mission["epoch"],
        )
        return {
            "status": "replied",
            "turn_id": turn_id,
            "channel": channel,
            "reply": reply,
            "latency_ms": latency_ms,
            "mission": mission,
        }

    def submit_utterance(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        text: str,
        stt_ms: int = 0,
        explicit_text_turn: bool = False,
        source: str = "voice",
        interrupt: bool = True,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        t_start = time.monotonic()
        clean_source = (source or "voice").strip().lower()
        cancelled_mid: str | None = None
        with self._lock:
            if s["closed"]:
                raise ArbitrationError(409, "session_closed", "Conversation session is closed.")
            if s["muted"]:
                raise ArbitrationError(409, "mic_muted", "Microphone is muted; unmute before sending input.")
            if not s["listening"] and not explicit_text_turn:
                raise ArbitrationError(409, "mic_inactive", "Activate microphone explicitly before sending voice input.")
            clean = (text or "").strip()
            if not clean:
                return {"status": "ignored_silence", "session_id": session_id}

            mission_active = self._is_active_session_mission(s)
            recently_spoke = (time.monotonic() - s["last_reply_ts_mono"]) <= 0.6
            if (
                not explicit_text_turn
                and clean_source == "voice"
                and (mission_active or recently_spoke)
                and _looks_like_feedback_echo(clean, s["last_reply_text"])
            ):
                echo_epoch = s["epoch"]
                owner_cid = s["owner_client_id"]
                echo_channel = s["channel"]
                suppress = True
            else:
                suppress = False
                echo_epoch = s["epoch"]
                owner_cid = s["owner_client_id"]
                echo_channel = s["channel"]
                if mission_active and interrupt:
                    cancelled_mid = s["active_mission_id"]
                    s["active_mission_id"] = None
                    s["speaking"] = False

        if suppress:
            self.event_bus.publish(
                "conversation.feedback_ignored",
                {
                    "session_id": session_id,
                    "channel": echo_channel,
                    "reason": "self_output_echo",
                },
                client_id=owner_cid,
                session_id=session_id,
                visibility="session",
                epoch=echo_epoch,
            )
            return {
                "status": "ignored_feedback",
                "session_id": session_id,
                "reason": "self_output_echo",
            }

        if cancelled_mid:
            try:
                self.arbitration.cancel_mission(
                    cancelled_mid,
                    client_id=owner_cid,
                    is_admin=True,
                    reason="user_interruption",
                )
            except ArbitrationError:
                pass
            self.event_bus.publish(
                "conversation.interrupted",
                {
                    "session_id": session_id,
                    "channel": echo_channel,
                    "cancelled_mission_id": cancelled_mid,
                    "reason": "user_interruption",
                },
                client_id=owner_cid,
                session_id=session_id,
                visibility="session",
                epoch=self.arbitration.stop_epoch,
            )

        with self._lock:
            # Refresh current epoch on a brand new explicit user turn
            s["epoch"] = self.arbitration.stop_epoch
            turn_id = f"trn-{uuid.uuid4().hex[:8]}"
            s["active_turn_id"] = turn_id
            s["active_turn_started_mono"] = t_start
            s["active_turn_stt_ms"] = max(0, int(stt_ms))
            s["active_turn_text"] = clean[:500]
            s["disconnected"] = False
            epoch = s["epoch"]
            provider_id = s["provider_id"]
            error_policy = s["on_provider_error"]
            channel = s["channel"]

        provider = self.providers[provider_id]
        if provider_id == "external_agent":
            self.event_bus.publish(
                "conversation.utterance",
                {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "channel": channel,
                    "text": clean[:500],
                    "stt_ms": max(0, int(stt_ms)),
                    "epoch": epoch,
                },
                client_id=s["owner_client_id"],
                session_id=session_id,
                visibility="session",
                epoch=epoch,
            )
            return {
                "status": "awaiting_external_reply",
                "session_id": session_id,
                "turn_id": turn_id,
                "channel": channel,
                "epoch": epoch,
            }

        t_prov = time.monotonic()
        try:
            reply = provider.generate_reply(session_id=session_id, turn_id=turn_id, text=clean, context={"channel": channel})
        except ProviderError as exc:
            if error_policy == "local_fallback":
                fallback = DeterministicLocalProvider()
                reply = fallback.generate_reply(session_id=session_id, turn_id=turn_id, text=clean, context={"fallback": True, "channel": channel})
                reply["fallback_used"] = True
            else:
                self.event_bus.publish(
                    "conversation.provider_unavailable",
                    {
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "channel": channel,
                        "error": str(exc)[:180],
                        "action": "quiet_exit",
                    },
                    client_id=s["owner_client_id"],
                    session_id=session_id,
                    visibility="session",
                    epoch=epoch,
                )
                with self._lock:
                    if s["active_turn_id"] == turn_id:
                        s["active_turn_id"] = None
                        s["active_turn_started_mono"] = None
                        s["active_turn_stt_ms"] = 0
                        s["active_turn_text"] = ""
                return {"status": "quiet_exit", "reason": "provider_unavailable", "turn_id": turn_id, "channel": channel}

        provider_ms = int((time.monotonic() - t_prov) * 1000)
        total_ms = int((time.monotonic() - t_start) * 1000) + max(0, int(stt_ms))
        latency = {"stt_ms": max(0, int(stt_ms)), "provider_ms": provider_ms, "total_turn_ms": total_ms}
        with self._lock:
            if s["active_turn_id"] == turn_id:
                s["active_turn_id"] = None
                s["active_turn_started_mono"] = None
                s["active_turn_stt_ms"] = 0
                s["active_turn_text"] = ""
        return self._speak_reply_via_performer(s, turn_id, reply, latency)

    def submit_external_reply(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        turn_id: str,
        reply: dict[str, Any],
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["closed"] or s["disconnected"]:
                raise ArbitrationError(409, "stale_reply", "Conversation session is closed or disconnected; reply discarded.")
            if self.arbitration.stop_epoch != s["epoch"]:
                raise ArbitrationError(409, "stale_reply", "Stop/cancel occurred; late reply rejected.")
            if expected_epoch is not None and int(expected_epoch) != self.arbitration.stop_epoch:
                raise ArbitrationError(409, "stale_reply", "Reply epoch does not match active stop epoch.")
            if not turn_id or s["active_turn_id"] != turn_id:
                raise ArbitrationError(409, "stale_reply", "Reply turn_id does not match active turn.")
            started_mono = s.get("active_turn_started_mono")
            stt_ms = int(s.get("active_turn_stt_ms") or 0)
            s["active_turn_id"] = None
            s["active_turn_started_mono"] = None
            s["active_turn_stt_ms"] = 0
            s["active_turn_text"] = ""
        provider_ms = int((time.monotonic() - started_mono) * 1000) if started_mono is not None else 0
        latency = {"stt_ms": stt_ms, "provider_ms": provider_ms, "total_turn_ms": stt_ms + provider_ms}
        return self._speak_reply_via_performer(s, turn_id, reply, latency)

    def handle_disconnect(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        reason: str = "client_disconnected",
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            s["listening"] = False
            s["disconnected"] = True
            s["active_turn_id"] = None
            s["active_turn_started_mono"] = None
            s["active_turn_stt_ms"] = 0
            s["active_turn_text"] = ""
            mid = s["active_mission_id"]
            s["active_mission_id"] = None
            s["speaking"] = False
            owner_cid = s["owner_client_id"]
        if mid:
            try:
                self.arbitration.cancel_mission(mid, client_id=owner_cid, is_admin=True, reason=reason[:120])
            except ArbitrationError:
                pass
        with self._lock:
            snap = self._public(s)
        self.event_bus.publish(
            "conversation.disconnected",
            {**snap, "reason": reason[:120]},
            client_id=owner_cid,
            session_id=session_id,
            visibility="session",
            epoch=self.arbitration.stop_epoch,
        )
        return snap

    def handle_provider_loss(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        turn_id: str | None = None,
        error: str = "provider_disconnected",
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["closed"]:
                raise ArbitrationError(409, "session_closed", "Conversation session is closed.")
            if turn_id and s["active_turn_id"] != turn_id:
                raise ArbitrationError(409, "stale_reply", "Provider loss turn_id does not match active turn.")
            tid = s["active_turn_id"] or f"trn-{uuid.uuid4().hex[:8]}"
            started_mono = s.get("active_turn_started_mono")
            stt_ms = int(s.get("active_turn_stt_ms") or 0)
            last_text = s.get("active_turn_text") or "hello"
            policy = s["on_provider_error"]
            owner_cid = s["owner_client_id"]
            channel = s["channel"]
            epoch = s["epoch"]
            s["active_turn_id"] = None
            s["active_turn_started_mono"] = None
            s["active_turn_stt_ms"] = 0
            s["active_turn_text"] = ""

        if policy == "local_fallback":
            fallback = DeterministicLocalProvider()
            reply = fallback.generate_reply(
                session_id=session_id,
                turn_id=tid,
                text=last_text,
                context={"fallback": True, "provider_loss": True, "channel": channel},
            )
            reply["fallback_used"] = True
            provider_ms = int((time.monotonic() - started_mono) * 1000) if started_mono is not None else 0
            latency = {"stt_ms": stt_ms, "provider_ms": provider_ms, "total_turn_ms": stt_ms + provider_ms}
            return self._speak_reply_via_performer(s, tid, reply, latency)

        self.event_bus.publish(
            "conversation.provider_unavailable",
            {
                "session_id": session_id,
                "turn_id": tid,
                "channel": channel,
                "error": str(error)[:180],
                "action": "quiet_exit",
            },
            client_id=owner_cid,
            session_id=session_id,
            visibility="session",
            epoch=epoch,
        )
        return {"status": "quiet_exit", "reason": "provider_unavailable", "turn_id": tid, "channel": channel}

    def close_session(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            s["closed"] = True
            s["listening"] = False
            s["active_turn_id"] = None
            s["active_turn_started_mono"] = None
            s["active_turn_stt_ms"] = 0
            s["active_turn_text"] = ""
            s["last_latency_ms"] = None
            s["latency_samples"] = []
            s["last_reply_text"] = ""
            s["active_mission_id"] = None
            s["speaking"] = False
            snap = self._public(s)
        self.event_bus.publish(
            "conversation.session.closed",
            snap,
            client_id=s["owner_client_id"],
            session_id=session_id,
            visibility="session",
            epoch=self.arbitration.stop_epoch,
        )
        return snap
