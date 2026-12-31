# Microduck MCP Evaluation & Architecture Decision (`#30`)

Evaluation of [`joeynyc/microduck-mcp`](https://github.com/joeynyc/microduck-mcp) as the sole adoption candidate for running a real physics-simulated Pollen Robotics Microduck on the existing LifeOS host without physical hardware.

## 1. Pinned Candidate & Dependencies

| Field | Value |
| --- | --- |
| Repository | `joeynyc/microduck-mcp` |
| Version / Pinned Commit | `0.1.0` @ `2cfc39c02fb242fd552bab7ad0aca72a6ae2cad3` (`2026-10-31`) |
| License | `Apache-2.0` (matches upstream `pollen-robotics/microduck`) |
| Maintenance Status | Active pre-hardware community project (`microduckhub.com`) |
| Node Dependencies | Node `>=18`, `@modelcontextprotocol/sdk ^1.30.0`, `zod ^4.5.4` |
| Python Sim Dependencies | Python `3.10` (`uv`), `mujoco==3.12.0`, `onnxruntime==1.23.2`, `numpy==2.2.6`, `pillow==12.3.0` |
| Upstream Assets (SHA-256 verified) | 127 files (`33.5 MB`) — `microduck_rl@d424a0c` (`scene.xml` + STLs) & `microduck@590b986` (7 ONNX policies) |

## 2. Measured Host Footprint & Performance (4-core x86_64 WSL2, 4.3 GiB RAM)

Measured during live spike alongside concurrent host workloads:

| Metric | Measured Result | Notes |
| --- | --- | --- |
| Disk Footprint | `350 MB` total | `78 MB` (`microduck-mcp` repo + `node_modules`) + `272 MB` (`microduck-sim` venv + assets) |
| Active Sidecar RSS | `777–800 MiB` (`799.7 MiB` peak, `777.4 MiB` post-render) | Mitigated by **on-demand spawn + 5-min idle-reap** (`pato.service` stays `~20 MiB` in standby) |
| Cold Sidecar Startup | `71.4 s` – `101.4 s` | XML mesh + 7 ONNX sessions loaded eagerly (`load_s: 62.6–97.6 s`) |
| Physics Control Loop | `50.8–50.9 Hz` | Matches `robotd` 50 Hz target (`missed: 2` during startup) |
| Headless GL Backend | `MUJOCO_GL=egl MUJOCO_EGL_DEVICE_ID=1` | Device 0 (`/dev/dri/renderD128`) lacks user access; device 1 uses Mesa `llvmpipe` |
| Camera Render (`320×240` PNG) | Cold: `93.6 s` · Warm: `28.0 s` | Software `llvmpipe` over STL meshes — **still-frame snapshots**, NOT 30 fps live video |

> **Honesty note:** Because software `llvmpipe` takes ~28 s per warm frame on this CPU, `pato` explicitly exposes rendered frames as on-demand / polled **simulated still-frame views** (`follow`, `front`, `side`, `top`, `head`), never claiming high-FPS streaming.

## 3. Verified Live Physics Execution (Distinct from Virtual SVG Gestures)

All 7 official Pollen ONNX policies loaded (`ground_pick`, `kick_left`, `kick_right`, `roulade`, `sitstand`, `stand`, `walk`):

- **Health:** `healthy: true`, `mode: "standing"`, `battery: 7.9 V (81.3%)` (mocked constant), `loop_hz: 50.9`, `sim: true`
- **Walk + Turn (`vx=0.25, vyaw=0.4`, ~2 s):** `odometry` moved from `(0.0025, -0.0003, z=0.116, yaw=0.0257)` → `(0.1497, 0.0199, z=0.1156, yaw=0.4313)`, `fallen: false` (real +14.7 cm displacement, +0.41 rad yaw)
- **Sit (`sit_toggle`):** `mode: "sitting"`, `policy: "sit"`, trunk dropped `z: 0.1156 → 0.1077 m`
- **Stand (`sit_toggle`):** `mode: "rise"`, `policy: "rise"`, trunk recovered `z: 0.1077 → 0.1143 m`
- **Camera (`follow`, `320×240`):** Valid non-blank `38,943`-byte PNG verified visually and via header inspection
- **Stop (`robot.stop`):** Cancels active walk loop immediately and zeroes velocity intent

## 4. Security, Safety & Missing Capabilities

- **No network listeners inside `duck_sim.py`:** Pure JSON-RPC 2.0 over stdio inside an isolated subprocess.
- **Safety caps preserved:** `maxLinearVelocity = 0.25 m/s`, `maxYawRate = 1.0 rad/s`, `duration_s` bounded `[0.2, 6.0]`, 15% battery floor, fallen guard refusing locomotion until `getup`, independent `robot.stop` + monotonic `stop_epoch`.
- **Missing / unavailable in `microduck-mcp` sim:**
  - No audio speaker or microphone (`quack` is virtual PWA sound only).
  - No markerless SLAM / `mapd` navigation (velocity/odometry locomotion only).
  - No charge-current or automatic docking sensors (battery voltage is mocked).
  - Reference scene under-tracks small velocity commands and yaw (matches upstream `infer_policy.py` per `microduck-mcp` README).
  - Zero physical hardware verification (Dynamixel torque, carpet traction, real camera, battery sag).
- **No `policy.install` / auto-update exposed:** Follows upstream safety stance refusing arbitrary model weight swaps.

## 5. Architecture Decision: Direct MCP vs Thin Pato Backend Adapter

| Criterion | Direct MCP (Superpato → `microduck-mcp` stdio) | **Thin Pato Adapter (Adopted)** |
| --- | --- | --- |
| Standalone without LifeOS / LLM | No (requires MCP host) | **Yes** (`pato.service` + PWA work standalone) |
| Multi-client arbitration (Superpato vs Domus) | Missing (`robotd`/stdio has no `stop_epoch`) | **Preserved** (`ArbitrationManager`, `409 busy`, `stop_epoch`) |
| AI-independent Parent Stop | Weak (depends on LLM client) | **Preserved** (`POST /api/stop` kills walk loop + sends `robot.stop`) |
| Single PWA / widget contract | Split across two stacks | **Unified** (`/api/robot/*` + `/api/simulator/camera` + existing PWA) |
| Second persistent agent framework | Risk of duplication | **Avoided** (Superpato stays inside LifeOS V2) |
| On-demand memory management | Host spawns per-session | **Built-in** (`?peek=1` standby + 5-min idle-reap) |

**Decision:** Adopt a **thin stdlib Pato adapter (`pato/microduck_mcp_adapter.py`)** wrapping `microduck-mcp/sim/duck_sim.py` directly over stdio JSON-RPC 2.0, keeping Pato's API, arbitration, auth, and PWA intact while reusing 100% of `microduck-mcp`'s MuJoCo physics, ONNX policies, and headless camera renderer.

## 6. Module Disposition Table

| Module | Disposition | Reason |
| --- | --- | --- |
| `pato/microduck_mcp_adapter.py` | **Added (wrap)** | Thin stdlib wrapper around `duck_sim.py` with on-demand spawn, 5-min idle-reap, safety caps & `?peek=1` standby |
| `pato/adapters.py` | **Keep + extend** | Selects `virtual`, `duck-body`, or `microduck-mcp` cleanly with explicit capability flags |
| `pato/sim_adapter.py` | **Keep** | Still useful for `duck-body` TCP + raycasted 8×8 ToF probes (`#17`) |
| `pato/arbitration.py`, `pato/auth.py` | **Keep** | Essential for multi-client isolation, `409 busy`, and monotonic `stop_epoch` |
| `pato/performer.py`, `storyteller.py`, `playground.py` | **Keep** | High-level UX/play engines not provided by `microduck-mcp` |
| `pato/explorer.py`, `pato/companion.py` | **Keep (explicit virtual/mock)** | Map planning and energy policy remain unimplemented in `microduck-mcp` |
| `pato/server.py`, `web/` | **Keep + extend** | Added `/api/robot/{state,walk,behavior}`, `/api/simulator/camera`, and separate MuJoCo view card |
