"""Bounded, SSRF-safe story loader for JSON (pato.story.v1), Markdown/text, and safe URLs."""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.parse import urlparse

from .arbitration import ArbitrationError
from .performer import VALID_EXPRESSIONS, VALID_GESTURES, VALID_SOUNDS

STORY_SCHEMA_VERSION = "pato.story.v1"
MAX_STORY_BYTES = 256 * 1024  # 256 KiB
MAX_CHAPTERS = 40
MAX_BEATS = 60
MAX_CHOICES = 8
URL_TIMEOUT_S = 5.0

_ROLE_RE = re.compile(r"^\[role:\s*([A-Za-z0-9_-]{1,32})\]\s*(.*)$", re.IGNORECASE)
_GESTURE_RE = re.compile(r"^\[gesture:\s*([A-Za-z0-9_-]{1,32})\]\s*(.*)$", re.IGNORECASE)
_CLUE_RE = re.compile(r"^\[clue\]\s*(.+)$", re.IGNORECASE)
_CHOICE_RE = re.compile(r"^\[choice:\s*([A-Za-z0-9_-]{1,40})\s*\|\s*([^|>\n]+?)\s*->\s*([A-Za-z0-9_-]{1,48})\]\s*$", re.IGNORECASE)
_OFFLINE_RE = re.compile(r"^\[offline\]\s*(.+)$", re.IGNORECASE)


