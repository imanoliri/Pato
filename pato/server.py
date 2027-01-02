"""Standalone local HTTP + SSE server for Pato."""

from __future__ import annotations

import json
import math
import mimetypes
import os
import queue
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import __version__
from .adapters import TargetAdapter, build_adapter
from .arbitration import ArbitrationError, ArbitrationManager
from .auth import AuthManager, ClientIdentity
from .companion import CompanionEnergyManager
from .conversation import ConversationManager
from .events import EventBus, format_sse
from .explorer import ExplorerEngine
from .performer import PerformerEngine
from .playground import PlaygroundEngine
from .storyteller import StorytellerEngine
from .storage import PrivateStore, default_repo_root, utc_now_iso

MAX_REQUEST_BODY_BYTES = 512 * 1024  # 512 KiB
_MISSION_RE = re.compile(r"^/api/missions/([A-Za-z0-9_.-]+)$")
_MISSION_CANCEL_RE = re.compile(r"^/api/missions/([A-Za-z0-9_.-]+)/cancel$")
_PERF_SCRIPT_RE = re.compile(r"^/api/performer/scripts/([A-Za-z0-9_.-]+)$")
_PERF_ACTION_RE = re.compile(r"^/api/performer/missions/([A-Za-z0-9_.-]+)/(pause|resume|cue|cancel)$")
_STORY_ID_RE = re.compile(r"^/api/stories/([A-Za-z0-9_.-]+)$")
_STORY_SESSION_RE = re.compile(r"^/api/stories/sessions/([A-Za-z0-9_.-]+)$")
_STORY_ACTION_RE = re.compile(r"^/api/stories/sessions/([A-Za-z0-9_.-]+)/(choose|repeat-clue|next|pause|resume|stop)$")
_CONV_SESSION_RE = re.compile(r"^/api/conversation/sessions/([A-Za-z0-9_.-]+)$")
_CONV_ACTION_RE = re.compile(r"^/api/conversation/sessions/([A-Za-z0-9_.-]+)/(mic|utterance|reply|close|disconnect|provider-loss)$")
_PG_ACTIVITY_RE = re.compile(r"^/api/playground/activities/([A-Za-z0-9_.-]+)$")
_PG_SESSION_RE = re.compile(r"^/api/playground/sessions/([A-Za-z0-9_.-]+)$")
_PG_ACTION_RE = re.compile(r"^/api/playground/sessions/([A-Za-z0-9_.-]+)/(repeat-clue|hint|advance|pause|resume|abandon|voice|voice-cue)$")
_EXP_MAP_RE = re.compile(r"^/api/explorer/maps/([A-Za-z0-9_.-]+)$")
_EXP_MAP_SELECT_RE = re.compile(r"^/api/explorer/maps/([A-Za-z0-9_.-]+)/select$")
_EXP_MAP_DESTS_RE = re.compile(r"^/api/explorer/maps/([A-Za-z0-9_.-]+)/destinations$")
_EXP_MAP_DEST_DEL_RE = re.compile(r"^/api/explorer/maps/([A-Za-z0-9_.-]+)/destinations/([A-Za-z0-9_.-]+)$")
_EXP_NAV_HB_RE = re.compile(r"^/api/explorer/navigate/([A-Za-z0-9_.-]+)/heartbeat$")
_COMP_RH_JOB_RE = re.compile(r"^/api/companion/return-home/([A-Za-z0-9_.-]+)$")


class PatoApp:
    """Wires Pato core components together without any external service dependency."""

    def __init__(
        self,
        *,
        data_dir: Path | str | None = None,
        target: str = "virtual",
        sim_endpoint: str | None = None,
        sim_backend: str | None = None,
        web_dir: Path | None = None,
        allow_in_repo_data_dir: bool = False,
        embed_origins: list[str] | None = None,
        allow_local_ui_bootstrap: bool = True,
    ) -> None:
        self.store = PrivateStore(data_dir=data_dir, allow_in_repo=allow_in_repo_data_dir)
        self.auth = AuthManager(self.store)
        self.adapter: TargetAdapter = build_adapter(target, sim_endpoint=sim_endpoint, sim_backend=sim_backend)
        self.event_bus = EventBus()
        self.arbitration = ArbitrationManager(self.store, self.event_bus, self.adapter)
        self.performer = PerformerEngine(self.store, self.arbitration, self.event_bus, self.adapter)
        self.storyteller = StorytellerEngine(self.store, self.performer, self.arbitration, self.event_bus)
        self.conversation = ConversationManager(self.performer, self.arbitration, self.event_bus)
        self.playground = PlaygroundEngine(
            self.store,
            self.storyteller,
            self.performer,
            self.arbitration,
            self.event_bus,
            conversation=self.conversation,
        )
        self.explorer = ExplorerEngine(self.store, self.arbitration, self.event_bus, self.adapter)
        self.companion = CompanionEnergyManager(self.store, self.arbitration, self.event_bus, self.adapter, self.explorer)
        self.explorer.set_companion(self.companion)
        self.web_dir = (web_dir or (default_repo_root() / "web")).resolve()
        self.embed_origins = embed_origins or self._read_embed_origins()
        self.allow_local_ui_bootstrap = allow_local_ui_bootstrap and os.environ.get("PATO_REQUIRE_EXPLICIT_TOKEN") != "1"
        self.shutdown_event = threading.Event()

    @staticmethod
    def _read_embed_origins() -> list[str]:
        raw = os.environ.get("PATO_EMBED_ORIGINS", "").strip()
        if not raw:
            return []
        return [item.strip() for item in raw.split(",") if item.strip()]


class PatoHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, server_address: tuple[str, int], app: PatoApp) -> None:
        self.app = app
        super().__init__(server_address, PatoRequestHandler)

    def shutdown(self) -> None:
        self.app.shutdown_event.set()
        super().shutdown()


class PatoRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        if os.environ.get("PATO_QUIET") == "1":
            return
        super().log_message(format, *args)

    @property
    def app(self) -> PatoApp:
        return self.server.app  # type: ignore[attr-defined]

    def _frame_ancestors_csp(self) -> str:
        origins = ["'self'", *self.app.embed_origins]
        return f"frame-ancestors {' '.join(origins)}"

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self._frame_ancestors_csp())
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_bytes(self, status: int, data: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy", self._frame_ancestors_csp())
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise ArbitrationError(400, "invalid_body", "Invalid Content-Length header.")
        if length < 0 or length > MAX_REQUEST_BODY_BYTES:
            raise ArbitrationError(413, "payload_too_large", "Request body exceeds maximum allowed size.")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ArbitrationError(400, "invalid_json", "Request body must be valid JSON.") from exc
        if not isinstance(parsed, dict):
            raise ArbitrationError(400, "invalid_json", "Request body must be a JSON object.")
        return parsed

    def _authenticate(self, *, allow_query: bool = False, query: dict[str, list[str]] | None = None) -> ClientIdentity | None:
        q_token = None
        if allow_query and query:
            vals = query.get("token")
            if vals:
                q_token = vals[0]
        candidate = self.app.auth.extract_token_from_headers(
            self.headers.get("Authorization"),
            self.headers.get("X-Pato-Token"),
            q_token,
            allow_query=allow_query,
        )
        identity = self.app.auth.authenticate(candidate)
        if identity is None:
            self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "unauthorized", "message": "Valid bearer token required."})
            return None
        return identity

    def _require_scope(self, identity: ClientIdentity, scope: str) -> bool:
        if identity.has_scope(scope):
            return True
        self._send_json(
            HTTPStatus.FORBIDDEN,
            {"error": "forbidden", "message": f"Missing required scope: {scope}"},
        )
        return False

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(HTTPStatus.NO_CONTENT)
        self.send_header("Allow", "GET, POST, DELETE, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)

        if path == "/api/health":
            state = self.app.arbitration.current_state()
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "service": "pato",
                    "version": __version__,
                    "ts": utc_now_iso(),
                    "target": state["target"],
                    "mode": state["mode"],
                    "stop_epoch": state["stop_epoch"],
                    "busy": state["busy"],
                    "standalone": True,
                    "requires_llm": False,
                    "requires_cloud": False,
                },
            )
            return

        if path == "/api/capabilities":
            caps = self.app.adapter.describe_capabilities()
            caps["stop_epoch"] = self.app.arbitration.stop_epoch
            caps["version"] = __version__
            self._send_json(HTTPStatus.OK, caps)
            return

        if path == "/api/ui/bootstrap":
            if not self.app.allow_local_ui_bootstrap:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "bootstrap_disabled", "message": "Explicit token required."})
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "token": self.app.auth.get_local_ui_token(),
                    "client_id": "local-ui",
                    "target": self.app.adapter.target_id,
                    "mode": self.app.adapter.target_mode,
                    "stop_epoch": self.app.arbitration.stop_epoch,
                },
            )
            return

        if path == "/api/auth/session":
            identity = self._authenticate()
            if not identity:
                return
            self._send_json(HTTPStatus.OK, identity.to_public_dict())
            return

        if path == "/api/storage/status":
            identity = self._authenticate()
            if not identity:
                return
            self._send_json(HTTPStatus.OK, self.app.store.status())
            return

        if path == "/api/state":
            identity = self._authenticate()
            if not identity:
                return
            self._send_json(HTTPStatus.OK, self.app.arbitration.current_state())
            return

        if path == "/api/robot/state":
            identity = self._authenticate()
            if not identity:
                return
            state = self.app.arbitration.current_state()
            telemetry_fn = getattr(self.app.adapter, "telemetry", None)
            if callable(telemetry_fn):
                peek = str((query.get("peek") or ["0"])[0]).lower() in ("1", "true", "yes")
                try:
                    import inspect
                    sig = inspect.signature(telemetry_fn)
                    if "peek" in sig.parameters:
                        telem = telemetry_fn(peek=peek)
                    else:
                        telem = telemetry_fn()
                except Exception as exc:
                    self._send_json(
                        HTTPStatus.BAD_GATEWAY,
                        {"error": "simulator_error", "message": f"Failed to read robot state: {exc}"},
                    )
                    return
                telem["stop_epoch"] = state["stop_epoch"]
                telem["arbitration_busy"] = state["busy"]
                telem["active_mission"] = state["active_mission"]
                self._send_json(HTTPStatus.OK, telem)
                return
            self._send_json(
                HTTPStatus.OK,
                {
                    "ok": True,
                    "target": self.app.adapter.target_id,
                    "mode": self.app.adapter.target_mode,
                    "evidence_class": self.app.adapter.target_mode,
                    "physics_available": False,
                    "stop_epoch": state["stop_epoch"],
                    "arbitration_busy": state["busy"],
                    "active_mission": state["active_mission"],
                    "note": "No physics simulator or physical robot attached.",
                },
            )
            return

        if path == "/api/simulator/camera":
            identity = self._authenticate(allow_query=True, query=query)
            if not identity:
                return
            cam_fn = getattr(self.app.adapter, "camera", None)
            if not callable(cam_fn):
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "simulator_camera_unavailable",
                        "message": "Simulator camera requires --target simulator --sim-backend microduck-mcp.",
                    },
                )
                return
            view = str((query.get("view") or ["follow"])[0])
            fmt = str((query.get("format") or ["png"])[0]).lower()
            try:
                width = int((query.get("width") or ["320"])[0])
                height = int((query.get("height") or ["240"])[0])
                distance = float((query.get("distance") or ["0.8"])[0])
                frame = cam_fn(view=view, width=width, height=height, distance=distance)
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": "simulator_camera_error", "message": f"Camera render failed: {exc}"},
                )
                return
            if fmt == "json":
                self._send_json(HTTPStatus.OK, {k: v for k, v in frame.items() if k != "png_bytes"})
            else:
                self._send_bytes(HTTPStatus.OK, frame["png_bytes"], "image/png")
            return

        if path == "/api/simulator/telemetry":
            identity = self._authenticate()
            if not identity:
                return
            telemetry_fn = getattr(self.app.adapter, "telemetry", None)
            if not callable(telemetry_fn):
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "simulator_unavailable",
                        "message": "Simulator telemetry is available only when --target simulator --sim-endpoint host:port is active.",
                    },
                )
                return
            try:
                self._send_json(HTTPStatus.OK, telemetry_fn())
            except Exception as exc:
                self._send_json(
                    HTTPStatus.BAD_GATEWAY,
                    {"error": "simulator_error", "message": f"Failed to read simulator telemetry: {exc}"},
                )
            return

        if path == "/api/missions":
            identity = self._authenticate()
            if not identity:
                return
            limit = 25
            if "limit" in query:
                try:
                    limit = int(query["limit"][0])
                except ValueError:
                    limit = 25
            missions = self.app.arbitration.list_missions(
                client_id=identity.client_id,
                is_admin=identity.is_admin,
                limit=limit,
            )
            self._send_json(HTTPStatus.OK, {"missions": missions, "stop_epoch": self.app.arbitration.stop_epoch})
            return

        m_match = _MISSION_RE.match(path)
        if m_match:
            identity = self._authenticate()
            if not identity:
                return
            try:
                mission = self.app.arbitration.get_mission(
                    m_match.group(1),
                    client_id=identity.client_id,
                    is_admin=identity.is_admin,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"mission": mission})
            return

        if path == "/api/events/recent":
            identity = self._authenticate()
            if not identity:
                return
            session_filter = query.get("session_id", [None])[0]
            events = self.app.event_bus.recent_for_client(
                client_id=identity.client_id,
                is_admin=identity.is_admin,
                session_id=session_filter,
            )
            self._send_json(HTTPStatus.OK, {"events": events, "stop_epoch": self.app.arbitration.stop_epoch})
            return

        if path == "/api/performer/scripts":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            self._send_json(HTTPStatus.OK, {"scripts": self.app.performer.list_scripts()})
            return

        ps_match = _PERF_SCRIPT_RE.match(path)
        if ps_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                script = self.app.performer.get_script(ps_match.group(1))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"script": script})
            return

        if path == "/api/stories":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            self._send_json(HTTPStatus.OK, {"stories": self.app.storyteller.list_stories()})
            return

        ss_match = _STORY_SESSION_RE.match(path)
        if ss_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            try:
                sess = self.app.storyteller.get_session(
                    ss_match.group(1),
                    client_id=identity.client_id,
                    is_admin=identity.is_admin,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"session": sess})
            return

        sid_match = _STORY_ID_RE.match(path)
        if sid_match and sid_match.group(1) not in ("start", "import-url", "sessions"):
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            try:
                story = self.app.storyteller.get_story(sid_match.group(1))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"story": story})
            return

        if path == "/api/conversation/providers":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "conversation"):
                return
            self._send_json(HTTPStatus.OK, {"providers": self.app.conversation.list_providers()})
            return

        cs_match = _CONV_SESSION_RE.match(path)
        if cs_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "conversation"):
                return
            try:
                sess = self.app.conversation.get_session(cs_match.group(1), client_id=identity.client_id, is_admin=identity.is_admin)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"session": sess})
            return

        if path == "/api/playground/activities":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            self._send_json(HTTPStatus.OK, {"activities": self.app.playground.list_activities()})
            return

        pga_match = _PG_ACTIVITY_RE.match(path)
        if pga_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            try:
                act = self.app.playground.get_activity(pga_match.group(1))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"activity": act})
            return

        pgs_match = _PG_SESSION_RE.match(path)
        if pgs_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            try:
                sess = self.app.playground.get_session(pgs_match.group(1), client_id=identity.client_id, is_admin=identity.is_admin)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"session": sess})
            return

        if path == "/api/explorer/state":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            self._send_json(HTTPStatus.OK, self.app.explorer.get_state())
            return

        if path == "/api/explorer/maps":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            self._send_json(HTTPStatus.OK, {"maps": self.app.explorer.list_maps()})
            return

        em_match = _EXP_MAP_RE.match(path)
        if em_match and em_match.group(1) != "import":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                self._send_json(HTTPStatus.OK, {"map": self.app.explorer.get_map(em_match.group(1))})
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
            return

        if path == "/api/explorer/camera/status":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            self._send_json(HTTPStatus.OK, self.app.explorer.get_camera_status())
            return

        if path == "/api/explorer/camera/frame":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            self._send_json(HTTPStatus.OK, self.app.explorer.get_camera_frame())
            return

        if path == "/api/companion/status":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            self._send_json(HTTPStatus.OK, self.app.companion.get_status())
            return

        if path == "/api/companion/docking":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            self._send_json(HTTPStatus.OK, self.app.companion.get_docking_status())
            return

        if path == "/api/companion/feasibility":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            dest = query.get("destination_id", [None])[0]
            kind = query.get("kind", ["navigate"])[0]
            is_home = query.get("is_return_home", ["false"])[0].lower() == "true"
            try:
                dist_raw = query.get("distance_m", [None])[0]
                dur_raw = query.get("duration_s", [None])[0]
                distance_m = float(dist_raw) if dist_raw is not None else None
                duration_s = float(dur_raw) if dur_raw is not None else 0.0
                if distance_m is not None and (not math.isfinite(distance_m) or distance_m < 0.0):
                    raise ValueError("distance_m must be a non-negative finite number.")
                if not math.isfinite(duration_s) or duration_s < 0.0:
                    raise ValueError("duration_s must be a non-negative finite number.")
                res = self.app.companion.check_mission_feasibility(
                    kind=kind,
                    destination_id=dest,
                    distance_m=distance_m,
                    duration_s=duration_s,
                    is_return_home=is_home,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        crh_match = _COMP_RH_JOB_RE.match(path)
        if crh_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            try:
                job = self.app.companion.get_return_home_job(crh_match.group(1))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"job": job})
            return

        if path == "/api/events":
            identity = self._authenticate(allow_query=True, query=query)
            if not identity:
                return
            self._handle_sse(identity, query)
            return

        if path.startswith("/api/"):
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": f"Unknown API endpoint: {path}"})
            return

        self._serve_static(path)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/api/stop":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "stop"):
                return
            try:
                body = self._read_json_body()
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            reason = str(body.get("reason") or "manual_stop")[:120]
            res = self.app.arbitration.stop_all(actor_client_id=identity.client_id, reason=reason)
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/robot/walk":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            walk_fn = getattr(self.app.adapter, "walk", None)
            if not callable(walk_fn):
                try:
                    self._read_json_body()
                except ArbitrationError:
                    pass
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "locomotion_unavailable",
                        "message": "Physics walking requires --target simulator --sim-backend microduck-mcp.",
                    },
                )
                return
            try:
                body = self._read_json_body()
                def _finite_walk_num(name: str, default: float) -> float:
                    raw = body.get(name, default)
                    if raw is None:
                        return default
                    if isinstance(raw, bool):
                        raise ValueError(f"Field '{name}' must be a finite number.")
                    val = float(raw)
                    if not math.isfinite(val):
                        raise ValueError(f"Field '{name}' must be a finite number.")
                    return val

                vx = _finite_walk_num("vx", 0.0)
                vy = _finite_walk_num("vy", 0.0)
                vyaw = _finite_walk_num("vyaw", 0.0)
                duration_s = _finite_walk_num("duration_s", 1.5)
                cancel_ev = threading.Event()
                mission = self.app.arbitration.acquire_mission(
                    client_id=identity.client_id,
                    session_id=body.get("session_id"),
                    kind="robot_walk",
                    title="Physics walk",
                    payload={"vx": vx, "vy": vy, "vyaw": vyaw, "duration_s": duration_s},
                    expected_epoch=body.get("expected_epoch"),
                    cancel_hook=lambda _r: cancel_ev.set(),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            mid = mission["mission_id"]
            epoch = mission["epoch"]
            try:
                result = walk_fn(vx=vx, vy=vy, vyaw=vyaw, duration_s=duration_s, cancel_event=cancel_ev)
            except Exception as exc:
                self.app.arbitration.update_mission(
                    mid,
                    status="failed",
                    step="error",
                    reason=str(exc)[:200],
                    event_type="mission.failed",
                    require_epoch=epoch,
                )
                self._send_json(HTTPStatus.CONFLICT, {"error": "walk_refused", "message": str(exc), "mission_id": mid})
                return
            final_status = "cancelled" if result.get("cancelled") else "completed"
            self.app.arbitration.update_mission(
                mid,
                status=final_status,
                progress=1.0,
                step=final_status,
                result={
                    "physics_executed": True,
                    "delta_distance_m": result.get("delta_distance_m"),
                    "delta_yaw_rad": result.get("delta_yaw_rad"),
                    "robot_mode": result.get("robot_mode"),
                    "policy": result.get("policy"),
                },
                event_type=f"mission.{final_status}",
                require_epoch=epoch,
            )
            self._send_json(HTTPStatus.OK, {**result, "mission_id": mid, "stop_epoch": self.app.arbitration.stop_epoch})
            return

        if path == "/api/robot/behavior":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            beh_fn = getattr(self.app.adapter, "behavior", None)
            if not callable(beh_fn):
                try:
                    self._read_json_body()
                except ArbitrationError:
                    pass
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {
                        "error": "behavior_unavailable",
                        "message": "Robot behaviors require --target simulator --sim-backend microduck-mcp.",
                    },
                )
                return
            try:
                body = self._read_json_body()
                action = str(body.get("action") or "").strip().lower()
                if not action:
                    raise ArbitrationError(400, "invalid_request", "Field 'action' is required.")
                mission = self.app.arbitration.acquire_mission(
                    client_id=identity.client_id,
                    session_id=body.get("session_id"),
                    kind="robot_behavior",
                    title=f"Physics behavior: {action}",
                    payload={"action": action},
                    expected_epoch=body.get("expected_epoch"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            mid = mission["mission_id"]
            epoch = mission["epoch"]
            try:
                result = beh_fn(action, body)
            except ValueError as exc:
                self.app.arbitration.update_mission(
                    mid, status="failed", step="invalid", reason=str(exc)[:200], event_type="mission.failed", require_epoch=epoch
                )
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_behavior", "message": str(exc), "mission_id": mid})
                return
            except Exception as exc:
                self.app.arbitration.update_mission(
                    mid, status="failed", step="error", reason=str(exc)[:200], event_type="mission.failed", require_epoch=epoch
                )
                self._send_json(HTTPStatus.CONFLICT, {"error": "behavior_refused", "message": str(exc), "mission_id": mid})
                return
            self.app.arbitration.update_mission(
                mid,
                status="completed",
                progress=1.0,
                step="completed",
                result={
                    "action": action,
                    "physics_executed": bool(result.get("physics_executed")),
                    "robot_mode": result.get("robot_mode"),
                    "policy": result.get("policy"),
                },
                event_type="mission.completed",
                require_epoch=epoch,
            )
            self._send_json(HTTPStatus.OK, {**result, "mission_id": mid, "stop_epoch": self.app.arbitration.stop_epoch})
            return

        if path == "/api/missions/hello":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                body = self._read_json_body()
                mission = self.app.arbitration.start_hello_pato(
                    client_id=identity.client_id,
                    session_id=body.get("session_id"),
                    text=body.get("text"),
                    gesture=str(body.get("gesture") or "wave"),
                    expression=str(body.get("expression") or "happy"),
                    duration_ms=int(body.get("duration_ms", 2400)),
                    timeout_ms=int(body.get("timeout_ms", 10000)),
                    expected_epoch=body.get("expected_epoch"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"mission": mission})
            return

        c_match = _MISSION_CANCEL_RE.match(path)
        if c_match:
            identity = self._authenticate()
            if not identity:
                return
            try:
                body = self._read_json_body()
                mission = self.app.arbitration.cancel_mission(
                    c_match.group(1),
                    client_id=identity.client_id,
                    is_admin=identity.is_admin,
                    reason=str(body.get("reason") or "client_cancel")[:120],
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"mission": mission})
            return

        if path == "/api/performer/validate" or path == "/api/performer/preview":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                body = self._read_json_body()
                script_obj = body.get("script") if isinstance(body.get("script"), dict) else body
                res = self.app.performer.preview(script_obj)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/performer/scripts":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                body = self._read_json_body()
                script_obj = body.get("script") if isinstance(body.get("script"), dict) else body
                saved = self.app.performer.save_script(script_obj)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.CREATED, {"script": saved})
            return

        if path == "/api/performer/play":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                body = self._read_json_body()
                mission = self.app.performer.play(
                    script=body.get("script"),
                    script_id=body.get("script_id"),
                    client_id=identity.client_id,
                    session_id=body.get("session_id"),
                    expected_epoch=body.get("expected_epoch"),
                    speed_scale=float(body.get("speed_scale", 1.0)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"mission": mission})
            return

        if path == "/api/performer/replay":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            try:
                body = self._read_json_body()
                mission = self.app.performer.replay(
                    script_id=body.get("script_id"),
                    client_id=identity.client_id,
                    session_id=body.get("session_id"),
                    speed_scale=float(body.get("speed_scale", 1.0)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"mission": mission})
            return

        pa_match = _PERF_ACTION_RE.match(path)
        if pa_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "perform"):
                return
            mid, action = pa_match.group(1), pa_match.group(2)
            try:
                body = self._read_json_body()
                if action == "pause":
                    out = {"mission": self.app.performer.pause(mid, client_id=identity.client_id, is_admin=identity.is_admin)}
                elif action == "resume":
                    out = {"mission": self.app.performer.resume(mid, client_id=identity.client_id, is_admin=identity.is_admin)}
                elif action == "cue":
                    out = self.app.performer.submit_cue(mid, client_id=identity.client_id, is_admin=identity.is_admin, value=str(body.get("value") or "ok"))
                else:
                    out = {"mission": self.app.arbitration.cancel_mission(mid, client_id=identity.client_id, is_admin=identity.is_admin)}
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, out)
            return

        if path == "/api/stories":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            try:
                body = self._read_json_body()
                if "story" in body and isinstance(body["story"], dict):
                    saved = self.app.storyteller.save_story(body["story"])
                elif "content" in body:
                    saved = self.app.storyteller.import_text(
                        str(body["content"]),
                        fmt=str(body.get("format") or "auto"),
                        title=str(body.get("title") or "Imported Story"),
                    )
                else:
                    saved = self.app.storyteller.save_story(body)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.CREATED, {"story": saved})
            return

        if path == "/api/stories/import-url":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            try:
                body = self._read_json_body()
                saved = self.app.storyteller.import_url(str(body.get("url") or ""))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.CREATED, {"story": saved})
            return

        if path == "/api/stories/start":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            try:
                body = self._read_json_body()
                sess = self.app.storyteller.start_session(
                    story_id=str(body.get("story_id") or ""),
                    client_id=identity.client_id,
                    speed_scale=float(body.get("speed_scale", 1.0)),
                    choice_timeout_ms=int(body["choice_timeout_ms"]) if body.get("choice_timeout_ms") else None,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
            return

        sa_match = _STORY_ACTION_RE.match(path)
        if sa_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "story"):
                return
            sid, action = sa_match.group(1), sa_match.group(2)
            try:
                body = self._read_json_body()
                if action == "choose":
                    sess = self.app.storyteller.choose(
                        sid,
                        choice_id=str(body.get("choice_id") or ""),
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        expected_epoch=body.get("expected_epoch"),
                    )
                    self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
                elif action == "repeat-clue":
                    res = self.app.storyteller.repeat_clue(sid, client_id=identity.client_id, is_admin=identity.is_admin)
                    self._send_json(HTTPStatus.ACCEPTED, res)
                elif action == "next":
                    sess = self.app.storyteller.next_page(sid, client_id=identity.client_id, is_admin=identity.is_admin)
                    self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
                elif action == "pause":
                    self._send_json(HTTPStatus.OK, {"session": self.app.storyteller.pause(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
                elif action == "resume":
                    self._send_json(HTTPStatus.OK, {"session": self.app.storyteller.resume(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
                else:
                    self._send_json(HTTPStatus.OK, {"session": self.app.storyteller.stop(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            return

        if path == "/api/conversation/sessions":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "conversation"):
                return
            try:
                body = self._read_json_body()
                sess = self.app.conversation.create_session(
                    client_id=identity.client_id,
                    provider_id=str(body.get("provider_id") or "deterministic_local"),
                    on_provider_error=str(body.get("on_provider_error") or "quiet_exit"),
                    speed_scale=float(body.get("speed_scale", 1.0)),
                    channel=str(body.get("channel") or "default"),
                    provider_timeout_ms=int(body.get("provider_timeout_ms", 8000)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.CREATED, {"session": sess})
            return

        ca_match = _CONV_ACTION_RE.match(path)
        if ca_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "conversation"):
                return
            sid, action = ca_match.group(1), ca_match.group(2)
            try:
                body = self._read_json_body()
                if action == "mic":
                    sess = self.app.conversation.set_mic(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        listening=body.get("listening"),
                        muted=body.get("muted"),
                        permission_state=body.get("permission_state"),
                    )
                    self._send_json(HTTPStatus.OK, {"session": sess})
                elif action == "utterance":
                    res = self.app.conversation.submit_utterance(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        text=str(body.get("text") or ""),
                        stt_ms=int(body.get("stt_ms", 0)),
                        explicit_text_turn=bool(body.get("explicit_text_turn", False)),
                        source=str(body.get("source") or "voice"),
                        interrupt=bool(body.get("interrupt", True)),
                    )
                    code = HTTPStatus.ACCEPTED if res.get("status") in ("replied", "awaiting_external_reply") else HTTPStatus.OK
                    self._send_json(code, res)
                elif action == "reply":
                    reply_obj = body.get("reply") if isinstance(body.get("reply"), dict) else body
                    res = self.app.conversation.submit_external_reply(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        turn_id=str(body.get("turn_id") or ""),
                        reply=reply_obj,
                        expected_epoch=body.get("expected_epoch"),
                    )
                    self._send_json(HTTPStatus.ACCEPTED, res)
                elif action == "disconnect":
                    sess = self.app.conversation.handle_disconnect(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        reason=str(body.get("reason") or "client_disconnected"),
                    )
                    self._send_json(HTTPStatus.OK, {"session": sess})
                elif action == "provider-loss":
                    res = self.app.conversation.handle_provider_loss(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        turn_id=str(body.get("turn_id") or "") or None,
                        error=str(body.get("error") or "provider_disconnected"),
                    )
                    code = HTTPStatus.ACCEPTED if res.get("status") == "replied" else HTTPStatus.OK
                    self._send_json(code, res)
                else:
                    sess = self.app.conversation.close_session(sid, client_id=identity.client_id, is_admin=identity.is_admin)
                    self._send_json(HTTPStatus.OK, {"session": sess})
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            return

        if path == "/api/playground/activities":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            try:
                body = self._read_json_body()
                act_obj = body.get("activity") if isinstance(body.get("activity"), dict) else body
                saved = self.app.playground.save_activity(act_obj)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.CREATED, {"activity": saved})
            return

        if path == "/api/playground/start":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            try:
                body = self._read_json_body()
                sess = self.app.playground.start_session(
                    activity_id=str(body.get("activity_id") or ""),
                    client_id=identity.client_id,
                    activity=body.get("activity") if isinstance(body.get("activity"), dict) else None,
                    prompt_overrides=body.get("prompt_overrides") if isinstance(body.get("prompt_overrides"), dict) else None,
                    voice_enabled=bool(body.get("voice_enabled", False)),
                    provider_id=str(body["provider_id"]) if body.get("provider_id") else None,
                    on_provider_error=str(body.get("on_provider_error") or "quiet_exit"),
                    seed=int(body["seed"]) if body.get("seed") is not None else None,
                    speed_scale=float(body.get("speed_scale", 1.0)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
            return

        pgact_match = _PG_ACTION_RE.match(path)
        if pgact_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "playground"):
                return
            sid, action = pgact_match.group(1), pgact_match.group(2)
            try:
                body = self._read_json_body()
                if action == "repeat-clue":
                    sess = self.app.playground.repeat_clue(sid, client_id=identity.client_id, is_admin=identity.is_admin)
                    self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
                elif action == "hint":
                    sess = self.app.playground.hint(sid, client_id=identity.client_id, is_admin=identity.is_admin)
                    self._send_json(HTTPStatus.ACCEPTED, {"session": sess})
                elif action == "advance":
                    res = self.app.playground.advance(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        idempotency_key=body.get("idempotency_key"),
                        action_seq=body.get("action_seq"),
                        expected_epoch=body.get("expected_epoch"),
                        expected_round_index=body.get("expected_round_index"),
                    )
                    self._send_json(HTTPStatus.OK if res["deduplicated"] else HTTPStatus.ACCEPTED, res)
                elif action == "voice":
                    sess = self.app.playground.set_voice_mic(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        listening=body.get("listening"),
                        muted=body.get("muted"),
                        permission_state=body.get("permission_state"),
                    )
                    self._send_json(HTTPStatus.OK, {"session": sess})
                elif action == "voice-cue":
                    res = self.app.playground.submit_voice_cue(
                        sid,
                        client_id=identity.client_id,
                        is_admin=identity.is_admin,
                        text=str(body.get("text") or ""),
                        idempotency_key=body.get("idempotency_key"),
                        expected_epoch=body.get("expected_epoch"),
                        expected_round_index=body.get("expected_round_index"),
                        explicit_text_cue=bool(body.get("explicit_text_cue", False)),
                        provider_id=str(body["provider_id"]) if body.get("provider_id") else None,
                    )
                    acted = res.get("status") == "executed" and res.get("action") in ("repeat_clue", "hint", "advance")
                    self._send_json(HTTPStatus.ACCEPTED if acted else HTTPStatus.OK, res)
                elif action == "pause":
                    self._send_json(HTTPStatus.OK, {"session": self.app.playground.pause(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
                elif action == "resume":
                    self._send_json(HTTPStatus.OK, {"session": self.app.playground.resume(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
                else:
                    self._send_json(HTTPStatus.OK, {"session": self.app.playground.abandon(sid, client_id=identity.client_id, is_admin=identity.is_admin)})
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            return

        if path in ("/api/explorer/maps", "/api/explorer/maps/import"):
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                map_obj = body.get("map") if isinstance(body.get("map"), dict) else body
                saved = self.app.explorer.save_map(map_obj)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.CREATED, {"map": saved})
            return

        ems_match = _EXP_MAP_SELECT_RE.match(path)
        if ems_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                state = self.app.explorer.select_map(ems_match.group(1))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, state)
            return

        emd_match = _EXP_MAP_DESTS_RE.match(path)
        if emd_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                dest_obj = body.get("destination") if isinstance(body.get("destination"), dict) else body
                updated = self.app.explorer.upsert_destination(emd_match.group(1), dest_obj)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"map": updated})
            return

        if path == "/api/explorer/relocalize":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                stops_raw = body.get("stops", 2)
                if isinstance(stops_raw, bool) or not isinstance(stops_raw, int):
                    raise ValueError("stops must be an integer.")
                res = self.app.explorer.relocalize(
                    hint_x=body.get("x"),
                    hint_y=body.get("y"),
                    hint_yaw=body.get("yaw"),
                    stops=stops_raw,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/explorer/plan":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                plan = self.app.explorer.plan_route(
                    destination_id=body.get("destination_id"),
                    target_x=body.get("target_x"),
                    target_y=body.get("target_y"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, plan)
            return

        if path == "/api/explorer/navigate":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                mission = self.app.explorer.navigate(
                    client_id=identity.client_id,
                    destination_id=body.get("destination_id"),
                    target_x=body.get("target_x"),
                    target_y=body.get("target_y"),
                    session_id=body.get("session_id"),
                    expected_epoch=body.get("expected_epoch"),
                    timeout_ms=int(body.get("timeout_ms", 15000)),
                    step_interval_ms=int(body.get("step_interval_ms", 60)),
                    heartbeat_timeout_ms=int(body["heartbeat_timeout_ms"]) if body.get("heartbeat_timeout_ms") is not None else None,
                    max_replans=int(body.get("max_replans", 3)),
                    is_return_home=bool(body.get("is_return_home", False)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"mission": mission})
            return

        ehb_match = _EXP_NAV_HB_RE.match(path)
        if ehb_match:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                res = self.app.explorer.heartbeat(ehb_match.group(1), identity.client_id)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/explorer/teleop":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                res = self.app.explorer.manual_teleop(
                    client_id=identity.client_id,
                    vx=body.get("vx", 0.0),
                    vy=body.get("vy", 0.0),
                    vyaw=body.get("vyaw", 0.0),
                    duration_ms=body.get("duration_ms", 300),
                    deadman_ms=body.get("deadman_ms", 500),
                    expected_epoch=body.get("expected_epoch"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/explorer/sim/event":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                body = self._read_json_body()
                res = self.app.explorer.inject_sim_event(str(body.get("event") or ""), body)
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/companion/feasibility":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            try:
                body = self._read_json_body()
                res = self.app.companion.check_mission_feasibility(
                    kind=str(body.get("kind") or "navigate"),
                    destination_id=body.get("destination_id"),
                    distance_m=float(body["distance_m"]) if body.get("distance_m") is not None else None,
                    duration_s=float(body.get("duration_s", 0.0)),
                    is_return_home=bool(body.get("is_return_home", False)),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/companion/telemetry":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            try:
                body = self._read_json_body()
                res = self.app.companion.update_telemetry(
                    volts=body.get("volts"),
                    percent=body.get("percent"),
                    source=body.get("source"),
                    mocked=body.get("mocked"),
                    stale=bool(body.get("stale", False)),
                    age_override_s=body.get("age_override_s"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        if path == "/api/companion/return-home":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            try:
                body = self._read_json_body()
                job = self.app.companion.start_return_home(
                    client_id=identity.client_id,
                    destination_id=body.get("destination_id"),
                    expected_epoch=body.get("expected_epoch"),
                    max_retries=int(body["max_retries"]) if body.get("max_retries") is not None else None,
                    retry_delay_ms=int(body.get("retry_delay_ms", 120)),
                    timeout_ms=int(body.get("timeout_ms", 20000)),
                    step_interval_ms=int(body.get("step_interval_ms", 40)),
                    heartbeat_timeout_ms=int(body["heartbeat_timeout_ms"]) if body.get("heartbeat_timeout_ms") is not None else None,
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            except (TypeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid_request", "message": str(exc)})
                return
            self._send_json(HTTPStatus.ACCEPTED, {"job": job})
            return

        if path == "/api/companion/recover":
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "companion"):
                return
            try:
                body = self._read_json_body()
                res = self.app.companion.manual_recover(
                    client_id=identity.client_id,
                    reason=str(body.get("reason") or "operator_manual_recovery"),
                    relocalize_pose=body.get("relocalize_pose"),
                    battery_percent=body.get("battery_percent"),
                    battery_volts=body.get("battery_volts"),
                )
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, res)
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": f"Unknown API endpoint: {path}"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        del_dest = _EXP_MAP_DEST_DEL_RE.match(path)
        if del_dest:
            identity = self._authenticate()
            if not identity or not self._require_scope(identity, "navigate"):
                return
            try:
                updated = self.app.explorer.delete_destination(del_dest.group(1), del_dest.group(2))
            except ArbitrationError as exc:
                self._send_json(exc.status_code, exc.to_dict())
                return
            self._send_json(HTTPStatus.OK, {"map": updated})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": f"Unknown API endpoint: {path}"})

    def _handle_sse(self, identity: ClientIdentity, query: dict[str, list[str]]) -> None:
        session_filter = query.get("session_id", [None])[0]
        last_event_id_raw = self.headers.get("Last-Event-ID") or query.get("last_event_id", ["0"])[0]
        try:
            last_seq = max(0, int(last_event_id_raw))
        except (TypeError, ValueError):
            last_seq = 0

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sub = self.app.event_bus.subscribe(
            client_id=identity.client_id,
            is_admin=identity.is_admin,
            session_id=session_filter,
        )
        try:
            hello = {
                "seq": 0,
                "event_id": "evt-connected",
                "ts": utc_now_iso(),
                "type": "connection.ready",
                "visibility": "session",
                "client_id": identity.client_id,
                "session_id": session_filter,
                "mission_id": None,
                "epoch": self.app.arbitration.stop_epoch,
                "payload": {
                    "target": self.app.adapter.target_id,
                    "mode": self.app.adapter.target_mode,
                    "stop_epoch": self.app.arbitration.stop_epoch,
                    "command_replay": False,
                },
            }
            self.wfile.write(format_sse(hello))
            if last_seq > 0:
                for ev in self.app.event_bus.history_since(
                    last_seq,
                    client_id=identity.client_id,
                    is_admin=identity.is_admin,
                    session_id=session_filter,
                ):
                    self.wfile.write(format_sse(ev))
            self.wfile.flush()

            idle_ticks = 0
            while not self.app.shutdown_event.is_set():
                try:
                    event = sub.queue.get(timeout=0.5)
                    self.wfile.write(format_sse(event))
                    self.wfile.flush()
                    idle_ticks = 0
                except queue.Empty:
                    idle_ticks += 1
                    if idle_ticks >= 20:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        idle_ticks = 0
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.app.event_bus.unsubscribe(sub)
            self.close_connection = True

    def _serve_static(self, path: str) -> None:
        if not self.app.web_dir.exists():
            self._send_placeholder_html()
            return
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        if ".." in Path(rel).parts:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "message": "Invalid path."})
            return
        target = (self.app.web_dir / rel).resolve()
        try:
            target.relative_to(self.app.web_dir)
        except ValueError:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "forbidden", "message": "Invalid path."})
            return
        if not target.is_file():
            index = self.app.web_dir / "index.html"
            if path in ("", "/") and not index.exists():
                self._send_placeholder_html()
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not_found", "message": f"Asset not found: {path}"})
            return
        data = target.read_bytes()
        ctype, _ = mimetypes.guess_type(str(target))
        if target.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        elif target.suffix == ".js":
            ctype = "application/javascript"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", f"{ctype or 'application/octet-stream'}; charset=utf-8" if (ctype or "").startswith(("text/", "application/javascript", "application/json", "application/manifest")) else (ctype or "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", self._frame_ancestors_csp())
        self.send_header("X-Content-Type-Options", "nosniff")
        if target.name == "sw.js":
            self.send_header("Service-Worker-Allowed", "/")
            self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def _send_placeholder_html(self) -> None:
        html = (
            "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            "<title>Pato Service</title></head>"
            "<body><h1>Pato local service is running</h1>"
            "<p>Check <a href='/api/health'>/api/health</a> and "
            "<a href='/api/capabilities'>/api/capabilities</a>.</p></body></html>\n"
        ).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.send_header("Content-Security-Policy", self._frame_ancestors_csp())
        self.end_headers()
        self.wfile.write(html)


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: Path | str | None = None,
    target: str = "virtual",
    sim_endpoint: str | None = None,
    sim_backend: str | None = None,
    allow_in_repo_data_dir: bool = False,
) -> PatoHTTPServer:
    app = PatoApp(
        data_dir=data_dir,
        target=target,
        sim_endpoint=sim_endpoint,
        sim_backend=sim_backend,
        allow_in_repo_data_dir=allow_in_repo_data_dir,
    )
    return PatoHTTPServer((host, port), app)
