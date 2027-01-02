"""Repeatable Hello Pato smoke test (standalone local service + headless browser)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pato.server import PatoApp, PatoHTTPServer  # noqa: E402


def run_smoke(*, screenshot_path: str | None = None) -> dict:
    from playwright.sync_api import sync_playwright

    os.environ["PATO_QUIET"] = "1"
    tmp = tempfile.mkdtemp(prefix="pato-pwa-smoke-")
    app = PatoApp(data_dir=Path(tmp) / "data", target="virtual")
    server = PatoHTTPServer(("127.0.0.1", 0), app)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    ext_token = app.auth.create_token("external-smoke-client", ["perform", "stop"])["token"]
    console_errors: list[str] = []
    page_errors: list[str] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 390, "height": 844})
            page = context.new_page()
            page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
            page.on("pageerror", lambda err: page_errors.append(str(err)))

            page.goto(base, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("#duck-stage .duck-svg", timeout=10000)
            page.wait_for_function("() => document.getElementById('conn-pill').textContent.includes('Connected')", timeout=10000)

            # 1. Trigger Hello Pato from PWA UI
            page.click("#hello-btn")
            page.wait_for_function("() => document.getElementById('duck-stage').dataset.gesture === 'wave'", timeout=5000)
            ui_bubble = page.text_content("#speech-bubble") or ""
            assert "Hello" in ui_bubble, f"Unexpected UI speech bubble: {ui_bubble!r}"

            if screenshot_path:
                page.screenshot(path=screenshot_path)

            # 2. Manual STOP from UI halts active mission
            page.click("#stop-btn")
            page.wait_for_function("() => document.getElementById('duck-stage').dataset.gesture === 'stopped'", timeout=5000)
            assert "Stopped" in (page.text_content("#speech-bubble") or "")

            # 3. Independent authenticated API call animates the connected PWA duck
            req = urllib.request.Request(
                f"{base}/api/missions/hello",
                data=json.dumps({"text": "API quack!", "gesture": "flap", "expression": "excited", "duration_ms": 1800}).encode(),
                headers={"Authorization": f"Bearer {ext_token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 202
            page.wait_for_function("() => document.getElementById('duck-stage').dataset.gesture === 'flap'", timeout=5000)
            assert "API quack!" in (page.text_content("#speech-bubble") or "")

            # 4. Talk & Play tabs exercise explicit mic, latency, repeat clue, hint & quiet finish
            page.click("button.tab[data-tab='talk']")
            page.wait_for_selector("#talk-error-policy", timeout=5000)
            assert "Off" in (page.text_content("#talk-listening-badge") or "")
            page.fill("#talk-text-input", "hello")
            page.click("#talk-form button[type='submit']")
            page.wait_for_function("() => (document.getElementById('talk-latency-label').textContent || '').includes('ms')", timeout=5000)
            page.click("#talk-close-btn")
            page.wait_for_function("() => (document.getElementById('talk-status-note').textContent || '').includes('Zero transcripts')", timeout=5000)

            page.click("#stop-btn")
            page.click("button.tab[data-tab='play']")
            page.wait_for_selector("#play-voice-btn", timeout=5000)
            page.wait_for_function("() => document.getElementById('play-activity-select').options.length >= 2", timeout=5000)
            page.click("#play-start-btn")
            page.wait_for_function("() => (document.getElementById('play-clue-text').textContent || '').length > 5", timeout=5000)
            clue_before = page.text_content("#play-clue-text") or ""
            page.click("#play-repeat-btn")
            page.wait_for_timeout(150)
            assert (page.text_content("#play-clue-text") or "") == clue_before
            page.click("#play-hint-btn")
            page.wait_for_selector("#play-hint-box:not([hidden])", timeout=5000)
            page.click("#play-abandon-btn")
            page.wait_for_function("() => document.getElementById('play-state-label').textContent === 'abandoned'", timeout=5000)

            # 5. Explore & Companion tabs render live controls and honest docking status
            page.click("button.tab[data-tab='explore']")
            page.wait_for_selector("#explore-map-svg rect", timeout=5000)
            page.wait_for_selector("#explore-reposition-btn", timeout=5000)
            page.click("button.tab[data-tab='companion']")
            page.wait_for_selector("#comp-docking-card", timeout=5000)
            page.wait_for_selector("#comp-sim-depleted-btn", timeout=5000)
            page.wait_for_selector("#comp-sim-disconnect-btn", timeout=5000)
            dock_text = page.text_content("#comp-docking-card") or ""
            assert "Unavailable" in dock_text, f"Unexpected docking card text: {dock_text!r}"

            # 6. Diagnostics tab renders capabilities
            page.click("button.tab[data-tab='diag']")
            page.wait_for_selector("#caps-list .cap-item", timeout=5000)
            cap_count = page.locator("#caps-list .cap-item").count()
            assert cap_count >= 14, f"Too few capabilities rendered: {cap_count}"

            # 7. Embed mode check
            page.goto(f"{base}/?embed=1", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_selector("body.embed-mode #duck-stage .duck-svg", timeout=10000)

            time.sleep(0.2)
            browser.close()

        assert not console_errors, f"Console errors: {console_errors}"
        assert not page_errors, f"Page errors: {page_errors}"
        return {
            "ok": True,
            "evidence_class": "virtual",
            "ui_hello_ok": True,
            "manual_stop_ok": True,
            "external_api_sync_ok": True,
            "talk_panel_ok": True,
            "play_panel_ok": True,
            "explore_tab_ok": True,
            "companion_tab_ok": True,
            "capabilities_rendered": cap_count,
            "embed_mode_ok": True,
            "console_errors": len(console_errors),
            "page_errors": len(page_errors),
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    shot = sys.argv[1] if len(sys.argv) > 1 else None
    result = run_smoke(screenshot_path=shot)
    print(json.dumps(result, indent=2))
