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


## Performer (`pato.script.v1`, P2)

Supported step types: `speak`, `gesture`, `sound`, `wait`, `cue`, `move` (capability-gated on `locomotion`; executes genuine MuJoCo walk/skills on `microduck-mcp` and fails `422` on virtual/unavailable targets), `visual` (capability-gated on `external_visuals`). Unsafe or unknown steps (and boolean/non-finite `move` `vx`/`vy`/`vyaw`) are rejected before start (`400 invalid_script`). Missing required capabilities or targets reporting `timed_scripts.supported: false` (e.g., `physical` stub) fail pre-start (`422 capability_unsupported`); `optional: true` steps skip cleanly with explicit `performer.step.skipped` events. Completed missions report `simulated_actions` and `virtual_actions` separately.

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


## Conversation (`P4`)

Explicit mic activation (`listening: false` by default), visible listening indicator, mute control, permission-denied fallback (`permission_state`), acoustic echo/feedback suppression (`ignored_feedback`), barge-in interruption, global `/api/stop` listener reset, zero passive listening, zero default transcript persistence on disk, session-scoped event/client isolation (`403` to other clients), stale reply rejection (`409 stale_reply`), disconnect cancellation, real external-agent latency stats, and Performer-routed expressive replies.

- `GET /api/conversation/providers` — list pluggable providers (`deterministic_local`, `external_agent`, plus optional `webhook` when `PATO_CONVERSATION_WEBHOOK_URL` is configured)
- `POST /api/conversation/sessions` — create session (`provider_id`, `on_provider_error`: `quiet_exit` default or `local_fallback`, `channel`, `provider_timeout_ms`)
- `GET /api/conversation/sessions/{session_id}` — inspect owned session state, `permission_state`, `disconnected`, `speaking`, and ephemeral `latency_stats` (`turns`, `last_ms`, `avg_total_ms`, `max_total_ms`)
- `POST /api/conversation/sessions/{session_id}/mic` — explicit `{listening, muted, permission_state}` toggle (`denied`/`unavailable` forces `listening: false`)
- `POST /api/conversation/sessions/{session_id}/utterance` — submit explicit utterance (`ignored_silence` on empty text, `ignored_feedback` on self-output echo, optional `interrupt: true` barge-in canceling the session's active reply, `source`: `voice`|`text`)
- `POST /api/conversation/sessions/{session_id}/reply` — external client reply for active `turn_id` and `expected_epoch` (records real `provider_ms` and `total_turn_ms`)
- `POST /api/conversation/sessions/{session_id}/disconnect` — cancel active output, disable mic, mark disconnected, reject late replies (`409 stale_reply`)
- `POST /api/conversation/sessions/{session_id}/provider-loss` — handle external provider drop (`quiet_exit` default or explicit `local_fallback`)
- `POST /api/conversation/sessions/{session_id}/close` — close session and clear ephemeral state

SSE events (session-scoped): `conversation.session.started`, `conversation.mic.state`, `conversation.utterance`, `conversation.reply`, `conversation.interrupted`, `conversation.feedback_ignored`, `conversation.disconnected`, `conversation.provider_unavailable`, `conversation.session.closed`.


## Playground (`pato.activity.v1`, P5)

Reusable `invitation -> clue -> offline_action -> hint -> finish / quiet_abandonment` primitives built on top of Storyteller (`pato.story.v1` schema validated on every session start) and Performer (zero duplicated story engine, zero personal profile persistence).

- `GET /api/playground/activities` — list built-in synthetic (`sunbeam_treasure_hunt`, `cloud_spotter_lab`) and saved private activities
- `GET /api/playground/activities/{activity_id}` — fetch full activity definition
- `POST /api/playground/activities` — validate and save activity JSON into `$PATO_DATA_DIR/activities/`
- `POST /api/playground/start` — start session from `activity_id` or inline `activity` with optional `prompt_overrides` (`invitation`, `finish`, `finish_offline_prompt`, `quiet_abandonment`, `title`), optional `voice_enabled` / `provider_id` / `on_provider_error`, and deterministic clue selection (`seed` fixed per session)
- `GET /api/playground/sessions/{session_id}` — inspect active round, clue, offline action, hints, `story_schema`, `compiled_chapter_count`, and voice state
- `POST /api/playground/sessions/{session_id}/repeat-clue` — repeat exact clue without rerolling (`409 session_paused` while paused)
- `POST /api/playground/sessions/{session_id}/hint` — play next optional hint without advancing round (`409 session_paused` while paused)
- `POST /api/playground/sessions/{session_id}/advance` — idempotent advance (`idempotency_key` / `action_seq` prevents rapid-tap skips; `expected_epoch` / `expected_round_index` reject stale inputs; `409 session_paused` while paused)
- `POST /api/playground/sessions/{session_id}/voice` — optional explicit voice-cue mic toggle (`listening`, `muted`, `permission_state`; off by default)
- `POST /api/playground/sessions/{session_id}/voice-cue` — optional deterministic voice cue routing (`repeat`, `hint`, `done`/`next`, `pause`, `resume`, `stop`/`abandon`) with idempotency, stale-epoch/round guards, and zero surprise actions on unrecognized input or provider loss
- `POST /api/playground/sessions/{session_id}/pause|resume|abandon` — pause, resume, or quiet abandonment

SSE events: `playground.started`, `playground.clue.repeated`, `playground.hint`, `playground.round.started`, `playground.paused`, `playground.resumed`, `playground.finished`, `playground.abandoned`, `playground.stopped`, `playground.voice.state`, `playground.voice.ignored`, `playground.voice.provider_unavailable`.

## Physics Simulator Adapter (`P0.2`)

Start Pato against an external upstream Microduck MuJoCo `duck-body` server (`PROTOCOL = 1`):

```bash
python3 -m pato serve --target simulator --sim-endpoint 127.0.0.1:7801
```

`PATO_SIM_ENDPOINT` may be used instead of `--sim-endpoint`. When neither is set, `--target simulator` remains an explicit `unavailable` stub.

- `GET /api/simulator/telemetry` (authenticated) — returns live `sim_time`, `trunk_z`, `imu`, 15 `joints`, summarized 8×8 VL53L5CX `tof` stats (`valid_zones`, `no_target_zones`, `min_distance_m`, `max_distance_m`), and `slow_sensors` marked `mocked: true`. Returns `503 simulator_unavailable` when no simulator endpoint is active.

## Microduck MCP MuJoCo Physics Adapter (`Pato#30`)

Start Pato wrapping a pinned `joeynyc/microduck-mcp` (`0.1.0@2cfc39c02fb2`) headless CPU-MuJoCo sidecar (`duck_sim.py`):

```bash
python3 -m pato serve --target simulator --sim-backend microduck-mcp
```

Env vars: `DUCK_SIM_HOME` (default `~/.local/share/pato/microduck-sim`), `PATO_MICRODUCK_MCP_DIR` (default `~/.local/share/pato/microduck-mcp`), `PATO_SIM_BACKEND=microduck-mcp`, `PATO_MUJOCO_GL` (default `egl`).

- `GET /api/robot/state` (authenticated) — returns live MuJoCo `health`, `state`, `odometry` (`x_m`, `y_m`, `z_m`, `yaw_rad`), active `policy`, `robot_mode`, `fallen`, `loop_hz`, and `physics_available`. On pure `virtual` target, returns `200` with `physics_available: false`.
- `GET /api/simulator/camera?view=follow&width=320&height=240&format=png|json` (authenticated, `?token=` supported for `<img>`) — renders a headless MuJoCo PNG frame (`follow`, `front`, `side`, `top`, `head`). Returns `503 simulator_camera_unavailable` when no camera-capable simulator is active.
- `POST /api/robot/walk` (scope: `perform`) — bounded, cancellable physics walk (`vx`, `vy` clamped to `±0.25 m/s`, `vyaw` clamped to `±1.0 rad/s`, `duration_s` `0.2..6.0 s`, rejects boolean/non-finite values with `400`, 15% battery floor, fallen guard, `expected_epoch` & `409 busy` arbitration). Returns `odometry_before`, `odometry_after`, `delta_distance_m`, `delta_yaw_rad`, `cancelled`, and `physics_executed: true`. Returns `503 locomotion_unavailable` on `virtual` or `physical` stub targets.
- `POST /api/robot/behavior` (scope: `perform`) — discrete physical skill (`sit`, `stand`, `getup`, `pickup`, `kick_left`, `kick_right`, `roulade`, `head`, `reset`, `quack`). `quack` is explicitly marked `physics_executed: false, evidence_class: "virtual"` because MuJoCo has no speaker. Returns `503 behavior_unavailable` on `virtual` target.

## Explorer (`pato.map.v1`, P6)

Requires scope `navigate` (or `admin`). Works independently of `conversation` or any LLM. `camera.supported` remains `false` on virtual and `duck-body`-only targets; `automatic_docking` remains `unavailable`.

- `GET /api/explorer/state` — active map, pose, localization confidence, obstacles, route, synthetic ToF rays, recent physics samples
- `GET /api/explorer/maps` & `GET /api/explorer/maps/{map_id}` — list or read built-in synthetic and private maps
- `POST /api/explorer/maps` / `POST /api/explorer/maps/import` — validate and save `pato.map.v1` into `$PATO_DATA_DIR/maps/`
- `POST /api/explorer/maps/{map_id}/select` — switch active map and reset to `home`
- `POST /api/explorer/maps/{map_id}/destinations` & `DELETE /api/explorer/maps/{map_id}/destinations/{dest_id}` — manage named destinations on free `.` cells
- `GET /api/explorer/camera/status` & `GET /api/explorer/camera/frame` — honest camera status (including `camera_endpoint` when supported) + synthetic ToF rays (+ non-waking `peek=True` live MuJoCo `tof` when active)
- `POST /api/explorer/relocalize` — markerless 2-stop geometric relocalization (`off_map` refusal on blocked/out-of-bounds pose; rejects boolean/non-integer `stops` with `400`)
- `POST /api/explorer/plan` — A* route preview avoiding `#`, `X` (`>=2 cm` threshold no-go), `C` (cliff), and dynamic obstacles (`400` on invalid numeric inputs)
- `POST /api/explorer/navigate` — verified destination navigation (`409 localization_lost`, `422 route_unreachable`, `409 busy`, `409 stale_epoch`; reports `arrival_failure_reason` on unverified arrival and halts adapter best-effort on internal safety faults)
- `POST /api/explorer/navigate/{mission_id}/heartbeat` — disconnect watchdog heartbeat
- `POST /api/explorer/teleop` — bounded manual control (`vx`, `vy`, `vyaw` clamped) with immediate autonomous override & deadman timer
- `POST /api/explorer/sim/event` — synthetic obstacle/reposition/bump/loss/disconnect/pickup/fall injection (validates finite numeric fields with `400`; disabled `403` on `physical`)

## Autonomous Companion (`pato.energy_policy.v1`, P7)

Requires scope `companion` (or `admin`). Strictly separates returning to named destination `home` from physical docking and charging (`automatic_docking_supported: false`, `charging_telemetry_supported: false`).

- `GET /api/companion/status` — battery (`volts`, `percent`, `mocked`, `charging_state: "unsupported"`), freshness (`fresh`, `age_s`, `ttl_s`), `power_state`, `recovery_state`, docking flags, and policy
- `GET /api/companion/docking` — upstream-grounded docking investigation (`pollen-robotics/microduck@40f02ee9`, API v79) and required supervised hardware evidence checklist
- `GET /api/companion/feasibility` & `POST /api/companion/feasibility` — check mission energy/freshness/reachability feasibility (`GET` accepts optional non-negative finite `distance_m`, `duration_s`, `destination_id`, `kind`, `is_return_home` query parameters)
- `POST /api/companion/telemetry` — update telemetry (virtual/simulator only; validates non-negative finite `volts`/`percent`/`age_override_s` with `400`; rejects synthetic injection on `physical` with `403`); emits battery-level transitions even during recovery lockout and interrupts active Explorer missions immediately on `battery_critical`, `battery_depleted_safe_park`, or `telemetry_stale`
- `POST /api/companion/return-home` & `GET /api/companion/return-home/{job_id}` — bounded retry return-home coordinator (`409 busy` when another job or mission owns output; treats `/api/stop` and direct mission cancel as clean `stopped` with zero retries; `physical_charging: false`, `docking_supported: false`)
- `POST /api/companion/recover` — supervised manual recovery clearing safe-park lockout and persisting recovery history (validates non-negative finite `battery_percent`/`battery_volts`)
