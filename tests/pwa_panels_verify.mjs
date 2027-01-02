// Live PWA Talk & Play panel verification against an ephemeral standalone PatoHTTPServer.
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
    innerHTML: "",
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
    setAttribute() {},
  };
  return el;
}

function setupMockDOM() {
  const elements = new Map();
  const ids = [
    ["talk-provider-select", "select"],
    ["talk-error-policy", "select"],
    ["talk-mic-btn", "button"],
    ["talk-mute-btn", "button"],
    ["talk-close-btn", "button"],
    ["talk-listening-badge", "span"],
    ["talk-latency-label", "strong"],
    ["talk-form", "form"],
    ["talk-text-input", "input"],
    ["talk-status-note", "p"],
    ["play-activity-select", "select"],
    ["play-start-btn", "button"],
    ["play-repeat-btn", "button"],
    ["play-hint-btn", "button"],
    ["play-done-btn", "button"],
    ["play-pause-btn", "button"],
    ["play-resume-btn", "button"],
    ["play-voice-btn", "button"],
    ["play-voice-note", "p"],
    ["play-abandon-btn", "button"],
    ["play-round-label", "span"],
    ["play-state-label", "strong"],
    ["play-clue-box", "div"],
    ["play-clue-text", "span"],
    ["play-offline-action", "p"],
    ["play-hint-box", "div"],
    ["play-hint-text", "p"],
  ];
  for (const [id, tag] of ids) {
    const el = makeElement(id, tag);
    elements.set(id, el);
  }
  elements.get("talk-provider-select").value = "deterministic_local";
  elements.get("talk-error-policy").value = "quiet_exit";

  const winListeners = new Map();
  const store = new Map();
  let lastRecognition = null;

  class MockSpeechRecognition {
    constructor() {
      this.lang = "en-US";
      this.interimResults = false;
      this.stopped = false;
      this.onresult = null;
      this.onerror = null;
      this.onend = null;
      lastRecognition = this;
    }
    start() {
      if (globalThis.__mockRecDeny) {
        globalThis.__mockRecDeny = false;
        if (this.onerror) this.onerror({ error: "not-allowed" });
      }
    }
    stop() {
      this.stopped = true;
      if (this.onend) this.onend();
    }
  }

  globalThis.document = {
    getElementById: (id) => elements.get(id) || null,
    createElement: (tag) => makeElement(`gen-${tag}`, tag),
  };
  globalThis.window = {
    location: { search: "" },
    sessionStorage: {
      getItem: (k) => store.get(k) || null,
      setItem: (k, v) => store.set(k, v),
      removeItem: (k) => store.delete(k),
    },
    SpeechRecognition: MockSpeechRecognition,
    addEventListener(type, fn) {
      if (!winListeners.has(type)) winListeners.set(type, []);
      winListeners.get(type).push(fn);
    },
    dispatch(type) {
      for (const fn of winListeners.get(type) || []) fn();
    },
  };
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { onLine: true },
  });

  return { elements, getLastRec: () => lastRecognition };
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
    "tok = app.auth.create_token('pwa-verify', ['conversation','playground','story','perform','stop'])['token']",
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
      } catch (err) {
        reject(new Error(`Failed to parse server line: ${line} stderr=${stderr}`));
      }
    });
    proc.once("exit", (code) => {
      reject(new Error(`Server exited early (${code}): ${stderr}`));
    });
  });
}

async function flush() {
  await new Promise((r) => setTimeout(r, 40));
}

