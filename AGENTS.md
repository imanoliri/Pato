# Pato — Agent & Contributor Contract

Pato is an open-source, standalone local service for expressive duck performances, interactive stories, and Microduck robotics.

## Core Principles

- **Standalone & Agent-Agnostic:** Zero mandatory dependency on any external orchestrator, cloud service, or LLM. No dedicated runtime AI agent lives inside this repository.
- **Stdlib-Only Service & Zero-Build Web UI:** Backend code under `pato/` uses Python `>=3.12` standard library only. Frontend code under `web/` uses zero-build browser ES modules and plain CSS.
- **Private Data Outside Git:** All runtime state, client tokens, scripts, stories, activities, media, and maps live in `$PATO_DATA_DIR` (default `~/.local/share/pato`), never inside the Git checkout.
- **Public Privacy Gate:** Never commit credentials, tokens, personal names, email addresses, private hostnames/IPs, local user paths, real maps, or audio/video recordings. Bundled examples must be strictly synthetic.
- **Evidence Separation:** Always distinguish `virtual` (local service / browser), `simulated` (physics simulator), and `physical` (Microduck hardware) evidence separately. Never claim simulated or physical verification from virtual tests.
- **Safety & Manual Stop:** Manual stop (`/api/stop`) stays independent of any AI, provider, or worker. Reconnects and server restarts never replay queued or interrupted commands.

## Local Verification

```bash
python3 -m unittest discover -s tests -v
python3 -m pato serve --host 127.0.0.1 --port 8765
```

## Contribution Flow

- One ticket per branch from `main`, one focused commit, PR + squash merge.
- Keep `docs/API.md`, `docs/ARCHITECTURE.md`, and `docs/STORAGE_BACKUP.md` synchronized with code changes.
