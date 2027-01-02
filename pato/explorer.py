"""P6 Explorer engine: private maps, A* replanning, markerless relocalization, bounded teleop, and destination nav."""

from __future__ import annotations

import heapq
import inspect
import json
import math
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .adapters import TargetAdapter
from .arbitration import ArbitrationError, ArbitrationManager
from .events import EventBus
from .storage import PrivateStore, default_repo_root, utc_now_iso

MAP_SCHEMA_VERSION = "pato.map.v1"
EXPLORER_STATE_FILE = "state/explorer.json"
ALLOWED_CELLS = frozenset({".", "#", "X", "C"})
IMPASSABLE_CELLS = frozenset({"#", "X", "C"})
VALID_DEST_KINDS = frozenset({"room", "waypoint", "home", "dock_area"})
MAX_MAP_DIM = 120
MIN_MAP_DIM = 4
MAX_DESTINATIONS = 64

MAX_TELEOP_VX = 0.25
MAX_TELEOP_VY = 0.15
MAX_TELEOP_VYAW = 0.8
MIN_TELEOP_DURATION_MS = 50
MAX_TELEOP_DURATION_MS = 2000
MIN_DEADMAN_MS = 100
MAX_DEADMAN_MS = 2000
MIN_LOC_CONFIDENCE = 0.55
SYNTHETIC_TOF_MAX_M = 4.0


def _is_finite_number(val: Any) -> bool:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return False
    return math.isfinite(float(val))


def _safe_id(val: Any, label: str, errors: list[str]) -> str:
    clean = str(val or "").strip()
    if not clean or len(clean) > 64:
        errors.append(f"{label} must be 1..64 characters")
        return ""
    if clean.startswith(".") or ".." in clean or not all(c.isalnum() or c in "-_" for c in clean):
        errors.append(f"{label} contains unsafe characters")
        return ""
    return clean


def _world_to_cell(map_doc: dict[str, Any], x: float, y: float) -> tuple[int, int]:
    res = float(map_doc["resolution_m"])
    ox = float(map_doc["origin"]["x"])
    oy = float(map_doc["origin"]["y"])
    col = int(math.floor((x - ox) / res))
    row = int(math.floor((y - oy) / res))
    return col, row


def _cell_to_world(map_doc: dict[str, Any], col: int, row: int) -> tuple[float, float]:
    res = float(map_doc["resolution_m"])
    ox = float(map_doc["origin"]["x"])
    oy = float(map_doc["origin"]["y"])
    return round(ox + (col + 0.5) * res, 4), round(oy + (row + 0.5) * res, 4)


def _cell_value(map_doc: dict[str, Any], col: int, row: int) -> str | None:
    rows = map_doc["rows"]
    if row < 0 or row >= len(rows):
        return None
    line = rows[row]
    if col < 0 or col >= len(line):
        return None
    return line[col]


def validate_map(raw: Any) -> dict[str, Any]:
    """Validate and normalize a ``pato.map.v1`` occupancy map and its named destinations."""
    if not isinstance(raw, dict):
        raise ArbitrationError(400, "invalid_map", "Map document must be a JSON object.", validation_errors=["not an object"])

    errors: list[str] = []
    if raw.get("schema_version") != MAP_SCHEMA_VERSION:
        errors.append(f"schema_version must be '{MAP_SCHEMA_VERSION}'")

    map_id = _safe_id(raw.get("map_id"), "map_id", errors)
    title = str(raw.get("title") or "").strip()
    if not title or len(title) > 120:
        errors.append("title must be a non-empty string (<= 120 chars)")

    resolution_raw = raw.get("resolution_m", 0.25)
    resolution_m = 0.25
    if not _is_finite_number(resolution_raw) or not (0.025 <= float(resolution_raw) <= 1.0):
        errors.append("resolution_m must be finite and within [0.025, 1.0]")
    else:
        resolution_m = round(float(resolution_raw), 4)

    origin_raw = raw.get("origin") or {"x": 0.0, "y": 0.0}
    if not isinstance(origin_raw, dict) or not _is_finite_number(origin_raw.get("x", 0.0)) or not _is_finite_number(origin_raw.get("y", 0.0)):
        errors.append("origin must be an object with finite numeric x and y")
        origin = {"x": 0.0, "y": 0.0}
    else:
        origin = {"x": round(float(origin_raw.get("x", 0.0)), 4), "y": round(float(origin_raw.get("y", 0.0)), 4)}

    rows_raw = raw.get("rows")
    rows: list[str] = []
    width = 0
    if not isinstance(rows_raw, list) or not (MIN_MAP_DIM <= len(rows_raw) <= MAX_MAP_DIM):
        errors.append(f"rows must be a list of {MIN_MAP_DIM}..{MAX_MAP_DIM} strings")
    else:
        for i, line in enumerate(rows_raw):
            if not isinstance(line, str) or not (MIN_MAP_DIM <= len(line) <= MAX_MAP_DIM):
                errors.append(f"rows[{i}] must be a string of length {MIN_MAP_DIM}..{MAX_MAP_DIM}")
                continue
            if i == 0:
                width = len(line)
            elif len(line) != width:
                errors.append(f"rows[{i}] width {len(line)} does not match row 0 width {width}")
            bad = sorted({ch for ch in line if ch not in ALLOWED_CELLS})
            if bad:
                errors.append(f"rows[{i}] contains invalid cell chars: {''.join(bad)}")
            rows.append(line)

    temp_doc = {"resolution_m": resolution_m, "origin": origin, "rows": rows}
    raw_dests = raw.get("destinations")
    dest_list: list[Any]
    if isinstance(raw_dests, dict):
        dest_list = [{"dest_id": k, **(v if isinstance(v, dict) else {})} for k, v in raw_dests.items()]
    elif isinstance(raw_dests, list):
        dest_list = raw_dests
    else:
        errors.append("destinations must be a non-empty list or object")
        dest_list = []

    if not (1 <= len(dest_list) <= MAX_DESTINATIONS):
        errors.append(f"destinations must contain 1..{MAX_DESTINATIONS} entries")

    destinations: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(dest_list):
        if not isinstance(item, dict):
            errors.append(f"destinations[{idx}] must be an object")
            continue
        did = _safe_id(item.get("dest_id") or item.get("id"), f"destinations[{idx}].dest_id", errors)
        if did:
            if did in seen_ids:
                errors.append(f"duplicate destination id '{did}'")
            seen_ids.add(did)
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 80:
            errors.append(f"destinations[{idx}].name must be 1..80 chars")
        kind = str(item.get("kind") or "room").strip().lower()
        if kind not in VALID_DEST_KINDS:
            errors.append(f"destinations[{idx}].kind '{kind}' must be one of {sorted(VALID_DEST_KINDS)}")
        x_raw, y_raw, yaw_raw = item.get("x"), item.get("y"), item.get("yaw", 0.0)
        tol_raw = item.get("tolerance_m", 0.25)
        if not (_is_finite_number(x_raw) and _is_finite_number(y_raw) and _is_finite_number(yaw_raw)):
            errors.append(f"destinations[{idx}] requires finite x, y, and yaw")
            continue
        if not _is_finite_number(tol_raw) or not (0.05 <= float(tol_raw) <= 1.0):
            errors.append(f"destinations[{idx}].tolerance_m must be finite and within [0.05, 1.0]")
            tol_m = 0.25
        else:
            tol_m = round(float(tol_raw), 4)
        fx, fy, fyaw = round(float(x_raw), 4), round(float(y_raw), 4), round(float(yaw_raw), 4)
        if rows and width:
            col, row = _world_to_cell(temp_doc, fx, fy)
            cell = _cell_value(temp_doc, col, row)
            if cell != ".":
                errors.append(
                    f"destinations[{idx}] '{did or name}' at ({fx}, {fy}) -> cell ({col}, {row}) is '{cell or 'out_of_bounds'}', must be free '.'"
                )
        destinations.append(
            {
                "dest_id": did,
                "name": name,
                "kind": kind,
                "x": fx,
                "y": fy,
                "yaw": fyaw,
                "tolerance_m": tol_m,
                "note": str(item.get("note") or "")[:240],
            }
        )

    legend_raw = raw.get("legend")
    if legend_raw is not None and not isinstance(legend_raw, dict):
        errors.append("legend must be an object when provided")
        legend_val: dict[str, Any] = {".": "free", "#": "wall", "X": "threshold_no_go", "C": "cliff"}
    else:
        legend_val = dict(legend_raw or {".": "free", "#": "wall", "X": "threshold_no_go", "C": "cliff"})

    thresholds_raw = raw.get("thresholds")
    if thresholds_raw is not None and not isinstance(thresholds_raw, list):
        errors.append("thresholds must be a list when provided")
        thresholds_val: list[Any] = []
    else:
        thresholds_val = list(thresholds_raw or [])[:20]

    landmarks_raw = raw.get("landmarks")
    if landmarks_raw is not None and not isinstance(landmarks_raw, list):
        errors.append("landmarks must be a list when provided")
        landmarks_val: list[Any] = []
    else:
        landmarks_val = list(landmarks_raw or [])[:32]

    if errors:
        raise ArbitrationError(
            400,
            "invalid_map",
            f"Map validation failed with {len(errors)} error(s).",
            validation_errors=errors,
        )

    return {
        "schema_version": MAP_SCHEMA_VERSION,
        "map_id": map_id,
        "title": title,
        "synthetic": bool(raw.get("synthetic", False)),
        "description": str(raw.get("description") or "")[:400],
        "resolution_m": resolution_m,
        "origin": origin,
        "width": width,
        "height": len(rows),
        "rows": rows,
        "legend": legend_val,
        "destinations": destinations,
        "thresholds": thresholds_val,
        "landmarks": landmarks_val,
    }


