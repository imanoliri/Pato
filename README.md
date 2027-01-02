# Pato

Pato is a standalone local service for expressive duck performances, interactive stories and Microduck robotics. Open the installable web app on a phone to hear a virtual duck speak, see it gesture, run timed performances, explore a two-branch dragon story, test explicit voice/text conversation, and play guided away-from-screen activities — all without hardware, cloud access, or an LLM.

**Current status (virtual & simulated separated; zero physical hardware claims):**
- **Implemented & verified on `virtual` target:** Standalone service & API/SSE (`P1.1`), installable Virtual Pato PWA with embed mode (`P1.2`), Performer (`P2`), Storyteller (`P3`), Conversation (`P4`), Playground (`P5`), Explorer (`P6`), and Autonomous Companion (`P7`).
- **Verified on `simulated` target:** `microduck-mcp` CPU-MuJoCo physics (`0.1.0@2cfc39c02fb2`, 7 ONNX policies at `50.0 Hz`, walk/turn, sit/stand/getup, head poses, still-frame camera, reactive yaw, stop/cancel, recovery, and P1–P5 via `scripts/sim_microduck_mcp_verify.py`), plus `duck-body` (`#17`) for Explorer/Companion (`P6`/`P7`).
- **Pending physical hardware:** Physical Microduck adapter remains a fail-closed `unavailable` stub; no hardware readiness is claimed here. See [docs/USE_CASE_CATALOGUE.md](docs/USE_CASE_CATALOGUE.md) and [docs/discovery/microduck-mcp-evaluation.md](docs/discovery/microduck-mcp-evaluation.md).

## Quick start

```bash
python3 -m unittest discover -s tests -v
python3 -m pato serve --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765`, tap **Enable Sound**, and explore **Home**, **Perform**, **Story** (*The Whispering Lantern Dragon*), **Talk**, **Play** (*Sunbeam Treasure Hunt* & *Cloud Spotter Discovery*), and **Diagnostics**. Runtime data lives outside this checkout in `$PATO_DATA_DIR` (default `~/.local/share/pato`). See [docs/STORAGE_BACKUP.md](docs/STORAGE_BACKUP.md), [docs/API.md](docs/API.md), and [docs/SMOKE_TEST.md](docs/SMOKE_TEST.md).

## How it fits together

```mermaid
flowchart TD
    UI["Installable PWA"] --> API["Pato API and events"]
    Client["Optional external client"] --> API
    API --> Engine["Mission and behaviour execution"]
    Engine --> Data["Private local storage"]
    Engine --> Virtual["Virtual duck in browser"]
    Engine --> Sim["Physics simulator"]
    Engine --> Robot["Microduck onboard services"]
```

The service works without LifeOS, cloud access or a language model. An optional external agent can maintain a character’s identity and memory, adapt a story and direct a live session through the authenticated API. Other authorized clients can request missions directly. Pato isolates session events, arbitrates competing commands and rejects late replies after cancellation. Manual stop remains available even when a client fails. A host app can embed (`/?embed=1`) or launch the PWA.

| Target | What it can demonstrate |
| --- | --- |
| Virtual Pato | Browser animation, local audio, performances, stories, conversation demo & playground (active) |
| Physics simulator | MuJoCo `microduck-mcp` adapter (`--sim-backend microduck-mcp`) for CPU-physics walking, skills (`sit`/`stand`/`getup`/`pickup`/`kick`/`roulade`), head pose, odometry & headless camera views (`#30`), plus `duck-body` probe (`#17`); see [evaluation](docs/discovery/microduck-mcp-evaluation.md) |
| Physical Microduck | Supervised evidence of actual sound, motion, stability and recovery (unavailable stub) |

Each target advertises its capabilities. Label mocks and unavailable features explicitly. A browser demo does not establish hardware support.

## Roadmap

The [use-case catalogue](https://github.com/imanoliri/Pato/issues/2) tracks priorities, dependencies and evidence.

| Epic | Demonstration | Status |
| --- | --- | --- |
| [P0 · Discovery](https://github.com/imanoliri/Pato/issues/4) | Published upstream evidence and simulator probe | [Capability matrix](docs/discovery/capability-matrix.md), [upstream audit](docs/discovery/upstream-audit.md) (`#16`), [MuJoCo probe](docs/discovery/simulator-probe.md) (`#17`) & [microduck-mcp evaluation](docs/discovery/microduck-mcp-evaluation.md) (`#30`) |
| [P1 · Virtual Pato](https://github.com/imanoliri/Pato/issues/3) | Speak, gesture and stop in the phone PWA | Virtual & `microduck-mcp` simulated verified (`#10`, `#11`, `#30`) |
| [P2 · Performer](https://github.com/imanoliri/Pato/issues/5) | Replay a timed scene without a connected client | Virtual & `microduck-mcp` simulated verified (`#12`, `#30`) |
| [P3 · Storyteller](https://github.com/imanoliri/Pato/issues/7) | Choose either ending of a dragon story | Virtual & `microduck-mcp` simulated verified (`#13`, `#30`) |
| [P4 · Conversation](https://github.com/imanoliri/Pato/issues/6) | Speak and hear a reply from an optional provider | Virtual & `microduck-mcp` simulated verified (audio virtual; `#14`, `#30`) |
| [P5 · Playground](https://github.com/imanoliri/Pato/issues/9) | Play a guided treasure hunt & educational lab | Virtual & `microduck-mcp` simulated verified (audio virtual; `#15`, `#30`) |
| [P6 · Explorer](https://github.com/imanoliri/Pato/issues/1) | Reach a named destination and verify arrival | Virtual & MuJoCo `duck-body` implemented (`#28`, [docs](docs/EXPLORER_COMPANION.md)); physical tests pending hardware |
| [P7 · Autonomous companion](https://github.com/imanoliri/Pato/issues/8) | Handle low power, return and recover safely | Virtual & MuJoCo `duck-body` implemented ([docs](docs/EXPLORER_COMPANION.md)); docking & physical tests pending hardware |

## Safety and privacy

- Keep manual stop independent of AI. Preserve onboard balance, motor control and watchdogs. Stop motion on stale commands, disconnect or unsafe localization. Never replay queued movement after reconnect.
- Store maps, scripts, media, missions, credentials and configuration outside the Git checkout in private persistent volumes. Use private backups and synthetic examples.
- Prefer markerless navigation and verified [upstream Microduck](https://github.com/pollen-robotics/microduck) services. Check interfaces and licenses before adoption. Project license selection is pending review.
