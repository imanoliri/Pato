"""Thread-safe event bus with strict session isolation and non-replaying diagnostics buffer."""

from __future__ import annotations

import json
import queue
import threading
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from .storage import utc_now_iso

MAX_HISTORY_EVENTS = 200
SUBSCRIBER_QUEUE_SIZE = 256


@dataclass
class Subscriber:
    client_id: str
    is_admin: bool
    session_id: str | None = None
    queue: queue.Queue[dict[str, Any]] = field(default_factory=lambda: queue.Queue(maxsize=SUBSCRIBER_QUEUE_SIZE))

    def can_receive(self, event: dict[str, Any]) -> bool:
        visibility = event.get("visibility", "session")
        if visibility == "public":
            return True
        if self.session_id and event.get("session_id") and event["session_id"] != self.session_id:
            return False
        if self.is_admin:
            return True
        return event.get("client_id") == self.client_id


class EventBus:
    """Pub/sub event stream enforcing per-client isolation and zero command replay on reconnect."""

    def __init__(self, *, max_history: int = MAX_HISTORY_EVENTS) -> None:
        self._lock = threading.RLock()
        self._seq = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=max_history)
        self._subscribers: list[Subscriber] = []

    def publish(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        client_id: str | None = None,
        session_id: str | None = None,
        mission_id: str | None = None,
        visibility: str = "session",
        epoch: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            event: dict[str, Any] = {
                "seq": self._seq,
                "event_id": f"evt-{self._seq}",
                "ts": utc_now_iso(),
                "type": event_type,
                "visibility": "public" if visibility == "public" else "session",
                "client_id": client_id,
                "session_id": session_id,
                "mission_id": mission_id,
                "epoch": epoch,
                "payload": dict(payload or {}),
            }
            self._history.append(event)
            subs = list(self._subscribers)

        for sub in subs:
            if not sub.can_receive(event):
                continue
            try:
                sub.queue.put_nowait(event)
            except queue.Full:
                try:
                    sub.queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    sub.queue.put_nowait(event)
                except queue.Full:
                    pass
        return event

    def subscribe(
        self,
        *,
        client_id: str,
        is_admin: bool = False,
        session_id: str | None = None,
    ) -> Subscriber:
        sub = Subscriber(client_id=client_id, is_admin=is_admin, session_id=session_id)
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            try:
                self._subscribers.remove(sub)
            except ValueError:
                pass

    def history_since(
        self,
        last_seq: int,
        *,
        client_id: str,
        is_admin: bool = False,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return bounded diagnostic history only. Marked ``replayed=True``; never re-dispatches commands."""
        probe = Subscriber(client_id=client_id, is_admin=is_admin, session_id=session_id)
        with self._lock:
            items = [e for e in self._history if e["seq"] > last_seq and probe.can_receive(e)]
        out: list[dict[str, Any]] = []
        for item in items:
            copy = dict(item)
            copy["replayed"] = True
            copy["command_replay"] = False
            out.append(copy)
        return out

    def recent_for_client(
        self,
        *,
        client_id: str,
        is_admin: bool = False,
        session_id: str | None = None,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        probe = Subscriber(client_id=client_id, is_admin=is_admin, session_id=session_id)
        with self._lock:
            items = [e for e in self._history if probe.can_receive(e)]
        return items[-max(1, limit):]


def format_sse(event: dict[str, Any]) -> bytes:
    data = json.dumps(event, separators=(",", ":"))
    event_id = event.get("seq", "")
    event_type = event.get("type", "message")
    return f"id: {event_id}\nevent: {event_type}\ndata: {data}\n\n".encode("utf-8")