def plan_grid_path(
    map_doc: dict[str, Any],
    start_xy: tuple[float, float],
    goal_xy: tuple[float, float],
    dynamic_obstacles: set[tuple[int, int]] | None = None,
) -> dict[str, Any]:
    """Pure stdlib A* planner on the occupancy grid avoiding ``#``, ``X``, ``C``, and dynamic obstacles."""
    blocked = dynamic_obstacles or set()
    rows = map_doc["rows"]
    height = len(rows)
    width = len(rows[0]) if rows else 0
    res = float(map_doc["resolution_m"])

    sc, sr = _world_to_cell(map_doc, start_xy[0], start_xy[1])
    gc, gr = _world_to_cell(map_doc, goal_xy[0], goal_xy[1])

    def _free(c: int, r: int) -> bool:
        if c < 0 or r < 0 or c >= width or r >= height:
            return False
        if (c, r) in blocked:
            return False
        return rows[r][c] not in IMPASSABLE_CELLS

    if not _free(sc, sr):
        return {"reachable": False, "waypoints": [], "cells": [], "distance_m": 0.0, "blocked_reason": "start_blocked"}
    if not _free(gc, gr):
        return {"reachable": False, "waypoints": [], "cells": [], "distance_m": 0.0, "blocked_reason": "goal_blocked"}
    if (sc, sr) == (gc, gr):
        wx, wy = _cell_to_world(map_doc, gc, gr)
        return {
            "reachable": True,
            "waypoints": [{"x": wx, "y": wy, "col": gc, "row": gr}],
            "cells": [[gc, gr]],
            "distance_m": 0.0,
        }

    open_heap: list[tuple[float, float, tuple[int, int]]] = []
    heapq.heappush(open_heap, (math.hypot(gc - sc, gr - sr), 0.0, (sc, sr)))
    came_from: dict[tuple[int, int], tuple[int, int]] = {}
    g_score: dict[tuple[int, int], float] = {(sc, sr): 0.0}
    neighbors = (
        (1, 0, 1.0),
        (-1, 0, 1.0),
        (0, 1, 1.0),
        (0, -1, 1.0),
        (1, 1, math.sqrt(2.0)),
        (-1, 1, math.sqrt(2.0)),
        (1, -1, math.sqrt(2.0)),
        (-1, -1, math.sqrt(2.0)),
    )

    found = False
    while open_heap:
        _, cur_g, cur = heapq.heappop(open_heap)
        if cur == (gc, gr):
            found = True
            break
        if cur_g > g_score.get(cur, math.inf):
            continue
        cc, cr = cur
        for dc, dr, cost in neighbors:
            nc, nr = cc + dc, cr + dr
            if not _free(nc, nr):
                continue
            # Prevent diagonal corner-cutting across obstacles/thresholds/cliffs.
            if dc != 0 and dr != 0 and (not _free(cc + dc, cr) or not _free(cc, cr + dr)):
                continue
            tentative = cur_g + cost
            if tentative < g_score.get((nc, nr), math.inf):
                g_score[(nc, nr)] = tentative
                came_from[(nc, nr)] = cur
                h = math.hypot(gc - nc, gr - nr)
                heapq.heappush(open_heap, (tentative + h, tentative, (nc, nr)))

    if not found:
        return {"reachable": False, "waypoints": [], "cells": [], "distance_m": 0.0, "blocked_reason": "no_free_path"}

    path_cells: list[tuple[int, int]] = [(gc, gr)]
    cur = (gc, gr)
    while cur in came_from:
        cur = came_from[cur]
        path_cells.append(cur)
    path_cells.reverse()

    waypoints = []
    for c, r in path_cells:
        wx, wy = _cell_to_world(map_doc, c, r)
        waypoints.append({"x": wx, "y": wy, "col": c, "row": r})
    total_m = g_score[(gc, gr)] * res
    return {
        "reachable": True,
        "waypoints": waypoints,
        "cells": [[c, r] for c, r in path_cells],
        "distance_m": round(total_m, 4),
    }


