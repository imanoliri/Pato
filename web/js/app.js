/* Main Virtual Pato PWA controller. Zero external dependencies, clean iframe embed mode. */

import { PatoAPI } from "./api.js";
import { VirtualDuck } from "./duck.js";
import { SpeechController } from "./speech.js";
import { initPerformerPanel, initPlayPanel, initStoryPanel, initTalkPanel } from "./panels.js";
import { initCompanionPanel, initExplorePanel } from "./explorer_companion.js";

const params = new URLSearchParams(window.location.search);
const isEmbed = params.get("embed") === "1";
if (isEmbed) {
  document.body.classList.add("embed-mode");
}

const els = {
  targetBadge: document.getElementById("target-badge"),
  connPill: document.getElementById("conn-pill"),
  offlineBanner: document.getElementById("offline-banner"),
  audioBanner: document.getElementById("audio-banner"),
  enableAudioBtn: document.getElementById("enable-audio-btn"),
  stopBtn: document.getElementById("stop-btn"),
  duckStage: document.getElementById("duck-stage"),
  gestureLabel: document.getElementById("gesture-label"),
  expressionLabel: document.getElementById("expression-label"),
  epochLabel: document.getElementById("epoch-label"),
  speechBubble: document.getElementById("speech-bubble"),
  helloBtn: document.getElementById("hello-btn"),
  testQuackBtn: document.getElementById("test-quack-btn"),
  helloText: document.getElementById("hello-text"),
  missionStatus: document.getElementById("mission-status"),
  diagEvidence: document.getElementById("diag-evidence"),
  diagAudio: document.getElementById("diag-audio"),
  capsList: document.getElementById("caps-list"),
  eventLog: document.getElementById("event-log"),
  tokenForm: document.getElementById("token-form"),
  tokenInput: document.getElementById("token-input"),
  simPhysicsCard: document.getElementById("sim-physics-card"),
  simCameraImg: document.getElementById("sim-camera-img"),
  simModeChip: document.getElementById("sim-mode-chip"),
  simPolicyChip: document.getElementById("sim-policy-chip"),
  simOdomChip: document.getElementById("sim-odom-chip"),
  simHzChip: document.getElementById("sim-hz-chip"),
  simViewSelect: document.getElementById("sim-view-select"),
  simLiveToggleBtn: document.getElementById("sim-live-toggle-btn"),
  simRefreshBtn: document.getElementById("sim-refresh-btn"),
  simActionStatus: document.getElementById("sim-action-status"),
  simWalkFwdBtn: document.getElementById("sim-walk-fwd-btn"),
  simTurnLeftBtn: document.getElementById("sim-turn-left-btn"),
  simTurnRightBtn: document.getElementById("sim-turn-right-btn"),
  simSitBtn: document.getElementById("sim-sit-btn"),
  simStandBtn: document.getElementById("sim-stand-btn"),
  simGetupBtn: document.getElementById("sim-getup-btn"),
  simKickBtn: document.getElementById("sim-kick-btn"),
};

let simAvailable = false;
let simLiveEnabled = true;
let simSidecarState = "standby";
let simPollTimer = null;
let simFrameBusy = false;

const duck = new VirtualDuck(els.duckStage, els.gestureLabel, els.expressionLabel);
const speech = new SpeechController({
  onSpeakingChange: (active) => duck.setSpeaking(active),
  onAudioStateChange: (label) => {
    if (els.diagAudio) els.diagAudio.textContent = label;
  },
});

function notifyParent(type, payload = {}) {
  if (!isEmbed || window.parent === window) return;
  try {
    window.parent.postMessage({ type, ...payload }, "*");
  } catch (_err) {
    // ignore cross-origin failure
  }
}

function appendEvent(ev) {
  const li = document.createElement("li");
  const summary = ev.payload && ev.payload.step ? ` (${ev.payload.step})` : "";
  li.textContent = `#${ev.seq ?? 0} ${ev.type}${summary}`;
  els.eventLog.prepend(li);
  while (els.eventLog.children.length > 30) {
    els.eventLog.removeChild(els.eventLog.lastChild);
  }
}

function updateEpoch(epoch) {
  if (typeof epoch === "number") {
    els.epochLabel.textContent = `epoch: ${epoch}`;
  }
}

function setConnectionUI(state) {
  const offline = state === "offline" || !navigator.onLine;
  els.offlineBanner.hidden = !offline;
  if (state === "connected" && navigator.onLine) {
    els.connPill.textContent = "Connected";
    els.connPill.className = "pill pill-connected";
  } else if (offline) {
    els.connPill.textContent = "Offline";
    els.connPill.className = "pill pill-offline";
  } else {
    els.connPill.textContent = "Connecting…";
    els.connPill.className = "pill pill-connecting";
  }
  notifyParent("pato:state", { connection: state, gesture: duck.gesture, target: "virtual" });
}

