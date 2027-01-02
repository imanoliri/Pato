"""Pluggable conversation providers (deterministic local, external agent handoff, optional webhook)."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from typing import Any

from .story_loader import validate_safe_url


class ProviderError(RuntimeError):
    """Raised when a conversation provider is unavailable or fails."""


class ConversationProvider(ABC):
    provider_id: str = "unknown"
    description: str = ""
    requires_external: bool = False

    def describe(self) -> dict[str, Any]:
        return {
            "provider_id": self.provider_id,
            "description": self.description,
            "requires_external": self.requires_external,
        }

    @abstractmethod
    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict[str, Any]) -> dict[str, Any]:
        """Return normalized reply spec: {text, gesture, expression, sound?, voice?}."""


class DeterministicLocalProvider(ConversationProvider):
    """Standalone zero-cloud, zero-LLM provider for deterministic demos and explicit local fallback."""

    provider_id = "deterministic_local"
    description = "Built-in standalone reply engine (no cloud or LLM required)."
    requires_external = False

    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict[str, Any]) -> dict[str, Any]:
        low = text.lower()
        if "hello" in low or "hi " in low or low.strip() == "hi":
            return {
                "text": "Quack! Hello there! It is nice to talk with you.",
                "gesture": "wave",
                "expression": "happy",
                "sound": "quack",
                "voice": {"pitch": 1.22, "rate": 1.04, "lang": "en-US"},
            }
        if "dragon" in low:
            return {
                "text": "Oh! A friendly dragon? Let's listen for clues and wave our wings!",
                "gesture": "flap",
                "expression": "excited",
                "sound": "sparkle",
                "voice": {"pitch": 1.18, "rate": 1.02, "lang": "en-US"},
            }
        if "bye" in low or "stop" in low or "sleep" in low:
            return {
                "text": "Gentle waves and sleepy feathers. See you next time!",
                "gesture": "sleepy",
                "expression": "calm",
                "sound": "gentle_bell",
                "voice": {"pitch": 1.05, "rate": 0.92, "lang": "en-US"},
            }
        if "?" in text:
            return {
                "text": f"Quack! That is a curious question about {text[:60].rstrip('?')}. Let's explore together!",
                "gesture": "curious_tilt",
                "expression": "curious",
                "sound": "chime",
                "voice": {"pitch": 1.2, "rate": 1.0, "lang": "en-US"},
            }
        return {
            "text": f"Quack! I heard: {text[:120]}.",
            "gesture": "nod",
            "expression": "happy",
            "sound": "quack",
            "voice": {"pitch": 1.2, "rate": 1.02, "lang": "en-US"},
        }


class ExternalAgentProvider(ConversationProvider):
    """Async handoff mode: emits session-scoped conversation.utterance and awaits /reply."""

    provider_id = "external_agent"
    description = "Routes utterances to an authenticated external client session via SSE + /reply."
    requires_external = True

    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict[str, Any]) -> dict[str, Any]:
        raise ProviderError("ExternalAgentProvider handles replies asynchronously via /reply.")


class WebhookProvider(ConversationProvider):
    """Optional HTTP POST provider with SSRF validation and bounded timeout."""

    provider_id = "webhook"
    description = "Optional external HTTPS webhook provider (SSRF-checked)."
    requires_external = True

    def __init__(self, url: str = "", timeout_s: float = 4.0) -> None:
        self.url = url.strip()
        self.timeout_s = max(0.5, min(float(timeout_s), 10.0))

    def generate_reply(self, *, session_id: str, turn_id: str, text: str, context: dict[str, Any]) -> dict[str, Any]:
        if not self.url:
            raise ProviderError("No webhook URL configured.")
        safe = validate_safe_url(self.url)
        body = json.dumps({"session_id": session_id, "turn_id": turn_id, "text": text, "context": context}).encode("utf-8")
        req = urllib.request.Request(safe, data=body, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read(65536).decode("utf-8"))
        except (urllib.error.URLError, OSError, json.JSONDecodeError) as exc:
            raise ProviderError(f"Webhook provider failed: {exc}") from exc
        reply_text = str(data.get("text") or "").strip()
        if not reply_text:
            raise ProviderError("Webhook provider returned empty reply.")
        return {
            "text": reply_text[:500],
            "gesture": str(data.get("gesture") or "nod"),
            "expression": str(data.get("expression") or "happy"),
            "sound": str(data.get("sound") or "") or None,
            "voice": data.get("voice") if isinstance(data.get("voice"), dict) else {"pitch": 1.15, "rate": 1.0, "lang": "en-US"},
        }


def default_providers() -> dict[str, ConversationProvider]:
    det = DeterministicLocalProvider()
    ext = ExternalAgentProvider()
    out: dict[str, ConversationProvider] = {
        det.provider_id: det,
        ext.provider_id: ext,
    }
    webhook_url = os.environ.get("PATO_CONVERSATION_WEBHOOK_URL", "").strip()
    if webhook_url:
        wh = WebhookProvider(url=webhook_url)
        out[wh.provider_id] = wh
    return out
