# Pato Living Use-Case Catalogue

Public, sanitized living catalogue synchronized with [roadmap issue #2](https://github.com/imanoliri/Pato/issues/2). Contains zero private notes, family details, or personal identifiers (see **ADR-004**).

> **Evidence Rule (ADR-003):** `Virtual` (local service / PWA), `Simulated` (MuJoCo physics), and `Physical` (Microduck hardware) readiness are tracked strictly independently. Neither virtual nor simulated evidence promotes physical hardware readiness.

## Readiness Summary

| Use Case ID | Epic | Title | Priority | Status | Virtual | Simulated | Physical |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `uc-hello-pato` | P1 | Hello Pato | p0 | verified_simulated | verified | verified | not_started |
| `uc-theatre` | P2 | Theatre (Scripted Scenes) | p1 | verified_simulated | verified | verified | not_started |
| `uc-storytelling` | P3 | Storytelling & Read-Aloud | p1 | verified_simulated | verified | verified | not_started |
| `uc-conversation` | P4 | Conversation | p2 | verified_simulated | verified | verified | not_started |
| `uc-playground` | P5 | Playground | p2 | verified_simulated | verified | verified | not_started |
| `uc-adventures` | P5 | Adventures | p1 | verified_simulated | verified | verified | not_started |
| `uc-academy` | — | Academy | p2 | deferred | not_started | not_started | not_started |
| `uc-navigation` | P6 | Navigation (Explorer) | p3 | verified_simulated | verified | verified | not_started |
| `uc-autonomous-charging` | P7 | Autonomous Charging | p3 | verified_simulated | verified | verified | not_started |

## Architecture Decision Records (ADRs)

- **ADR-001 — Standalone Pato service & single installable PWA:** `imanoliri/Pato` runs standalone without external orchestrators, cloud access, or an LLM. Host apps may embed the exact same PWA (`/?embed=1`) with zero duplicate frontend.
- **ADR-002 — Separation of runtime roles from development lead:** Content planning, live play sessions, standalone Pato execution, and Microduck onboard safety stay separated from development catalogue ownership.
- **ADR-003 — Strict virtual vs simulated vs physical evidence taxonomy:** Automated tests and browser demos never claim physics-simulator or physical Microduck validation.
- **ADR-004 — Public/private catalogue split:** This public repository stores only code, schemas, synthetic examples, and sanitized use-case specifications.

## Use-Case Specifications

### `uc-hello-pato` (P1 · P0) — Hello Pato
- **Intended experience:** Tap a single button to hear Pato greet warmly with synchronized expressive gesture, and stop immediately even if any client or AI is offline.
- **Required capabilities:** `pato.speech.tts`, `pato.gesture.expressive`, `pato.stop.ai_independent`, `pato.pwa.embed`
- **Acceptance checks:** Standalone PWA renders duck, speaks greeting with expressive gesture, exposes Diagnostics; embed mode strips token leakage; Stop halts immediately independent of AI; offline state stays honest with zero stale replay.
- **Evidence:** Virtual (PR #19, PR #20); Simulated (`scripts/sim_microduck_mcp_verify.py` via `microduck-mcp` `0.1.0@2cfc39c02fb2`); Physical `not_started`.

### `uc-theatre` (P2 · P1) — Theatre (Scripted Scenes)
- **Intended experience:** Replay validated, versioned timed performances combining voices, gestures, sound cues, optional physics `move` steps, and optional external visuals.
- **Required capabilities:** `pato.performer.engine`, `pato.script.schema_v1`, `pato.offline.replay`
- **Acceptance checks:** Versioned script validates pre-start and rejects malformed/unsupported cues (`400`/`422`); stored scene replays to completion with client disconnected; `move` executes physics on simulator (`422` on virtual) and fails closed on physical stub.
- **Evidence:** Virtual (PR #21, `tests/test_performer.py`); Simulated (`scripts/sim_microduck_mcp_verify.py`: `theatre_clockwork_duck` `simulated_actions: 4`, `move` script `move_delta_distance_m: 0.0424`, `tests/test_simulated_p2_p5.py`); Physical `not_started`.

### `uc-storytelling` (P3 · P1) — Storytelling & Read-Aloud
- **Intended experience:** Interactive branching read-aloud stories with distinct voice roles, repeatable clues, and parent-cued endings.
- **Required capabilities:** `pato.storyteller.engine`, `pato.story.branches`, `pato.parent.cues`
- **Acceptance checks:** Both story branches execute cleanly with exact repeatable clue; parent cues operate without open mic; invalid choice rejected (`400`); quiet exit stops playback cleanly.
- **Evidence:** Virtual (PR #22, `tests/test_storyteller.py`); Simulated (`scripts/sim_microduck_mcp_verify.py` & `tests/test_simulated_p2_p5.py` both branches with MuJoCo `robot.head` cues); Physical `not_started`.

### `uc-conversation` (P4 · P2) — Conversation
- **Intended experience:** Explicitly triggered turn-based voice or text conversation routed to a pluggable optional provider with strict session isolation.
- **Required capabilities:** `pato.conversation.explicit_mic`, `pato.provider.pluggable`, `pato.session.isolated`
- **Acceptance checks:** Zero passive/background microphone listening; echo suppression and barge-in; stale reply rejected (`409`); `quiet_exit`/`local_fallback` on provider loss; zero transcript persistence.
- **Evidence:** Virtual (PR #23, PR #35, `tests/test_conversation.py`); Simulated (`scripts/sim_microduck_mcp_verify.py` & `tests/test_simulated_p2_p5.py` with Performer-routed MuJoCo `robot.head` cues; audio stays virtual); Physical `not_started`.

### `uc-playground` (P5 · P2) — Playground
- **Intended experience:** Reusable guided away-from-screen games and treasure hunts built from invitation, clue, offline action, hint, and finish primitives.
- **Required capabilities:** `pato.playground.primitives`, `pato.hint.on_demand`, `pato.session.pause_resume`
- **Acceptance checks:** Compiles/validates against `pato.story.v1`; deterministic clue repeat without rerolling; hint, pause/resume, idempotent advance, stale-round guard, safe unrecognized voice cue ignore, quiet abandon; zero personal profiles.
- **Evidence:** Virtual (PR #24, PR #35, `tests/test_playground.py`); Simulated (`scripts/sim_microduck_mcp_verify.py` & `tests/test_simulated_p2_p5.py` for `sunbeam_treasure_hunt` & `cloud_spotter_lab`); Physical `not_started`.

### `uc-adventures` (P5 · P1) — Adventures
- **Intended experience:** Multi-step story-driven expeditions combining materials prep, branching clues, and optional keepsakes using Storyteller + Playground primitives.
- **Required capabilities:** `pato.storyteller.engine`, `pato.playground.primitives`, `pato.handoff.bounded`
- **Acceptance checks:** Bounded handoff excludes private notes; withdrawal or expiry cancels active playback immediately.
- **Evidence:** Virtual (PR #22, PR #24, PR #35); Simulated (Storyteller + Playground verified on `microduck-mcp` in `scripts/sim_microduck_mcp_verify.py`); Physical `not_started`.

### `uc-academy` (Deferred · P2) — Academy
- **Intended experience:** Short, curiosity-led educational micro-activities paired with offline observation.
- **Required capabilities:** `pato.playground.primitives`, `pato.content.templates`
- **Status:** Deferred (`not_started` across all targets).

### `uc-navigation` (P6 · P3) — Navigation (Explorer)
- **Intended experience:** Reach a named room destination using markerless localization and verify safe arrival before reporting completion.
- **Required capabilities:** `pato.nav.markerless`, `pato.relocalization`, `pato.safety.stop_on_stale`
- **Evidence:** Virtual (PR #28, PR #36, `tests/test_explorer.py`); Simulated (`scripts/sim_explorer_companion_verify.py` against `duck-body` MuJoCo, [EXPLORER_COMPANION.md](EXPLORER_COMPANION.md)); SLAM/`mapd` remains unavailable in `microduck-mcp`; Physical `not_started`.

### `uc-autonomous-charging` (P7 · P3) — Autonomous Charging
- **Intended experience:** Monitor power telemetry, return safely to dock on low battery, and recover cleanly without unattended hazards.
- **Required capabilities:** `pato.telemetry.power`, `pato.nav.docking`, `pato.recovery.safe_stop`
- **Evidence:** Virtual (PR #29, PR #36, `tests/test_companion.py`); Simulated (`scripts/sim_explorer_companion_verify.py` against `duck-body` MuJoCo; `automatic_docking` and `charging_telemetry` remain explicitly `unavailable`); Physical `not_started`.

## References

- [Microduck MCP Evaluation & Architecture Decision (`#30`)](discovery/microduck-mcp-evaluation.md)
- [Microduck & Pato Capability Matrix (`#16`)](discovery/capability-matrix.md)
- [Explorer & Autonomous Companion (`#1`, `#8`)](EXPLORER_COMPANION.md)
- [Repeatable Smoke Tests](SMOKE_TEST.md)
