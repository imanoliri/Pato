"""Playground primitives (pato.activity.v1): built on Storyteller + Performer with zero personal profiles."""

from __future__ import annotations

import json
import random
import re
import threading
import uuid
from pathlib import Path
from typing import Any

from .arbitration import ArbitrationError, ArbitrationManager
from .conversation import ConversationManager
from .events import EventBus
from .performer import PerformerEngine, SCRIPT_SCHEMA_VERSION
from .providers import ProviderError
from .storage import PrivateStore, default_repo_root, utc_now_iso
from .story_loader import validate_story
from .storyteller import StorytellerEngine

ACTIVITY_SCHEMA_VERSION = "pato.activity.v1"
_ALLOWED_PROMPT_OVERRIDES = ("invitation", "finish", "finish_offline_prompt", "quiet_abandonment", "title")
_VALID_PERMISSION_STATES = ("unknown", "granted", "denied", "unavailable")
_WORD_RE = re.compile(r"[a-z]+")


def _parse_voice_cue_intent(text: str) -> str | None:
    """Deterministic voice cue matcher; returns None for unrecognized text (zero surprise actions)."""
    low = (text or "").strip().lower()
    if not low:
        return None
    if any(phrase in low for phrase in ("finish early", "found it", "all done")):
        if "finish early" in low:
            return "abandon"
        return "advance"
    tokens = set(_WORD_RE.findall(low))
    if tokens & {"stop", "quit", "abandon"}:
        return "abandon"
    if tokens & {"pause", "wait"}:
        return "pause"
    if tokens & {"resume", "continue"}:
        return "resume"
    if tokens & {"hint", "help", "tip"}:
        return "hint"
    if tokens & {"repeat", "again", "clue"}:
        return "repeat_clue"
    if tokens & {"done", "next", "ready"}:
        return "advance"
    return None


