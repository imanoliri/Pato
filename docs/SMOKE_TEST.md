# Repeatable Hello Pato Smoke Test (Virtual Target)

This verifies the standalone local service and installable Virtual Pato PWA end-to-end without hardware, cloud, or an LLM.

> **Evidence Note:** Passing this smoke test records **virtual** evidence only. It does not validate physics simulation or physical Microduck hardware.

## Automated Smoke (Headless Browser)

```bash
uv --offline run --no-project --with playwright python scripts/smoke_hello_pato.py
```

The script:
1. Starts an isolated local Pato service with a temporary `$PATO_DATA_DIR`.
2. Opens the PWA at a mobile viewport (`390x844`) and confirms SSE connection.
3. Clicks **Hello Pato** and verifies duck gesture (`wave`) + speech bubble update.
4. Clicks **STOP** and verifies immediate reset to `stopped`.
5. Sends an independent authenticated `POST /api/missions/hello` request from a second client token and confirms the connected PWA duck animates (`flap`).
6. Opens the **Diagnostics** tab and confirms explicit capability badges render.
7. Loads `/?embed=1` and confirms compact iframe embed mode renders with zero console/page errors.

## Manual Phone Check

1. Start Pato: `python3 -m pato serve --host 0.0.0.0 --port 8765` (on a trusted local network only).
2. Open the URL on a phone browser, tap **Install / Add to Home Screen** (optional).
3. Tap **Enable Sound**, then **Hello Pato**.
4. Confirm speech plays, the duck waves, and **STOP** halts audio immediately.
