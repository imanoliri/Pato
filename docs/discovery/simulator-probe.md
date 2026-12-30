# Microduck Physics Simulator Probe

**Ticket:** [#17](https://github.com/imanoliri/Pato/issues/17) (Parent: [#4](https://github.com/imanoliri/Pato/issues/4))  
**Probe Date:** 2026-12-30  
**Evidence Class:** **`simulated` (MuJoCo `duck-body` only — NOT physical hardware, NOT full `robotd --sim` locomotion)**

## 1. Reproducible Setup & Run Commands

All third-party assets stay strictly outside Git in `$PATO_SIM_CACHE` (default `$HOME/.cache/pato-sim`) to respect `microduck_rl`'s `CC-BY-NC-SA-4.0` license on `.stl` meshes. Only CPU `mujoco` and `numpy` are installed (no CUDA, PyTorch, or `mjlab` needed to run `body_server.py`).

```bash
# Run full idempotent setup + live end-to-end probe against pinned microduck_rl
python3 scripts/sim_probe.py

# Or start the Pato service manually against a running duck-body server:
python3 -m pato serve --host 127.0.0.1 --port 8765 --target simulator --sim-endpoint 127.0.0.1:7801
```

Manual `duck-body` command used by `scripts/sim_probe.py`:

```bash
PYTHONPATH="$PATO_SIM_CACHE/microduck_rl/src" \
  "$PATO_SIM_CACHE/venv/bin/python" -m mjlab_microduck.sim.body_server \
  --scene "$PATO_SIM_CACHE/microduck_rl/src/mjlab_microduck/robot/microduck/scene_backlash.xml" \
  --keyframe SIT --headless --host 127.0.0.1 --port 7801
```

> **Scene Warning:** Never use `scene_walk.xml` — upstream documents that its actuator defaults carry `contype="0" conaffinity="0"`, causing the duck to fall through the floor. Always use `scene_backlash.xml` (matches `velstand` training).

## 2. Live Probe Transcript & Measured Output

Pinned upstream revision: `pollen-robotics/microduck_rl` @ `5cb94acc14fdaeca0e0e2b20e076b18761db0aaf`  
Runtime packages: `mujoco 4.2.0`, `numpy 2.6.0` (Linux x86_64 headless CPU)

```json
{
  "ok": true,
  "evidence_class": "simulated",
  "mock_audio": true,
  "upstream": {
    "repo": "https://github.com/pollen-robotics/microduck_rl.git",
    "commit": "5cb94acc14fdaeca0e0e2b20e076b18761db0aaf",
    "scene": "scene_backlash.xml",
    "keyframe": "SIT",
    "headless": true,
    "mujoco": "4.2.0",
    "numpy": "2.6.0"
  },
  "startup_log": [
    "== scene_backlash.xml: 1 duck(s), starting at SIT",
    "==   duck 0: robotd --sim 127.0.0.1:36947"
  ],
  "capabilities": {
    "evidence_class": "simulated",
    "gestures": "simulated",
    "speech_supported": false,
    "speech_mocked": true,
    "battery_mocked": true,
    "locomotion_mode": "unavailable"
  },
  "telemetry_before": {
    "sim_time": 0.2200000000000001,
    "trunk_z": 0.07,
    "head_yaw": 0.0,
    "neck_pitch": 0.5,
    "tof": {
      "zone_count": 64,
      "valid_zones": 64,
      "no_target_zones": 0,
      "other_status_zones": 0,
      "min_distance_m": 0.117,
      "max_distance_m": 0.184
    },
    "slow_sensors_mocked": true
  },
  "telemetry_during": {
    "sim_time": 0.8000000000000006,
    "sim_time_delta_s": 0.58,
    "trunk_z": 0.0482,
    "head_yaw": 0.47344,
    "neck_pitch": 0.3758,
    "head_yaw_delta_rad": 0.47344,
    "neck_pitch_delta_rad": -0.1242,
    "tof": {
      "zone_count": 64,
      "valid_zones": 0,
      "no_target_zones": 64,
      "other_status_zones": 0,
      "min_distance_m": null,
      "max_distance_m": null
    }
  },
  "mission": {
    "mission_id": "msn-f8f3997a38",
    "status_mid_run": "running",
    "step_mid_run": "gesture:1/3",
    "events_observed": [
      "mission.progress",
      "mission.started",
      "system.ready"
    ],
    "cancel_status": "cancelled",
    "stop_epoch_before": 1,
    "stop_epoch_after": 3,
    "stop_torque_disabled": true,
    "stale_epoch_rejection_http": 409,
    "stale_epoch_error": "stale_epoch"
  }
}
```

### What Was Verified (Simulated)
1. **Protocol handshake:** TCP NDJSON `{"op": "hello", "protocol": 1}` succeeded against real upstream `body_server.py`.
2. **Real physics & joint actuation:** Commanded `wave` gesture enabled torque (`kp=200`), moved `head_yaw` by `+0.47344 rad` and `neck_pitch` by `-0.1242 rad`, while gravity settled `trunk_z` from `0.070 m` to `0.0482 m` over `+0.58 s` of MuJoCo time.
3. **Real raycasted VL53L5CX ToF frame (`distance_mm`, `status`):** While seated looking downward, all 64 zones reported valid floor hits (`0.117–0.184 m`). Once the head pitched up/yawed on the empty bare-floor scene, all 64 zones shifted cleanly to `status=255` (`no_target`).
4. **Status updates & events:** Active mission observed mid-run (`running`, `gesture:1/3`) with `system.ready`, `mission.started`, and `mission.progress` events.
5. **Cancellation, limp stop & stale-epoch guard:** `POST /api/missions/{id}/cancel` and `POST /api/stop` incremented `stop_epoch` (`1 → 3`), sent `{"op": "torque", "on": false}` (`stop_torque_disabled: true`), and a follow-up request carrying the old epoch was rejected with `409 stale_epoch`.

## 3. Explicit Mock & Gap Boundaries

- **Mock Audio Separation:** `duck-body` has no speaker or microphone. In `simulator` mode, `speech` and `sound_effects` report `supported: false, mode: "unavailable", mocked: true`. Performer `speak`/`sound` steps return `mock_audio: true` and emit events only — zero acoustic synthesis is claimed.
- **Mock Battery / Temperature:** `body_server.py`'s `slow` op returns hard-coded constants (`7.4 V`, `32.0 °C`). Pato marks `battery_telemetry.mocked = true` and `slow_sensors.mocked = true`.
- **Full `robotd --sim` Stack Gap:** Running full bipedal walking (`velstand.onnx`), balance, fall detection, pickup detection, and `mapd` in simulation requires compiling `pollen-robotics/microduck`'s Rust daemons (`rustc >= 1.89`) plus `libonnxruntime >= 1.23` (`target 1.28.0`). Upstream GitHub releases ship `aarch64` daemon tarballs only; this probe host does not have `rustc`/`cargo` or Docker socket access. Accordingly, `locomotion` and `navigation` remain explicitly `unavailable` on the `duck-body`-only adapter.
- **Zero Physical Hardware Claims:** Nothing in this report validates Dynamixel servo response, battery voltage sag, carpet traction, acoustic loudness, or real VL53L5CX noise/range.
