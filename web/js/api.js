/* Authenticated HTTP + SSE client. Never queues stale commands on disconnect. */

const TOKEN_STORAGE_KEY = "pato_client_token";

export class PatoAPI {
  constructor({ onEvent, onConnectionChange } = {}) {
    this.token = "";
    this.stopEpoch = null;
    this.onEvent = onEvent || (() => {});
    this.onConnectionChange = onConnectionChange || (() => {});
    this._es = null;
    this._reconnectTimer = null;
    this._retryMs = 1000;
    this._closed = false;
  }

  loadSavedToken() {
    try {
      return window.sessionStorage.getItem(TOKEN_STORAGE_KEY) || "";
    } catch (_err) {
      return "";
    }
  }

  setToken(token) {
    this.token = String(token || "").trim();
    try {
      if (this.token) {
        window.sessionStorage.setItem(TOKEN_STORAGE_KEY, this.token);
      } else {
        window.sessionStorage.removeItem(TOKEN_STORAGE_KEY);
      }
    } catch (_err) {
      // ignore storage errors
    }
  }

  async bootstrap() {
    const saved = this.loadSavedToken();
    if (saved) {
      this.token = saved;
      return { token: saved, source: "session" };
    }
    const res = await fetch("/api/ui/bootstrap", { cache: "no-store" });
    if (!res.ok) {
      return { token: "", source: "explicit_required" };
    }
    const data = await res.json();
    if (data.token) {
      this.setToken(data.token);
    }
    if (typeof data.stop_epoch === "number") {
      this.stopEpoch = data.stop_epoch;
    }
    return { token: this.token, source: "bootstrap", data };
  }

  async request(method, path, body = undefined) {
    if (!navigator.onLine) {
      throw new Error("Offline — command was not sent or queued.");
    }
    const headers = {};
    if (this.token) {
      headers.Authorization = `Bearer ${this.token}`;
    }
    const opts = { method, headers, cache: "no-store" };
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(path, opts);
    const data = await res.json().catch(() => ({}));
    if (typeof data.stop_epoch === "number") {
      this.stopEpoch = data.stop_epoch;
    } else if (data.mission && typeof data.mission.epoch === "number") {
      this.stopEpoch = data.mission.epoch;
    }
    if (!res.ok) {
      const err = new Error(data.message || data.error || `HTTP ${res.status}`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  getCapabilities() {
    return fetch("/api/capabilities", { cache: "no-store" }).then((r) => r.json());
  }

  getState() {
    return this.request("GET", "/api/state");
  }

  sendHello(payload = {}) {
    return this.request("POST", "/api/missions/hello", payload);
  }

  stop(reason = "pwa_manual_stop") {
    return this.request("POST", "/api/stop", { reason });
  }

  getRobotState(peek = false) {
    return this.request("GET", peek ? "/api/robot/state?peek=1" : "/api/robot/state");
  }

  walkRobot(payload = {}) {
    return this.request("POST", "/api/robot/walk", payload);
  }

  robotBehavior(action, params = {}) {
    return this.request("POST", "/api/robot/behavior", { action, ...params });
  }

  cameraFrameUrl(view = "follow", width = 320, height = 240) {
    const q = new URLSearchParams({
      view: String(view || "follow"),
      width: String(width),
      height: String(height),
      t: String(Date.now()),
    });
    if (this.token) q.set("token", this.token);
    return `/api/simulator/camera?${q.toString()}`;
  }

  connectEvents() {
    this._closed = false;
    if (this._es) {
      this._es.close();
      this._es = null;
    }
    if (!this.token || !navigator.onLine) {
      this.onConnectionChange("offline");
      return;
    }
    this.onConnectionChange("connecting");
    const url = `/api/events?token=${encodeURIComponent(this.token)}`;
    const es = new EventSource(url);
    this._es = es;

    const handle = (evt) => {
      try {
        const parsed = JSON.parse(evt.data);
        if (typeof parsed.epoch === "number") {
          this.stopEpoch = parsed.epoch;
        }
        this.onEvent(parsed);
      } catch (_err) {
        // ignore malformed event
      }
    };

    es.onopen = () => {
      this._retryMs = 1000;
      this.onConnectionChange("connected");
    };

    [
      "connection.ready",
      "system.ready",
      "system.stopped",
      "mission.started",
      "mission.progress",
      "mission.paused",
      "mission.resumed",
      "mission.completed",
      "mission.cancelled",
      "mission.stopped",
      "mission.failed",
      "mission.timed_out",
      "performer.step.skipped",
      "performer.warning",
      "story.chapter.started",
      "story.awaiting_choice",
      "story.awaiting_page_turn",
      "story.choice.timeout",
      "story.clue.repeated",
      "story.paused",
      "story.resumed",
      "story.stopped",
      "story.finished",
      "conversation.session.started",
      "conversation.mic.state",
      "conversation.utterance",
      "conversation.reply",
      "conversation.interrupted",
      "conversation.feedback_ignored",
      "conversation.disconnected",
      "conversation.provider_unavailable",
      "conversation.session.closed",
      "playground.started",
      "playground.clue.repeated",
      "playground.hint",
      "playground.round.started",
      "playground.paused",
      "playground.resumed",
      "playground.finished",
      "playground.abandoned",
      "playground.stopped",
      "playground.voice.state",
      "playground.voice.ignored",
      "playground.voice.provider_unavailable",
      "explorer.map.saved",
      "explorer.destination.updated",
      "explorer.route.planned",
      "explorer.route.replanned",
      "explorer.obstacle.detected",
      "explorer.obstacle.updated",
      "explorer.pose.updated",
      "explorer.relocalized",
      "explorer.localization.lost",
      "explorer.safety.interrupted",
      "explorer.teleop.watchdog_stop",
      "explorer.arrived",
      "companion.telemetry.updated",
      "companion.telemetry.stale",
      "companion.battery.low",
      "companion.battery.critical",
      "companion.mission.rejected",
      "companion.mission.interrupted",
      "companion.return_home.started",
      "companion.return_home.retry",
      "companion.return_home.arrived",
      "companion.return_home.failed",
      "companion.recovery.required",
      "companion.recovered",
    ].forEach((type) => es.addEventListener(type, handle));

    es.onerror = () => {
      es.close();
      this._es = null;
      if (this._closed) return;
      this.onConnectionChange(navigator.onLine ? "connecting" : "offline");
      clearTimeout(this._reconnectTimer);
      this._reconnectTimer = setTimeout(() => {
        this._retryMs = Math.min(this._retryMs * 1.8, 12000);
        this.connectEvents();
      }, this._retryMs);
    };
  }

  disconnect() {
    this._closed = true;
    clearTimeout(this._reconnectTimer);
    if (this._es) {
      this._es.close();
      this._es = null;
    }
  }
}
