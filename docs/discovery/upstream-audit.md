# Microduck Upstream & RL Audit

**Ticket:** [#16](https://github.com/imanoliri/Pato/issues/16) (Parent: [#4](https://github.com/imanoliri/Pato/issues/4))  
**Audit Date:** 2026-12-30  
**Evidence Scope:** Read-only source inspection of pinned upstream commits (zero firmware edits, zero physical hardware claims).

## 1. Pinned Upstream Revisions & Licenses

| Repository | Branch / Tag | Pinned Commit SHA | Commit Date (UTC) | License (SPDX) | Audit Role & Constraints |
| --- | --- | --- | --- | --- | --- |
| [`pollen-robotics/microduck`](https://github.com/pollen-robotics/microduck/tree/40f02ee9a4d21d5dd97a4194ff83a688341cf137) | `main` (`daemon-v0.25.1`) | `40f02ee9a4d21d5dd97a4194ff83a688341cf137` | 2026-12-21 | `Apache-2.0` | Onboard Rust daemon suite, IPC (`API_VERSION = 79`), hardware safety, simulation client (`--sim`). Note: dev release `daemon-dev-navette-proto` (`0.23.2-dev.2222.9cf016b`, 2026-12-30) exists as an experimental branch release. |
| [`pollen-robotics/microduck_rl`](https://github.com/pollen-robotics/microduck_rl/tree/5cb94acc14fdaeca0e0e2b20e076b18761db0aaf) | `develop` | `5cb94acc14fdaeca0e0e2b20e076b18761db0aaf` | 2026-12-08 | `Apache-2.0 AND CC-BY-NC-SA-4.0` | MuJoCo Warp RL training (`mjlab`), MJCF models, `duck-body` TCP physics simulator. **Critical:** `src/mjlab_microduck/robot/*/assets/*.stl` are `CC-BY-NC-SA-4.0` — **never vendor `.stl` meshes into Pato**. |
| [`pollen-robotics/Navette`](https://github.com/pollen-robotics/Navette/tree/5f25e33f5854d8845c595cd9ff8cce609b65e336) | `main` | `5f25e33f5854d8845c595cd9ff8cce609b65e336` | 2026-12-17 | `Apache-2.0` | Pollen's lightweight Rust+Python camera floor-mask navigation stack (first target: Reachy Mini base; experimental Microduck integration via `daemon-dev-navette-proto`). |
| [`pollen-robotics/microduck_yocto`](https://github.com/pollen-robotics/microduck_yocto/tree/457af13a541943fd546cf585df2b142992d3d8c2) | `main` | `457af13a541943fd546cf585df2b142992d3d8c2` | 2026-12-21 | `Apache-2.0` | OS image builder (A/B rootfs; `/var/lib/robot` is the sole persistent partition). |
| [`pollen-robotics/microduck-gst-plugins`](https://github.com/pollen-robotics/microduck-gst-plugins/tree/a9a839f274fb20698d3abc2639a28d75421c5471) | `main` | `a9a839f274fb20698d3abc2639a28d75421c5471` | 2026-08-25 | `Apache-2.0` | Prebuilt `aarch64` Rockchip MPP H.264 + `webrtcsink` GStreamer plugins. |
| [`pollen-robotics/microduck-companion`](https://github.com/pollen-robotics/microduck-companion/tree/0a7412c04e145d54e7683eff254ca377afdc40fc) | `main` | `0a7412c04e145d54e7683eff254ca377afdc40fc` | 2026-12-08 | **None detected** | Reference metadata only (menu bar status client). **Do not copy code.** |
| [`andreagenovese/quacknav`](https://github.com/andreagenovese/quacknav/tree/89d1ab521dad8fadf0e51ab3132fb92d5c56cd7e) | `main` (`v0.3.0-rc3`) | `89d1ab521dad8fadf0e51ab3132fb92d5c56cd7e` | 2026-12-12 | `Apache-2.0` | Independent community navigation daemon (`quack-navd`) validated on MuJoCo & paper twins only; pins `duck-ipc-proto` & `kinematics` at `daemon-v0.21.1`. |

**Hardware Target (from upstream docs):** ~25 cm tall, ~800 g biped running on a **Radxa Zero 3W** (Rockchip **RK3566**, quad Cortex-A55, NPU used by `duck-detect`), 15 Dynamixel XL330 servos + `imu_to_dxl` v2 board (ID 200) on one UART (`/dev/ttyS2`, 1 Mbps), VL53L5CX-class 8×8 ToF depth sensor in the head, camera via `rkisp` (UYVY 29.3 fps / `mpph264enc`), and TLV320AIC3104 audio codec (mic + speaker).

---

## 2. Daemon & Service Hypothesis Verification

Every daemon name listed in [#4](https://github.com/imanoliri/Pato/issues/4) / [#16](https://github.com/imanoliri/Pato/issues/16) was treated as a hypothesis and checked directly against the `Cargo.toml` workspace and design docs at `40f02ee9`.

| Hypothesis Name | Verified? | Workspace Crate → Binary | Socket / Port | IPC Namespace(s) | Key Verified Facts & Limitations |
| --- | --- | --- | --- | --- | --- |
| `robotd` | **Confirmed** | `robotd` → `robotd` | `/run/robotd.sock` (advisory lock `<socket>.lock`) | `robot.*` | Sole owner of `/dev/ttyS2` 50 Hz control loop (15 servos + IMU ID 200). Executes ONNX policies (`velstand`), safety clamps, deadman, limp-fall, pickup detector (`pickup_detector.onnx`), and `robot.health` (45 Hz gate). **No arbitrary audio playback method.** |
| `autod` | **Confirmed** | `autod` → `autod` | Client only (no listener) | Calls `robot.*`, reads `tofd` & `mapd` | Off by default (`[autonomous] enabled`). Pure decision loop (`autod/src/brain.rs`), walk-only (refused in roller mode). Switching `robot.autonomous {active: false}` sends zero twist and stops laser/soccer. |
| `mapd` | **Confirmed** | `mapd` + `maploc` → `mapd` | `/run/mapd/map.sock` | `map.status`, `map.state`, `map.grid`, `map.stream`, `map.wipe` | Stop-based ToF + leg-odometry graph-SLAM (2.5 cm grid cells, Cauchy-kernel LM solver). Read-only subscriber to `robotd`/`tofd` — **commands nothing**. **No named destinations, path planning (`go_to`), or cliff guard** (`mapping-design.md` §8). Off by default unless `[map] enabled` or autonomous mode active. |
| `mediad` | **Confirmed (gap verified)** | `mediad` → `mediad` | Default `127.0.0.1` (`:8080` console/PNG, `:8443` WebRTC signalling), `/run/mediad/media.sock` | `media.*`, relays JSON-RPC over WebRTC `control` datachannel | Streams H.264 constrained-baseline (`mpph264enc` → `webrtcsink`) + JSON-RPC relay. Binds loopback by default in production candidate (local LAN direct WebRTC disabled pending auth gateway). **Upstream [#215](https://github.com/pollen-robotics/microduck/issues/215) verified gap:** see §3 below. |
| `tofd` | **Confirmed** | **`tof`** → `tofd` | `/run/tofd/tof.sock` | `tof.stream`, `tof.frame` | Publishes 8×8 VL53L5CX depth frames (~15 Hz, 45° square FoV, 4 m max). On real recordings: valid status 5/9 median range 0.42–0.56 m, 90th percentile <1 m; status 0 is 21–50% (mostly upper rows). |
| `configd` | **Confirmed** | `configd` → `configd` | `/run/configd.sock` | `net.*`, `pad.*`, `system.*` | Owns Wi-Fi (NetworkManager), BlueZ bonding, robot identity/name, pairing PIN (`/var/lib/robot/config/config.json`). Survives a dead `robotd` (recovery path). |
| `updaterd` | **Confirmed** | **`updater`** → `updaterd` | `/run/updaterd.sock` | `update.*`, `policy.*`, `account.*`, `os.*` | Signed (`minisign`) atomic symlink swap under `/opt/robot/daemon/releases/<ver>/`, health-gated on `robot.health` (45 Hz). Survives a dead `robotd`. Manages HF OAuth device-grant token (`/var/lib/robot/hf-token`). |

### Additional Discovered Daemons & CLI Tools

| Name | Role | Transport / Notes |
| --- | --- | --- |
| `btd` | BLE GATT recovery/app transport | Subsets `robot.*`/`configd`/`updaterd`; requires `system.authenticate` PIN; **refuses `map.*`, `tof.stream`, `robot.init`, and `robot.relax`** over BLE. |
| `padd` / `netpadd` | Gamepad input transports | `padd` serves raw `pad.input` on `/run/padd/pad.sock`; `netpadd` receives UDP LAN pad state. Both send intents to `/run/robotd.sock`. |
| `robotctl` / `duckctl` | Local CLI / laptop BLE CLI | `robotctl` talks to all local Unix sockets; `duckctl` manages robots over BLE without SSH/network. |
| `duck-ether` / `chorale` | Multi-duck local simulation/BLE sync | Multi-duck BLE advertisement sync (`robot.chorale`, `chorale.*`). |

---

## 3. Upstream Issue #215 Verification — Two-Way Audio Status

- **Source:** [`pollen-robotics/microduck#215`](https://github.com/pollen-robotics/microduck/issues/215) (*Two-way audio over WebRTC*, open, audited 2026-12-30).
- **Hardware readiness:** The TLV320AIC3104 codec and mic capture path (`deploy/audio/aic3104-init.sh`) exist onboard and power the `sounds` crate's speaker output.
- **Robot → Brain (mic capture):** `mediad/src/*` on `main` implements **video only** — no Opus audio track is wired into the WebRTC session. An unmerged `mediad-mic-track` branch proposes lending raw S16LE mono 16 kHz capture via `/run/robotd/mic.sock` + WebRTC Opus track, but it is heavily diverged (~300 commits behind `main`, no PR).
- **Brain → Robot (arbitrary TTS / audio playback):** **Closed at IPC (`API_VERSION = 79`).** The only audio method is `robot.sound { tag: SoundTag, hold?: bool }` accepting a closed 8-variant enum: `alarm`, `greet`, `inquire`, `peck`, `chirp`, `coo`, `wheee`, `bwep`. No IPC method or inbound WebRTC audio track accepts a PCM buffer, Opus stream, or audio file.
- **Impact on Pato:** Physical Microduck **cannot** currently play arbitrary synthesized speech (P3 Storyteller / P4 Conversation) via stock `robotd`/`mediad` IPC without upstream two-way audio support. Pato must advertise `speech` and `sound_effects` accurately per target and treat simulator audio strictly as `mocked: true`.

---

## 4. Transport, Auth, Commands, Arbitration, Timing & Safety

### Wire Format & Auth
- **Local IPC:** JSON-RPC 2.0, newline-delimited (NDJSON) over Unix domain sockets (`0660`, group `robot`). Protocol constant `API_VERSION = 79` in [`duck-ipc-proto/src/lib.rs`](https://github.com/pollen-robotics/microduck/blob/40f02ee9a4d21d5dd97a4194ff83a688341cf137/duck-ipc-proto/src/lib.rs).
- **Version skew policy:** Daemons never reject handshakes solely on `API_VERSION` mismatch; unknown methods return `METHOD_NOT_FOUND` and unknown params fail `deny_unknown_fields` with `INVALID_PARAMS`.
- **Remote access:** Hugging Face OAuth device grant (`hf-robot-account`, 30-day rotating token in `/var/lib/robot/hf-token`) → rendezvous (`reachy_mini_central`) → local loopback `mediad` WebRTC signaller (`127.0.0.1:8443`). Local mode must remain independent of cloud rendezvous.
- **BLE auth:** `system.authenticate` PIN gate on `btd`.

### Key Motion, Gesture & Telemetry Methods
- **Locomotion:** `robot.move { vx, vy, vyaw }` (m/s, m/s, rad/s; deadman zeroes velocity if intents cease).
- **Head & Gaze:** `robot.head { neck_pitch, head_pitch, head_yaw, head_roll, alpha? }` (radians; `alpha` overrides per-tick EMA rate at 50 Hz, default `0.2`, e.g. faster shakes with `alpha` up to `1.0`). `robot.look { x, y, z, neck_pitch }` runs trunk-frame IK (`floor ≈ -0.12 m`).
- **Body Pose & Mouth:** `robot.pose { z, roll, pitch, ... }` (trained range `z: -0.025..+0.010 m`, `roll/pitch: ±0.26 rad`), `robot.mouth`.
- **Skills:** `robot.do { skill, command? }` (e.g., `ground_pick`, `sit_toggle`, kicks, roulade, configured skills).
- **Voice Bank:** `robot.sound { tag, hold? }` (8 fixed `SoundTag` values only).
- **Telemetry:** `robot.subscribe` pushes decimated `robot.state` frames (`t`, `move`, `head`, `policy`, `safety`, `loop`, `joints[15]`, `targets[15]`, `velocities[15]`, `currents_ma[15]`, `odom?`). `robot.health` reports loop deadline rate (45/50 Hz gate), bus/IMU health, battery volts/%, hottest servo °C, board °C.

### Safety, Fall Handling, Pickup & Arbitration
- **Structural write exclusivity:** `safety` holds the sole `RobotIo` write handle; enforces non-finite (`NaN`) refusal, actuator range clamping, and command deadman (**stop = stand still, not limp**).
- **Safe stop vs relax:** `robot.stop` zeroes velocity while keeping balance. `robot.relax` drops torque (refused over BLE). `robot.enable` runs `Limp → Homing (2 s ramp) → Ready`. Restarting `robotd` adopts current joint positions and never touches torque on startup.
- **Limp-fall detector (`duck_control::fall`):** Gyro-rate predictor (`ġ = -ω × g`, ~0.3 s horizon, ~26° tilt gate), armed from standing (`200 ms`), softens fall at `gain_limp`, ramps back and retries stand-up up to 3 times (`3 s` window each) before parking.
- **Pickup detector (`duck_control::pickup`):** Onboard `pickup_detector.onnx` classifier pauses policy (`>0.8` for `100 ms`), ramps to mean standing pose (`300 ms`), resumes (`<0.35` for `80 ms` after `300 ms` hold). Battery empty shutdown triggers at `6.6 V` EMA (`~10 s`).
- **Multi-client arbitration gap:** `robotd` enforces **bus exclusivity** (`<socket>.lock`) and last-writer intent handling for concurrent sockets (`padd`, `autod`, `mediad`), NOT session-scoped mission ownership with monotonic `stop_epoch`. **Pato's own `ArbitrationManager` remains essential** above `robotd` to prevent conflicting clients and stale command replay.

---

## 5. RL & Physics Simulator Audit (`microduck_rl`)

- **Training stack:** `mjlab==1.3.0` + `warp-lang==1.12.0` + `torch==2.9.1` (CUDA required for training) + `Rhoban/bam` (`xl330m288t-mg-rl` actuator model). Requires Python `>=3.12, <3.13` in upstream `pyproject.toml`.
- **Current production gait:** `velstand.onnx` (v7 / re-published v9 tag, trained on `Mjlab-VelStand-Rough-Backlash-MicroDuck`). Combines walking, standing still, protective fall, and recovery.
- **Rough-terrain & foot-lift envelope** ([`microduck_velocity_env_cfg.py`](https://github.com/pollen-robotics/microduck_rl/blob/5cb94acc14fdaeca0e0e2b20e076b18761db0aaf/src/mjlab_microduck/tasks/microduck_velocity_env_cfg.py)):
  - Explicit upstream comment: *"The robot can only lift its feet ~1-2 cm, so steps are capped at 1.5 cm."*
  - `pyramid_stairs`: `step_height_range=(0.0, 0.015)` (max **1.5 cm**).
  - `random_grid`: `grid_height_range=(0.0, 0.010)` (max **1.0 cm**).
  - `pyramid_slope`: `slope_range=(0.03, 0.10)` (**1.7°–5.7°**).
- **Physics body server (`duck-body`):** [`src/mjlab_microduck/sim/body_server.py`](https://github.com/pollen-robotics/microduck_rl/blob/5cb94acc14fdaeca0e0e2b20e076b18761db0aaf/src/mjlab_microduck/sim/body_server.py)
  - Imports **only stdlib + `mujoco` + `numpy`** (no CUDA/PyTorch/mjlab needed to run the body server!).
  - Wire protocol: TCP NDJSON, `PROTOCOL = 1`, ops: `hello`, `read`, `write`, `gain`, `torque`, `slow`, `tof`.
  - Joint layout: 15-element `JOINT_NAMES` array matching `duck_ipc_proto` (inserts/drops unactuated `mouth` index 9 transparently).
  - Extra non-hardware debug telemetry fields: `trunk`, `trunk_z`, `sim_time`. `slow` returns constant mock values (`7.4 V`, `32.0 °C`).
  - **Scene pitfall:** `scene_walk.xml` carries `contype="0" conaffinity="0"` (robot falls through floor). Use `scene_backlash.xml` (required by `velstand` backlash training) with `--keyframe SIT --headless`.
  - **Audio:** Not simulated (no speaker or microphone device in `duck-body`).
  - **Full `robotd --sim` stack:** Requires compiling Rust `1.89+` binaries + `libonnxruntime >= 1.23` (`target 1.28.0`); upstream release tarballs ship `aarch64` only.