def compute_synthetic_tof_rays(
    map_doc: dict[str, Any],
    pose: dict[str, float],
    dynamic_obstacles: set[tuple[int, int]] | None = None,
    *,
    num_rays: int = 8,
) -> list[dict[str, float]]:
    """Cast 8 geometric ToF rays on the occupancy grid for markerless relocalization and diagnostics."""
    blocked = dynamic_obstacles or set()
    res = float(map_doc["resolution_m"])
    step = max(0.03, res * 0.25)
    rays: list[dict[str, float]] = []
    x0, y0, yaw0 = float(pose["x"]), float(pose["y"]), float(pose["yaw"])
    for i in range(num_rays):
        rel = (2.0 * math.pi * i) / num_rays
        ang = yaw0 + rel
        dx, dy = math.cos(ang), math.sin(ang)
        dist = 0.0
        hit = False
        while dist < SYNTHETIC_TOF_MAX_M:
            dist += step
            col, row = _world_to_cell(map_doc, x0 + dx * dist, y0 + dy * dist)
            val = _cell_value(map_doc, col, row)
            if val is None or val in IMPASSABLE_CELLS or (col, row) in blocked:
                hit = True
                break
        rays.append(
            {
                "angle_rad": round(rel, 4),
                "distance_m": round(min(dist, SYNTHETIC_TOF_MAX_M), 3),
                "hit": hit,
            }
        )
    return rays


