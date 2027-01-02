// Live PWA Explore (P6) & Companion (P7) panel verification against an ephemeral PatoHTTPServer.
// Uses Node.js >=20 stdlib only (zero npm dependencies).

import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import readline from "node:readline";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "..");

function makeElement(id, tag = "div") {
  const listeners = new Map();
  const el = {
    id,
    tagName: tag.toUpperCase(),
    value: "",
    textContent: "",
    className: "",
    hidden: false,
    children: [],
    dataset: {},
    attrs: {},
    _innerHTML: "",
    get innerHTML() {
      return this._innerHTML;
    },
    set innerHTML(v) {
      this._innerHTML = String(v);
      if (v === "") this.children = [];
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    async dispatch(type, evt = {}) {
      const fns = listeners.get(type) || [];
      for (const fn of fns) {
        await fn({ preventDefault() {}, target: el, ...evt });
      }
    },
    appendChild(child) {
      el.children.push(child);
      if (tag === "select" && !el.value && child.value) {
        el.value = child.value;
      }
      return child;
    },
    setAttribute(k, v) {
      this.attrs[k] = String(v);
    },
    getAttribute(k) {
      return this.attrs[k] ?? null;
    },
  };
  return el;
}

function setupMockDOM() {
  const elements = new Map();
  const ids = [
    ["explore-map-select", "select"],
    ["explore-map-svg", "svg"],
    ["explore-evidence-badge", "span"],
    ["explore-pose-label", "p"],
    ["explore-loc-label", "p"],
    ["explore-route-label", "p"],
    ["explore-camera-label", "p"],
    ["explore-dest-select", "select"],
    ["explore-goto-btn", "button"],
    ["explore-home-btn", "button"],
    ["explore-cancel-btn", "button"],
    ["explore-reloc-btn", "button"],
    ["explore-reposition-btn", "button"],
    ["explore-lost-btn", "button"],
    ["explore-obs-btn", "button"],
    ["explore-clear-obs-btn", "button"],
    ["explore-note", "p"],
    ["explore-new-dest-name", "input"],
    ["explore-new-dest-x", "input"],
    ["explore-new-dest-y", "input"],
    ["explore-add-dest-btn", "button"],
    ["explore-del-dest-btn", "button"],
    ["explore-map-json", "textarea"],
    ["explore-import-map-btn", "button"],
    ["teleop-fwd-btn", "button"],
    ["teleop-back-btn", "button"],
    ["teleop-left-btn", "button"],
    ["teleop-right-btn", "button"],
    ["teleop-stop-btn", "button"],
    ["comp-mock-pill", "span"],
    ["comp-battery-label", "p"],
    ["comp-fresh-label", "p"],
    ["comp-power-label", "p"],
    ["comp-recovery-label", "p"],
    ["comp-feas-label", "strong"],
    ["comp-docking-note", "p"],
    ["comp-return-home-btn", "button"],
    ["comp-recover-btn", "button"],
    ["comp-check-feas-btn", "button"],
    ["comp-sim-pct", "input"],
    ["comp-apply-pct-btn", "button"],
    ["comp-sim-crit-btn", "button"],
    ["comp-sim-depleted-btn", "button"],
    ["comp-sim-stale-btn", "button"],
    ["comp-sim-disconnect-btn", "button"],
    ["comp-sim-full-btn", "button"],
  ];
  for (const [id, tag] of ids) {
    elements.set(id, makeElement(id, tag));
  }
  const store = new Map();
  globalThis.document = {
    getElementById: (id) => elements.get(id) || null,
    createElement: (tag) => makeElement(`gen-${tag}`, tag),
    createElementNS: (_ns, tag) => makeElement(`svg-${tag}`, tag),
  };
  globalThis.window = {
    location: { search: "" },
    sessionStorage: {
      getItem: (k) => store.get(k) || null,
      setItem: (k, v) => store.set(k, v),
      removeItem: (k) => store.delete(k),
    },
    addEventListener() {},
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { onLine: true },
  });
  return { elements };
}

function startPythonServer() {
  const pyCode = [
    "import json, os, sys, tempfile, threading",
    "from pathlib import Path",
    `sys.path.insert(0, ${JSON.stringify(repoRoot)})`,
    "os.environ['PATO_QUIET'] = '1'",
    "from pato.server import PatoApp, PatoHTTPServer",
    "tmp = tempfile.TemporaryDirectory()",
    "app = PatoApp(data_dir=Path(tmp.name)/'data', target='virtual')",
    "srv = PatoHTTPServer(('127.0.0.1', 0), app)",
    "t = threading.Thread(target=srv.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)",
    "t.start()",
    "tok = app.auth.create_token('pwa-ec-verify', ['navigate','companion','stop'])['token']",
    "print(json.dumps({'port': srv.server_address[1], 'token': tok}), flush=True)",
    "sys.stdin.readline()",
    "srv.shutdown(); srv.server_close(); t.join(timeout=2); tmp.cleanup()",
  ].join("\n");
  const proc = spawn("python3", ["-c", pyCode], { stdio: ["pipe", "pipe", "pipe"] });
  return new Promise((resolve, reject) => {
    const rl = readline.createInterface({ input: proc.stdout });
    let stderr = "";
    proc.stderr.on("data", (d) => { stderr += d.toString(); });
    rl.once("line", (line) => {
      try {
        const info = JSON.parse(line);
        resolve({ proc, ...info, stop: () => { try { proc.stdin.write("\n"); proc.stdin.end(); } catch {} } });
      } catch (_err) {
        reject(new Error(`Failed to parse server line: ${line} stderr=${stderr}`));
      }
    });
    proc.once("exit", (code) => {
      reject(new Error(`Server exited early (${code}): ${stderr}`));
    });
  });
}

