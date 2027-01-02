# Repeatable Virtual Pato Smoke Tests

> **Evidence Note:** Passing these tests records **virtual** evidence only (local service + browser). It does not validate physics simulation or physical Microduck hardware.

## Unit & Contract Suite

```bash
python3 -m unittest discover -s tests -v
```

Covers storage isolation & verified backup/restore, auth/scopes, capabilities, arbitration (`409 busy`, `stop_epoch`, restart reconciliation), PWA assets/CSP + live Talk/Play and Explore/Companion ES-module panel verification (`tests/pwa_panels_verify.mjs` and `tests/pwa_explorer_companion_verify.mjs` via Node when available), Performer scripts, Storyteller loader/SSRF/dragon story branches, Conversation explicit mic/permission denial/echo suppression/barge-in/isolation/latency/disconnect/stale-reply/provider-loss, Playground Storyteller-schema reuse/inline & prompt overrides/idempotency/paused-guard/repeat-without-rerolling/optional voice cues/zero-surprise provider loss/zero-profiles, Explorer maps/validation/persistence/relocalization/replanning/watchdogs/teleop/peek camera, and Autonomous Companion energy/freshness/events/live-interruption/bounded-retries/fault-scenarios/recovery/docking honesty.

## Node PWA Panel Checks (Zero npm Dependencies)

```bash
node --check web/js/api.js web/js/app.js web/js/duck.js web/js/explorer_companion.js web/js/panels.js web/js/speech.js
node tests/pwa_panels_verify.mjs
node tests/pwa_explorer_companion_verify.mjs
```

Exercises the real `web/js/api.js`, `web/js/panels.js`, and `web/js/explorer_companion.js` ES modules against an ephemeral local `PatoHTTPServer` with mocked DOM + `SpeechRecognition` (evidence class: `virtual`).

## Physics-Simulated Verification

```bash
# Full P1-P5, walk/turn/sit/stand/camera/reactive/stop/recovery & physical fail-closed verification
MUJOCO_GL=egl PATO_MUJOCO_EGL_DEVICE_ID=1 python3 scripts/sim_microduck_mcp_verify.py

# Explorer & Companion against pinned MuJoCo duck-body (PROTOCOL = 1)
python3 scripts/sim_explorer_companion_verify.py --skip-setup
```

Runs against pinned `joeynyc/microduck-mcp` (`0.1.0@2cfc39c02fb2`) in `$DUCK_SIM_HOME` / `$PATO_MICRODUCK_MCP_DIR` and `duck-body` in `$PATO_SIM_CACHE` (evidence class: `simulated`, not physical hardware).

## Headless Browser Smoke (Hello Pato)

```bash
uv --offline run --no-project --with playwright python scripts/smoke_hello_pato.py
```

Exercises a `390x844` mobile viewport across the standalone PWA, manual **STOP**, independent authenticated external API sync, **Diagnostics** capability badges, and `/?embed=1` iframe mode.

## Manual Phone Check

1. Start Pato on a trusted local network: `python3 -m pato serve --host 0.0.0.0 --port 8765`.
2. Open the URL on a phone browser and optionally **Add to Home Screen**.
3. Tap **Enable Sound**, then walk through:
   - **Home:** Hello Pato + STOP.
   - **Perform:** Preview and play *The Clockwork Pond Overture*.
   - **Story:** Play *The Whispering Lantern Dragon*, repeat the clue, test either parent cue branch, and view the offline activity card.
   - **Talk:** Toggle explicit **Start Listening**, send a message, check latency readout, and mute.
   - **Play:** Try *Sunbeam Treasure Hunt* and *Cloud Spotter Discovery*, repeat clue, view a hint, tap **Done / Next**, and test **Quiet Finish**.