def _slug(value: str, fallback: str = "story") -> str:
    chars = [ch.lower() if ch.isalnum() else "_" for ch in (value or "").strip()]
    clean = "".join(chars).strip("_")
    while "__" in clean:
        clean = clean.replace("__", "_")
    return (clean[:64] or fallback)


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_safe_url(url: str, *, resolver: Callable[..., list[Any]] | None = None) -> str:
    """Allow http/https only and reject loopback, private, link-local, multicast, or reserved IPs."""
    clean = (url or "").strip()
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ArbitrationError(400, "unsafe_url", "Only http:// and https:// URLs with a valid hostname are allowed.")
    host = parsed.hostname.strip().lower()
    if host in ("localhost", "localhost.localdomain") or host.endswith(".local"):
        raise ArbitrationError(400, "unsafe_url", "Local and private hostnames are blocked.")
    # Direct IP literal check
    try:
        ipaddress.ip_address(host)
        if not _is_public_ip(host):
            raise ArbitrationError(400, "unsafe_url", "Private or loopback IP addresses are blocked.")
        return clean
    except ValueError:
        pass

    resolve_fn = resolver or socket.getaddrinfo
    try:
        infos = resolve_fn(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except OSError as exc:
        raise ArbitrationError(400, "url_unreachable", f"Could not resolve hostname: {exc}") from exc
    if not infos:
        raise ArbitrationError(400, "url_unreachable", "Hostname resolved to no addresses.")
    for info in infos:
        sockaddr = info[4]
        if not sockaddr or not _is_public_ip(str(sockaddr[0])):
            raise ArbitrationError(400, "unsafe_url", "URL resolves to a non-public IP address.")
    return clean


def _normalize_voice_roles(raw: Any) -> dict[str, dict[str, Any]]:
    defaults = {
        "narrator": {"pitch": 0.96, "rate": 0.94, "lang": "en-US"},
        "pato": {"pitch": 1.2, "rate": 1.04, "lang": "en-US"},
    }
    if not isinstance(raw, dict):
        return defaults
    out: dict[str, dict[str, Any]] = {}
    for role, cfg in raw.items():
        if not isinstance(cfg, dict):
            continue
        rid = _slug(str(role), "narrator")
        pitch = max(0.5, min(2.0, float(cfg.get("pitch", 1.0))))
        rate = max(0.5, min(2.0, float(cfg.get("rate", 1.0))))
        out[rid] = {"pitch": round(pitch, 2), "rate": round(rate, 2), "lang": str(cfg.get("lang", "en-US"))[:20]}
    for k, v in defaults.items():
        out.setdefault(k, v)
    return out


def validate_story(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ArbitrationError(400, "invalid_story", "Story document must be a JSON object.")
    errors: list[str] = []
    if raw.get("schema_version") != STORY_SCHEMA_VERSION:
        errors.append(f"schema_version must be '{STORY_SCHEMA_VERSION}'")
    title = str(raw.get("title") or "").strip()
    if not title or len(title) > 120:
        errors.append("title must be non-empty (<= 120 chars)")
    story_id = _slug(str(raw.get("story_id") or title), "story")
    voice_roles = _normalize_voice_roles(raw.get("voice_roles"))

    raw_chapters = raw.get("chapters")
    if not isinstance(raw_chapters, list) or not (1 <= len(raw_chapters) <= MAX_CHAPTERS):
        errors.append(f"chapters must contain 1..{MAX_CHAPTERS} items")
        raw_chapters = []

    chapters: list[dict[str, Any]] = []
    chapter_ids: set[str] = set()
    for ci, ch in enumerate(raw_chapters):
        if not isinstance(ch, dict):
            errors.append(f"chapter[{ci}] must be an object")
            continue
        cid = _slug(str(ch.get("chapter_id") or f"chapter_{ci + 1}"), f"chapter_{ci + 1}")
        if cid in chapter_ids:
            errors.append(f"duplicate chapter_id '{cid}'")
        chapter_ids.add(cid)

        raw_beats = ch.get("beats") or []
        if not isinstance(raw_beats, list) or not (1 <= len(raw_beats) <= MAX_BEATS):
            errors.append(f"chapter '{cid}' beats must contain 1..{MAX_BEATS} items")
            raw_beats = []
        beats: list[dict[str, Any]] = []
        for bi, beat in enumerate(raw_beats):
            if not isinstance(beat, dict):
                errors.append(f"chapter '{cid}' beat[{bi}] must be an object")
                continue
            text = str(beat.get("text") or "").strip()
            if not text or len(text) > 1000:
                errors.append(f"chapter '{cid}' beat[{bi}].text must be non-empty (<= 1000 chars)")
            role = _slug(str(beat.get("role") or "narrator"), "narrator")
            gesture = str(beat.get("gesture") or "nod").strip()
            if gesture not in VALID_GESTURES:
                gesture = "nod"
            expression = str(beat.get("expression") or "calm").strip()
            if expression not in VALID_EXPRESSIONS:
                expression = "calm"
            sound = str(beat.get("sound") or "").strip()
            if sound and sound not in VALID_SOUNDS:
                sound = ""
            dur_ms = max(100, min(int(beat.get("duration_ms", 1600)), 30000))
            norm_beat: dict[str, Any] = {
                "role": role,
                "text": text,
                "gesture": gesture,
                "expression": expression,
                "duration_ms": dur_ms,
                "is_clue": bool(beat.get("is_clue", False)),
            }
            if sound:
                norm_beat["sound"] = sound
            beats.append(norm_beat)

        raw_choices = ch.get("choices") or []
        if not isinstance(raw_choices, list) or len(raw_choices) > MAX_CHOICES:
            errors.append(f"chapter '{cid}' choices must be a list of <= {MAX_CHOICES} entries")
            raw_choices = []
        choices: list[dict[str, str]] = []
        for cji, choice in enumerate(raw_choices):
            if not isinstance(choice, dict):
                errors.append(f"chapter '{cid}' choice[{cji}] must be an object")
                continue
            chid = _slug(str(choice.get("choice_id") or f"choice_{cji + 1}"), f"choice_{cji + 1}")
            label = str(choice.get("label") or chid).strip()[:120]
            nxt = _slug(str(choice.get("next_chapter") or ""), "")
            if not nxt:
                errors.append(f"chapter '{cid}' choice '{chid}' requires next_chapter")
            choices.append({"choice_id": chid, "label": label, "next_chapter": nxt})

        clue_text = str(ch.get("clue") or "").strip()[:600]
        if not clue_text:
            clue_beats = [b["text"] for b in beats if b.get("is_clue")]
            clue_text = " ".join(clue_beats)[:600]

        next_ch = _slug(str(ch.get("next_chapter") or ""), "") if ch.get("next_chapter") else ""
        offline = ch.get("offline_activity")
        norm_offline = None
        if isinstance(offline, dict) and str(offline.get("prompt") or "").strip():
            norm_offline = {
                "title": str(offline.get("title") or "Offline Activity")[:100],
                "prompt": str(offline.get("prompt"))[:500],
            }
        elif isinstance(offline, str) and offline.strip():
            norm_offline = {"title": "Offline Activity", "prompt": offline.strip()[:500]}

        chapters.append(
            {
                "chapter_id": cid,
                "title": str(ch.get("title") or cid)[:120],
                "beats": beats,
                "clue": clue_text,
                "choices": choices,
                "next_chapter": next_ch or None,
                "manual_page_turn": bool(ch.get("manual_page_turn", False)),
                "choice_prompt": str(ch.get("choice_prompt") or "Choose what happens next:")[:200],
                "choice_timeout_ms": max(200, min(int(ch.get("choice_timeout_ms", 120000)), 600000)),
                "offline_activity": norm_offline,
            }
        )

    # Validate branch targets exist
    for ch in chapters:
        for choice in ch["choices"]:
            if choice["next_chapter"] not in chapter_ids:
                errors.append(f"chapter '{ch['chapter_id']}' choice '{choice['choice_id']}' points to unknown chapter '{choice['next_chapter']}'")
        if ch["next_chapter"] and ch["next_chapter"] not in chapter_ids:
            errors.append(f"chapter '{ch['chapter_id']}' next_chapter '{ch['next_chapter']}' does not exist")

    if errors:
        raise ArbitrationError(400, "invalid_story", "Story validation failed.", validation_errors=errors)

    start_id = _slug(str(raw.get("start_chapter") or chapters[0]["chapter_id"]), chapters[0]["chapter_id"])
    if start_id not in chapter_ids:
        start_id = chapters[0]["chapter_id"]

    return {
        "schema_version": STORY_SCHEMA_VERSION,
        "story_id": story_id,
        "title": title,
        "description": str(raw.get("description") or "")[:300],
        "voice_roles": voice_roles,
        "start_chapter": start_id,
        "chapters": chapters,
    }


def parse_story_text(text: str, *, title: str = "Imported Story", story_id: str | None = None) -> dict[str, Any]:
    """Parse structured Markdown/text into a validated ``pato.story.v1`` document."""
    raw_bytes = (text or "").encode("utf-8")
    if len(raw_bytes) > MAX_STORY_BYTES:
        raise ArbitrationError(413, "story_too_large", f"Story exceeds maximum size of {MAX_STORY_BYTES} bytes.")
    lines = text.splitlines()
    chapters: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    active_role = "narrator"
    active_gesture = "nod"

    def _ensure_chapter(heading: str) -> dict[str, Any]:
        nonlocal current
        ch = {
            "chapter_id": _slug(heading, f"chapter_{len(chapters) + 1}"),
            "title": heading.strip()[:120] or f"Chapter {len(chapters) + 1}",
            "beats": [],
            "clue": "",
            "choices": [],
        }
        chapters.append(ch)
        current = ch
        return ch

    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            _ensure_chapter(line.lstrip("#").strip())
            continue
        if current is None:
            _ensure_chapter(title)

        rm = _ROLE_RE.match(line)
        if rm:
            active_role = _slug(rm.group(1), "narrator")
            rest = rm.group(2).strip()
            if rest:
                current["beats"].append({"role": active_role, "text": rest, "gesture": active_gesture})
            continue
        gm = _GESTURE_RE.match(line)
        if gm:
            g = gm.group(1).strip().lower()
            active_gesture = g if g in VALID_GESTURES else "nod"
            rest = gm.group(2).strip()
            if rest:
                current["beats"].append({"role": active_role, "text": rest, "gesture": active_gesture})
            continue
        cm = _CLUE_RE.match(line)
        if cm:
            clue_text = cm.group(1).strip()
            current["clue"] = clue_text
            current["beats"].append({"role": active_role, "text": clue_text, "gesture": "curious_tilt", "is_clue": True})
            continue
        chm = _CHOICE_RE.match(line)
        if chm:
            current["choices"].append(
                {
                    "choice_id": chm.group(1).strip(),
                    "label": chm.group(2).strip(),
                    "next_chapter": chm.group(3).strip(),
                }
            )
            continue
        om = _OFFLINE_RE.match(line)
        if om:
            prompt = om.group(1).strip()
            current["offline_activity"] = {"title": "Offline Activity", "prompt": prompt}
            if not current["beats"]:
                current["beats"].append({"role": active_role, "text": prompt, "gesture": "happy_hop", "expression": "happy"})
            continue

        current["beats"].append({"role": active_role, "text": line, "gesture": active_gesture})

    if not chapters:
        raise ArbitrationError(400, "invalid_story", "Story text contained no chapters or lines.")
    return validate_story(
        {
            "schema_version": STORY_SCHEMA_VERSION,
            "story_id": story_id or _slug(title, "imported_story"),
            "title": title,
            "chapters": chapters,
        }
    )


def parse_story_payload(content: str, *, fmt: str = "auto", title: str = "Imported Story") -> dict[str, Any]:
    encoded = (content or "").encode("utf-8")
    if len(encoded) > MAX_STORY_BYTES:
        raise ArbitrationError(413, "story_too_large", f"Story exceeds maximum size of {MAX_STORY_BYTES} bytes.")
    stripped = (content or "").lstrip()
    if fmt == "json" or (fmt == "auto" and stripped.startswith("{")):
        try:
            doc = json.loads(content)
        except json.JSONDecodeError as exc:
            raise ArbitrationError(400, "invalid_json", f"Invalid story JSON: {exc}") from exc
        return validate_story(doc)
    return parse_story_text(content, title=title)


def import_story_from_url(
    url: str,
    *,
    fetcher: Callable[[str, int, float], bytes] | None = None,
    resolver: Callable[..., list[Any]] | None = None,
) -> dict[str, Any]:
    safe_url = validate_safe_url(url, resolver=resolver)

    def _default_fetch(target_url: str, max_bytes: int, timeout_s: float) -> bytes:
        req = urllib.request.Request(target_url, headers={"User-Agent": "PatoStoryLoader/0.1"})
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                data = resp.read(max_bytes + 1)
        except (urllib.error.URLError, OSError) as exc:
            raise ArbitrationError(400, "url_unreachable", f"Failed to fetch story URL: {exc}") from exc
        if len(data) > max_bytes:
            raise ArbitrationError(413, "story_too_large", f"Remote story exceeds {max_bytes} bytes.")
        return data

    fn = fetcher or _default_fetch
    raw_bytes = fn(safe_url, MAX_STORY_BYTES, URL_TIMEOUT_S)
    if len(raw_bytes) > MAX_STORY_BYTES:
        raise ArbitrationError(413, "story_too_large", f"Remote story exceeds {MAX_STORY_BYTES} bytes.")
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ArbitrationError(400, "invalid_encoding", "Story URL must serve UTF-8 text or JSON.") from exc
    return parse_story_payload(text, fmt="auto", title="Imported URL Story")
