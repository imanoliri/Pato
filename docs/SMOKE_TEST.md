# Repeatable Virtual Pato Smoke Tests

> **Evidence Note:** Passing these tests records **virtual** evidence only (local service + browser). It does not validate physics simulation or physical Microduck hardware.

## Unit & Contract Suite

```bash
python3 -m unittest discover -s tests -v
```

Covers storage isolation & verified backup/restore, auth/scopes, capabilities, arbitration (`409 busy`, `stop_epoch`, restart reconciliation), PWA assets/CSP, Performer scripts, Storyteller loader/SSRF/dragon story branches, Conversation isolation/stale-reply/provider-loss, Playground idempotency/repeat-without-rerolling/zero-profiles, Explorer maps/relocalization/replanning/watchdogs/teleop, and Autonomous Companion energy/freshness/live-interruption/bounded-retries/recovery/docking honesty.

## Physics-Simulated Explorer & Companion Verification

```bash
python3 scripts/sim_explorer_companion_verify.py --skip-setup
```

Runs against pinned MuJoCo `duck-body` (`PROTOCOL = 1`) in `$PATO_SIM_CACHE` (evidence class: `simulated`, not `robotd --sim` bipedal walking and not physical hardware).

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