function handleServerEvent(ev) {
  appendEvent(ev);
  updateEpoch(ev.epoch);
  if (typeof performerPanel !== "undefined") performerPanel.onEvent(ev);
  if (typeof storyPanel !== "undefined") storyPanel.onEvent(ev);
  if (typeof talkPanel !== "undefined") talkPanel.onEvent(ev);
  if (typeof playPanel !== "undefined") playPanel.onEvent(ev);
  if (typeof explorePanel !== "undefined") explorePanel.onEvent(ev);
  if (typeof companionPanel !== "undefined") companionPanel.onEvent(ev);
  const payload = ev.payload || {};

  if (ev.type === "system.stopped" || ev.type === "mission.stopped" || ev.type === "mission.cancelled") {
    speech.stop();
    duck.stop();
    els.speechBubble.textContent = "Stopped.";
    els.missionStatus.textContent = "stopped";
    notifyParent("pato:state", { status: "stopped", epoch: ev.epoch });
    return;
  }

  if (ev.type === "mission.started") {
    els.missionStatus.textContent = `${payload.kind || "mission"}: running`;
    return;
  }

  if (ev.type === "mission.progress" && payload.action) {
    const act = payload.action;
    if (act.gesture || act.expression) {
      duck.apply(act.gesture || "wave", act.expression || "happy", act.duration_ms || 2400);
    }
    if (act.sound) {
      speech.playSound(act.sound);
    }
    if (act.text) {
      els.speechBubble.textContent = act.text;
      speech.speak(act.text, {
        pitch: act.voice?.pitch ?? 1.08,
        rate: act.voice?.rate ?? 1.0,
        durationMs: act.duration_ms || 2200,
      });
    }
    return;
  }

  if (ev.type === "mission.completed") {
    els.missionStatus.textContent = "completed";
    notifyParent("pato:state", { status: "completed", mission_id: ev.mission_id });
    return;
  }

  if (ev.type === "mission.failed" || ev.type === "mission.timed_out") {
    speech.stop();
    duck.apply("idle", "calm");
    els.missionStatus.textContent = ev.type.replace("mission.", "");
  }
}

const api = new PatoAPI({
  onEvent: handleServerEvent,
  onConnectionChange: setConnectionUI,
});

const performerPanel = initPerformerPanel({ api, speech });
const storyPanel = initStoryPanel({ api, speech, duck, speechBubble: els.speechBubble });
const talkPanel = initTalkPanel({ api, speech, duck });
const playPanel = initPlayPanel({ api, speech });
const explorePanel = initExplorePanel({ api, duck, speechBubble: els.speechBubble });
const companionPanel = initCompanionPanel({ api, duck });

function formatSimTelemetry(data) {
  if (!data) return;
  if (data.sidecar_state) simSidecarState = String(data.sidecar_state);
  if (els.simModeChip) els.simModeChip.textContent = `mode: ${data.robot_mode || data.mode || "—"}`;
  if (els.simPolicyChip) els.simPolicyChip.textContent = `policy: ${data.policy || "—"}`;
  if (els.simOdomChip && data.odometry) {
    const o = data.odometry;
    const x = typeof o.x_m === "number" ? o.x_m.toFixed(2) : "0.00";
    const y = typeof o.y_m === "number" ? o.y_m.toFixed(2) : "0.00";
    const yaw = typeof o.yaw_rad === "number" ? o.yaw_rad.toFixed(2) : "0.00";
    els.simOdomChip.textContent = `odom: (${x}, ${y}) yaw=${yaw}`;
  }
  if (els.simHzChip) els.simHzChip.textContent = `loop: ${data.loop_hz ?? "—"} Hz`;
}

function snapSimFrame() {
  if (!simAvailable || !els.simCameraImg || !api.token || !navigator.onLine || simFrameBusy) return;
  const view = els.simViewSelect ? els.simViewSelect.value : "follow";
  simFrameBusy = true;
  const nextUrl = api.cameraFrameUrl(view, 320, 240);
  const done = () => { simFrameBusy = false; };
  els.simCameraImg.onload = () => {
    els.simCameraImg.hidden = false;
    done();
  };
  els.simCameraImg.onerror = done;
  els.simCameraImg.src = nextUrl;
}

