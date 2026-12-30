# Markerless Navigation, Relocalization & 3 cm Threshold Feasibility Study

**Ticket:** [#18](https://github.com/imanoliri/Pato/issues/18) (Parent: [#1](https://github.com/imanoliri/Pato/issues/1)) | **Depends on:** [#16](https://github.com/imanoliri/Pato/issues/16) | **Roadmap:** [#2](https://github.com/imanoliri/Pato/issues/2)  
**Study Date:** 2026-12-30 (ahead of the 10 May 2027 deadline)  
**Evidence Scope:** Pinned source audit + published twin benchmarks only. **Zero firmware changes. Zero physical reliability claims.**

## 1. Executive Risk Summary

| Area | Feasibility Rating | Evidence Basis | Key Finding |
| --- | --- | --- | --- |
| **Markerless mapping (single floor)** | 🟢 **Feasible (software verified in twin / GT replay)** | Native `mapd`/`maploc` (`40f02ee9`) | Stop-based 8×8 ToF + leg-odometry 2.5 cm graph-SLAM; no markers or apartment modifications required. |
| **Relocalization after repositioning / carry** | 🟡 **Moderate (slow, conservative, room-dependent)** | `mapping-design.md` §4 & §7 (`40f02ee9`) | 2-stop confirmation avoids false positives; recovered **6/8** solvable kidnaps (3–7 cm, median **31 s**) in recorded GT replay. Requires recognizable geometry. |
| **Named destinations & path planning (`go_to`)** | 🟡 **Gap in native `mapd`** | `mapping-design.md` §8 vs `quacknav` (`89d1ab52`) | Stock `mapd` is a read-only mapper (no planner, no named places, no cliff guard). Community `quack-nav` fills the gap on twins only (`90%` go_to arrival across 3 simulated houses). |
| **Carpets & rugs** | 🟠 **Unmeasured / High uncertainty** | `mapping-design.md` §1 & RL terrain config | Real-hardware leg odometry drift is unmeasured; soft pile and raised rug edges risk both slip drift and tripping with ~1–2 cm foot lift. |
| **Pickup & fall handling** | 🟢 **Well-designed natively (unverified physically)** | `robotd-design.md` §2.4.1–2.4.2 | Onboard `pickup_detector.onnx` (<1 s = `Bumped`, ≥1 s = carry) + `limp_fall` protective recovery. Pato must cancel active nav missions and never replay queued steps. |
| **3 cm vertical door thresholds** | 🔴 **High Risk / Likely Untraversable (stock gait)** | `microduck_velocity_env_cfg.py` (`5cb94acc`) | Upstream training explicitly caps steps at **1.5 cm** (*"robot can only lift its feet ~1–2 cm"*). Do **not** assume vertical 3 cm steps are crossable without ramps or a new policy. |
| **Stair / drop safety** | 🔴 **Critical gap in stock `robotd` teleop** | `quacknav` `upstream-asks.md` §8 | `robotd` has **no built-in cliff guard**. Any autonomous or remote navigation requires drop protection and supervised testing away from stairs. |

---

## 2. Deep-Dive: 3 cm Vertical Threshold Feasibility (Key Finding)

From pinned [`pollen-robotics/microduck_rl` (`5cb94acc`) — `microduck_velocity_env_cfg.py`](https://github.com/pollen-robotics/microduck_rl/blob/5cb94acc14fdaeca0e0e2b20e076b18761db0aaf/src/mjlab_microduck/tasks/microduck_velocity_env_cfg.py):

- Upstream comment: ***"The robot can only lift its feet ~1-2 cm, so steps are capped at 1.5 cm."***
- `pyramid_stairs`: `step_height_range = (0.0, 0.015)` (**1.5 cm max** vertical step).
- `random_grid`: `grid_height_range = (0.0, 0.010)` (**1.0 cm max** uneven bump).
- `pyramid_slope`: `slope_range = (0.03, 0.10)` (**1.7°–5.7°** rise/run).

**Assessment:** A sharp **3 cm vertical threshold is 2× the maximum trained step height** and exceeds the stock `velstand` gait's 1–2 cm foot clearance. On real hardware, approaching a square 3 cm lip is very likely to stub a foot, stall forward progress, or trigger a fall.

**Non-firmware mitigations (preserve stock Microduck safety & firmware):**
1. **Treat vertical thresholds ≥2 cm as room boundaries (no-go zones)** in the private map by default until physically tested.
2. **Optional removable gentle wedge ramp:** A 3 cm rise at ≤5.7° (`0.10` rise/run, matching the trained slope envelope) requires a **≥30 cm horizontal run** (ideally 35–40 cm non-slip surface). Do not assume steep 5–10 cm threshold strips are safe.
3. **Human-assisted transitions:** Allow carrying Pato between rooms across high thresholds; leverage native carry detection + relocalization on the saved map.

---

## 3. Markerless Mapping, Relocalization, Carpets & Pickup

### Native `mapd` / `maploc` (`40f02ee9`)
- **Sensor reality:** The VL53L5CX-class 8×8 ToF is a narrow *"cane, not a lidar"* (45° FoV, real recordings median **0.42–0.56 m** valid return, 21–50% status 0). Visual odometry was rejected upstream because a bobbing biped without metric depth loses track constantly.
- **Stop-based keyframes:** Maps only while standing still (`2.5 cm` cells, height-classified obstacles vs floor vs overhead table tops). Idle head glances widen each stop to ~120°.
- **Pickup vs bump distinction:** Brief pickups `<1 s` are classified as `Bumped` (keeps local tracking with widened window). True carries `≥1 s`, falls, sits, and reboots trigger global relocalization requiring **two consecutive agreeing stops** before belief is accepted.
- **Measured GT benchmark (`SLAM_JJ_Salon_with_GT`, recorded real hardware replay):** Odometry stayed within ~5 cm over a 4-minute session; tracking median error **3.3 cm** (worst 7.7 cm); **6/8** solvable kidnaps recovered (**3–7 cm**, median **31 s**, **0 wrong relocalizations**).
- **Documented missing pieces (`mapping-design.md` §8):** Deliberate stop head-sweep request, camera place fingerprints, **named destinations**, **path planning (`go_to`)**, and **drop/cliff guard**.

### Carpets & Rugs
- `velstand` was trained on rigid MuJoCo boxes (`solref` softened to `0.04 s` for edge stability), not compliant fabric pile.
- Real leg-odometry stride-scale drift on carpets is **unmeasured**. Raised rug edges (0.5–1.5 cm) approach the foot-clearance envelope and can snag toes during turns.
- **Mitigation:** Expect higher odometry uncertainty on plush rugs; avoid mapping assumptions that rely on single-stop dead reckoning across long carpet stretches.

### Pickup & Safe Recovery
- `robotd` owns `pickup_detector.onnx` (pauses policy >0.8 for 100 ms, resumes <0.35 for 80 ms after 300 ms hold) and `limp_fall` (gyro rate predictor + up to 3 stand-up retries).
- **Pato contract:** Subscribe to `robot.state` and `map.status`; immediately pause/cancel active navigation goals on `picked_up`, `fallen`, `lost`/`off_map`, stale `stop_epoch`, or client disconnect. **Never replay queued movement commands.**

---

## 4. Gap-Driven Architecture Comparison

Compared **strictly for P6.1 demonstrated gaps** (named destinations, costmap planning, cliff guard, relocalization UX):

| Option | License | Transport / IPC | RK3566 Compute / RAM Fit | Evidence Class | Pin / Maintenance Risk | Covers Verified Gaps? |
| --- | --- | --- | --- | --- | --- | --- |
| **Native `robotd` + `tofd` + `mapd`** (`40f02ee9`) | `Apache-2.0` | Unix NDJSON JSON-RPC 2.0 (`API_VERSION = 79`) | **Excellent** (already resident; ~4 ms/stop median laptop, low CPU) | Recorded real-robot GT replay (`maploc`) + MuJoCo twin | **Lowest** (first-party upstream) | Mapping & relocalization **yes**; planner, named places, cliff guard **no**. |
| **[`andreagenovese/quacknav`](https://github.com/andreagenovese/quacknav/tree/89d1ab521dad8fadf0e51ab3132fb92d5c56cd7e)** (`v0.3.0-rc3`) | `Apache-2.0` | Unix NDJSON JSON-RPC 2.0 (`/run/quack-nav/nav.sock`: `nav.catalog`, `nav.call`) | **Good** (pure Rust, designed for RK3566 4× Cortex-A55 alongside `robotd`) | **MuJoCo & paper twins only** (`46/51 = 90%` `go_to`, `15/17 = 88%` homecoming, `1/64` phantom drop, `0` falls) | **Medium** (pins `duck-ipc-proto` at `daemon-v0.21.1` vs current `daemon-v0.25.1`; unvalidated on real hardware) | **Yes** — named places, Dijkstra costmap, explorer, cliff guard, homecoming. |
| **[`pollen-robotics/Navette`](https://github.com/pollen-robotics/Navette/tree/5f25e33f5854d8845c595cd9ff8cce609b65e336)** (`main`) | `Apache-2.0` | Rust core + PyO3 (`navette`) + TOML config | **Good** (designed for Pi CM4; 1.4 ms median laptop; camera floor-mask cost TBD on RK3566) | Reachy Mini base + experimental Microduck branch (`daemon-dev-navette-proto`) | **Medium** (early prototype; Microduck port not yet in `daemon-v0.25.1`) | Frontier exploration & collision monitor; **no** mature Microduck named-place relocalization yet. |
| **ROS 2 / Nav2** | `Apache-2.0` | DDS middleware (heavy discovery & serialization) | **Poor onboard** (hundreds of MiB RAM + DDS CPU overhead alongside 50 Hz ONNX `robotd` + GStreamer `mediad` on RK3566) | Mature on wheeled robots; unvalidated for 800 g 8×8-ToF Microduck | **High** (large bridge/OS maintenance burden; mismatches native NDJSON Unix sockets) | Overkill for demonstrated gap; poor fit for onboard hardware. |

### Architectural Recommendation
1. **Keep native `robotd` + `tofd` + `mapd` as the safety and mapping backbone.** Zero firmware changes.
2. **Track `pollen-robotics/Navette` (`daemon-dev-navette-proto`) upstream** before hardware arrival — if Pollen ships native planning + cliff guard on `main`, adopt it first.
3. **If native planning has not landed by hardware arrival**, evaluate **`quack-nav`** behind an optional Pato navigation adapter (strictly after updating/verifying compatibility with the board's `daemon-v0.25.x` `API_VERSION`, never downgrading stock `robotd`).
4. **Do NOT deploy ROS 2 / Nav2 onboard the RK3566.** Only consider off-board ROS 2 research if a future sensor suite (lidar/depth camera) demonstrably exceeds `mapd`/`quack-nav` capabilities.

---

## 5. Supervised Physical Hardware Test Checklist (Pre-10 May 2027 Ready)

Run **only** with stock firmware, a verified manual stop button, battery >30%, soft landing mats near thresholds, and **zero stairs/drops unguarded**:

- [ ] **1. Pre-flight & Safe Stop:** Confirm `robotctl version`, `robotctl health` ≥45 Hz, immediate `robot.stop` / gamepad override response, and zero command replay after disconnecting a client.
- [ ] **2. Flat-Floor Odometry & Stop-Based Mapping:** Walk a taped 2 m × 2 m box twice; record real odometry drift per metre vs `mapd` optimized loop closure (`map.grid`).
- [ ] **3. Named Destination & Obstacle Replan (when planner wired):** Save 2 named destinations; command `go_to`; place a 15 cm synthetic box mid-route; verify stop, replan, or clean refusal without bumping hard.
- [ ] **4. Bump vs Carry Relocalization:**
  - Brief lift `<1 s` placed ~25 cm away → verify `Bumped` (local tracking retained).
  - Full carry `≥2 s` moved `>1 m` to a known room → verify `lost` state, zero blind motion, and honest recovery time (or `off_map` refusal).
- [ ] **5. Carpet & Rug Transition:** Test flat hard floor → low-pile mat → medium-pile rug (edge height measured in mm). Record slip drift, foot snagging, and falls (stop immediately after 2 snags/falls).
- [ ] **6. Threshold Test (1.5 cm vs 3 cm vs Ramp):**
  - Start with **1.0 cm**, then **1.5 cm** (within RL training cap).
  - Test **3 cm vertical lip** **only** spotter-guarded over soft mat — document pass/fail honestly without forcing retries.
  - Test a removable **≤5.7° wedge ramp** (~30–40 cm run for 3 cm rise) and confirm traction + descent stability.
- [ ] **7. Cliff / Drop Guard (Dry Run):** With **physical spotter catching before edge**, verify whether the active navigation layer halts prior to a mock elevated step. **Do not** run unattended near real stairs.
- [ ] **8. Disconnect, Stale Epoch & Low-Battery Behavior:** Disconnect network/client mid-goal (deadman stops); send stale `stop_epoch` (rejected `409`); verify clean park/shutdown warning behavior.

> **Final Gate Note:** Completing this checklist on physical hardware is required **before** claiming reliable autonomous navigation in `#1`.
