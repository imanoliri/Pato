"""Session-scoped conversation routing with explicit mic activation & zero passive retention."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any

from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .performer import PerformerEngine, SCRIPT_SCHEMA_VERSION, VALID_EXPRESSIONS, VALID_GESTURES, VALID_SOUNDS
from .providers import ConversationProvider, DeterministicLocalProvider, ProviderError, default_providers
from .storage import utc_now_iso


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

    def list_providers(self) -> list[dict[str, Any]]:
        return [p.describe() for p in self.providers.values()]

    def create_session(
        self,
        *,
        client_id: str,
        provider_id: str = "deterministic_local",
        on_provider_error: str = "quiet_exit",
        speed_scale: float = 1.0,
    ) -> dict[str, Any]:
        if provider_id not in self.providers:
            raise ArbitrationError(400, "unknown_provider", f"Unknown provider '{provider_id}'.")
        policy = "local_fallback" if on_provider_error == "local_fallback" else "quiet_exit"
        session_id = f"cnv-{uuid.uuid4().hex[:8]}"
        session = {
            "session_id": session_id,
            "owner_client_id": client_id,
            "provider_id": provider_id,
            "on_provider_error": policy,
            "listening": False,
            "muted": False,
            "closed": False,
            "active_turn_id": None,
            "epoch": self.arbitration.stop_epoch,
            "speed_scale": max(0.05, min(float(speed_scale), 2.0)),
            "persist_transcripts": False,  # Zero passive recording or default retention
            "last_latency_ms": None,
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

    def _public(self, s: dict[str, Any]) -> dict[str, Any]:
        return {
            "session_id": s["session_id"],
            "provider_id": s["provider_id"],
            "on_provider_error": s["on_provider_error"],
            "listening": s["listening"],
            "muted": s["muted"],
            "closed": s["closed"],
            "active_turn_id": s["active_turn_id"],
            "epoch": s["epoch"],
            "persist_transcripts": False,
            "last_latency_ms": s["last_latency_ms"],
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
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["closed"]:
                raise ArbitrationError(409, "session_closed", "Conversation session is closed.")
            if muted is not None:
                s["muted"] = bool(muted)
                if s["muted"]:
                    s["listening"] = False
            if listening is not None:
                if s["muted"] and listening:
                    s["listening"] = False
                else:
                    s["listening"] = bool(listening)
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

    def _speak_reply_via_performer(self, s: dict[str, Any], turn_id: str, reply: dict[str, Any], latency_ms: dict[str, int]) -> dict[str, Any]:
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
        self.event_bus.publish(
            "conversation.reply",
            {
                "session_id": s["session_id"],
                "turn_id": turn_id,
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
        return {"status": "replied", "turn_id": turn_id, "reply": reply, "latency_ms": latency_ms, "mission": mission}

    def submit_utterance(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        text: str,
        stt_ms: int = 0,
        explicit_text_turn: bool = False,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        t_start = time.monotonic()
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
            # Refresh current epoch on a brand new explicit user turn
            s["epoch"] = self.arbitration.stop_epoch
            turn_id = f"trn-{uuid.uuid4().hex[:8]}"
            s["active_turn_id"] = turn_id
            epoch = s["epoch"]
            provider_id = s["provider_id"]
            error_policy = s["on_provider_error"]

        provider = self.providers[provider_id]
        if provider_id == "external_agent":
            self.event_bus.publish(
                "conversation.utterance",
                {
                    "session_id": session_id,
                    "turn_id": turn_id,
                    "text": clean[:500],
                    "stt_ms": max(0, int(stt_ms)),
                    "epoch": epoch,
                },
                client_id=s["owner_client_id"],
                session_id=session_id,
                visibility="session",
                epoch=epoch,
            )
            return {"status": "awaiting_external_reply", "session_id": session_id, "turn_id": turn_id, "epoch": epoch}

        t_prov = time.monotonic()
        try:
            reply = provider.generate_reply(session_id=session_id, turn_id=turn_id, text=clean, context={})
        except ProviderError as exc:
            if error_policy == "local_fallback":
                fallback = DeterministicLocalProvider()
                reply = fallback.generate_reply(session_id=session_id, turn_id=turn_id, text=clean, context={"fallback": True})
                reply["fallback_used"] = True
            else:
                self.event_bus.publish(
                    "conversation.provider_unavailable",
                    {"session_id": session_id, "turn_id": turn_id, "error": str(exc)[:180], "action": "quiet_exit"},
                    client_id=s["owner_client_id"],
                    session_id=session_id,
                    visibility="session",
                    epoch=epoch,
                )
                with self._lock:
                    if s["active_turn_id"] == turn_id:
                        s["active_turn_id"] = None
                return {"status": "quiet_exit", "reason": "provider_unavailable", "turn_id": turn_id}

        provider_ms = int((time.monotonic() - t_prov) * 1000)
        total_ms = int((time.monotonic() - t_start) * 1000) + max(0, int(stt_ms))
        latency = {"stt_ms": max(0, int(stt_ms)), "provider_ms": provider_ms, "total_turn_ms": total_ms}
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
            if s["closed"]:
                raise ArbitrationError(409, "stale_reply", "Conversation session is closed; reply discarded.")
            if self.arbitration.stop_epoch != s["epoch"]:
                raise ArbitrationError(409, "stale_reply", "Stop/cancel occurred; late reply rejected.")
            if expected_epoch is not None and int(expected_epoch) != self.arbitration.stop_epoch:
                raise ArbitrationError(409, "stale_reply", "Reply epoch does not match active stop epoch.")
            if not turn_id or s["active_turn_id"] != turn_id:
                raise ArbitrationError(409, "stale_reply", "Reply turn_id does not match active turn.")
            s["active_turn_id"] = None
        latency = {"stt_ms": 0, "provider_ms": 0, "total_turn_ms": 0}
        return self._speak_reply_via_performer(s, turn_id, reply, latency)

    def close_session(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            s["closed"] = True
            s["listening"] = False
            s["active_turn_id"] = None
            s["last_latency_ms"] = None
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
