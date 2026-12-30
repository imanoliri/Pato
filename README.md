# Pato

Pato is a standalone local service for expressive duck performances, interactive stories and Microduck robotics. The first demo will let you open an installable web app on a phone, hear a virtual duck speak, see it gesture and stop it immediately.

**Planning stage.** The capabilities below are targets. No working release or physical validation is claimed.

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

The service must work without LifeOS, cloud access or a language model. An optional external agent can maintain a character’s identity and memory, adapt a story and direct a live session through the authenticated API. Other authorized clients can request missions directly. Pato isolates session events, arbitrates competing commands and rejects late replies after cancellation. Manual stop remains available even when a client fails. A host app can embed or launch the PWA. Pato validates inputs, runs scripts, reports progress and handles cancellation.

| Target | What it can demonstrate |
| --- | --- |
| Virtual Pato | Browser animation, local audio, interactive story flow and preview |
| Physics simulator | Supported movement, sensors and navigation in a simulated environment |
| Physical Microduck | Supervised evidence of actual sound, motion, stability and recovery |

Each target advertises its capabilities. Label mocks and unavailable features explicitly. A browser demo does not establish hardware support.

## Roadmap

The [use-case catalogue](https://github.com/imanoliri/Pato/issues/2) tracks priorities, dependencies and evidence. Each epic includes its API, PWA controls, tests and documentation.

| Epic | Demonstration | Start when |
| --- | --- | --- |
| [P0 · Discovery](https://github.com/imanoliri/Pato/issues/4) | Published upstream evidence and simulator probe | Now |
| [P1 · Virtual Pato](https://github.com/imanoliri/Pato/issues/3) | Speak, gesture and stop in the phone PWA | Now |
| [P2 · Performer](https://github.com/imanoliri/Pato/issues/5) | Replay a timed scene without a connected client | P1 works |
| [P3 · Storyteller](https://github.com/imanoliri/Pato/issues/7) | Choose either ending of a dragon story | P2 works |
| [P4 · Conversation](https://github.com/imanoliri/Pato/issues/6) | Speak and hear a reply from an optional provider | P2 works |
| [P5 · Playground](https://github.com/imanoliri/Pato/issues/9) | Play a guided treasure hunt | P3 works, voice optional |
| [P6 · Explorer](https://github.com/imanoliri/Pato/issues/1) | Reach a named destination and verify arrival | Investigate now, implement after P0 and the P1 API |
| [P7 · Autonomous companion](https://github.com/imanoliri/Pato/issues/8) | Handle low power, return and recover safely | P6 and verified telemetry |

The first integrated story uses a timed performance and a choice between two paths. A person can cue the choice from the phone. Robotics discovery runs in parallel, so hardware availability does not delay the story.

## Safety and privacy

- Keep manual stop independent of AI. Preserve onboard balance, motor control and watchdogs. Stop motion on stale commands, disconnect or unsafe localization. Never replay queued movement after reconnect.
- Store maps, scripts, media, missions, credentials and configuration outside the Git checkout in private persistent volumes. Use private backups and synthetic examples.
- Prefer markerless navigation and verified [upstream Microduck](https://github.com/pollen-robotics/microduck) services. Check interfaces and licenses before adoption. Project license selection is pending review.
