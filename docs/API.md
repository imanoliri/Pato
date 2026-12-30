# Pato Local HTTP & SSE API (v0.1)

Base URL default: `http://127.0.0.1:8765`

## Authentication

Protected endpoints accept:
- `Authorization: Bearer <token>`
- `X-Pato-Token: <token>`
- `?token=<token>` (accepted **only** on `GET /api/events` for browser `EventSource`)

Manage client tokens outside Git:

```bash
python3 -m pato tokens list
python3 -m pato tokens create --client-id client-a --scopes perform,stop
```

## Public Endpoints

### `GET /api/health`
Returns liveness, version, active target (`virtual` default), `stop_epoch`, `busy`, and standalone flags (`requires_llm: false`, `requires_cloud: false`).

### `GET /api/capabilities`
Returns explicit capability map marking each capability's `supported` boolean and `mode` (`virtual`, `simulated`, `physical`, or `unavailable`).

### `GET /api/ui/bootstrap`
Returns the local `local-ui` session token for same-origin local PWA convenience (disabled when `PATO_REQUIRE_EXPLICIT_TOKEN=1`).

## Authenticated Endpoints

### `GET /api/auth/session`
Returns caller `client_id`, `scopes`, and `is_admin` (never returns raw tokens).

### `GET /api/storage/status`
Returns `$PATO_DATA_DIR` layout confirmation (`outside_repo: true`), item counts, total bytes, and configured quotas without exposing private host paths.

### `GET /api/state`
Returns current arbitration state (`target`, `mode`, `stop_epoch`, `busy`, `active_mission`).

### `POST /api/missions/hello` (scope: `perform`)
Starts a synchronized Hello Pato mission (`speak` + `gesture` + `expression` + `quack`).
- Returns `202 Accepted` with `{ "mission": { ... } }`.
- Returns `409 busy` if another mission currently owns output.
- Returns `409 stale_epoch` if `expected_epoch` does not match current `stop_epoch`.

Optional JSON fields: `text`, `gesture`, `expression`, `duration_ms`, `timeout_ms`, `session_id`, `expected_epoch`.

### `GET /api/missions` and `GET /api/missions/{mission_id}`
Lists or fetches mission details visible to the caller (public missions or caller-owned session missions; admin sees all).

### `POST /api/missions/{mission_id}/cancel`
Cancels an active mission owned by the caller (or any mission for admin), increments `stop_epoch`, and emits `mission.cancelled`.

### `POST /api/stop` (scope: `stop`)
AI-independent immediate stop. Always succeeds (`200`), increments `stop_epoch`, stops the target adapter, cancels any active mission, and emits public `system.stopped` + `mission.stopped` events.

### `GET /api/events` (SSE) and `GET /api/events/recent`
- Streams `connection.ready` followed by real-time events isolated to the caller's visibility (`public` events plus caller-owned `session` events).
- Optional `Last-Event-ID` emits bounded diagnostic history marked `replayed: true, command_replay: false`. It **never** re-executes commands or motion.


## Performer (`pato.script.v1`, P2.1)

Supported step types: `speak`, `gesture`, `sound`, `wait`, `cue`, `move` (capability-gated on `locomotion`), `visual` (capability-gated on `external_visuals`). Unsafe or unknown steps are rejected before start (`400 invalid_script`). Missing required capabilities fail pre-start (`422 capability_unsupported`); `optional: true` steps skip cleanly with explicit `performer.step.skipped` events.

- `GET /api/performer/scripts` — list built-in synthetic and private saved scripts
- `GET /api/performer/scripts/{script_id}` — fetch full script document
- `POST /api/performer/validate` & `POST /api/performer/preview` — dry-run validation, duration estimate, capability/missing-media warnings
- `POST /api/performer/scripts` — validate and save script into `$PATO_DATA_DIR/scripts/`
- `POST /api/performer/play` — start autonomous timed playback (`202 Accepted`; `409 busy` on lock conflict)
- `POST /api/performer/replay` — replay script with a new `mission_id` and current `stop_epoch`
- `POST /api/performer/missions/{id}/pause|resume|cue|cancel` — control active performance


