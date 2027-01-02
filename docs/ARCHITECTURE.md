# Pato Architecture

Pato is a standalone, open-source local service implemented with Python `>=3.12` standard library modules and a zero-build browser PWA.

## Boundaries

- **No Mandatory External Runtime:** Pato runs without cloud access, an external orchestrator, or an LLM.
- **Agent-Agnostic API:** Optional external clients (character agents, household automations, or third-party scripts) authenticate with scoped tokens and talk to one shared HTTP + SSE contract.
- **Single-Output Arbitration:** `ArbitrationManager` grants output ownership to one active mission at a time and returns `409 busy` to competing clients.
- **AI-Independent Stop & Monotonic Epoch:** `POST /api/stop` always increments `stop_epoch`, interrupts active work immediately, and rejects stale commands (`409 stale_epoch`).
- **Zero Stale Replay on Restart or Reconnect:** On startup, any mission left in `running`/`paused`/`waiting_cue` is reconciled to `interrupted` (`service_restart_no_replay`). Reconnects never replay queued commands.
- **Target Adapters & Evidence Discipline:**
  - `virtual` — browser animation, Web SpeechSynthesis, Web Audio cues (active default).
  - `simulator` — optional stdlib-only TCP NDJSON adapter (`pato/sim_adapter.py`) connecting to upstream Microduck MuJoCo `duck-body` (`PROTOCOL = 1`) when `--sim-endpoint` / `PATO_SIM_ENDPOINT` is supplied (explicit `unavailable` stub otherwise). Audio and battery constants remain marked `mocked: true`; full walking requires `robotd --sim`.
  - `physical` — physical Microduck adapter stub (`unavailable` until hardware arrives).

## Module Layout

| Module | Responsibility |
| --- | --- |
| `pato/storage.py` | `$PATO_DATA_DIR` layout outside Git, `0600`/`0700` atomic writes, verified backup/restore |
| `pato/auth.py` | Constant-time scoped bearer token auth (`tokens.json`) |
| `pato/adapters.py` | `TargetAdapter` contract, `VirtualAdapter`, optional `simulator` dispatch, unavailable stubs |
| `pato/sim_adapter.py` | Stdlib-only TCP NDJSON client & adapter for upstream Microduck MuJoCo `duck-body` (`PROTOCOL = 1`) |
| `pato/events.py` | Thread-safe SSE `EventBus` with session isolation and non-replaying diagnostics buffer |
| `pato/arbitration.py` | Single-output lock, `stop_epoch`, boot reconciliation, `hello_pato` mission runner |
| `pato/server.py` | `ThreadingHTTPServer` HTTP JSON API, SSE stream, static PWA serving |
| `pato/conversation.py` | P4 Conversation: explicit mic, permission/disconnect handling, echo suppression, barge-in, latency stats, global stop hook |
| `pato/providers.py` | Pluggable conversation providers (`deterministic_local`, `external_agent`, optional SSRF-checked `webhook`) |
| `pato/playground.py` | P5 Playground: reusable `pato.activity.v1` flows validated against `pato.story.v1`, inline/prompt overrides, optional safe voice cues |
| `pato/explorer.py` | P6 Explorer: private maps, A* replanning, 2-stop markerless relocalization, bounded teleop, destination nav |
| `pato/companion.py` | P7 Autonomous Companion: energy policy, freshness gating, return-home bounded retries, recovery & docking honesty |
| `pato/__main__.py` | CLI (`serve`, `backup`, `restore`, `tokens`) |