async function refreshSimState(peek = true) {
  if (!simAvailable || !api.token || !navigator.onLine) return;
  try {
    const data = await api.getRobotState(peek);
    formatSimTelemetry(data);
    if (data.sidecar_state === "standby" && els.simActionStatus) {
      els.simActionStatus.textContent = "standby (memory-saving) — tap Snap Frame or Walk to wake MuJoCo";
    } else if (data.fallen && els.simActionStatus) {
      els.simActionStatus.textContent = "fallen (limp) — tap Get Up";
    }
  } catch (_err) {
    // Keep UI calm on transient offline polls.
  }
}

function syncSimLoop() {
  if (simPollTimer) {
    clearInterval(simPollTimer);
    simPollTimer = null;
  }
  if (!simAvailable || !simLiveEnabled || document.hidden) return;
  refreshSimState(true);
  if (simSidecarState !== "running") return;
  snapSimFrame();
  simPollTimer = setInterval(() => {
    if (!simAvailable || !simLiveEnabled || document.hidden || !navigator.onLine || simSidecarState !== "running") return;
    snapSimFrame();
    refreshSimState(true);
  }, 600);
}

async function runSimAction(label, fn) {
  if (!simAvailable) return;
  if (els.simActionStatus) els.simActionStatus.textContent = `${label}…`;
  try {
    const res = await fn();
    formatSimTelemetry(res);
    if (typeof res.delta_distance_m === "number") {
      els.simActionStatus.textContent = `${label}: moved ${res.delta_distance_m.toFixed(3)} m, yaw ${Number(res.delta_yaw_rad || 0).toFixed(2)} rad (${res.robot_mode || "ok"})`;
    } else {
      els.simActionStatus.textContent = `${label}: ${res.robot_mode || res.note || "done"}`;
    }
    snapSimFrame();
  } catch (err) {
    if (els.simActionStatus) els.simActionStatus.textContent = err.message || `${label} failed`;
  }
}

async function refreshCapabilities() {
  try {
    const caps = await api.getCapabilities();
    const target = caps.target || "virtual";
    const capMap = caps.capabilities || {};
    const hasPhysics = Boolean(
      (capMap.locomotion && capMap.locomotion.supported && capMap.locomotion.mode === "simulated")
      || (capMap.camera && capMap.camera.supported)
    );
    simAvailable = hasPhysics;
    if (els.simPhysicsCard) els.simPhysicsCard.hidden = !hasPhysics;
    if (hasPhysics) {
      els.targetBadge.textContent = "Target: MuJoCo Physics (Simulated)";
      els.targetBadge.className = "pill pill-sim";
    } else {
      els.targetBadge.textContent = `Target: ${target.charAt(0).toUpperCase()}${target.slice(1)}`;
      els.targetBadge.className = "pill pill-virtual";
    }
    const evClass = caps.evidence_class || target;
    els.diagEvidence.textContent =
      evClass === "physical"
        ? "physical (hardware)"
        : `${evClass} (physical hardware not verified)`;
    updateEpoch(caps.stop_epoch);
    els.capsList.innerHTML = "";
    Object.entries(capMap).forEach(([name, info]) => {
      const row = document.createElement("div");
      row.className = "cap-item";
      const left = document.createElement("span");
      left.textContent = name.replace(/_/g, " ");
      const badge = document.createElement("span");
      badge.className = `cap-mode ${info.supported ? (info.mode === "simulated" ? "cap-sim" : "cap-virtual") : "cap-unavailable"}`;
      badge.textContent = info.supported ? info.mode : "unavailable";
      badge.title = info.note || "";
      row.append(left, badge);
      els.capsList.appendChild(row);
    });
    if (hasPhysics && api.token) syncSimLoop();
  } catch (_err) {
    els.diagEvidence.textContent = "offline / unreachable";
  }
}

async function triggerStop() {
  // Always halt local audio and animation immediately, even when offline.
  speech.stop();
  duck.stop();
  els.speechBubble.textContent = "Stopped.";
  els.missionStatus.textContent = "stopped";
  try {
    await api.stop("pwa_manual_stop");
  } catch (err) {
    appendEvent({ seq: 0, type: "local.stop", payload: { step: err.message } });
  }
}

