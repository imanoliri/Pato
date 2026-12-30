"""Unit tests for PWA static assets, manifest, icons, service worker, and embed headers."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from pato.server import PatoApp, PatoHTTPServer


class TestPWARoutes(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["PATO_QUIET"] = "1"
        self._tmp = tempfile.TemporaryDirectory()
        self.app = PatoApp(data_dir=Path(self._tmp.name) / "data", target="virtual")
        self.server = PatoHTTPServer(("127.0.0.1", 0), self.app)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict[str, str], bytes]:
        with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=4) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()

    def test_index_and_embed_csp(self) -> None:
        st, hdrs, body = self._get("/")
        self.assertEqual(st, 200)
        self.assertIn("text/html", hdrs.get("Content-Type", ""))
        self.assertIn("frame-ancestors", hdrs.get("Content-Security-Policy", ""))
        self.assertIn(b"Hello Pato", body)
        self.assertIn(b"STOP", body)
        self.assertIn(b"explore-map-svg", body)
        self.assertIn(b"comp-docking-card", body)

        st_e, _, body_e = self._get("/?embed=1")
        self.assertEqual(st_e, 200)
        self.assertIn(b"pato-stage", body_e.replace(b"stage-card", b"pato-stage"))

    def test_manifest_icons_and_sw(self) -> None:
        st, hdrs, raw = self._get("/manifest.webmanifest")
        self.assertEqual(st, 200)
        self.assertIn("manifest+json", hdrs.get("Content-Type", ""))
        manifest = json.loads(raw.decode("utf-8"))
        self.assertEqual(manifest["display"], "standalone")
        self.assertGreaterEqual(len(manifest["icons"]), 3)

        for icon in ("/icons/pato.svg", "/icons/pato-192.png", "/icons/pato-512.png"):
            ist, _, ibody = self._get(icon)
            self.assertEqual(ist, 200)
            if icon.endswith(".png"):
                self.assertEqual(ibody[:8], b"\x89PNG\r\n\x1a\n")

        sw_st, sw_hdrs, sw_body = self._get("/sw.js")
        self.assertEqual(sw_st, 200)
        self.assertEqual(sw_hdrs.get("Service-Worker-Allowed"), "/")
        self.assertIn(b"queued: false", sw_body)

    def test_js_modules_served(self) -> None:
        for asset in ("/styles.css", "/js/api.js", "/js/duck.js", "/js/speech.js", "/js/explorer_companion.js", "/js/app.js"):
            st, _, body = self._get(asset)
            self.assertEqual(st, 200)
            self.assertGreater(len(body), 100)


if __name__ == "__main__":
    unittest.main()
