# Microduck & Pato Capability Matrix

**Ticket:** [#16](https://github.com/imanoliri/Pato/issues/16) (Parent: [#4](https://github.com/imanoliri/Pato/issues/4)) | **Roadmap:** [#2](https://github.com/imanoliri/Pato/issues/2)  
**Companion Docs:** [Upstream Audit](upstream-audit.md) · [Simulator Probe](simulator-probe.md) (`#17`) · [Navigation Feasibility](navigation-feasibility.md) (`#18`) · [Microduck MCP Evaluation](microduck-mcp-evaluation.md) (`#30`)  
**Last Updated:** 2027-01-02

> **Evidence Separation Rule:** `virtual` (browser/local service), `simulated` (MuJoCo physics), and `physical` (Microduck hardware) evidence are tracked strictly separately. Nothing verified in virtual or simulated targets establishes physical hardware readiness.

## 1. Environment-Separated Capability Matrix

| Capability | Virtual Pato (`virtual`) | Physics Simulator (`simulated`) | Physical Microduck (`physical`) | Reuse / Build Decision |
| --- | --- | --- | --- | --- |
| **Speech / arbitrary TTS** | ✅ Verified (browser `SpeechSynthesis` after gesture) | ⚠️ **Virtual only** (`microduck-mcp` & `duck-body` have no speaker) | ❌ **Blocked upstream** ([microduck#215](https://github.com/pollen-robotics/microduck/issues/215): IPC has no audio buffer/stream method) | Keep browser/host speaker fallback; wait for upstream two-way audio before promising robot-voice TTS. |
| **Mic capture (robot → brain)** | ✅ Verified (explicit browser mic, off by default) | ❌ Unavailable (no sim mic) | ⚠️ **Unmerged upstream** (`mediad-mic-track` branch ~300 commits behind `main`, no PR) | Keep explicit client/browser mic; re-evaluate once upstream stabilizes `/run/robotd/mic.sock` or WebRTC Opus. |
| **Short sound effects (`quack` / cues)** | ✅ Verified (Web Audio API) | ⚠️ **Virtual only** (`behavior("quack")` reports `physics_executed: false, evidence_class: "virtual"`) | 🟡 Supported via `robot.sound` (`8` fixed `SoundTag` values; **unverified on hardware**) | Map Pato semantic cues to `SoundTag` enum on hardware; label mock cues explicitly in sim. |
| **Head / neck / mouth gestures & expressions** | ✅ Verified (SVG Duck animation) | ✅ **Verified (`microduck-mcp`)**: bounded `robot.head` poses (`neck_pitch`, `head_pitch`, `head_yaw`, `head_roll`); `duck-body` exposes 15 joints (`#17`) | 🟡 Supported via `robot.head` / `robot.look` / `robot.mouth` (**unverified on hardware**) | Reuse `robot.head` (with `alpha` rate control) & `robot.look` IK directly; never bypass `robotd` safety. |
| **Timed scripts (Performer P2, `#5`)** | ✅ Verified (`pato.script.v1`) | ✅ **Verified (`microduck-mcp`)**: `theatre_clockwork_duck` drives `robot.head` (`simulated_actions: 4`), `move` step executes genuine walk/skills (`move_delta_distance_m: 0.0424`); audio remains virtual | 🟡 Depends on `robot.head` / `robot.do` / `robot.sound` (**fail-closed `422` until enabled**) | Reuse Pato Performer engine; capability-gate `move` and `external_visuals` pre-start. |
| **Branching stories (Storyteller P3, `#7`)** | ✅ Verified (*Whispering Lantern Dragon*) | ✅ **Verified (`microduck-mcp`)**: both branches (`lantern_bridge`, `star_meadow`) cue `robot.head`, repeat clue exact, `400 invalid_choice`; speech remains virtual | ⚠️ Blocked for onboard arbitrary TTS (`#215`); playable with host/phone voice | Keep voice-output decoupled from motion target so stories work with phone audio + duck body. |
| **Conversation routing (P4, `#6`)** | ✅ Verified (explicit mic + pluggable providers) | ✅ **Verified (`microduck-mcp`)**: explicit mic, Performer-routed `robot.head` cues, latency stats, echo suppression, barge-in, stale reply `409`, `quiet_exit`/`local_fallback`, zero transcript retention; audio remains virtual | ⚠️ Blocked for onboard duplex audio (`#215`) | Keep Pato session isolation and stale-reply rejection; external audio bridge optional later. |
| **Guided activities (Playground P5, `#9`)** | ✅ Verified (*Sunbeam Treasure Hunt*, *Cloud Spotter*) | ✅ **Verified (`microduck-mcp`)**: both examples validate `pato.story.v1`, cue `robot.head`, repeat without rerolling, hint, idempotent advance, paused/stale guards, safe voice-cue ignore, quiet abandon; audio remains virtual | ⚠️ Same TTS limit (`#215`) | Reuse Pato Playground engine unchanged. |
| **Biped locomotion & balance** | ❌ Unavailable (explicitly gated `422`) | ✅ **Verified (`microduck-mcp`)**: CPU MuJoCo + 7 official Pollen ONNX policies at `50.0 Hz` (`delta_distance_m: 0.0888`, `delta_yaw_rad: 0.0502`, `sit`/`stand`/`getup`, reactive yaw) | 🟡 Supported via `robot.move` + `velstand.onnx` (**unverified on hardware**) | **Preserve native `robotd` / Pollen ONNX.** Never reimplement balance or servo loops in Pato. |
| **8×8 ToF depth sensor** | ❌ Unavailable | 🟡 Raycasted 8×8 VL53L5CX in `duck-body` (`#17`); **unavailable in `microduck-mcp`** | 🟡 Native `tofd` (`/run/tofd/tof.sock`; **unverified on hardware**) | Reuse `tofd` directly; consume summarized depth/obstacle status. |
| **Head camera stream** | ❌ Unavailable | ✅ **Still-frame verified (`microduck-mcp`)**: headless PNG (`follow`/`front`/`side`/`top`/`head`, `320×240`, `44,578` bytes, `1.25 s` on Mesa `llvmpipe`); **not** 30 fps live video | 🟡 Native `mediad` H.264 WebRTC / `/run/mediad/media.sock` (**unverified**) | Reuse `mediad` on hardware; keep sim camera explicitly labeled as still-frame snapshot. |
| **Battery / thermal telemetry** | ⚠️ Synthetic policy (`mocked: true`) | ⚠️ **Mock constants** (`7.9 V` in `microduck-mcp`, `7.4 V / 32.0 °C` in `duck-body`) | 🟡 Native `robot.health` + `robot.state` (**unverified**) | Mark sim battery `mocked: true`; read real `robot.health` on hardware. |
| **Automatic docking & charging telemetry** | ❌ Unavailable (explicitly exposed) | ❌ Unavailable (no dock/charge sensor in `microduck-mcp` or `duck-body`) | ❌ **Not in stock `robotd` (`API_VERSION = 79`)** | Require supervised physical evidence of dock contact & charging current before enabling (`#8`). |
| **Markerless mapping & relocalization** | ❌ Unavailable (synthetic A\* only) | 🟡 Available via `mapd`/`maploc` or `quack-nav` twin (`#18`); **unavailable in `microduck-mcp`** | 🟡 Native `mapd` (no planner; **unverified on hardware**) | Reuse native `mapd`/`maploc` first; see `#18` for gap-only comparison vs `quack-nav` / `Navette`. |
| **Named destinations & path planning** | ❌ Unavailable (synthetic A\* only) | ❌ Missing in `microduck-mcp` and native `mapd`; present in community `quack-nav` (twin only) | ❌ **Not in stock `mapd`** | Track upstream `Navette`/`mapd`; evaluate `quack-nav` only for demonstrated gap (`#18`). |
| **AI-independent safe stop** | ✅ Verified (`POST /api/stop` + monotonic `stop_epoch`) | ✅ **Verified (`microduck-mcp`)**: mid-walk cancel (`cancelled: true`, `sim_stopped: true`) + `409 stale_epoch`; `torque: false` limp-stop on `duck-body` (`#17`) | 🟡 Native `robot.stop`, deadman, `robot.relax` (**unverified**, local `/api/stop` returns `200`) | Keep Pato `stop_epoch` + native `robotd` deadman; never allow AI to block stop. |
| **Multi-client arbitration** | ✅ Verified (`409 busy` single-output lock) | ✅ Same Pato `ArbitrationManager` above `microduck-mcp` & `duck-body` | 🟡 `robotd` has bus lock only, no mission lock | **Keep Pato `ArbitrationManager`** as mission-level arbiter above `robotd`. |

**Legend:** ✅ Verified in this environment · 🟡 Upstream-supported / partially wired (not yet physically verified) · ⚠️ Mocked, virtual-only, partial, or unmerged upstream · ❌ Unavailable / blocked.

---

## 2. Licensing & Redistribution Constraints

1. **Apache-2.0 compatibility:** `joeynyc/microduck-mcp`, `pollen-robotics/microduck`, `Navette`, `microduck_yocto`, `microduck-gst-plugins`, and `andreagenovese/quacknav` are all `Apache-2.0`. Pato's own project license selection remains pending owner review (`README.md`).
2. **Strict `CC-BY-NC-SA-4.0` mesh exclusion:** `pollen-robotics/microduck_rl` dual-licenses its `src/mjlab_microduck/robot/*/assets/*.stl` 3D meshes under `CC-BY-NC-SA-4.0`. Pato **must never commit or vendor those `.stl` files**; simulator setup fetches assets externally into `$DUCK_SIM_HOME` / `$PATO_SIM_CACHE` outside Git.
3. **Unlicensed repos excluded from code reuse:** `pollen-robotics/microduck-companion` has no license file; reference metadata/links only.
4. **No firmware/policy redistribution:** Pato talks over documented IPC/stdio/TCP seams and does not ship Microduck binaries, `.onnx` policy weights, or `robotd.toml` overrides.

---

## 3. Open Unknowns (Do Not Guess)

- Upstream [#215](https://github.com/pollen-robotics/microduck/issues/215) timeline and final contract for mic input + arbitrary brain→robot audio playback.
- Physical odometry drift per metre, carpet/rug traction, and slip rates on a real unit (`mapping-design.md` §1 marks real drift unmeasured).
- Physical behavior on 1.5 cm vs 3 cm vertical door thresholds (simulation training caps steps at 1.5 cm; see `#18`).
- Whether upstream `Navette` (`daemon-dev-navette-proto`) supersedes or merges with `mapd` before hardware delivery.
- Exact `quack-nav` upgrade effort from `daemon-v0.21.1` to `daemon-v0.25.1` (`API_VERSION = 79`).
- Onboard RK3566 RAM/CPU headroom when running Pato alongside `robotd` + `mediad` + `mapd` (alternatively host Pato off-board on a local home server).

---

## 4. Supervised Physical Hardware Test Plan

Execute **only** when a physical Microduck arrives, with a spotter present and **zero firmware modifications**:

1. **Pre-flight & Safe Stop Gate:** Verify stock firmware version (`robotctl version`), `robotctl health` (≥45 Hz loop, battery >30%), physical power switch access, and confirm `robot.stop` / gamepad override halts motion immediately.
2. **Read-Only Telemetry & Capabilities:** Connect Pato physical adapter in read-only mode; verify `robot.state`, `robot.health`, `tofd`, and `map.status` without commanding motors; confirm unsupported audio capabilities (`#215`) report honestly.
3. **Head Gestures & Voice Bank:** Verify bounded `robot.head` (low `alpha` then tuned `alpha`), `robot.look`, `robot.mouth`, and all 8 `SoundTag` values; record measured latency and tracking error.
4. **Arbitration & Stale Replay:** Trigger competing client command (`409 busy`), kill client mid-move (verify deadman stops within configured window), reconnect, and confirm **zero** queued command replay.
5. **Fall & Pickup Safety:** Supervised controlled pickup (verify `pickup_detector` pauses policy cleanly) and gentle low-height tip onto soft mat (verify `limp_fall` + standup without Pato interfering).
6. **Navigation & Thresholds:** Follow the dedicated supervised checklist in [Navigation Feasibility](navigation-feasibility.md) (`#18`) for flat floor, carpets, brief-bump vs full-carry relocalization, and 1.5 cm vs 3 cm thresholds.
