# Pato

Open-source autonomy, behaviours and navigation for Microduck.

**Project status: planning.** No working implementation or hardware validation yet.

Pato knows how to do things. A higher-level client decides what to do, when and why.

## Architecture

```mermaid
flowchart TD
  A[External AI agent or application] <-->|Commands, events, telemetry| B[Pato API]
  B --> C[Mission execution and behaviours]
  C --> D[Mapping, localization and navigation]
  C --> E[Perception and recovery]
  D --> F[Microduck driver]
  E --> F
  F <-->|Wi-Fi| G[Microduck onboard control and sensors]
```

Pato runs as a standalone service on a local computer. It must not require LifeOS, an LLM or cloud access. LifeOS is an optional client. Microduck retains onboard balance, motor control and safety-critical functions.

## Initial scope

- Existing Wi-Fi remote-control and telemetry interfaces; avoid firmware changes.
- Persistent maps and markerless localization, including relocalization after repositioning.
- Named destinations, route planning, obstacle avoidance and verified arrival.
- Reusable behaviours, mission progress, cancellation and recovery.
- Optional standalone map and manual-control interface.
- Simulator-first development using upstream Microduck software.
- Local watchdog, safe stop on stale commands or disconnect, supervised hardware validation.

## Proposed API

```python
pato.go_to("kitchen")
pato.status()
pato.camera()
pato.stop()
# Future behaviours
pato.follow_person()
pato.dance()
pato.explore()
pato.return_home()
```

These are design proposals, not implemented methods.

## Roadmap

1. Survey upstream Microduck and community navigation stacks (including ROS 2/Nav2 and Quack-nav); verify capabilities and licenses.
2. Connect simulator and implement the smallest viable driver/API.
3. Reuse existing map-based navigation and demonstrate relocalization and named destinations without physical markers.
4. Add mission events, safety and recovery tests.
5. Provide reproducible standalone demo and optional external-client integration.
6. Validate on physical hardware and document limitations.

Prefer reuse and upstream contributions over reinventing robotics algorithms.

## Upstream

- [Microduck](https://github.com/pollen-robotics/microduck)

License selection is pending dependency and upstream license review. No private maps, credentials, recordings or personal configuration belong in this repository.
