# Microduck MCP Evaluation & Architecture Decision (`#30`)

Evaluation of [`joeynyc/microduck-mcp`](https://github.com/joeynyc/microduck-mcp) as the sole adoption candidate for running a real physics-simulated Pollen Robotics Microduck on the existing Linux host without physical hardware.

**Related:** [#2](https://github.com/imanoliri/Pato/issues/2) (canonical roadmap) · [#4](https://github.com/imanoliri/Pato/issues/4) (P0 discovery) · [#5](https://github.com/imanoliri/Pato/issues/5) (P2 Performer) · [#7](https://github.com/imanoliri/Pato/issues/7) (P3 Storyteller) · [#6](https://github.com/imanoliri/Pato/issues/6) (P4 Conversation) · [#9](https://github.com/imanoliri/Pato/issues/9) (P5 Playground)

## 1. Pinned Candidate & Dependencies

| Field | Value |
| --- | --- |
| Repository | `joeynyc/microduck-mcp` |
| Version / Pinned Commit | `0.1.0` @ `2cfc39c02fb242fd552bab7ad0aca72a6ae2cad3` (`2026-10-31`) |
| License | `Apache-2.0` (matches upstream `pollen-robotics/microduck`) |
| Maintenance Status | Active pre-hardware community project (`microduckhub.com`) |
| Upstream Manifest Packages | Python `3.10`, `mujoco==3.12.0`, `onnxruntime==1.23.2`, `numpy==2.2.6`, `pillow==12.3.0` |
| Host Python 3.14 Verified Packages | Python `3.14.4`, `mujoco==3.12.0`, `onnxruntime==1.32.0`, `numpy==2.6.0`, `pillow==13.1.0` (`cp314` binary wheels) |
| Upstream Assets (SHA-256 verified) | 127 files (`33,488,116` bytes) — `microduck_rl@d424a0c` (`scene.xml` + STLs) & `microduck@590b986` (7 ONNX policies), stored outside Git |

> **License note:** `microduck_rl` STL meshes are `CC-BY-NC-SA-4.0`. Pato never vendors or commits `.stl` or `.onnx` files; setup downloads them outside Git into `$DUCK_SIM_HOME`.

## 2. Measured Host Footprint & Performance

| Metric | Prior Constrained WSL2 Spike (4.3 GiB RAM) | Fresh Reproducible Run (15 GiB RAM, Python 3.14) | Notes |
| --- | --- | --- | --- |
| Disk Footprint | `350 MB` (`78 MB` repo + `272 MB` sim) | `329 MB` (`17 MB` repo without `node_modules` + `312 MB` sim venv/assets) | Kept outside Git checkout |
| Active Sidecar RSS | `777–800 MiB` peak | Managed via on-demand spawn + 5-min idle-reap | Standby `?peek=1` keeps service `~20–30 MiB` |
| Cold Sidecar Startup | `71.4–101.4 s` | `1.41 s` | XML meshes + 7 ONNX policies loaded |
| Physics Control Loop | `50.8–50.9 Hz` | `50.0 Hz` (`missed: 0`) | Matches `robotd` 50 Hz target |
| Headless GL Backend | `MUJOCO_GL=egl MUJOCO_EGL_DEVICE_ID=1` | `MUJOCO_GL=egl MUJOCO_EGL_DEVICE_ID=1` | Device 0 render node lacks user access; device 1 uses Mesa `llvmpipe` |
| Camera Render (`320×240` PNG) | Cold: `93.6 s` · Warm: `28.0 s` | `1.25 s` (`44,578` bytes) | Software `llvmpipe` — **still-frame snapshots**, NOT 30 fps live video |

## 3. Live Physics Verification (`scripts/sim_microduck_mcp_verify.py`)

Reproduced end-to-end via `MUJOCO_GL=egl PATO_MUJOCO_EGL_DEVICE_ID=1 python3 scripts/sim_microduck_mcp_verify.py` against pinned `joeynyc/microduck-mcp` (`0.1.0@2cfc39c02fb2`):

- **Standby peek:** `GET /api/robot/state?peek=1` returned `sidecar_state: "standby"`, `physics_available: true` without spawning `duck_sim.py`.
- **Policies loaded (7/7):** `ground_pick`, `kick_left`, `kick_right`, `roulade`, `sitstand`, `stand`, `walk`.
- **P1 Hello Pato (`POST /api/missions/hello`):** `completed` with simulated head pose cues.
- **Walk + Turn (`vx=0.25, vyaw=0.4, duration_s=1.5`):** odometry moved `(0.0024, -0.0002, z=0.1159, yaw=0.0149)` → `(0.0895, 0.0171, z=0.1215, yaw=0.0651)` (`delta_distance_m: 0.0888`, `delta_yaw_rad: 0.0502`, `fallen: false`).
- **Behaviors:** `sit` settled into `robot_mode: "sitting"` (`z_m: 0.1174`); `stand` recovered `robot_mode: "standing"` (`z_m: 0.1155`); `head` returned `physics_executed: true`; `quack` honestly returned `physics_executed: false`, `evidence_class: "virtual"`.
- **Environment Observation (`GET /api/simulator/camera?view=follow&width=320&height=240`):** valid non-blank PNG (`44,578` bytes, `1.25 s`).
- **Reactive Adaptation:** read live `yaw_rad: 0.2862`, issued opposite `counter_vyaw: -0.5` → `delta_yaw_rad: -0.1073`.
- **Stop / Cancel & Stale Epoch:** mid-walk `POST /api/stop` cancelled the active 4.0 s walk (`cancelled: true`, `sim_stopped: true`) and rejected a subsequent walk with the old `expected_epoch` (`409 stale_epoch`).
- **Failure Recovery:** invalid behavior rejected (`400`), `getup` (`fallen: false`), `reset` (`robot_mode: "standing"`), followed by a clean walking command (`followup_walk_ok: true`).
- **P2 Performer (`#5`):** `theatre_clockwork_duck` `completed` (`evidence_class: "simulated"`, `simulated_actions: 4`); custom `move` step script `completed` with real displacement (`move_delta_distance_m: 0.0424`).
- **P3 Storyteller (`#7`):** `story_whispering_lantern_dragon` repeated clue exactly without rerolling, rejected invalid choice (`400`), and completed `lantern_bridge` with simulated head pose cues.
- **P4 Conversation (`#6`):** explicit mic default `false`, `deterministic_local` turn routed through Performer (`latency_turns: 1`), `external_agent` stale reply rejected (`409`) after `/api/stop`, zero transcripts persisted on disk.
- **P5 Playground (`#9`):** both `sunbeam_treasure_hunt` and `cloud_spotter_lab` validated against `pato.story.v1` (3 chapters each), exact clue repeat, hint, pause/stale guards, safe unrecognized voice cue ignore, idempotent advance, quiet abandon, zero personal profiles persisted.
- **Physical target fail-closed:** `target=physical` reports `mode: "unavailable"`, refuses `performer/play` (`422`), `robot/walk`, `robot/behavior`, and `simulator/camera` (`503`), refuses `explorer/sim/event` and `companion/telemetry` (`403`), and keeps `POST /api/stop` active (`200`).

> **Note on asynchronous physics settling:** `robot.do({"skill": "sit_toggle"})` transitions asynchronously at 50 Hz once EMA velocity decays to zero; callers polling `robot_mode` observe `walking` → `standing` → `sitting` rather than an instant teleport.

## 4. Viewport / Perception / Virtual / Genuine Physics / Physical Separation

| Layer | Mechanism | What It Proves | What It Does NOT Prove |
| --- | --- | --- | --- |
| **Live Viewport (PWA)** | SVG Virtual Duck + polled MuJoCo PNG card | UI responsiveness, controls, layout, stop button | Physical robot visuals or 30 fps video |
| **Still-Frame Perception** | On-demand `sim.camera` PNG (`follow`/`front`/`side`/`top`/`head`) | Headless scene rendering & non-blank frames (`1.25 s`) | Real camera optics, latency, lighting, SLAM |
| **Mocked / Virtual Behavior** | Browser `SpeechSynthesis`, Web Audio `quack`, mocked battery `7.9 V`, synthetic A\* maps | Standalone UX, audio cues, policy logic, client flows | Physical acoustics, battery sag, floor traction |
| **Genuine Physics Simulation** | CPU MuJoCo (`duck_sim.py`) + 7 official Pollen ONNX policies at 50 Hz | Walking odometry delta, turning, sit/stand/skills, head poses, reactive yaw, stop/cancel, recovery | Real Dynamixel torque, carpet slip, 3 cm thresholds, docking contact |
| **Physical Hardware** | Stock `robotd` on Microduck (`target=physical`) | **Pending hardware** (currently fail-closed `unavailable`) | N/A until supervised tests run |

## 5. Architecture Decision: Direct MCP vs Thin Pato Backend Adapter

| Criterion | Direct MCP (External Agent → `microduck-mcp` stdio) | **Thin Pato Adapter (Adopted)** |
| --- | --- | --- |
| Standalone without external host / LLM | No (requires MCP host) | **Yes** (Pato service + PWA work standalone) |
| Multi-client arbitration (play vs household) | Missing (`robotd`/stdio has no `stop_epoch`) | **Preserved** (`ArbitrationManager`, `409 busy`, `stop_epoch`) |
| AI-independent Parent Stop | Weak (depends on LLM client) | **Preserved** (`POST /api/stop` kills walk loop + sends `robot.stop`) |
| Single PWA / widget contract | Split across two stacks | **Unified** (`/api/robot/*` + `/api/simulator/camera` + existing PWA) |
| Second persistent agent framework | Risk of duplication | **Avoided** (external agents stay outside Pato) |
| On-demand memory management | Host spawns per-session | **Built-in** (`?peek=1` standby + 5-min idle-reap) |

**Decision:** Adopt a **thin stdlib Pato adapter (`pato/microduck_mcp_adapter.py`)** wrapping `microduck-mcp/sim/duck_sim.py` directly over stdio JSON-RPC 2.0, keeping Pato's API, arbitration, auth, and PWA intact while reusing 100% of `microduck-mcp`'s MuJoCo physics, ONNX policies, and headless camera renderer.

## 6. Module Disposition: Keep / Replace / Wrap / Remove

| Module | Disposition | Rationale, Trade-offs & Gaps |
| --- | --- | --- |
| `pato/microduck_mcp_adapter.py` | **Wrap (Adopted)** | Wraps `duck_sim.py` over stdio JSON-RPC 2.0 with on-demand spawn, 5-min idle-reap, `?peek=1` standby, safety caps, head-pose cues, and Performer `move` walk/skill execution. |
| `pato/adapters.py` | **Keep** | Clean `TargetAdapter` abstraction selecting `virtual`, `duck-body`, `microduck-mcp`, or fail-closed `unavailable` physical stub. |
| `pato/sim_adapter.py` | **Keep** | Complementary `duck-body` TCP probe providing raycasted 8×8 VL53L5CX ToF (`#17`), which `microduck-mcp` lacks. |
| `pato/arbitration.py` | **Keep** | Mission lock (`409 busy`), monotonic `stop_epoch`, AI-independent stop listeners, and zero stale replay on restart. |
| `pato/auth.py` | **Keep** | Constant-time scoped bearer tokens (`0600` outside Git); prevents unrelated clients from sharing sessions. |
| `pato/storage.py` | **Keep** | Atomic private `$PATO_DATA_DIR` storage outside Git plus verified backup/restore. |
| `pato/events.py` | **Keep** | Thread-safe SSE bus with per-client isolation and non-replaying diagnostic history. |
| `pato/performer.py` | **Keep + Extended** | Timed `pato.script.v1` engine with pause/resume/replay/cue; extended with fail-closed `timed_scripts` check, `move` numeric validation, and `simulated_actions`/`virtual_actions` tracking. |
| `pato/storyteller.py` | **Keep** | Branching chapters, voice roles, repeatable clue, and offline activities not provided by `microduck-mcp`. |
| `pato/story_loader.py` | **Keep** | Bounded JSON/text/Markdown and SSRF-checked URL importer outside Git. |
| `pato/conversation.py` | **Keep** | Explicit mic, echo suppression, barge-in, disconnect/provider-loss policies, and zero transcript retention. |
| `pato/providers.py` | **Keep** | Pluggable `deterministic_local`, `external_agent`, and optional SSRF-checked `webhook` providers. |
| `pato/playground.py` | **Keep** | Reusable `pato.activity.v1` primitives compiled onto `pato.story.v1` with zero personal profiles. |
| `pato/explorer.py` | **Keep (explicit virtual/mock)** | Private maps, A\* planning, and 2-stop relocalization fill the `mapd`/planner gap missing in `microduck-mcp`. |
| `pato/companion.py` | **Keep (explicit virtual/mock)** | Energy policy, freshness gating, bounded retries, and honest docking flags (no real dock/charge sensor in `microduck-mcp`). |
| `pato/server.py`, `pato/__main__.py` | **Keep + Hardened** | Standalone HTTP/SSE server & CLI; `/api/robot/walk` rejects boolean/non-finite numeric values (`400`). |
| `web/*` | **Keep** | Single zero-build installable PWA with embed mode, standby-safe MuJoCo view card, and P1–P7 tabs. |
| Custom servo/balance loops | **Remove / Never Build** | Replaced entirely by upstream Pollen ONNX policies inside `microduck-mcp` / onboard `robotd`. |
| Second embedded agent runtime | **Remove / Never Build** | External agents connect via scoped API tokens; Pato stays LLM-optional and agent-agnostic. |

## 7. Security, Safety & Missing Capabilities

- **No network listeners inside `duck_sim.py`:** pure JSON-RPC 2.0 over stdio in an isolated child process.
- **Safety caps preserved:** `maxLinearVelocity = 0.25 m/s`, `maxYawRate = 1.0 rad/s`, `duration_s` bounded `[0.2, 6.0]`, 15% battery floor, fallen guard refusing locomotion until `getup`, independent `robot.stop` + monotonic `stop_epoch`.
- **No `policy.install` / auto-update exposed:** refuses arbitrary model weight swaps.
- **Missing / unavailable in `microduck-mcp` sim:** speaker/microphone audio (`quack` is virtual), markerless SLAM / `mapd` navigation, charge-current / automatic docking sensors (battery voltage mocked at `7.9 V`), and physical hardware validation.

## 8. Environment-Separated Verification Evidence

| Environment | Scope | Evidence & Result | Status |
| --- | --- | --- | --- |
| **Virtual** | `#30`, `#5`, `#7`, `#6`, `#9` (`P1`–`P5`) | `python3 -m unittest discover -s tests -v`, `node --check web/js/*.js`, `node tests/pwa_panels_verify.mjs`, `node tests/pwa_explorer_companion_verify.mjs` | **Verified** |
| **Physics-Simulated** | `#30`, `#5`, `#7`, `#6`, `#9` (`P1`–`P5`) | `MUJOCO_GL=egl PATO_MUJOCO_EGL_DEVICE_ID=1 python3 scripts/sim_microduck_mcp_verify.py` (`ok: true`, `cold_start_s: 1.41`, `loop_hz: 50.0`, `delta_distance_m: 0.0888`, `png_bytes: 44578`, `move_delta_distance_m: 0.0424`, `physical_fail_closed.ok: true`) | **Verified** |
| **Physical Hardware** | All epics (`P1`–`P7`) | No physical Microduck attached; `target=physical` fails closed (`unavailable`, `422`/`503`/`403`, `/api/stop` `200`) | **Pending hardware** |
