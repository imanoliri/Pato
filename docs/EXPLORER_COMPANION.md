# Explorer (P6) & Autonomous Companion (P7)

**Issues:** [#1](https://github.com/imanoliri/Pato/issues/1) (P6 Explorer) · [#8](https://github.com/imanoliri/Pato/issues/8) (P7 Autonomous Companion) · **Roadmap:** [#2](https://github.com/imanoliri/Pato/issues/2)  
**Prerequisite Discovery:** [Navigation Feasibility (`#18`)](discovery/navigation-feasibility.md) · [Capability Matrix (`#16`)](discovery/capability-matrix.md) · [MuJoCo Probe (`#17`)](discovery/simulator-probe.md)

> **Evidence Honesty Rule:** `virtual`, `simulated` (MuJoCo `duck-body` head/ToF physics + planar twin base — **not** full `robotd --sim` bipedal walking), and `physical` (Microduck hardware) evidence are strictly separated below. Neither Explorer navigation nor automatic docking/charging is claimed as physically reliable until supervised hardware tests pass.

## 1. What Shipped

### P6 · Explorer (`pato/explorer.py`, `examples/map_synthetic_apartment.json`)
- **Private maps outside Git:** Stored in `$PATO_DATA_DIR/maps/` (`0700` dir, `0600` JSON) and included in verified `pato backup` / `pato restore`.
- **Validated map import (`pato.map.v1`):** Checks schema, safe IDs, finite coordinates, rectangular grid bounds, cell alphabet (`.`, `#`, `X`, `C`), and rejects destinations placed on walls (`#`), `>=2 cm` threshold no-go boundaries (`X` per `#18`), cliffs (`C`), or out-of-bounds.
- **Named destinations CRUD:** Create, update, delete, and select destinations independent of any conversation agent or LLM (`scope: navigate`).
- **A\* route planning & dynamic obstacle replanning:** Pure stdlib `heapq` A\* planner avoiding walls, thresholds, cliffs, and dynamic obstacles, with non-corner-cutting diagonals and arrival verification (`distance_error <= tolerance_m`, free cell, confirmed localization).
- **Markerless 2-stop geometric relocalization:** Mirrors native `mapd`/`maploc` two-stop confirmation using geometric ToF wall signatures (no markers/apartment modifications) with explicit `off_map` refusal.
- **Bounded manual control & safety watchdogs:** Clamped `vx/vy/vyaw` teleop immediately overrides active autonomous navigation (`manual_override`), enforces obstacle/threshold/cliff guards, and stops on deadman timer expiry. Handles timeouts, cancellation, `/api/stop`, `409 stale_epoch`, disconnect watchdogs (`client_disconnected`), localization loss, pickup, and fall interrupts without command replay.
- **Camera & ToF honesty:** Reports `camera.supported: false` on virtual and `duck-body`-only targets while exposing synthetic 8-ray ToF previews (plus live MuJoCo `tof` when active).

### P7 · Autonomous Companion (`pato/companion.py`, `examples/companion_energy_policy.json`)
- **Battery telemetry & NP-F550 curve:** Models `pollen-robotics/microduck@40f02ee9` (`6.6 V = 0%`, `8.2 V = 100%` under load via averaged Dynamixel servo supply voltage register 144, empty shutdown at `6.6 V` EMA ~10 s). Explicitly marks virtual/simulator battery telemetry `mocked: true`.
- **Freshness & mission feasibility gating:** Rejects unsafe non-essential missions (`battery_low`, `battery_critical`, `telemetry_stale`, `insufficient_energy_margin`, `recovery_required`, `battery_depleted_safe_park`, `route_unreachable`) with clear reasons.
- **Live mission interruption:** Interrupts active Explorer navigation immediately if battery drops to critical/depleted or telemetry goes stale.
- **Safe return-home with bounded retries:** Separates returning to the named destination `home` (`physical_charging: false`, `docking_supported: false`) from physical docking/charging. Stops immediately on `manual_stop`, `localization_lost`, or `client_disconnected` with zero blind motion; retries unreachable routes up to `max_retries` (default 2) before safe-parking and requiring manual recovery.
- **Manual recovery:** `POST /api/companion/recover` clears recovery lockouts after supervised human intervention and persists recovery history in `$PATO_DATA_DIR/state/companion.json`.
- **Docking investigation & explicit unsupported state:** `GET /api/companion/docking` exposes `automatic_docking_supported: false`, `charging_telemetry_supported: false`, and `hardware_evidence_verified: false`.

## 2. Usage & Synthetic Examples

```bash
# Run full unit/contract test suite (virtual + mocked sim adapter)
python3 -m unittest discover -s tests -v

# Run live ES-module PWA checks for Explore & Companion (zero npm dependencies)
node tests/pwa_explorer_companion_verify.mjs

# Run headless mobile PWA smoke test (virtual)
uv --offline run --no-project --with playwright python scripts/smoke_hello_pato.py

# Run MuJoCo duck-body physics-simulated Explorer + Companion verification
python3 scripts/sim_explorer_companion_verify.py --skip-setup
```

Open the PWA and use the **Explore** and **Companion** tabs alongside **Home**, **Perform**, **Story**, **Talk**, **Play**, and **Diagnostics**.

## 3. Upstream Docking & Battery Investigation (`pollen-robotics/microduck@40f02ee9`)

- **API version:** `79` (NDJSON JSON-RPC 2.0).
- **Battery sensing:** No dedicated fuel gauge; `slow_sensors()` reads Dynamixel servo supply voltage (`register 144`) every 1 s and maps `6.6 V → 0%`, `8.2 V → 100%` (NP-F550 2S pack).
- **Empty-pack protection:** `safety.battery_empty_shutdown` (on by default) sits down and powers off at `6.6 V` EMA (~10 s window).
- **Docking / charging IPC:** **None present** in `API_VERSION = 79` (`MicroDock` appears in `docs/design/robotd-design.md` only as a seated-policy example for `"scoot"`). No charge-current, dock-contact, or auto-dock command exists.

## 4. Environment-Separated Verification Evidence

| Environment | Evidence Verified | Status | Notes |
| --- | --- | --- | --- |
| **Virtual** (`target=virtual` + Node ES-module PWA verify + prior Chromium smoke) | `python3 -m unittest discover -s tests -v` (includes `tests/pwa_panels_verify.mjs` & `tests/pwa_explorer_companion_verify.mjs`); prior PR #29 Chromium `smoke_hello_pato.py` (**OK**, 19 capabilities rendered, 0 console/page errors) | Verified | Uses synthetic map & mocked battery telemetry; headless Chromium not installed on current host |
| **Physics-Simulated** (`target=simulator` + MuJoCo `4.2.0` `duck-body` @ `5cb94acc`) | `sim_explorer_companion_verify.py --skip-setup`: **OK** (`arrival_verified: true`, `replans: 1`, `physics_sim_samples: 3`, `last_sim_time: 0.84`, `manual_override_ok: true`, `torque_disabled_on_stop: true`, `stale_epoch_rejected_409: true`, `low_battery_rejected_422: true`, `return_home_arrived_verified: true`, `physical_charging: false`, `unreachable_home_retries_used: 2`, `manual_recovery_ok: true`, `automatic_docking_supported: false`); `sim_probe.py --skip-setup`: **OK** | Verified | **NOT** full `robotd --sim` bipedal walking; battery constants mocked (`7.4 V`, `32 °C`) |
| **Physical Microduck** (`target=physical`) | Real locomotion, carpets, 1.5 cm / 3 cm thresholds, pickup/fall, real NP-F550 voltage sag, cliff guard, dock contact, actual charging current | **Pending hardware** | Explicitly exposed as `unavailable` / unverified |

## 5. Supervised Physical Hardware Verification Checklist

### P6 · Explorer (run only with spotter, stock firmware, manual stop ready, away from unguarded stairs)
- [ ] Verify `robotctl health` ≥45 Hz and immediate `robot.stop` / gamepad override with zero queued command replay.
- [ ] Walk a taped 2 m × 2 m box on flat floor; measure odometry drift vs `mapd` loop closure.
- [ ] Test named destination arrival + dynamic 15 cm box obstacle replan / safe refusal.
- [ ] Test `<1 s` bump (`Bumped`) vs `>=2 s` carry (`lost` → honest 2-stop relocalization or `off_map` refusal).
- [ ] Test low-pile and medium-pile rugs (stop after 2 snags/falls).
- [ ] Test 1.0 cm, 1.5 cm, and spotter-guarded 3 cm lip vs `>=30 cm` `<=5.7°` wedge ramp (treat `>=2 cm` sharp steps as no-go by default).
- [ ] Dry-run cliff/drop guard with spotter catching before any edge.

### P7 · Autonomous Companion & Docking (required before advertising auto-docking or charging)
- [ ] Record real NP-F550 voltage curve under standing vs walking load and verify `6.6 V` EMA empty-shutdown timing.
- [ ] Verify stale/missing `robot.health` telemetry rejects and interrupts active navigation missions.
- [ ] Verify low-battery `return_home` reaches named destination `home` cleanly and parks safely without claiming charging.
- [ ] Confirm compatible physical docking hardware and unobstructed approach corridor.
- [ ] Record repeated supervised evidence of electrical contact AND rising pack voltage / measured charging current before enabling `automatic_docking` or `charging_telemetry`.
