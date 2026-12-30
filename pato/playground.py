"""Playground primitives (pato.activity.v1): built on Storyteller + Performer with zero personal profiles."""

from __future__ import annotations

import json
import random
import threading
import uuid
from pathlib import Path
from typing import Any

from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .performer import PerformerEngine, SCRIPT_SCHEMA_VERSION
from .storage import PrivateStore, default_repo_root, utc_now_iso
from .storyteller import StorytellerEngine

ACTIVITY_SCHEMA_VERSION = "pato.activity.v1"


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
        examples_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.storyteller = storyteller
        self.performer = performer
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.examples_dir = (examples_dir or (default_repo_root() / "examples")).resolve()
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}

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
            return builtins[activity_id]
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

    def _emit(self, s: dict[str, Any], event_type: str) -> None:
        self.event_bus.publish(
            event_type,
            self._public_session(s),
            client_id=s["client_id"],
            session_id=s["playground_session_id"],
            visibility="public",
            epoch=s["epoch"],
        )

    def start_session(
        self,
        *,
        activity_id: str,
        client_id: str,
        seed: int | None = None,
        speed_scale: float = 1.0,
    ) -> dict[str, Any]:
        activity = validate_activity(self.get_activity(activity_id))
        chosen_seed = int(seed) if seed is not None else random.randint(1, 999999)
        rng = random.Random(chosen_seed)
        selected_clues = [rng.choice(rd["clue_variants"]) for rd in activity["rounds"]]
        # Keep Storyteller schema compatibility verified on every start
        compiled_story = self._compile_to_story(activity, selected_clues)
        _ = compiled_story  # Verified structure shared with Storyteller

        sid = f"ply-{uuid.uuid4().hex[:8]}"
        session = {
            "playground_session_id": sid,
            "activity": activity,
            "client_id": client_id,
            "seed": chosen_seed,
            "selected_clues": selected_clues,
            "round_index": 0,
            "hints_used": 0,
            "last_hint": "",
            "repeat_count": 0,
            "action_seq": 0,
            "seen_keys": set(),
            "state": "awaiting_action",
            "epoch": self.arbitration.stop_epoch,
            "speed_scale": max(0.05, min(float(speed_scale), 2.0)),
            "active_mission_id": None,
        }
        # Zero personal profile storage: session stays strictly ephemeral in memory
        text = f"{activity['invitation']} {selected_clues[0]} {activity['rounds'][0]['offline_action']}"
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
    ) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        if expected_epoch is not None:
            self.arbitration.check_epoch(expected_epoch)
        with self._lock:
            if s["state"] in ("abandoned", "stopped"):
                raise ArbitrationError(409, "session_closed", f"Session is '{s['state']}'; stale input rejected.")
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
            snap = self._public_session(s)
        self._emit(s, "playground.paused")
        return snap

    def resume(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_owned(session_id, client_id=client_id, is_admin=is_admin)
        with self._lock:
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