async function flush(ms = 60) {
  await new Promise((r) => setTimeout(r, ms));
}

async function waitFor(predicate, timeoutMs = 4000, label = "condition") {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await predicate()) return;
    await flush(50);
  }
  throw new Error(`Timed out waiting for ${label}`);
}

async function main() {
  const { elements } = setupMockDOM();
  const srv = await startPythonServer();
  const base = `http://127.0.0.1:${srv.port}`;

  const origFetch = globalThis.fetch;
  globalThis.fetch = (input, init) => {
    const url = typeof input === "string" && input.startsWith("/") ? `${base}${input}` : input;
    return origFetch(url, init);
  };

  try {
    const { PatoAPI } = await import("../web/js/api.js");
    const { initExplorePanel, initCompanionPanel } = await import("../web/js/explorer_companion.js");

    const api = new PatoAPI();
    api.setToken(srv.token);
    const duck = { lastGesture: "idle", apply(g) { this.lastGesture = g; }, stop() { this.lastGesture = "stopped"; } };
    const speechBubble = { textContent: "" };

    const explore = initExplorePanel({ api, duck, speechBubble });
    const companion = initCompanionPanel({ api, duck });

    await explore.refresh();
    await companion.refresh();

    // 1. Explore: SVG map, pose/confidence/route labels, honest camera state
    const svg = elements.get("explore-map-svg");
    const rectCount = svg.children.filter((c) => c.tagName === "RECT").length;
    const circleCount = svg.children.filter((c) => c.tagName === "CIRCLE").length;
    assert.ok(rectCount >= 100, `Expected grid rects in SVG, got ${rectCount}`);
    assert.ok(circleCount >= 5, `Expected destination + robot circles, got ${circleCount}`);
    assert.match(elements.get("explore-pose-label").textContent, /x=0\.63 y=0\.63/);
    assert.match(elements.get("explore-loc-label").textContent, /localized \(94%\)/);
    assert.match(elements.get("explore-camera-label").textContent, /unavailable/i);
    assert.equal(elements.get("explore-evidence-badge").className, "cap-mode cap-virtual");

    // 2. Map import validation (invalid rejected, valid imported)
    elements.get("explore-map-json").value = JSON.stringify({ schema_version: "bad", map_id: "x" });
    await elements.get("explore-import-map-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-note").textContent, /validation failed/i);

    const customMap = {
      schema_version: "pato.map.v1",
      map_id: "pwa_lab",
      title: "PWA Lab",
      synthetic: true,
      resolution_m: 0.25,
      rows: ["######", "#....#", "#....#", "######"],
      destinations: [
        { dest_id: "home", name: "Home", kind: "home", x: 0.375, y: 0.375 },
        { dest_id: "desk", name: "Desk", kind: "room", x: 1.125, y: 0.625 },
      ],
    };
    elements.get("explore-map-json").value = JSON.stringify(customMap);
    await elements.get("explore-import-map-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-note").textContent, /Imported map 'pwa_lab'/);

    // 3. Add and delete named destination on synthetic_apartment
    elements.get("explore-new-dest-name").value = "Temp Spot";
    elements.get("explore-new-dest-x").value = "1.375";
    elements.get("explore-new-dest-y").value = "0.625";
    await elements.get("explore-add-dest-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-note").textContent, /Saved destination/);

    elements.get("explore-dest-select").value = "temp_spot";
    await elements.get("explore-del-dest-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-note").textContent, /Deleted destination 'temp_spot'/);

    // 4. Reposition -> lost -> nav refused -> 2-stop relocalize
    await elements.get("explore-reposition-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-loc-label").textContent, /lost \(0%\)/);

    elements.get("explore-dest-select").value = "play_corner";
    await elements.get("explore-goto-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("explore-route-label").textContent, "localization_lost");

    await elements.get("explore-reloc-btn").dispatch("click");
    await flush();
    assert.match(elements.get("explore-note").textContent, /Relocalized/);

    // 5. Navigate with mid-route obstacle replan and verified arrival
    elements.get("explore-dest-select").value = "play_corner";
    await elements.get("explore-goto-btn").dispatch("click");
    await waitFor(() => elements.get("explore-route-label").textContent.includes("navigating"), 2000, "nav start");
    await elements.get("explore-obs-btn").dispatch("click");
    await waitFor(async () => {
      const st = await api.request("GET", "/api/explorer/state");
      return !st.active_nav_mission_id && Boolean(st.last_arrival?.arrival_verified);
    }, 5000, "nav arrival");
    await explore.refresh();
    assert.match(elements.get("explore-route-label").textContent, /arrived: play_corner/);
    const polyCount = svg.children.filter((c) => c.tagName === "POLYLINE").length;
    assert.equal(polyCount, 0); // cleared after arrival

    // 6. Verify polyline renders during active navigation + manual teleop override
    elements.get("explore-dest-select").value = "living_room";
    await elements.get("explore-goto-btn").dispatch("click");
    await flush(90);
    await explore.refresh();
    assert.ok(svg.children.filter((c) => c.tagName === "POLYLINE").length >= 1, "Expected active route polyline");
    await elements.get("teleop-fwd-btn").dispatch("click");
    await flush(80);
    assert.match(elements.get("explore-note").textContent, /override|Moved|blocked/i);

    // 7. Cancel/stop event handling
    explore.onEvent({ type: "explorer.localization.lost" });
    assert.equal(elements.get("explore-route-label").textContent, "localization_lost");
    explore.onEvent({ type: "companion.mission.interrupted", payload: { reason: "battery_critical" } });
    assert.equal(elements.get("explore-route-label").textContent, "battery_critical");
    await elements.get("explore-reloc-btn").dispatch("click");
    await flush();

    // 8. Companion: telemetry labels, honest unavailable docking card
    await companion.refresh();
    assert.match(elements.get("comp-battery-label").textContent, /80%/);
    assert.match(elements.get("comp-fresh-label").textContent, /fresh/);
    assert.equal(elements.get("comp-power-label").textContent, "normal");
    assert.match(elements.get("comp-docking-note").textContent, /never claims docking or charging/i);

    // Low battery rejects feasibility check for selected destination
    elements.get("comp-sim-pct").value = "20";
    await elements.get("comp-apply-pct-btn").dispatch("click");
    await flush();
    elements.get("explore-dest-select").value = "play_corner";
    await elements.get("comp-check-feas-btn").dispatch("click");
    await flush();
    assert.match(elements.get("comp-feas-label").textContent, /rejected: battery_low/);

    // Critical + stale + depleted + disconnect buttons
    await elements.get("comp-sim-crit-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("comp-power-label").textContent, "critical");

    await elements.get("comp-sim-stale-btn").dispatch("click");
    await flush();
    assert.match(elements.get("comp-fresh-label").textContent, /stale/);

    await elements.get("comp-sim-depleted-btn").dispatch("click");
    await flush();
    assert.match(elements.get("comp-feas-label").textContent, /6\.5 V/);

    await elements.get("comp-sim-disconnect-btn").dispatch("click");
    await flush();
    assert.match(elements.get("comp-feas-label").textContent, /disconnect/);

    // Reset to 80%, move to play_corner, drop to 20%, verify return-home arrival (no charging)
    await elements.get("comp-sim-full-btn").dispatch("click");
    await api.request("POST", "/api/explorer/sim/event", { event: "clear_obstacles" });
    await api.request("POST", "/api/explorer/relocalize", { x: 3.125, y: 1.125, yaw: 0.0, stops: 2 });
    elements.get("comp-sim-pct").value = "20";
    await elements.get("comp-apply-pct-btn").dispatch("click");
    await elements.get("comp-return-home-btn").dispatch("click");
    await flush(120);
    await waitFor(async () => {
      const st = await api.request("GET", "/api/explorer/state");
      return !st.active_nav_mission_id && st.last_arrival?.destination_id === "home";
    }, 5000, "return home arrival");
    companion.onEvent({ type: "companion.return_home.arrived" });
    assert.match(elements.get("comp-feas-label").textContent, /charging unsupported/);

    // Unreachable home bounded retries -> recovery required with retry count -> manual recovery
    await api.request("POST", "/api/explorer/relocalize", { x: 3.125, y: 1.125, yaw: 0.0, stops: 2 });
    for (const [col, row] of [[12,4],[13,4],[14,4],[12,8],[13,8],[14,8],[11,1],[11,2],[11,3],[11,4],[11,5],[11,6],[11,7]]) {
      await api.request("POST", "/api/explorer/sim/event", { event: "obstacle", col, row });
    }
    await elements.get("comp-return-home-btn").dispatch("click");
    await waitFor(async () => {
      const st = await api.request("GET", "/api/companion/status");
      return Boolean(st.recovery_state?.required);
    }, 5000, "recovery required");
    await companion.refresh();
    assert.match(elements.get("comp-recovery-label").textContent, /required \(unreachable_home, 2\/2 retries\)/);

    await elements.get("comp-recover-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("comp-recovery-label").textContent, "ready");
    assert.match(elements.get("comp-feas-label").textContent, /recovered/);

    console.log(JSON.stringify({ ok: true, evidence_class: "virtual", explore_ok: true, companion_ok: true }));
  } finally {
    srv.stop();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