async function main() {
  const { elements, getLastRec } = setupMockDOM();
  const srv = await startPythonServer();
  const base = `http://127.0.0.1:${srv.port}`;

  // Rewrite relative URLs in fetch to point at the ephemeral local server
  const origFetch = globalThis.fetch;
  globalThis.fetch = (input, init) => {
    const url = typeof input === "string" && input.startsWith("/") ? `${base}${input}` : input;
    return origFetch(url, init);
  };

  try {
    const { PatoAPI } = await import("../web/js/api.js");
    const { initTalkPanel, initPlayPanel } = await import("../web/js/panels.js");

    const api = new PatoAPI();
    api.setToken(srv.token);
    const speech = { unlock() {}, stop() {} };
    const duck = { lastGesture: "idle", apply(g) { this.lastGesture = g; }, stop() { this.lastGesture = "stopped"; } };

    // --- Talk Panel verification ---
    const talkPanel = initTalkPanel({ api, speech, duck });
    const badge = elements.get("talk-listening-badge");
    const latency = elements.get("talk-latency-label");
    const note = elements.get("talk-status-note");

    // 1. Permission denied resets badge back to Off
    globalThis.__mockRecDeny = true;
    await elements.get("talk-mic-btn").dispatch("click");
    await flush();
    assert.match(badge.textContent, /Off/i);
    assert.match(note.textContent, /denied/i);

    // 2. Explicit activation + send text turn updates latency
    await elements.get("talk-mic-btn").dispatch("click");
    await flush();
    assert.match(badge.textContent, /Listening/i);
    elements.get("talk-text-input").value = "hello dragon";
    await elements.get("talk-form").dispatch("submit");
    await flush();
    assert.match(latency.textContent, /latency: \d+ ms/);

    // 3. Mute disables listening
    await elements.get("talk-mute-btn").dispatch("click");
    await flush();
    assert.match(badge.textContent, /Muted/i);

    // 4. Close session resets state cleanly
    await elements.get("talk-close-btn").dispatch("click");
    await flush();
    assert.match(note.textContent, /Zero transcripts retained/i);
    assert.equal(latency.textContent, "latency: —");
    talkPanel.onEvent({ type: "system.stopped" });

    // Wait briefly for reply mission to clear lock
    await new Promise((r) => setTimeout(r, 1500));
    await api.stop("between_panels");

    // --- Play Panel verification ---
    const playPanel = initPlayPanel({ api, speech });
    await playPanel.refresh();
    const actSelect = elements.get("play-activity-select");
    assert.ok(actSelect.children.length >= 2, "Expected at least 2 built-in activities");

    // 1. Sunbeam Treasure Hunt flow
    actSelect.value = "sunbeam_treasure_hunt";
    await elements.get("play-start-btn").dispatch("click");
    await flush();
    const firstClue = elements.get("play-clue-text").textContent;
    assert.ok(firstClue.length > 5);

    // Repeat clue never rerolls
    await elements.get("play-repeat-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-clue-text").textContent, firstClue);

    // Hint reveals hint without advancing round
    await elements.get("play-hint-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-hint-box").hidden, false);
    assert.match(elements.get("play-round-label").textContent, /\(1\/2\)/);

    // Advance twice to finish
    await elements.get("play-done-btn").dispatch("click");
    await flush();
    assert.match(elements.get("play-round-label").textContent, /\(2\/2\)/);
    await elements.get("play-done-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-state-label").textContent, "finished");

    // 2. Cloud Spotter Discovery + optional voice cues + pause/resume/abandon
    await api.stop("reset_play");
    actSelect.value = "cloud_spotter_lab";
    await elements.get("play-start-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-voice-btn").textContent, "Voice Cue: Off");

    await elements.get("play-voice-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-voice-btn").textContent, "Voice Cue: On");
    const rec = getLastRec();
    assert.ok(rec && rec.onresult, "Expected mock SpeechRecognition for voice cues");

    // Unrecognized voice cue triggers zero surprise actions
    await rec.onresult({ results: [[{ transcript: "purple telescope banana" }]] });
    await flush();
    assert.match(elements.get("play-round-label").textContent, /\(1\/2\)/);
    assert.match(elements.get("play-voice-note").textContent, /no surprise action/i);

    // Recognized voice cue ("hint") shows hint without advancing
    await rec.onresult({ results: [[{ transcript: "hint please" }]] });
    await flush();
    assert.equal(elements.get("play-hint-box").hidden, false);
    assert.match(elements.get("play-round-label").textContent, /\(1\/2\)/);

    // Pause, resume, quiet finish
    await elements.get("play-pause-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-state-label").textContent, "paused");
    await elements.get("play-resume-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-state-label").textContent, "awaiting_action");
    await elements.get("play-abandon-btn").dispatch("click");
    await flush();
    assert.equal(elements.get("play-state-label").textContent, "abandoned");

    console.log(JSON.stringify({ ok: true, evidence_class: "virtual", talk_ok: true, play_ok: true, activities_verified: 2 }));
  } finally {
    srv.stop();
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