class ExplorerEngine:
    """Manages private maps, destinations, markerless relocalization, manual teleop, and destination nav."""

    def __init__(
        self,
        store: PrivateStore,
        arbitration: ArbitrationManager,
        event_bus: EventBus,
        adapter: TargetAdapter,
    ) -> None:
        self.store = store
        self.arbitration = arbitration
        self.event_bus = event_bus
        self.adapter = adapter
        self._lock = threading.RLock()
        self._examples_dir = default_repo_root() / "examples"
        self._builtin_maps: dict[str, dict[str, Any]] = {}
        self._companion: Any = None

        self._active_map_id: str = "synthetic_apartment"
        self._pose: dict[str, float] = {"x": 0.625, "y": 0.625, "yaw": 0.0}
        self._localization_state: str = "localized"
        self._confidence: float = 0.94
        self._stop_confirmations: int = 2
        self._dynamic_obstacles: set[tuple[int, int]] = set()
        self._active_route: list[dict[str, Any]] = []
        self._active_nav_mission_id: str | None = None
        self._active_nav_dest_id: str | None = None
        self._active_nav_cancel: threading.Event | None = None
        self._active_nav_reason: str | None = None
        self._active_nav_heartbeat: float = 0.0
        self._teleop_vel: dict[str, float] = {"vx": 0.0, "vy": 0.0, "vyaw": 0.0}
        self._teleop_timer: threading.Timer | None = None
        self._last_arrival: dict[str, Any] | None = None
        self._physics_samples: list[dict[str, Any]] = []

        self._load_builtins()
        self._load_state_and_reconcile()
        self.arbitration.register_stop_listener(self._on_global_stop)

    def set_companion(self, companion: Any) -> None:
        """Attach optional P7 CompanionEnergyManager for feasibility & live energy gating."""
        with self._lock:
            self._companion = companion

    def _load_builtins(self) -> None:
        path = self._examples_dir / "map_synthetic_apartment.json"
        if path.is_file():
            doc = validate_map(json.loads(path.read_text(encoding="utf-8")))
            doc["source"] = "builtin_synthetic"
            self._builtin_maps[doc["map_id"]] = doc

    def _load_state_and_reconcile(self) -> None:
        with self._lock:
            saved = self.store.read_json(EXPLORER_STATE_FILE, default=None)
            if isinstance(saved, dict):
                mid = str(saved.get("active_map_id") or self._active_map_id)
                if self._map_exists_locked(mid):
                    self._active_map_id = mid
                pose = saved.get("pose")
                if isinstance(pose, dict) and all(_is_finite_number(pose.get(k)) for k in ("x", "y", "yaw")):
                    self._pose = {k: round(float(pose[k]), 4) for k in ("x", "y", "yaw")}
                loc = str(saved.get("localization_state") or "localized")
                if loc in ("localized", "bumped", "relocalizing", "lost", "off_map"):
                    self._localization_state = loc
                conf = saved.get("confidence", 0.94)
                if _is_finite_number(conf):
                    self._confidence = max(0.0, min(1.0, float(conf)))
            # Never replay queued routes or teleop velocity across restarts.
            self._active_route = []
            self._active_nav_mission_id = None
            self._active_nav_dest_id = None
            self._teleop_vel = {"vx": 0.0, "vy": 0.0, "vyaw": 0.0}
            self._persist_state_locked()

    def _persist_state_locked(self) -> None:
        self.store.write_json_atomic(
            EXPLORER_STATE_FILE,
            {
                "schema_version": "pato.explorer_state.v1",
                "active_map_id": self._active_map_id,
                "pose": dict(self._pose),
                "localization_state": self._localization_state,
                "confidence": round(self._confidence, 3),
                "stop_confirmations": self._stop_confirmations,
                "updated_at": utc_now_iso(),
            },
        )

    def _map_exists_locked(self, map_id: str) -> bool:
        if map_id in self._builtin_maps:
            return True
        return self.store.exists(f"maps/{map_id}.json")

    def _load_map_locked(self, map_id: str) -> dict[str, Any]:
        clean = self.store.validate_id(map_id, "map_id")
        rel = f"maps/{clean}.json"
        if self.store.exists(rel):
            raw = self.store.read_json(rel)
            doc = validate_map(raw)
            doc["source"] = "private_store"
            return doc
        if clean in self._builtin_maps:
            return json.loads(json.dumps(self._builtin_maps[clean]))
        raise ArbitrationError(404, "not_found", f"Map '{clean}' not found.")

    def _cancel_teleop_timer_locked(self) -> None:
        if self._teleop_timer is not None:
            self._teleop_timer.cancel()
            self._teleop_timer = None

    def _on_global_stop(self, reason: str) -> None:
        cancel_ev: threading.Event | None = None
        with self._lock:
            self._cancel_teleop_timer_locked()
            self._teleop_vel = {"vx": 0.0, "vy": 0.0, "vyaw": 0.0}
            self._active_route = []
            self._active_nav_reason = reason
            cancel_ev = self._active_nav_cancel
            self._active_nav_cancel = None
            self._active_nav_mission_id = None
            self._active_nav_dest_id = None
            self._persist_state_locked()
        if cancel_ev is not None:
            cancel_ev.set()

    def _find_destination(self, map_doc: dict[str, Any], dest_id: str) -> dict[str, Any] | None:
        for d in map_doc["destinations"]:
            if d["dest_id"] == dest_id:
                return dict(d)
        return None

    def _evidence_class(self) -> str:
        return self.adapter.target_mode if self.adapter.target_mode in ("virtual", "simulated", "physical") else "unavailable"

    def list_maps(self) -> list[dict[str, Any]]:
        with self._lock:
            ids = set(self._builtin_maps.keys())
            ids.update(self.store.list_json_dir("maps"))
            out: list[dict[str, Any]] = []
            for mid in sorted(ids):
                try:
                    doc = self._load_map_locked(mid)
                except Exception:
                    continue
                out.append(
                    {
                        "map_id": doc["map_id"],
                        "title": doc["title"],
                        "synthetic": bool(doc.get("synthetic", False)),
                        "source": doc.get("source", "builtin_synthetic"),
                        "width": doc["width"],
                        "height": doc["height"],
                        "resolution_m": doc["resolution_m"],
                        "destination_count": len(doc["destinations"]),
                        "active": doc["map_id"] == self._active_map_id,
                    }
                )
            return out

    def get_map(self, map_id: str) -> dict[str, Any]:
        with self._lock:
            return self._load_map_locked(map_id)

    def save_map(self, raw_map: dict[str, Any]) -> dict[str, Any]:
        doc = validate_map(raw_map)
        doc["updated_at"] = utc_now_iso()
        with self._lock:
            self.store.write_json_atomic(f"maps/{doc['map_id']}.json", doc, mode=0o600)
            doc["source"] = "private_store"
        self.event_bus.publish(
            "explorer.map.saved",
            {"map_id": doc["map_id"], "title": doc["title"], "synthetic": doc["synthetic"]},
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        return doc

    def select_map(self, map_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self._load_map_locked(map_id)
            self._active_map_id = doc["map_id"]
            self._dynamic_obstacles.clear()
            self._active_route = []
            home = self._find_destination(doc, "home") or doc["destinations"][0]
            self._pose = {"x": home["x"], "y": home["y"], "yaw": home["yaw"]}
            self._localization_state = "localized"
            self._confidence = 0.94
            self._stop_confirmations = 2
            self._persist_state_locked()
        return self.get_state()

    def upsert_destination(self, map_id: str, dest_raw: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(dest_raw, dict):
            raise ArbitrationError(400, "invalid_destination", "Destination payload must be a JSON object.")
        with self._lock:
            doc = self._load_map_locked(map_id)
            did = str(dest_raw.get("dest_id") or dest_raw.get("id") or "").strip()
            if not did:
                raw_name = str(dest_raw.get("name") or "spot").lower()
                did = "".join(ch if ch.isalnum() else "_" for ch in raw_name).strip("_")[:48] or "spot"
            candidate = {
                "dest_id": did,
                "name": str(dest_raw.get("name") or did).strip(),
                "kind": str(dest_raw.get("kind") or "room").strip().lower(),
                "x": dest_raw.get("x"),
                "y": dest_raw.get("y"),
                "yaw": dest_raw.get("yaw", 0.0),
                "tolerance_m": dest_raw.get("tolerance_m", 0.25),
                "note": str(dest_raw.get("note") or "")[:240],
            }
            dests = [d for d in doc["destinations"] if d["dest_id"] != did]
            dests.append(candidate)
            doc["destinations"] = dests
            validated = validate_map(doc)
            self.store.write_json_atomic(f"maps/{validated['map_id']}.json", validated, mode=0o600)
            saved_dest = self._find_destination(validated, did)
        self.event_bus.publish(
            "explorer.destination.updated",
            {"map_id": validated["map_id"], "destination": saved_dest},
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        return validated

    def delete_destination(self, map_id: str, dest_id: str) -> dict[str, Any]:
        with self._lock:
            doc = self._load_map_locked(map_id)
            remaining = [d for d in doc["destinations"] if d["dest_id"] != dest_id]
            if len(remaining) == len(doc["destinations"]):
                raise ArbitrationError(404, "not_found", f"Destination '{dest_id}' not found.")
            if not remaining:
                raise ArbitrationError(400, "invalid_map", "Cannot delete the last remaining destination.")
            doc["destinations"] = remaining
            validated = validate_map(doc)
            self.store.write_json_atomic(f"maps/{validated['map_id']}.json", validated, mode=0o600)
        return validated

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            rays = compute_synthetic_tof_rays(map_doc, self._pose, self._dynamic_obstacles)
            return {
                "evidence_class": self._evidence_class(),
                "target": self.adapter.target_id,
                "active_map_id": self._active_map_id,
                "map": map_doc,
                "pose": dict(self._pose),
                "localization_state": self._localization_state,
                "confidence": round(self._confidence, 3),
                "stop_confirmations": self._stop_confirmations,
                "dynamic_obstacles": [[c, r] for c, r in sorted(self._dynamic_obstacles)],
                "active_route": list(self._active_route),
                "active_nav_mission_id": self._active_nav_mission_id,
                "active_nav_dest_id": self._active_nav_dest_id,
                "teleop_velocity": dict(self._teleop_vel),
                "last_arrival": dict(self._last_arrival) if self._last_arrival else None,
                "tof_rays_synthetic": rays,
                "physics_sim_samples": list(self._physics_samples[-6:]),
                "stop_epoch": self.arbitration.stop_epoch,
                "automatic_docking_supported": False,
            }

    def get_camera_status(self) -> dict[str, Any]:
        caps = self.adapter.describe_capabilities().get("capabilities", {})
        cam_cap = caps.get("camera", {})
        supported = bool(cam_cap.get("supported", False))
        return {
            "evidence_class": self._evidence_class(),
            "camera_hardware_supported": supported,
            "camera_endpoint": "/api/simulator/camera" if supported else None,
            "mode": str(cam_cap.get("mode", "unavailable")),
            "note": str(cam_cap.get("note", "No camera hardware attached.")),
            "synthetic_preview": True,
        }

    def get_camera_frame(self) -> dict[str, Any]:
        status = self.get_camera_status()
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            pose = dict(self._pose)
            rays = compute_synthetic_tof_rays(map_doc, pose, self._dynamic_obstacles)
        sim_tof = None
        telemetry_fn = getattr(self.adapter, "telemetry", None)
        if callable(telemetry_fn):
            try:
                if "peek" in inspect.signature(telemetry_fn).parameters:
                    tel = telemetry_fn(peek=True)
                else:
                    tel = telemetry_fn()
                sim_tof = {"sim_time": tel.get("sim_time"), "trunk_z": tel.get("trunk_z"), "tof": tel.get("tof")}
            except Exception:
                sim_tof = None
        return {
            **status,
            "ts": utc_now_iso(),
            "pose": pose,
            "synthetic_tof_rays": rays,
            "simulator_tof": sim_tof,
            "image_data_url": None,
        }

    def plan_route(
        self,
        *,
        destination_id: str | None = None,
        target_x: float | None = None,
        target_y: float | None = None,
        start_xy: tuple[float, float] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            pose_xy = start_xy if start_xy is not None else (self._pose["x"], self._pose["y"])
            dest: dict[str, Any] | None = None
            if destination_id:
                dest = self._find_destination(map_doc, destination_id)
                if not dest:
                    raise ArbitrationError(404, "not_found", f"Destination '{destination_id}' not found.")
                goal_xy = (dest["x"], dest["y"])
            elif target_x is not None and target_y is not None:
                if not (_is_finite_number(target_x) and _is_finite_number(target_y)):
                    raise ArbitrationError(400, "invalid_request", "target_x and target_y must be finite numbers.")
                goal_xy = (float(target_x), float(target_y))
            else:
                raise ArbitrationError(400, "invalid_request", "Provide destination_id or target_x/target_y.")

            plan = plan_grid_path(map_doc, pose_xy, goal_xy, self._dynamic_obstacles)
            plan["destination"] = dest
            plan["map_id"] = map_doc["map_id"]
            plan["evidence_class"] = self._evidence_class()
            return plan

    def _run_sim_scan_if_supported(self, head_yaw: float) -> dict[str, Any] | None:
        if self.adapter.target_id != "simulator" or self.adapter.target_mode != "simulated":
            return None
        try:
            res = self.adapter.execute_action({"type": "nav_scan", "head_yaw": head_yaw})
        except Exception:
            return None
        if res.get("accepted"):
            sample = {
                "ts": utc_now_iso(),
                "head_yaw": res.get("head_yaw"),
                "sim_time": res.get("sim_time"),
                "trunk_z": res.get("trunk_z"),
                "tof": res.get("tof"),
            }
            with self._lock:
                self._physics_samples.append(sample)
                if len(self._physics_samples) > 30:
                    self._physics_samples = self._physics_samples[-30:]
            return sample
        return None

    def relocalize(
        self,
        *,
        hint_x: float | None = None,
        hint_y: float | None = None,
        hint_yaw: float | None = None,
        stops: int = 2,
    ) -> dict[str, Any]:
        """Simulate native mapd 2-stop geometric markerless relocalization."""
        if isinstance(stops, bool) or not isinstance(stops, int):
            raise ArbitrationError(400, "invalid_request", "stops must be an integer.")
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            candidate_x = float(hint_x) if hint_x is not None else self._pose["x"]
            candidate_y = float(hint_y) if hint_y is not None else self._pose["y"]
            candidate_yaw = float(hint_yaw) if hint_yaw is not None else self._pose["yaw"]
            if not all(_is_finite_number(v) for v in (candidate_x, candidate_y, candidate_yaw)):
                raise ArbitrationError(400, "invalid_pose", "Relocalization hint coordinates must be finite numbers.")
            col, row = _world_to_cell(map_doc, candidate_x, candidate_y)
            cell = _cell_value(map_doc, col, row)
            if cell != ".":
                self._localization_state = "off_map"
                self._confidence = 0.0
                self._stop_confirmations = 0
                self._persist_state_locked()
                result = {
                    "relocalized": False,
                    "localization_state": "off_map",
                    "confidence": 0.0,
                    "stop_confirmations": 0,
                    "reason": f"position_on_{cell or 'out_of_bounds'}",
                    "pose": dict(self._pose),
                    "evidence_class": self._evidence_class(),
                }
            else:
                requested_stops = max(1, min(int(stops), 2))
                scan_sample = self._run_sim_scan_if_supported(0.35 if requested_stops >= 2 else -0.25)
                if hint_x is not None or hint_y is not None or hint_yaw is not None:
                    self._pose = {
                        "x": round(candidate_x, 4),
                        "y": round(candidate_y, 4),
                        "yaw": round(candidate_yaw, 4),
                    }
                    self._stop_confirmations = requested_stops
                else:
                    self._stop_confirmations = min(2, self._stop_confirmations + requested_stops)
                rays = compute_synthetic_tof_rays(map_doc, self._pose, self._dynamic_obstacles)
                hit_count = sum(1 for r in rays if r["hit"])
                if self._stop_confirmations >= 2 and hit_count >= 3:
                    self._localization_state = "localized"
                    self._confidence = round(min(0.96, 0.72 + 0.03 * hit_count), 3)
                    relocalized = True
                else:
                    self._localization_state = "relocalizing"
                    self._confidence = round(0.35, 3)
                    relocalized = False
                self._persist_state_locked()
                result = {
                    "relocalized": relocalized,
                    "localization_state": self._localization_state,
                    "confidence": self._confidence,
                    "stop_confirmations": self._stop_confirmations,
                    "pose": dict(self._pose),
                    "tof_hits": hit_count,
                    "evidence_class": self._evidence_class(),
                    "physics_sim_sample": scan_sample,
                }

        self.event_bus.publish(
            "explorer.relocalized",
            result,
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        self.event_bus.publish(
            "explorer.pose.updated",
            {
                "pose": result["pose"],
                "localization_state": result["localization_state"],
                "confidence": result["confidence"],
            },
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        return result

    def interrupt_active(self, reason: str) -> bool:
        """Immediately interrupt an active navigation mission without advancing stop_epoch."""
        cancel_ev: threading.Event | None = None
        mid: str | None = None
        with self._lock:
            mid = self._active_nav_mission_id
            cancel_ev = self._active_nav_cancel
            self._active_nav_reason = reason
            self._active_route = []
        if cancel_ev is not None:
            cancel_ev.set()
            return mid is not None
        return False

    def manual_teleop(
        self,
        *,
        client_id: str,
        vx: float = 0.0,
        vy: float = 0.0,
        vyaw: float = 0.0,
        duration_ms: int = 300,
        deadman_ms: int = 500,
        expected_epoch: int | None = None,
    ) -> dict[str, Any]:
        """Bounded manual motion with immediate autonomous override and deadman watchdog."""
        self.arbitration.check_epoch(expected_epoch)
        if not all(_is_finite_number(v) for v in (vx, vy, vyaw)):
            raise ArbitrationError(400, "invalid_command", "vx, vy, and vyaw must be finite numbers.")
        if not _is_finite_number(duration_ms) or not _is_finite_number(deadman_ms):
            raise ArbitrationError(400, "invalid_command", "duration_ms and deadman_ms must be numeric.")

        c_vx = max(-MAX_TELEOP_VX, min(MAX_TELEOP_VX, float(vx)))
        c_vy = max(-MAX_TELEOP_VY, min(MAX_TELEOP_VY, float(vy)))
        c_vyaw = max(-MAX_TELEOP_VYAW, min(MAX_TELEOP_VYAW, float(vyaw)))
        dur_ms = max(MIN_TELEOP_DURATION_MS, min(MAX_TELEOP_DURATION_MS, int(duration_ms)))
        dm_ms = max(MIN_DEADMAN_MS, min(MAX_DEADMAN_MS, int(deadman_ms)))

        overrode_nav = self.interrupt_active("manual_override")
        clamped_by_guard = False
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            dt = dur_ms / 1000.0
            yaw = self._pose["yaw"] + c_vyaw * dt
            nx = self._pose["x"] + (c_vx * math.cos(yaw) - c_vy * math.sin(yaw)) * dt
            ny = self._pose["y"] + (c_vx * math.sin(yaw) + c_vy * math.cos(yaw)) * dt
            col, row = _world_to_cell(map_doc, nx, ny)
            cell = _cell_value(map_doc, col, row)
            if cell != "." or (col, row) in self._dynamic_obstacles:
                clamped_by_guard = True
                self._pose["yaw"] = round(yaw, 4)
            else:
                self._pose = {"x": round(nx, 4), "y": round(ny, 4), "yaw": round(yaw, 4)}
            self._teleop_vel = {"vx": round(c_vx, 4), "vy": round(c_vy, 4), "vyaw": round(c_vyaw, 4)}
            self._persist_state_locked()
            pose_snap = dict(self._pose)
            vel_snap = dict(self._teleop_vel)

            self._cancel_teleop_timer_locked()

            def _watchdog_expire() -> None:
                with self._lock:
                    self._teleop_vel = {"vx": 0.0, "vy": 0.0, "vyaw": 0.0}
                    self._teleop_timer = None
                self.event_bus.publish(
                    "explorer.teleop.watchdog_stop",
                    {"reason": "deadman_timeout", "pose": dict(self._pose)},
                    visibility="public",
                    epoch=self.arbitration.stop_epoch,
                )

            timer = threading.Timer(dm_ms / 1000.0, _watchdog_expire)
            timer.daemon = True
            self._teleop_timer = timer
            timer.start()

        payload = {
            "accepted": True,
            "evidence_class": self._evidence_class(),
            "pose": pose_snap,
            "velocity": vel_snap,
            "duration_ms": dur_ms,
            "deadman_ms": dm_ms,
            "clamped_by_guard": clamped_by_guard,
            "overrode_navigation": overrode_nav,
            "actor": client_id,
        }
        self.event_bus.publish(
            "explorer.pose.updated",
            {
                "pose": pose_snap,
                "localization_state": self._localization_state,
                "confidence": self._confidence,
                "source": "manual_teleop",
            },
            visibility="public",
            epoch=self.arbitration.stop_epoch,
        )
        return payload

    def heartbeat(self, mission_id: str, client_id: str) -> dict[str, Any]:
        with self._lock:
            if self._active_nav_mission_id != mission_id:
                raise ArbitrationError(404, "not_found", f"No active navigation mission '{mission_id}'.")
            self._active_nav_heartbeat = time.monotonic()
            return {"ok": True, "mission_id": mission_id, "client_id": client_id}

    def inject_sim_event(self, event_type: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Inject synthetic fault/obstacle events in virtual or simulated targets (refused on physical)."""
        if self.adapter.target_id == "physical" or self.adapter.target_mode == "physical":
            raise ArbitrationError(403, "forbidden", "Simulation fault injection is disabled on physical targets.")
        data = params or {}
        etype = str(event_type or "").strip().lower()
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            if etype == "obstacle":
                target_cell: tuple[int, int] | None = None
                if "col" in data and "row" in data:
                    if not (_is_finite_number(data["col"]) and _is_finite_number(data["row"])):
                        raise ArbitrationError(400, "invalid_request", "col and row must be finite numbers.")
                    target_cell = (int(data["col"]), int(data["row"]))
                elif "x" in data and "y" in data:
                    if not (_is_finite_number(data["x"]) and _is_finite_number(data["y"])):
                        raise ArbitrationError(400, "invalid_request", "x and y must be finite numbers.")
                    target_cell = _world_to_cell(map_doc, float(data["x"]), float(data["y"]))
                elif self._active_route and len(self._active_route) >= 2:
                    ahead_raw = data.get("ahead_steps", 2)
                    if not _is_finite_number(ahead_raw):
                        raise ArbitrationError(400, "invalid_request", "ahead_steps must be a finite number.")
                    idx = min(len(self._active_route) - 2, max(1, int(ahead_raw)))
                    wp = self._active_route[idx]
                    target_cell = (int(wp["col"]), int(wp["row"]))
                else:
                    raise ArbitrationError(400, "invalid_obstacle", "Provide col/row, x/y, or have an active route.")
                self._dynamic_obstacles.add(target_cell)
                out = {"event": "obstacle", "cell": list(target_cell), "obstacles": [[c, r] for c, r in sorted(self._dynamic_obstacles)]}
            elif etype == "clear_obstacles":
                self._dynamic_obstacles.clear()
                out = {"event": "clear_obstacles", "obstacles": []}
            elif etype == "reposition":
                rx_raw = data.get("x", self._pose["x"])
                ry_raw = data.get("y", self._pose["y"])
                ryaw_raw = data.get("yaw", self._pose["yaw"])
                if not (_is_finite_number(rx_raw) and _is_finite_number(ry_raw) and _is_finite_number(ryaw_raw)):
                    raise ArbitrationError(400, "invalid_request", "Reposition x, y, and yaw must be finite numbers.")
                rx, ry, ryaw = float(rx_raw), float(ry_raw), float(ryaw_raw)
                self._pose = {"x": round(rx, 4), "y": round(ry, 4), "yaw": round(ryaw, 4)}
                self._localization_state = "lost"
                self._confidence = 0.0
                self._stop_confirmations = 0
                self._persist_state_locked()
                out = {"event": "reposition", "pose": dict(self._pose), "localization_state": "lost", "confidence": 0.0}
            elif etype == "bump":
                self._localization_state = "bumped"
                self._confidence = round(min(self._confidence, 0.7), 3)
                self._persist_state_locked()
                out = {"event": "bump", "localization_state": "bumped", "confidence": self._confidence}
            elif etype == "localization_loss":
                self._localization_state = "lost"
                self._confidence = 0.0
                self._stop_confirmations = 0
                self._persist_state_locked()
                out = {"event": "localization_loss", "localization_state": "lost", "confidence": 0.0}
            elif etype == "disconnect":
                out = {"event": "disconnect"}
            elif etype in ("pickup", "fall"):
                out = {"event": etype}
            else:
                raise ArbitrationError(400, "invalid_event", f"Unknown sim event '{etype}'.")

        if etype in ("reposition", "localization_loss"):
            self.interrupt_active("localization_lost")
            self.event_bus.publish(
                "explorer.localization.lost",
                out,
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )
        elif etype == "disconnect":
            self.interrupt_active("client_disconnected")
        elif etype in ("pickup", "fall"):
            self.interrupt_active(f"safety_{etype}")
            self.event_bus.publish(
                "explorer.safety.interrupted",
                {"reason": f"safety_{etype}"},
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )
        elif etype in ("obstacle", "clear_obstacles"):
            self.event_bus.publish(
                "explorer.obstacle.updated",
                out,
                visibility="public",
                epoch=self.arbitration.stop_epoch,
            )
        return out

    def navigate(
        self,
        *,
        client_id: str,
        destination_id: str | None = None,
        target_x: float | None = None,
        target_y: float | None = None,
        session_id: str | None = None,
        expected_epoch: int | None = None,
        timeout_ms: int = 15000,
        step_interval_ms: int = 60,
        heartbeat_timeout_ms: int | None = None,
        max_replans: int = 3,
        is_return_home: bool = False,
        on_terminal: Callable[[dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Navigate to a named destination or map point with obstacle replanning and arrival verification."""
        self.arbitration.check_epoch(expected_epoch)
        with self._lock:
            map_doc = self._load_map_locked(self._active_map_id)
            if self._localization_state not in ("localized", "bumped") or self._confidence < MIN_LOC_CONFIDENCE:
                raise ArbitrationError(
                    409,
                    "localization_lost",
                    "Cannot navigate while localization is lost or unconfirmed; relocalize first.",
                    localization_state=self._localization_state,
                    confidence=round(self._confidence, 3),
                )
            plan = self.plan_route(destination_id=destination_id, target_x=target_x, target_y=target_y)
            dest = plan.get("destination")
            goal_xy = (dest["x"], dest["y"]) if dest else (float(target_x), float(target_y))  # type: ignore[arg-type]
            tol_m = float(dest["tolerance_m"]) if dest else 0.25
            dest_label = dest["name"] if dest else f"({goal_xy[0]:.2f}, {goal_xy[1]:.2f})"
            dest_id_val = dest["dest_id"] if dest else None
            companion = self._companion

        if companion is not None:
            feas = companion.check_mission_feasibility(
                kind="return_home" if is_return_home else "navigate",
                destination_id=dest_id_val,
                distance_m=float(plan.get("distance_m") or 0.0),
                duration_s=max(1.0, len(plan.get("waypoints") or []) * max(10, int(step_interval_ms)) / 1000.0),
                is_return_home=is_return_home,
            )
            if not feas["feasible"]:
                self.event_bus.publish(
                    "companion.mission.rejected",
                    {"destination_id": dest_id_val, "reason": feas["reason"], "details": feas},
                    visibility="public",
                    epoch=self.arbitration.stop_epoch,
                )
                status_code = 409 if feas["reason"] in ("recovery_required", "telemetry_stale", "battery_depleted_safe_park") else 422
                raise ArbitrationError(status_code, feas["reason"], feas["message"], feasibility=feas)

        if not plan["reachable"]:
            raise ArbitrationError(
                422,
                "route_unreachable",
                f"Destination '{dest_label}' is currently unreachable ({plan['blocked_reason']}).",
                blocked_reason=plan["blocked_reason"],
            )

        cancel_event = threading.Event()
        mission = self.arbitration.acquire_mission(
            client_id=client_id,
            session_id=session_id,
            kind="return_home" if is_return_home else "navigate",
            title=f"{'Return Home' if is_return_home else 'Navigate'}: {dest_label}",
            payload={
                "map_id": map_doc["map_id"],
                "destination_id": dest_id_val,
                "goal": {"x": goal_xy[0], "y": goal_xy[1]},
                "is_return_home": is_return_home,
                "initial_distance_m": plan["distance_m"],
            },
            expected_epoch=expected_epoch,
            cancel_hook=lambda r: self.interrupt_active(r),
            visibility="public",
        )
        mid = mission["mission_id"]
        epoch = mission["epoch"]
        step_s = max(10, min(1000, int(step_interval_ms))) / 1000.0
        to_s = max(0.2, min(120.0, int(timeout_ms) / 1000.0))
        hb_s = max(0.15, int(heartbeat_timeout_ms) / 1000.0) if heartbeat_timeout_ms is not None else None
        max_rep = max(0, min(10, int(max_replans)))

        with self._lock:
            self._active_nav_mission_id = mid
            self._active_nav_dest_id = dest_id_val
            self._active_nav_cancel = cancel_event
            self._active_nav_reason = None
            self._active_nav_heartbeat = time.monotonic()
            self._active_route = list(plan["waypoints"])

        def _finish_cb(final_mission: dict[str, Any] | None) -> None:
            if on_terminal and final_mission:
                try:
                    on_terminal(final_mission)
                except Exception:
                    pass

        def _run() -> None:
            started_t = time.monotonic()
            route = list(plan["waypoints"])
            wp_idx = 0
            replans = 0
            distance_traveled = 0.0
            sim_samples: list[dict[str, Any]] = []
            final_snap: dict[str, Any] | None = None

            def _safe_adapter_stop() -> None:
                try:
                    self.adapter.stop()
                except Exception:
                    pass

            try:
                sample0 = self._run_sim_scan_if_supported(0.0)
                if sample0:
                    sim_samples.append(sample0)
                self.event_bus.publish(
                    "explorer.route.planned",
                    {
                        "mission_id": mid,
                        "destination_id": dest_id_val,
                        "waypoint_count": len(route),
                        "distance_m": plan["distance_m"],
                        "waypoints": route,
                    },
                    visibility="public",
                    epoch=epoch,
                    mission_id=mid,
                )

                while wp_idx < len(route):
                    if cancel_event.is_set() or self.arbitration.stop_epoch != epoch:
                        with self._lock:
                            reason = self._active_nav_reason or "cancelled"
                        if reason not in ("manual_override", "client_cancel", "manual_stop", "pwa_manual_stop", "ui_nav_cancel"):
                            _safe_adapter_stop()
                        final_snap = self.arbitration.update_mission(
                            mid,
                            status="failed" if reason not in ("client_cancel", "manual_stop", "pwa_manual_stop", "ui_nav_cancel") else "stopped",
                            reason=reason,
                            event_type="mission.failed" if reason not in ("client_cancel", "manual_stop", "pwa_manual_stop", "ui_nav_cancel") else "mission.stopped",
                            require_epoch=epoch,
                        )
                        return

                    if (time.monotonic() - started_t) > to_s:
                        _safe_adapter_stop()
                        final_snap = self.arbitration.update_mission(
                            mid,
                            status="timed_out",
                            reason="navigation_timeout",
                            event_type="mission.timed_out",
                            require_epoch=epoch,
                        )
                        return

                    if hb_s is not None:
                        with self._lock:
                            hb_age = time.monotonic() - self._active_nav_heartbeat
                        if hb_age > hb_s:
                            _safe_adapter_stop()
                            final_snap = self.arbitration.update_mission(
                                mid,
                                status="failed",
                                reason="client_disconnected",
                                event_type="mission.failed",
                                require_epoch=epoch,
                            )
                            return

                    if companion is not None:
                        live_check = companion.check_live_safety(is_return_home=is_return_home)
                        if not live_check["safe"]:
                            _safe_adapter_stop()
                            self.event_bus.publish(
                                "companion.mission.interrupted",
                                {"mission_id": mid, "reason": live_check["reason"], "details": live_check},
                                visibility="public",
                                epoch=epoch,
                                mission_id=mid,
                            )
                            final_snap = self.arbitration.update_mission(
                                mid,
                                status="failed",
                                reason=live_check["reason"],
                                event_type="mission.failed",
                                require_epoch=epoch,
                            )
                            return

                    with self._lock:
                        if self._localization_state not in ("localized", "bumped") or self._confidence < MIN_LOC_CONFIDENCE:
                            _safe_adapter_stop()
                            final_snap = self.arbitration.update_mission(
                                mid,
                                status="failed",
                                reason="localization_lost",
                                event_type="mission.failed",
                                require_epoch=epoch,
                            )
                            return
                        cur_map = self._load_map_locked(self._active_map_id)
                        nxt = route[wp_idx]
                        nc, nr = int(nxt["col"]), int(nxt["row"])
                        cell = _cell_value(cur_map, nc, nr)
                        blocked_now = cell != "." or (nc, nr) in self._dynamic_obstacles
                        if blocked_now:
                            cur_xy = (self._pose["x"], self._pose["y"])
                            self.event_bus.publish(
                                "explorer.obstacle.detected",
                                {"mission_id": mid, "cell": [nc, nr], "replans": replans},
                                visibility="public",
                                epoch=epoch,
                                mission_id=mid,
                            )
                            if replans >= max_rep:
                                _safe_adapter_stop()
                                final_snap = self.arbitration.update_mission(
                                    mid,
                                    status="failed",
                                    reason="route_blocked",
                                    event_type="mission.failed",
                                    require_epoch=epoch,
                                )
                                return
                            new_plan = plan_grid_path(cur_map, cur_xy, goal_xy, self._dynamic_obstacles)
                            if not new_plan["reachable"]:
                                _safe_adapter_stop()
                                final_snap = self.arbitration.update_mission(
                                    mid,
                                    status="failed",
                                    reason="route_blocked",
                                    event_type="mission.failed",
                                    require_epoch=epoch,
                                )
                                return
                            replans += 1
                            route = list(new_plan["waypoints"])
                            wp_idx = 1 if len(route) > 1 else 0
                            self._active_route = list(route)
                            self.event_bus.publish(
                                "explorer.route.replanned",
                                {
                                    "mission_id": mid,
                                    "replans": replans,
                                    "distance_m": new_plan["distance_m"],
                                    "waypoints": route,
                                },
                                visibility="public",
                                epoch=epoch,
                                mission_id=mid,
                            )
                            continue

                        prev_x, prev_y = self._pose["x"], self._pose["y"]
                        nx, ny = float(nxt["x"]), float(nxt["y"])
                        step_dist = math.hypot(nx - prev_x, ny - prev_y)
                        yaw = math.atan2(ny - prev_y, nx - prev_x) if step_dist > 1e-4 else self._pose["yaw"]
                        self._pose = {"x": round(nx, 4), "y": round(ny, 4), "yaw": round(yaw, 4)}
                        distance_traveled += step_dist
                        self._persist_state_locked()
                        pose_snap = dict(self._pose)
                        progress = (wp_idx + 1) / max(1, len(route))

                    if wp_idx in (len(route) // 2, len(route) - 1):
                        scan = self._run_sim_scan_if_supported(0.28 if wp_idx % 2 == 0 else -0.28)
                        if scan:
                            sim_samples.append(scan)

                    self.event_bus.publish(
                        "explorer.pose.updated",
                        {
                            "mission_id": mid,
                            "pose": pose_snap,
                            "localization_state": self._localization_state,
                            "confidence": self._confidence,
                            "waypoint_index": wp_idx,
                            "waypoint_total": len(route),
                        },
                        visibility="public",
                        epoch=epoch,
                        mission_id=mid,
                    )
                    self.arbitration.update_mission(
                        mid,
                        progress=min(0.95, progress),
                        step=f"nav:{wp_idx + 1}/{len(route)}",
                        require_epoch=epoch,
                    )
                    wp_idx += 1
                    if wp_idx < len(route) and cancel_event.wait(step_s):
                        continue

                # Arrival verification gate
                with self._lock:
                    cur_map = self._load_map_locked(self._active_map_id)
                    dist_err = math.hypot(self._pose["x"] - goal_xy[0], self._pose["y"] - goal_xy[1])
                    fc, fr = _world_to_cell(cur_map, self._pose["x"], self._pose["y"])
                    cell_ok = _cell_value(cur_map, fc, fr) == "." and (fc, fr) not in self._dynamic_obstacles
                    loc_ok = self._localization_state == "localized" and self._confidence >= MIN_LOC_CONFIDENCE
                    verified = dist_err <= tol_m and cell_ok and loc_ok
                    if verified:
                        arrival_failure_reason = None
                    elif dist_err > tol_m:
                        arrival_failure_reason = "distance_exceeded"
                    elif not cell_ok:
                        arrival_failure_reason = "cell_blocked"
                    else:
                        arrival_failure_reason = "localization_not_confirmed"
                    result = {
                        "evidence_class": self._evidence_class(),
                        "destination_id": dest_id_val,
                        "destination_name": dest_label,
                        "arrival_verified": verified,
                        "arrival_failure_reason": arrival_failure_reason,
                        "distance_error_m": round(dist_err, 4),
                        "distance_traveled_m": round(distance_traveled, 4),
                        "replans": replans,
                        "final_pose": dict(self._pose),
                        "localization_state": self._localization_state,
                        "confidence": round(self._confidence, 3),
                        "physical_charging": False,
                        "docking_supported": False,
                        "physics_sim_samples": sim_samples,
                    }
                    self._last_arrival = dict(result)
                    self._active_route = []

                if verified:
                    self.event_bus.publish(
                        "explorer.arrived",
                        {"mission_id": mid, **result},
                        visibility="public",
                        epoch=epoch,
                        mission_id=mid,
                    )
                    final_snap = self.arbitration.update_mission(
                        mid,
                        status="completed",
                        progress=1.0,
                        step="arrived_verified",
                        result=result,
                        require_epoch=epoch,
                        event_type="mission.completed",
                    )
                else:
                    final_snap = self.arbitration.update_mission(
                        mid,
                        status="failed",
                        reason="arrival_unverified",
                        result=result,
                        require_epoch=epoch,
                        event_type="mission.failed",
                    )
            except Exception as exc:
                final_snap = self.arbitration.update_mission(
                    mid,
                    status="failed",
                    reason=str(exc)[:180],
                    require_epoch=epoch,
                    event_type="mission.failed",
                )
            finally:
                with self._lock:
                    if self._active_nav_mission_id == mid:
                        self._active_nav_mission_id = None
                        self._active_nav_dest_id = None
                        self._active_nav_cancel = None
                        self._active_route = []
                if final_snap is None:
                    try:
                        final_snap = self.arbitration.get_mission(mid, client_id=client_id, is_admin=True)
                    except Exception:
                        pass
                _finish_cb(final_snap)

        worker = threading.Thread(target=_run, name=f"pato-nav-{mid}", daemon=True)
        self.arbitration.register_worker(mid, worker)
        worker.start()
        return mission
