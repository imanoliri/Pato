"""Storyteller engine built on top of Performer: chapters, voice roles, branches & parent cues."""

from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Any

from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .performer import PerformerEngine, SCRIPT_SCHEMA_VERSION
from .storage import PrivateStore, default_repo_root, utc_now_iso
from .story_loader import import_story_from_url, parse_story_payload, validate_story


class StorytellerEngine:
    """Orchestrates branching chapters, repeatable clues, parent cues, and offline activities."""

    def __init__(
        self,
        store: PrivateStore,
        performer: PerformerEngine,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        *,
        examples_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.performer = performer
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.examples_dir = (examples_dir or (default_repo_root() / "examples")).resolve()
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._timeout_timers: dict[str, threading.Timer] = {}

    def _load_builtins(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if not self.examples_dir.is_dir():
            return out
        for path in sorted(self.examples_dir.glob("story_*.json")):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
                sid = str(doc.get("story_id") or path.stem)
                doc["source"] = "builtin_synthetic"
                out[sid] = doc
            except (OSError, json.JSONDecodeError):
                continue
        return out

    def list_stories(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for sid, doc in self._load_builtins().items():
            items.append(
                {
                    "story_id": sid,
                    "title": doc.get("title", sid),
                    "description": doc.get("description", ""),
                    "chapter_count": len(doc.get("chapters", [])),
                    "voice_roles": sorted(doc.get("voice_roles", {}).keys()),
                    "source": "builtin_synthetic",
                }
            )
        for sid in self.store.list_json_dir("stories"):
            doc = self.store.read_json(f"stories/{sid}.json", default=None)
            if isinstance(doc, dict):
                items.append(
                    {
                        "story_id": sid,
                        "title": doc.get("title", sid),
                        "description": doc.get("description", ""),
                        "chapter_count": len(doc.get("chapters", [])),
                        "voice_roles": sorted(doc.get("voice_roles", {}).keys()),
                        "source": "private_store",
                    }
                )
        return items

    def get_story(self, story_id: str) -> dict[str, Any]:
        builtins = self._load_builtins()
        if story_id in builtins:
            return builtins[story_id]
        clean = self.store.validate_id(story_id, "story_id")
        doc = self.store.read_json(f"stories/{clean}.json", default=None)
        if not isinstance(doc, dict):
            raise ArbitrationError(404, "not_found", f"Story '{story_id}' not found.")
        doc["source"] = "private_store"
        return doc

    def save_story(self, story: dict[str, Any]) -> dict[str, Any]:
        normalized = validate_story(story)
        sid = self.store.validate_id(normalized["story_id"], "story_id")
        normalized["saved_at"] = utc_now_iso()
        self.store.write_json_atomic(f"stories/{sid}.json", normalized)
        normalized["source"] = "private_store"
        return normalized

    def import_text(self, content: str, *, fmt: str = "auto", title: str = "Imported Story") -> dict[str, Any]:
        doc = parse_story_payload(content, fmt=fmt, title=title)
        return self.save_story(doc)

    def import_url(self, url: str, *, fetcher: Any = None, resolver: Any = None) -> dict[str, Any]:
        doc = import_story_from_url(url, fetcher=fetcher, resolver=resolver)
        return self.save_story(doc)

    def _find_chapter(self, story: dict[str, Any], chapter_id: str) -> dict[str, Any]:
        for ch in story["chapters"]:
            if ch["chapter_id"] == chapter_id:
                return ch
        raise ArbitrationError(404, "chapter_not_found", f"Chapter '{chapter_id}' not found.")

    def _cancel_timer(self, session_id: str) -> None:
        timer = self._timeout_timers.pop(session_id, None)
        if timer:
            timer.cancel()

    def _compile_chapter_script(self, story: dict[str, Any], chapter: dict[str, Any]) -> dict[str, Any]:
        roles = story.get("voice_roles", {})
        steps: list[dict[str, Any]] = []
        for beat in chapter["beats"]:
            role = beat.get("role", "narrator")
            voice = roles.get(role, {"pitch": 1.0, "rate": 1.0, "lang": "en-US"})
            step: dict[str, Any] = {
                "type": "speak",
                "role": role,
                "text": beat["text"],
                "gesture": beat.get("gesture", "nod"),
                "expression": beat.get("expression", "calm"),
                "voice": voice,
                "duration_ms": beat.get("duration_ms", 1600),
            }
            if beat.get("sound"):
                step["sound"] = beat["sound"]
            steps.append(step)
        return {
            "schema_version": SCRIPT_SCHEMA_VERSION,
            "script_id": f"{story['story_id']}__{chapter['chapter_id']}",
            "title": f"{story['title']} — {chapter['title']}",
            "steps": steps,
        }

    def _public_session(self, s: dict[str, Any]) -> dict[str, Any]:
        return {
            "story_session_id": s["story_session_id"],
            "story_id": s["story_id"],
            "title": s["title"],
            "current_chapter_id": s["current_chapter_id"],
            "chapter_title": s["chapter_title"],
            "state": s["state"],
            "clue": s["clue"],
            "choices": list(s["choices"]),
            "choice_prompt": s["choice_prompt"],
            "offline_activity": s["offline_activity"],
            "history": list(s["history"]),
            "active_mission_id": s["active_mission_id"],
            "epoch": s["epoch"],
            "repeat_count": s["repeat_count"],
        }

    def _emit_state(self, s: dict[str, Any], event_type: str = "story.state") -> None:
        self.event_bus.publish(
            event_type,
            self._public_session(s),
            client_id=s["client_id"],
            session_id=s["story_session_id"],
            mission_id=s["active_mission_id"],
            visibility="public",
            epoch=s["epoch"],
        )

    def _play_chapter_and_watch(
        self,
        session_id: str,
        *,
        speed_scale: float = 1.0,
        choice_timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            s = self._sessions[session_id]
            story = s["story"]
            ch = self._find_chapter(story, s["current_chapter_id"])
            script = self._compile_chapter_script(story, ch)

        mission = self.performer.play(
            script=script,
            client_id=s["client_id"],
            session_id=session_id,
            speed_scale=speed_scale,
            visibility="public",
        )
        mid = mission["mission_id"]
        epoch = mission["epoch"]
        with self._lock:
            s["active_mission_id"] = mid
            s["epoch"] = epoch
            s["chapter_title"] = ch["title"]
            s["clue"] = ch.get("clue") or ""
            s["choices"] = list(ch.get("choices") or [])
            s["choice_prompt"] = ch.get("choice_prompt") or "Choose what happens next:"
            s["offline_activity"] = ch.get("offline_activity")
            s["state"] = "playing_chapter"
            if ch["chapter_id"] not in s["history"]:
                s["history"].append(ch["chapter_id"])
            snap = self._public_session(s)
        self._emit_state(s, "story.chapter.started")

        # Background watcher transitions chapter to awaiting_choice / awaiting_page_turn / finished
        timeout_override = choice_timeout_ms if choice_timeout_ms is not None else ch.get("choice_timeout_ms", 120000)

        def _watch() -> None:
            while True:
                if self.arbitration.stop_epoch != epoch:
                    with self._lock:
                        if s["epoch"] == epoch and s["state"] not in ("stopped", "finished"):
                            s["state"] = "stopped"
                            s["active_mission_id"] = None
                            self._emit_state(s, "story.stopped")
                    return
                try:
                    m = self.arbitration.get_mission(mid, client_id=s["client_id"], is_admin=True)
                except ArbitrationError:
                    return
                st = m["status"]
                if st == "completed":
                    break
                if st in ("stopped", "cancelled", "failed", "timed_out", "interrupted"):
                    with self._lock:
                        if s["active_mission_id"] == mid:
                            s["state"] = "stopped"
                            s["active_mission_id"] = None
                            self._emit_state(s, "story.stopped")
                    return
                threading.Event().wait(0.05)

            with self._lock:
                if s["active_mission_id"] != mid or self.arbitration.stop_epoch != epoch:
                    return
                s["active_mission_id"] = None
                if ch.get("choices"):
                    s["state"] = "awaiting_choice"
                    self._emit_state(s, "story.awaiting_choice")
                    self._cancel_timer(session_id)
                    wait_s = max(0.2, (timeout_override * max(0.05, min(speed_scale, 2.0))) / 1000.0)
                    # Only enforce short explicit overrides or standard timeout
                    timer = threading.Timer(wait_s, self._on_choice_timeout, args=(session_id, epoch, ch["chapter_id"]))
                    timer.daemon = True
                    self._timeout_timers[session_id] = timer
                    timer.start()
                elif ch.get("next_chapter") and ch.get("manual_page_turn"):
                    s["state"] = "awaiting_page_turn"
                    self._emit_state(s, "story.awaiting_page_turn")
                else:
                    s["state"] = "finished"
                    self._emit_state(s, "story.finished")

        threading.Thread(target=_watch, name=f"pato-story-{session_id}", daemon=True).start()
        return snap

    def _on_choice_timeout(self, session_id: str, epoch: int, chapter_id: str) -> None:
        with self._lock:
            s = self._sessions.get(session_id)
            if not s or s["epoch"] != epoch or s["current_chapter_id"] != chapter_id or s["state"] != "awaiting_choice":
                return
            s["state"] = "paused_timeout"
            self._timeout_timers.pop(session_id, None)
            self._emit_state(s, "story.choice.timeout")

    def start_session(
        self,
        *,
        story_id: str,
        client_id: str,
        speed_scale: float = 1.0,
        choice_timeout_ms: int | None = None,
    ) -> dict[str, Any]:
        story = self.get_story(story_id)
        session_id = f"sty-{uuid.uuid4().hex[:8]}"
        start_ch = self._find_chapter(story, story["start_chapter"])
        with self._lock:
            self._sessions[session_id] = {
                "story_session_id": session_id,
                "story_id": story["story_id"],
                "title": story["title"],
                "story": story,
                "client_id": client_id,
                "current_chapter_id": start_ch["chapter_id"],
                "chapter_title": start_ch["title"],
                "state": "starting",
                "clue": start_ch.get("clue") or "",
                "choices": list(start_ch.get("choices") or []),
                "choice_prompt": start_ch.get("choice_prompt") or "Choose what happens next:",
                "offline_activity": start_ch.get("offline_activity"),
                "history": [],
                "active_mission_id": None,
                "epoch": self.arbitration.stop_epoch,
                "repeat_count": 0,
                "speed_scale": speed_scale,
                "choice_timeout_ms": choice_timeout_ms,
            }
        return self._play_chapter_and_watch(session_id, speed_scale=speed_scale, choice_timeout_ms=choice_timeout_ms)

    def _get_session_for_caller(self, session_id: str, client_id: str, is_admin: bool) -> dict[str, Any]:
        with self._lock:
            s = self._sessions.get(session_id)
        if not s:
            raise ArbitrationError(404, "not_found", f"Story session '{session_id}' not found.")
        if not is_admin and s["client_id"] != client_id:
            raise ArbitrationError(403, "forbidden", "Story session belongs to another client.")
        return s

    def get_session(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        with self._lock:
            return self._public_session(s)

    def choose(
        self,
        session_id: str,
        *,
        choice_id: str,
        client_id: str,
        is_admin: bool,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        self.arbitration.check_epoch(expected_epoch)
        with self._lock:
            if s["state"] not in ("awaiting_choice", "paused_timeout", "playing_chapter"):
                raise ArbitrationError(409, "invalid_state", f"Cannot choose while story state is '{s['state']}'.")
            match = next((c for c in s["choices"] if c["choice_id"] == choice_id), None)
            if not match:
                raise ArbitrationError(400, "invalid_choice", f"Choice '{choice_id}' is not valid for this chapter.")
            # If chapter narration is still running, cancel it cleanly before branching
            old_mid = s["active_mission_id"]
            self._cancel_timer(session_id)
            s["current_chapter_id"] = match["next_chapter"]
            s["active_mission_id"] = None

        if old_mid:
            try:
                self.arbitration.cancel_mission(old_mid, client_id=client_id, is_admin=True, reason="parent_cue_branch")
            except ArbitrationError:
                pass
        return self._play_chapter_and_watch(
            session_id,
            speed_scale=s["speed_scale"],
            choice_timeout_ms=s["choice_timeout_ms"],
        )

    def repeat_clue(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        """Deterministically repeat the current chapter's clue without rerolling or altering choices."""
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        with self._lock:
            clue = s["clue"]
            if not clue:
                raise ArbitrationError(404, "no_clue", "Current chapter has no clue to repeat.")
            if s["active_mission_id"]:
                raise ArbitrationError(409, "busy", "Wait for current chapter narration to finish or pause before repeating clue.")
            s["repeat_count"] += 1
            snap = self._public_session(s)

        script = {
            "schema_version": SCRIPT_SCHEMA_VERSION,
            "script_id": f"{s['story_id']}__clue",
            "title": "Repeat Clue",
            "steps": [
                {
                    "type": "speak",
                    "role": "pato",
                    "text": clue,
                    "gesture": "curious_tilt",
                    "expression": "curious",
                    "sound": "chime",
                    "voice": s["story"].get("voice_roles", {}).get("pato", {"pitch": 1.2, "rate": 1.0, "lang": "en-US"}),
                    "duration_ms": 1800,
                }
            ],
        }
        mission = self.performer.play(
            script=script,
            client_id=s["client_id"],
            session_id=session_id,
            speed_scale=s["speed_scale"],
            visibility="public",
        )
        self.event_bus.publish(
            "story.clue.repeated",
            {"story_session_id": session_id, "clue": clue, "repeat_count": snap["repeat_count"], "mission_id": mission["mission_id"]},
            client_id=s["client_id"],
            session_id=session_id,
            mission_id=mission["mission_id"],
            visibility="public",
            epoch=mission["epoch"],
        )
        return {"session": snap, "mission": mission}

    def next_page(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        with self._lock:
            ch = self._find_chapter(s["story"], s["current_chapter_id"])
            nxt = ch.get("next_chapter")
            if not nxt:
                s["state"] = "finished"
                self._emit_state(s, "story.finished")
                return self._public_session(s)
            self._cancel_timer(session_id)
            s["current_chapter_id"] = nxt
        return self._play_chapter_and_watch(session_id, speed_scale=s["speed_scale"], choice_timeout_ms=s["choice_timeout_ms"])

    def pause(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        self._cancel_timer(session_id)
        with self._lock:
            mid = s["active_mission_id"]
            if mid:
                self.performer.pause(mid, client_id=client_id, is_admin=is_admin)
            s["state"] = "paused"
            self._emit_state(s, "story.paused")
            return self._public_session(s)

    def resume(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        with self._lock:
            mid = s["active_mission_id"]
            if mid:
                self.performer.resume(mid, client_id=client_id, is_admin=is_admin)
                s["state"] = "playing_chapter"
            elif s["choices"]:
                s["state"] = "awaiting_choice"
            self._emit_state(s, "story.resumed")
            return self._public_session(s)

    def stop(self, session_id: str, *, client_id: str, is_admin: bool) -> dict[str, Any]:
        s = self._get_session_for_caller(session_id, client_id, is_admin)
        self._cancel_timer(session_id)
        with self._lock:
            mid = s["active_mission_id"]
            s["state"] = "stopped"
            s["active_mission_id"] = None
        if mid:
            try:
                self.arbitration.cancel_mission(mid, client_id=client_id, is_admin=True, reason="story_quiet_stop")
            except ArbitrationError:
                pass
        with self._lock:
            s["epoch"] = self.arbitration.stop_epoch
            self._emit_state(s, "story.stopped")
            return self._public_session(s)