def validate_activity(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ArbitrationError(400, "invalid_activity", "Activity must be a JSON object.")
    errors: list[str] = []
    if raw.get("schema_version") != ACTIVITY_SCHEMA_VERSION:
        errors.append(f"schema_version must be '{ACTIVITY_SCHEMA_VERSION}'")
    title = str(raw.get("title") or "").strip()
    if not title or len(title) > 120:
        errors.append("title must be non-empty (<= 120 chars)")
    activity_id = str(raw.get("activity_id") or "").strip()
    if not activity_id:
        errors.append("activity_id is required")
    rounds = raw.get("rounds")
    if not isinstance(rounds, list) or not (1 <= len(rounds) <= 12):
        errors.append("rounds must contain 1..12 entries")
        rounds = []
    invitation = str(raw.get("invitation") or "").strip()
    if not invitation:
        errors.append("invitation text is required")
    finish = str(raw.get("finish") or "").strip()
    if not finish:
        errors.append("finish text is required")

    norm_rounds: list[dict[str, Any]] = []
    for idx, rd in enumerate(rounds):
        if not isinstance(rd, dict):
            errors.append(f"round[{idx}] must be an object")
            continue
        variants = rd.get("clue_variants")
        if isinstance(variants, list) and variants:
            clue_list = [str(v).strip() for v in variants if str(v).strip()]
        else:
            single = str(rd.get("clue") or "").strip()
            clue_list = [single] if single else []
        if not clue_list:
            errors.append(f"round[{idx}] requires clue or clue_variants")
        offline_action = str(rd.get("offline_action") or "").strip()
        if not offline_action:
            errors.append(f"round[{idx}] requires offline_action")
        hints = [str(h).strip() for h in (rd.get("hints") or []) if str(h).strip()]
        norm_rounds.append(
            {
                "round_id": str(rd.get("round_id") or f"round_{idx + 1}")[:48],
                "title": str(rd.get("title") or f"Step {idx + 1}")[:80],
                "clue_variants": clue_list,
                "offline_action": offline_action[:400],
                "hints": hints[:5],
            }
        )

    if errors:
        raise ArbitrationError(400, "invalid_activity", "Activity validation failed.", validation_errors=errors)

    return {
        "schema_version": ACTIVITY_SCHEMA_VERSION,
        "activity_id": activity_id[:80],
        "title": title,
        "kind": str(raw.get("kind") or "guided_activity")[:40],
        "description": str(raw.get("description") or "")[:300],
        "voice_roles": raw.get("voice_roles") if isinstance(raw.get("voice_roles"), dict) else {"pato": {"pitch": 1.22, "rate": 1.03, "lang": "en-US"}},
        "invitation": invitation[:400],
        "rounds": norm_rounds,
        "finish": finish[:400],
        "finish_offline_prompt": str(raw.get("finish_offline_prompt") or finish)[:400],
        "quiet_abandonment": str(raw.get("quiet_abandonment") or "We can pause here and play again anytime.")[:300],
    }


class PlaygroundEngine:
    """Reusable invitation -> clue -> offline action -> hint -> finish engine over Storyteller + Performer."""

    def __init__(
        self,
        store: PrivateStore,
        storyteller: StorytellerEngine,
        performer: PerformerEngine,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        *,
        conversation: ConversationManager | None = None,
        examples_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.storyteller = storyteller
        self.performer = performer
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.conversation = conversation
        self.examples_dir = (examples_dir or (default_repo_root() / "examples")).resolve()
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self.arbitration.register_stop_listener(self._on_global_stop)

    def _on_global_stop(self, reason: str) -> None:
        emitted: list[dict[str, Any]] = []
        epoch = self.arbitration.stop_epoch
        with self._lock:
            for s in self._sessions.values():
                if s["state"] in ("awaiting_action", "paused"):
                    s["state"] = "stopped"
                    s["voice_listening"] = False
                    s["active_mission_id"] = None
                    s["epoch"] = epoch
                    emitted.append(self._public_session(s))
        for snap in emitted:
            self.event_bus.publish(
                "playground.stopped",
                {**snap, "reason": reason},
                client_id=self._owner_for_session(snap["playground_session_id"]),
                session_id=snap["playground_session_id"],
                visibility="public",
                epoch=epoch,
            )

    def _owner_for_session(self, session_id: str) -> str:
        with self._lock:
            s = self._sessions.get(session_id)
            return s["client_id"] if s else "system"

    def _load_builtins(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not self.examples_dir.is_dir():
            return out
        for path in sorted(self.examples_dir.glob("playground_*.json")):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                aid = str(doc.get("activity_id") or path.stem)
                doc["source"] = "builtin_synthetic"
                out[aid] = doc
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def list_activities(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for aid, doc in self._load_builtins().items():
            items.append(
                {
                    "activity_id": aid,
                    "title": doc.get("title", aid),
                    "kind": doc.get("kind", "guided_activity"),
                    "description": doc.get("description", ""),
                    "round_count": len(doc.get("rounds", [])),
                    "source": "builtin_synthetic",
                }
            )
        for aid in self.store.list_json_dir("activities"):
            doc = self.store.read_json(f"activities/{aid}.json", default=None)
            if isinstance(doc, dict):
                items.append(
                    {
                        "activity_id": aid,
                        "title": doc.get("title", aid),
                        "kind": doc.get("kind", "guided_activity"),
                        "description": doc.get("description", ""),
                        "round_count": len(doc.get("rounds", [])),
                        "source": "private_store",
                    }
                )
        return items

    def get_activity(self, activity_id: str) -> dict[str, Any]:
        builtins = self._load_builtins()
        if activity_id in builtins:
            return dict(builtins[activity_id])
        clean = self.store.validate_id(activity_id, "activity_id")
        doc = self.store.read_json(f"activities/{clean}.json", default=None)
        if not isinstance(doc, dict):
            raise ArbitrationError(404, "not_found", f"Activity '{activity_id}' not found.")
        doc["source"] = "private_store"
        return doc

    def save_activity(self, activity: dict[str, Any]) -> dict[str, Any]:
        norm = validate_activity(activity)
        aid = self.store.validate_id(norm["activity_id"], "activity_id")
        norm["saved_at"] = utc_now_iso()
        self.store.write_json_atomic(f"activities/{aid}.json", norm)
        norm["source"] = "private_store"
        return norm

    def _compile_to_story(self, activity: dict[str, Any], selected_clues: list[str]) -> dict[str, Any]:
        """Compile pato.activity.v1 onto pato.story.v1 chapters so Storyteller is reused (zero duplication)."""
        chapters: list[dict[str, Any]] = []
        rounds = activity["rounds"]
        for i, rd in enumerate(rounds):
            beats = []
            if i == 0:
                beats.append({"role": "pato", "text": activity["invitation"], "gesture": "wave", "expression": "excited", "sound": "quack", "duration_ms": 1400})
            beats.append({"role": "pato", "text": selected_clues[i], "gesture": "curious_tilt", "expression": "curious", "sound": "chime", "is_clue": True, "duration_ms": 1600})
            beats.append({"role": "pato", "text": rd["offline_action"], "gesture": "happy_hop", "expression": "happy", "duration_ms": 1500})
            is_last = i == len(rounds) - 1
            chapters.append(
                {
                    "chapter_id": rd["round_id"],
                    "title": rd["title"],
                    "beats": beats,
                    "clue": selected_clues[i],
                    "choices": [{"choice_id": "done", "label": "Done / Next", "next_chapter": "finish" if is_last else rounds[i + 1]["round_id"]}],
                }
            )
        chapters.append(
            {
                "chapter_id": "finish",
                "title": "Finished!",
                "beats": [{"role": "pato", "text": activity["finish"], "gesture": "celebrate", "expression": "excited", "sound": "sparkle", "duration_ms": 1600}],
                "offline_activity": {"title": activity["title"], "prompt": activity["finish_offline_prompt"]},
            }
        )
        return {
            "schema_version": "pato.story.v1",
            "story_id": f"pg_{activity['activity_id']}",
            "title": activity["title"],
            "voice_roles": activity["voice_roles"],
            "start_chapter": rounds[0]["round_id"],
            "chapters": chapters,
        }

    def _public_session(self, s: dict[str, Any]) -> dict[str, Any]:
        idx = s["round_index"]
        rounds = s["activity"]["rounds"]
        finished = s["state"] == "finished"
        rd = rounds[idx] if 0 <= idx < len(rounds) and not finished else None
        return {
            "playground_session_id": s["playground_session_id"],
            "activity_id": s["activity"]["activity_id"],
            "title": s["activity"]["title"],
            "kind": s["activity"]["kind"],
            "state": s["state"],
            "round_index": idx,
            "round_total": len(rounds),
            "round_title": rd["title"] if rd else "Finished",
            "clue": s["selected_clues"][idx] if rd else "",
            "offline_action": rd["offline_action"] if rd else s["activity"]["finish_offline_prompt"],
            "hints_used": s["hints_used"],
            "hints_total": len(rd["hints"]) if rd else 0,
            "last_hint": s["last_hint"],
            "repeat_count": s["repeat_count"],
            "seed": s["seed"],
            "action_seq": s["action_seq"],
            "epoch": s["epoch"],
            "finish_text": s["activity"]["finish"] if finished else None,
            "story_schema": s["story_schema"],
            "compiled_chapter_count": s["compiled_chapter_count"],
            "voice_enabled": s["voice_enabled"],
            "voice_listening": s["voice_listening"],
            "voice_muted": s["voice_muted"],
            "voice_permission_state": s["voice_permission_state"],
        }

    def _speak_line(self, s: dict[str, Any], text: str, gesture: str, expression: str, sound: str | None = None) -> dict[str, Any]:
        step: dict[str, Any] = {
            "type": "speak",
            "role": "pato",
            "text": text,
            "gesture": gesture,
            "expression": expression,
            "voice": s["activity"]["voice_roles"].get("pato", {"pitch": 1.22, "rate": 1.02, "lang": "en-US"}),
            "duration_ms": 1400,
        }
        if sound:
            step["sound"] = sound
        script = {"schema_version": SCRIPT_SCHEMA_VERSION, "script_id": "pg_line", "title": s["activity"]["title"], "steps": [step]}
        return self.performer.play(
            script=script,
            client_id=s["client_id"],
            session_id=s["playground_session_id"],
            speed_scale=s["speed_scale"],
            visibility="public",
        )

    def _emit(self, s: dict[str, Any], event_type: str, extra: dict[str, Any] | None = None) -> None:
        payload = self._public_session(s)
        if extra:
            payload.update(extra)
        self.event_bus.publish(
            event_type,
            payload,
            client_id=s["client_id"],
            session_id=s["playground_session_id"],
            visibility="public",
            epoch=s["epoch"],
        )

    def start_session(
        self,
        *,
        activity_id: str = "",
        client_id: str,
        activity: dict[str, Any] | None = None,
        prompt_overrides: dict[str, Any] | None = None,
        voice_enabled: bool = False,
        provider_id: str | None = None,
        on_provider_error: str = "quiet_exit",
        seed: int | None = None,
        speed_scale: float = 1.0,
    ) -> dict[str, Any]:
        raw_activity = dict(activity) if isinstance(activity, dict) else self.get_activity(activity_id)
        if isinstance(prompt_overrides, dict):
            for key in _ALLOWED_PROMPT_OVERRIDES:
                if key in prompt_overrides and prompt_overrides[key] is not None:
                    raw_activity[key] = str(prompt_overrides[key])
        validated_activity = validate_activity(raw_activity)
        chosen_seed = int(seed) if seed is not None else random.randint(1, 999999)
        rng = random.Random(chosen_seed)
        selected_clues = [rng.choice(rd["clue_variants"]) for rd in validated_activity["rounds"]]
        # Actively validate against Storyteller schema (zero duplicated story engine)
        validated_story = validate_story(self._compile_to_story(validated_activity, selected_clues))

        policy = "local_fallback" if on_provider_error == "local_fallback" else "quiet_exit"
        sid = f"ply-{uuid.uuid4().hex[:8]}"
        session: dict[str, Any] = {
            "playground_session_id": sid,
            "activity": validated_activity,
            "client_id": client_id,
            "seed": chosen_seed,
            "selected_clues": selected_clues,
            "story_schema": validated_story["schema_version"],
            "compiled_chapter_count": len(validated_story["chapters"]),
            "round_index": 0,
            "hints_used": 0,
            "last_hint": "",
            "repeat_count": 0,
            "action_seq": 0,
            "seen_keys": set(),
            "seen_voice_keys": set(),
            "state": "awaiting_action",
            "epoch": self.arbitration.stop_epoch,
            "speed_scale": max(0.05, min(float(speed_scale), 2.0)),
            "active_mission_id": None,
            "voice_enabled": bool(voice_enabled),
            "voice_listening": False,
            "voice_muted": False,
            "voice_permission_state": "unknown",
            "voice_provider_id": (provider_id or "deterministic_local").strip() or "deterministic_local",
            "on_provider_error": policy,
        }
        # Zero personal profile storage: session stays strictly ephemeral in memory
        text = f"{validated_activity['invitation']} {selected_clues[0]} {validated_activity['rounds'][0]['offline_action']}"
        mission = self._speak_line(session, text[:480], "wave", "excited", "quack")
        session["active_mission_id"] = mission["mission_id"]
        session["epoch"] = mission["epoch"]
        with self._lock:
            self._sessions[sid] = session
        self._emit(session, "playground.started")
        return self._public_session(session)

    def _get_owned(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(session_id)
        if not s:
            raise ArbitrationError(404, "not_found", f"Playground session '{session_id}' not found.")
        if not is_admin and s["client_id"] != client_id:
            raise ArbitrationError(403, "forbidden", "Playground session belongs to another client.")
        return s

    def get_session(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            return self._public_session(s)

    def repeat_clue(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        """Always repeats the exact same selected clue for this session without rerolling."""
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["state"] == "paused":
                raise ArbitrationError(409, "session_paused", "Session is paused; resume before continuing.")
            if s["state"] in ("abandoned", "finished", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Cannot repeat clue while state is '{s['state']}'.")
            clue = s["selected_clues"][s["round_index"]]
            s["repeat_count"] += 1
            old_mid = s["active_mission_id"]
        if old_mid:
            try:
                self.arbitration.cancel_mission(old_mid, client_id=client_id, is_admin=True, reason="repeat_clue")
            except ArbitrationError:
                pass
        mission = self._speak_line(s, clue, "curious_tilt", "curious", "chime")
        with self._lock:
            s["active_mission_id"] = mission["mission_id"]
            s["epoch"] = mission["epoch"]
            snap = self._public_session(s)
        self._emit(s, "playground.clue.repeated")
        return snap

    def hint(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["state"] == "paused":
                raise ArbitrationError(409, "session_paused", "Session is paused; resume before continuing.")
            if s["state"] in ("abandoned", "finished", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Cannot give hint while state is '{s['state']}'.")
            rd = s["activity"]["rounds"][s["round_index"]]
            hints = rd["hints"]
            if not hints:
                return self._public_session(s)
            hint_text = hints[min(s["hints_used"], len(hints) - 1)]
            s["hints_used"] = min(s["hints_used"] + 1, len(hints))
            s["last_hint"] = hint_text
            old_mid = s["active_mission_id"]
        if old_mid:
            try:
                self.arbitration.cancel_mission(old_mid, client_id=client_id, is_admin=True, reason="play_hint")
            except ArbitrationError:
                pass
        mission = self._speak_line(s, hint_text, "nod", "whisper", "gentle_bell")
        with self._lock:
            s["active_mission_id"] = mission["mission_id"]
            s["epoch"] = mission["epoch"]
            snap = self._public_session(s)
        self._emit(s, "playground.hint")
        return snap

    def advance(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        idempotency_key: str | None = None,
        action_seq: int | None = None,
        expected_epoch: int | None = None,
        expected_round_index: int | None = None,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        if expected_epoch is not None:
            self.arbitration.check_epoch(expected_epoch)
        with self._lock:
            if s["state"] in ("abandoned", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Session is '{s['state']}'; stale input rejected.")
            if s["state"] == "paused":
                raise ArbitrationError(409, "session_paused", "Session is paused; resume before continuing.")
            if expected_round_index is not None and int(expected_round_index) != s["round_index"]:
                raise ArbitrationError(409, "stale_reply", "Stale round index; input rejected.")
            if s["state"] == "finished":
                return {"session": self._public_session(s), "deduplicated": True}
            key = (idempotency_key or "").strip()
            if key and key in s["seen_keys"]:
                return {"session": self._public_session(s), "deduplicated": True}
            if action_seq is not None and int(action_seq) <= s["action_seq"]:
                return {"session": self._public_session(s), "deduplicated": True}

            if key:
                s["seen_keys"].add(key)
            s["action_seq"] = max(s["action_seq"] + 1, int(action_seq) if action_seq is not None else s["action_seq"] + 1)
            old_mid = s["active_mission_id"]
            s["round_index"] += 1
            s["hints_used"] = 0
            s["last_hint"] = ""
            rounds = s["activity"]["rounds"]
            finished = s["round_index"] >= len(rounds)
            if finished:
                s["state"] = "finished"
                s["voice_listening"] = False
                text = s["activity"]["finish"]
                gesture, expr, snd = "celebrate", "excited", "sparkle"
            else:
                rd = rounds[s["round_index"]]
                clue = s["selected_clues"][s["round_index"]]
                s["state"] = "awaiting_action"
                text = f"{clue} {rd['offline_action']}"
                gesture, expr, snd = "happy_hop", "happy", "chime"

        if old_mid:
            try:
                self.arbitration.cancel_mission(old_mid, client_id=client_id, is_admin=True, reason="advance_round")
            except ArbitrationError:
                pass
        mission = self._speak_line(s, text[:480], gesture, expr, snd)
        with self._lock:
            s["active_mission_id"] = mission["mission_id"]
            s["epoch"] = mission["epoch"]
            snap = self._public_session(s)
        self._emit(s, "playground.finished" if finished else "playground.round.started")
        return {"session": snap, "deduplicated": False}

    def set_voice_mic(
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
            if s["state"] in ("abandoned", "finished", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Cannot change voice mic while state is '{s['state']}'.")
            if permission_state is not None:
                norm_perm = str(permission_state).strip().lower()
                if norm_perm in _VALID_PERMISSION_STATES:
                    s["voice_permission_state"] = norm_perm
                    if norm_perm in ("denied", "unavailable"):
                        s["voice_listening"] = False
            if muted is not None:
                s["voice_muted"] = bool(muted)
                if s["voice_muted"]:
                    s["voice_listening"] = False
            if listening is not None:
                if s["voice_muted"] or s["voice_permission_state"] in ("denied", "unavailable"):
                    s["voice_listening"] = False
                else:
                    s["voice_listening"] = bool(listening)
                    if s["voice_listening"]:
                        s["voice_enabled"] = True
            snap = self._public_session(s)
        self._emit(s, "playground.voice.state")
        return snap

    def submit_voice_cue(
        self,
        session_id: str,
        *,
        client_id: str,
        is_admin: bool,
        text: str,
        idempotency_key: str | None = None,
        expected_epoch: int | None = None,
        expected_round_index: int | None = None,
        explicit_text_cue: bool = False,
        provider_id: str | None = None,
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        if expected_epoch is not None:
            self.arbitration.check_epoch(expected_epoch)
        with self._lock:
            if s["state"] in ("abandoned", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Session is '{s['state']}'; voice cue rejected.")
            if expected_round_index is not None and int(expected_round_index) != s["round_index"]:
                raise ArbitrationError(409, "stale_reply", "Stale round index; voice cue rejected.")
            if s["voice_muted"]:
                raise ArbitrationError(409, "mic_muted", "Voice cue microphone is muted.")
            if not s["voice_listening"] and not explicit_text_cue:
                raise ArbitrationError(409, "mic_inactive", "Activate voice cues explicitly before sending voice input.")
            clean = (text or "").strip()
            if not clean:
                return {"status": "ignored_silence", "action": "none", "session": self._public_session(s)}
            key = (idempotency_key or "").strip()
            if key and key in s["seen_voice_keys"]:
                return {
                    "status": "deduplicated",
                    "action": "none",
                    "deduplicated": True,
                    "session": self._public_session(s),
                }
            if key:
                s["seen_voice_keys"].add(key)
            chosen_provider = (provider_id or s["voice_provider_id"] or "deterministic_local").strip()
            error_policy = s["on_provider_error"]
            snap_before = self._public_session(s)

        # Optional external provider resolution: never triggers surprise actions on loss
        resolved_text = clean
        if chosen_provider != "deterministic_local" and self.conversation is not None:
            provider = self.conversation.providers.get(chosen_provider)
            if provider is None:
                self._emit(s, "playground.voice.provider_unavailable", {"provider_id": chosen_provider, "reason": "unknown_provider"})
                if error_policy != "local_fallback":
                    return {"status": "provider_unavailable_no_action", "action": "none", "session": snap_before}
            else:
                try:
                    resp = provider.generate_reply(
                        session_id=session_id,
                        turn_id=key or f"pgv-{uuid.uuid4().hex[:8]}",
                        text=clean,
                        context={"activity_id": s["activity"]["activity_id"], "mode": "playground_voice_cue"},
                    )
                    if isinstance(resp, dict) and str(resp.get("action") or "").strip():
                        resolved_text = str(resp["action"]).strip()
                    elif isinstance(resp, dict) and str(resp.get("text") or "").strip():
                        resolved_text = str(resp["text"]).strip()
                except ProviderError as exc:
                    if error_policy != "local_fallback":
                        self._emit(
                            s,
                            "playground.voice.provider_unavailable",
                            {"provider_id": chosen_provider, "error": str(exc)[:180]},
                        )
                        return {"status": "provider_unavailable_no_action", "action": "none", "session": snap_before}

        intent = _parse_voice_cue_intent(resolved_text)
        if not intent:
            self._emit(s, "playground.voice.ignored", {"reason": "unrecognized_cue"})
            return {"status": "ignored_unrecognized", "action": "none", "session": self._public_session(s)}

        if intent == "repeat_clue":
            sess = self.repeat_clue(session_id, client_id=client_id, is_admin=is_admin)
            return {"status": "executed", "action": "repeat_clue", "session": sess}
        if intent == "hint":
            sess = self.hint(session_id, client_id=client_id, is_admin=is_admin)
            return {"status": "executed", "action": "hint", "session": sess}
        if intent == "advance":
            res = self.advance(
                session_id,
                client_id=client_id,
                is_admin=is_admin,
                idempotency_key=key or None,
                expected_epoch=expected_epoch,
                expected_round_index=expected_round_index,
            )
            return {"status": "deduplicated" if res["deduplicated"] else "executed", "action": "advance", "deduplicated": res["deduplicated"], "session": res["session"]}
        if intent == "pause":
            sess = self.pause(session_id, client_id=client_id, is_admin=is_admin)
            return {"status": "executed", "action": "pause", "session": sess}
        if intent == "resume":
            sess = self.resume(session_id, client_id=client_id, is_admin=is_admin)
            return {"status": "executed", "action": "resume", "session": sess}
        sess = self.abandon(session_id, client_id=client_id, is_admin=is_admin)
        return {"status": "executed", "action": "abandon", "session": sess}

    def pause(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            mid = s["active_mission_id"]
            if mid:
                try:
                    self.performer.pause(mid, client_id=client_id, is_admin=is_admin)
                except ArbitrationError:
                    pass
            s["state"] = "paused"
            s["voice_listening"] = False
            snap = self._public_session(s)
        self._emit(s, "playground.paused")
        return snap

    def resume(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            if s["state"] in ("abandoned", "stopped", "finished"):
                raise ArbitrationError(409, "session_closed", f"Cannot resume while state is '{s['state']}'.")
            mid = s["active_mission_id"]
            if mid:
                try:
                    self.performer.resume(mid, client_id=client_id, is_admin=is_admin)
                except ArbitrationError:
                    pass
            s["state"] = "awaiting_action"
            snap = self._public_session(s)
        self._emit(s, "playground.resumed")
        return snap

    def abandon(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        """Quiet abandonment without errors or stale follow-ups."""
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
            mid = s["active_mission_id"]
            s["state"] = "abandoned"
            s["voice_listening"] = False
            s["active_mission_id"] = None
        if mid:
            try:
                self.arbitration.cancel_mission(mid, client_id=client_id, is_admin=True, reason="quiet_abandonment")
            except ArbitrationError:
                pass
        with self._lock:
            s["epoch"] = self.arbitration.stop_epoch
            snap = self._public_session(s)
        self._emit(s, "playground.abandoned")
        return snap
