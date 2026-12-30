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
