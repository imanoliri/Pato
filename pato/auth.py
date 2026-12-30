"""Token-based authentication and scoped client identities for Pato."""

from __future__ import annotations

import hmac
import secrets
import threading
from dataclasses import dataclass
from typing import Any

from .storage import PrivateStore, utc_now_iso

ALL_SCOPES = ("perform", "story", "conversation", "playground", "navigate", "companion", "stop", "admin")
LOCAL_UI_CLIENT_ID = "local-ui"
TOKENS_FILE = "tokens.json"


@dataclass(frozen=True)
class ClientIdentity:
    client_id: str
    scopes: frozenset[str]

    @property
    def is_admin(self) -> bool:
        return "admin" in self.scopes

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "admin" in self.scopes

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "client_id": self.client_id,
            "scopes": sorted(self.scopes),
            "is_admin": self.is_admin,
        }


class AuthManager:
    """Stores hashed-free 0600 client tokens in ``$PATO_DATA_DIR/tokens.json``."""

    def __init__(self, store: PrivateStore) -> None:
        self.store = store
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}
        self._load_or_bootstrap()

    def _load_or_bootstrap(self) -> None:
        with self._lock:
            raw = self.store.read_json(TOKENS_FILE, default=None)
            if isinstance(raw, dict) and isinstance(raw.get("clients"), dict):
                self._records = raw["clients"]
            else:
                self._records = {}
            if LOCAL_UI_CLIENT_ID not in self._records:
                self._records[LOCAL_UI_CLIENT_ID] = {
                    "token": secrets.token_urlsafe(32),
                    "scopes": list(ALL_SCOPES),
                    "created_at": utc_now_iso(),
                }
                self._save()

    def _save(self) -> None:
        self.store.write_json_atomic(
            TOKENS_FILE,
            {"schema_version": "pato.tokens.v1", "clients": self._records},
            mode=0o600,
        )

    def get_local_ui_token(self) -> str:
        with self._lock:
            rec = self._records.get(LOCAL_UI_CLIENT_ID)
            if not rec:
                raise RuntimeError("local-ui token missing")
            return str(rec["token"])

    def create_token(self, client_id: str, scopes: list[str] | tuple[str, ...]) -> dict[str, Any]:
        clean_id = self.store.validate_id(client_id, "client_id")
        valid_scopes = sorted({s.strip() for s in scopes if s.strip() in ALL_SCOPES})
        if not valid_scopes:
            raise ValueError(f"At least one valid scope required: {', '.join(ALL_SCOPES)}")
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._records[clean_id] = {
                "token": token,
                "scopes": valid_scopes,
                "created_at": utc_now_iso(),
            }
            self._save()
        return {"client_id": clean_id, "scopes": valid_scopes, "token": token}

    def list_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {
                    "client_id": cid,
                    "scopes": sorted(rec.get("scopes", [])),
                    "created_at": rec.get("created_at"),
                }
                for cid, rec in sorted(self._records.items())
            ]

    def authenticate(self, candidate: str | None) -> ClientIdentity | None:
        if not candidate:
            return None
        supplied = candidate.strip()
        if not supplied:
            return None
        with self._lock:
            matched: ClientIdentity | None = None
            for cid, rec in self._records.items():
                stored = str(rec.get("token", ""))
                if stored and hmac.compare_digest(supplied, stored):
                    matched = ClientIdentity(
                        client_id=cid,
                        scopes=frozenset(rec.get("scopes", [])),
                    )
            return matched

    @staticmethod
    def extract_token_from_headers(
        auth_header: str | None,
        x_token_header: str | None,
        query_token: str | None = None,
        *,
        allow_query: bool = False,
    ) -> str | None:
        if auth_header:
            parts = auth_header.strip().split(None, 1)
            if len(parts) == 2 and parts[0].lower() == "bearer":
                return parts[1].strip()
        if x_token_header and x_token_header.strip():
            return x_token_header.strip()
        if allow_query and query_token and query_token.strip():
            return query_token.strip()
        return None