// Tabs
document.querySelectorAll(".tab").forEach((btn) => {
  btn.addEventListener("click", () => {
    const tab = btn.dataset.tab;
    document.querySelectorAll(".tab").forEach((b) => {
      const active = b.dataset.tab === tab;
      b.classList.toggle("active", active);
      b.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".panel").forEach((panel) => {
      const active = panel.id === `panel-${tab}`;
      panel.hidden = !active;
      panel.classList.toggle("active", active);
    });
  });
});

// Controls
els.enableAudioBtn.addEventListener("click", () => {
  speech.unlock();
  speech.playSound("chime");
  els.audioBanner.hidden = true;
});

els.stopBtn.addEventListener("click", () => {
  triggerStop();
});

if (els.simViewSelect) {
  els.simViewSelect.addEventListener("change", () => snapSimFrame());
}
if (els.simRefreshBtn) {
  els.simRefreshBtn.addEventListener("click", () => {
    simSidecarState = "running";
    snapSimFrame();
    refreshSimState(false);
  });
}
if (els.simLiveToggleBtn) {
  els.simLiveToggleBtn.addEventListener("click", () => {
    simLiveEnabled = !simLiveEnabled;
    els.simLiveToggleBtn.textContent = simLiveEnabled ? "Pause View" : "Resume View";
    syncSimLoop();
  });
}
if (els.simWalkFwdBtn) {
  els.simWalkFwdBtn.addEventListener("click", () => runSimAction("Walk forward", () => api.walkRobot({ vx: 0.2, vy: 0, vyaw: 0, duration_s: 1.5 })));
}
if (els.simTurnLeftBtn) {
  els.simTurnLeftBtn.addEventListener("click", () => runSimAction("Turn left", () => api.walkRobot({ vx: 0, vy: 0, vyaw: 0.7, duration_s: 1.5 })));
}
if (els.simTurnRightBtn) {
  els.simTurnRightBtn.addEventListener("click", () => runSimAction("Turn right", () => api.walkRobot({ vx: 0, vy: 0, vyaw: -0.7, duration_s: 1.5 })));
}
if (els.simSitBtn) {
  els.simSitBtn.addEventListener("click", () => runSimAction("Sit", () => api.robotBehavior("sit")));
}
if (els.simStandBtn) {
  els.simStandBtn.addEventListener("click", () => runSimAction("Stand", () => api.robotBehavior("stand")));
}
if (els.simGetupBtn) {
  els.simGetupBtn.addEventListener("click", () => runSimAction("Get up", () => api.robotBehavior("getup")));
}
if (els.simKickBtn) {
  els.simKickBtn.addEventListener("click", () => runSimAction("Kick", () => api.robotBehavior("kick_right")));
}
document.addEventListener("visibilitychange", () => syncSimLoop());

els.testQuackBtn.addEventListener("click", () => {
  speech.unlock();
  els.audioBanner.hidden = true;
  speech.playSound("quack");
  duck.apply("happy_hop", "excited", 900);
  els.speechBubble.textContent = "Quack!";
});

els.helloBtn.addEventListener("click", async () => {
  speech.unlock();
  els.audioBanner.hidden = true;
  const text = (els.helloText.value || "").trim() || "Quack! Hello, I am Pato. Ready to play!";
  try {
    const res = await api.sendHello({ text, gesture: "wave", expression: "happy", duration_ms: 2200 });
    els.missionStatus.textContent = `running (${res.mission.mission_id})`;
  } catch (err) {
    els.speechBubble.textContent = err.message;
    els.missionStatus.textContent = err.status === 409 ? "busy" : "error";
  }
});

els.tokenForm.addEventListener("submit", (e) => {
  e.preventDefault();
  const tok = els.tokenInput.value.trim();
  if (tok) {
    api.setToken(tok);
    els.tokenInput.value = "";
    api.connectEvents();
    refreshCapabilities();
  }
});

window.addEventListener("online", () => {
  setConnectionUI("connecting");
  api.connectEvents();
  refreshCapabilities();
});

window.addEventListener("offline", () => {
  setConnectionUI("offline");
});

window.addEventListener("message", (evt) => {
  const data = evt.data;
  if (!data || typeof data !== "object") return;
  if (data.type === "pato:auth" && typeof data.token === "string") {
    api.setToken(data.token);
    api.connectEvents();
    refreshCapabilities();
  } else if (data.type === "pato:stop") {
    triggerStop();
  }
});

// Service worker (app shell only; never queues commands)
if ("serviceWorker" in navigator) {
  window.addEventListener("load", () => {
    navigator.serviceWorker.register("/sw.js").catch(() => {});
  });
}

// Boot
(async function init() {
  els.diagAudio.textContent = speech.describeState();
  await refreshCapabilities();
  try {
    const boot = await api.bootstrap();
    if (boot.token) {
      api.connectEvents();
      performerPanel.refresh();
      storyPanel.refresh();
      playPanel.refresh();
      explorePanel.refresh();
      companionPanel.refresh();
      syncSimLoop();
    } else {
      setConnectionUI("offline");
      els.speechBubble.textContent = "Paste a client token in Diagnostics to connect.";
    }
  } catch (_err) {
    setConnectionUI("offline");
  }
  notifyParent("pato:ready", { target: "virtual", embed: isEmbed });
})();