## Storyteller (`pato.story.v1`, P3.1)

Built directly on top of Performer. Accepts JSON (`pato.story.v1`), structured text/Markdown, or SSRF-safe public URLs (256 KiB cap, 5s timeout, copies stored strictly in `$PATO_DATA_DIR/stories/`).

- `GET /api/stories` — list built-in synthetic and saved private stories
- `GET /api/stories/{story_id}` — fetch full story document
- `POST /api/stories` — validate and save story JSON or Markdown/text content
- `POST /api/stories/import-url` — SSRF-checked fetch and save
- `POST /api/stories/start` — start story session (`202 Accepted`)
- `GET /api/stories/sessions/{session_id}` — current chapter, clue, choices, offline activity
- `POST /api/stories/sessions/{session_id}/choose` — parent cue branch selection (`400 invalid_choice` preserves state)
- `POST /api/stories/sessions/{session_id}/repeat-clue` — deterministic clue replay without rerolling
- `POST /api/stories/sessions/{session_id}/next|pause|resume|stop` — manual page turn, pause, resume, quiet stop


## Conversation (`P4.1`)

Explicit mic activation (`listening: false` by default), visible listening indicator, mute control, zero passive listening, zero default transcript persistence on disk, session-scoped event/client isolation (`403` to other clients), stale reply rejection (`409 stale_reply`), and Performer-routed expressive replies.

- `GET /api/conversation/providers` — list pluggable providers (`deterministic_local`, `external_agent`)
- `POST /api/conversation/sessions` — create session (`provider_id`, `on_provider_error`: `quiet_exit` default or `local_fallback`)
- `GET /api/conversation/sessions/{session_id}` — inspect owned session state & last turn latency
- `POST /api/conversation/sessions/{session_id}/mic` — explicit `{listening, muted}` toggle
- `POST /api/conversation/sessions/{session_id}/utterance` — submit explicit utterance (`ignored_silence` on empty text)
- `POST /api/conversation/sessions/{session_id}/reply` — external client reply for active `turn_id` and `expected_epoch`
- `POST /api/conversation/sessions/{session_id}/close` — close session and clear ephemeral state


## Playground (`pato.activity.v1`, P5.1)

Reusable `invitation -> clue -> offline_action -> hint -> finish / quiet_abandonment` primitives built on top of Storyteller and Performer (zero duplicated story engine, zero personal profile persistence).

- `GET /api/playground/activities` — list built-in synthetic (`sunbeam_treasure_hunt`, `cloud_spotter_lab`) and saved private activities
- `GET /api/playground/activities/{activity_id}` — fetch full activity definition
- `POST /api/playground/activities` — validate and save activity JSON into `$PATO_DATA_DIR/activities/`
- `POST /api/playground/start` — start session with deterministic clue selection (`seed` fixed per session)
- `GET /api/playground/sessions/{session_id}` — inspect active round, clue, offline action, hints
- `POST /api/playground/sessions/{session_id}/repeat-clue` — repeat exact clue without rerolling
- `POST /api/playground/sessions/{session_id}/hint` — play next optional hint without advancing round
- `POST /api/playground/sessions/{session_id}/advance` — idempotent advance (`idempotency_key` / `action_seq` prevents rapid-tap skips)
- `POST /api/playground/sessions/{session_id}/pause|resume|abandon` — pause, resume, or quiet abandonment

## Physics Simulator Adapter (`P0.2`)

Start Pato against an external upstream Microduck MuJoCo `duck-body` server (`PROTOCOL = 1`):

```bash
python3 -m pato serve --target simulator --sim-endpoint 127.0.0.1:7801
```

`PATO_SIM_ENDPOINT` may be used instead of `--sim-endpoint`. When neither is set, `--target simulator` remains an explicit `unavailable` stub.

- `GET /api/simulator/telemetry` (authenticated) — returns live `sim_time`, `trunk_z`, `imu`, 15 `joints`, summarized 8×8 VL53L5CX `tof` stats (`valid_zones`, `no_target_zones`, `min_distance_m`, `max_distance_m`), and `slow_sensors` marked `mocked: true`. Returns `503 simulator_unavailable` when no simulator endpoint is active.
