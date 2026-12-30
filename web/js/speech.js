/* Browser speech synthesis & Web Audio cue synthesizer (zero external media files). */

export class SpeechController {
  constructor({ onSpeakingChange, onAudioStateChange } = {}) {
    this.onSpeakingChange = onSpeakingChange || (() => {});
    this.onAudioStateChange = onAudioStateChange || (() => {});
    this.audioCtx = null;
    this.unlocked = false;
    this._activeTimer = null;
    this._activeNodes = new Set();
  }

  unlock() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (AudioCtx && !this.audioCtx) {
        this.audioCtx = new AudioCtx();
      }
      if (this.audioCtx && this.audioCtx.state === "suspended") {
        this.audioCtx.resume().catch(() => {});
      }
      this.unlocked = true;
      this.onAudioStateChange(this.describeState());
    } catch (_err) {
      this.unlocked = false;
      this.onAudioStateChange("unavailable");
    }
    return this.unlocked;
  }

  describeState() {
    const hasSpeech = typeof window.speechSynthesis !== "undefined";
    if (!this.unlocked) return hasSpeech ? "locked (awaiting tap)" : "muted (no SpeechSynthesis)";
    return hasSpeech ? "ready (SpeechSynthesis + Web Audio)" : "Web Audio only";
  }

  playSound(kind = "quack") {
    if (!this.unlocked || !this.audioCtx) return false;
    try {
      const ctx = this.audioCtx;
      const now = ctx.currentTime;
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.connect(gain);
      gain.connect(ctx.destination);
      this._activeNodes.add(osc);
      osc.onended = () => this._activeNodes.delete(osc);

      if (kind === "quack") {
        osc.type = "sawtooth";
        osc.frequency.setValueAtTime(520, now);
        osc.frequency.exponentialRampToValueAtTime(260, now + 0.14);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.linearRampToValueAtTime(0.11, now + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.19);
        osc.start(now);
        osc.stop(now + 0.2);
      } else if (kind === "sparkle" || kind === "chime") {
        osc.type = "sine";
        osc.frequency.setValueAtTime(660, now);
        osc.frequency.setValueAtTime(880, now + 0.08);
        osc.frequency.setValueAtTime(1180, now + 0.16);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.linearRampToValueAtTime(0.09, now + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.35);
        osc.start(now);
        osc.stop(now + 0.36);
      } else if (kind === "drumroll") {
        osc.type = "triangle";
        osc.frequency.setValueAtTime(140, now);
        osc.frequency.linearRampToValueAtTime(180, now + 0.25);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.linearRampToValueAtTime(0.1, now + 0.05);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.32);
        osc.start(now);
        osc.stop(now + 0.34);
      } else {
        osc.type = "sine";
        osc.frequency.setValueAtTime(523.25, now);
        gain.gain.setValueAtTime(0.001, now);
        gain.gain.linearRampToValueAtTime(0.08, now + 0.02);
        gain.gain.exponentialRampToValueAtTime(0.001, now + 0.28);
        osc.start(now);
        osc.stop(now + 0.3);
      }
      return true;
    } catch (_err) {
      return false;
    }
  }

  speak(text, { pitch = 1.08, rate = 1.0, lang = "en-US", durationMs = 2000 } = {}) {
    this.stop();
    const clean = String(text || "").trim();
    if (!clean) return Promise.resolve();

    const fallbackMs = Math.max(600, Math.min(durationMs, 15000));
    if (typeof window.speechSynthesis === "undefined" || !this.unlocked) {
      this.onSpeakingChange(true);
      return new Promise((resolve) => {
        this._activeTimer = setTimeout(() => {
          this._activeTimer = null;
          this.onSpeakingChange(false);
          resolve();
        }, fallbackMs);
      });
    }

    return new Promise((resolve) => {
      let settled = false;
      const done = () => {
        if (settled) return;
        settled = true;
        if (this._activeTimer) {
          clearTimeout(this._activeTimer);
          this._activeTimer = null;
        }
        this.onSpeakingChange(false);
        resolve();
      };

      const utter = new SpeechSynthesisUtterance(clean);
      utter.pitch = Math.max(0.5, Math.min(2.0, Number(pitch) || 1.08));
      utter.rate = Math.max(0.5, Math.min(2.0, Number(rate) || 1.0));
      utter.lang = lang;
      utter.onstart = () => this.onSpeakingChange(true);
      utter.onend = done;
      utter.onerror = done;

      this.onSpeakingChange(true);
      this._activeTimer = setTimeout(done, Math.max(fallbackMs + 1500, 3500));
      try {
        window.speechSynthesis.speak(utter);
      } catch (_err) {
        done();
      }
    });
  }

  stop() {
    if (this._activeTimer) {
      clearTimeout(this._activeTimer);
      this._activeTimer = null;
    }
    for (const node of this._activeNodes) {
      try {
        node.stop();
      } catch (_err) {
        // already stopped
      }
    }
    this._activeNodes.clear();
    if (typeof window.speechSynthesis !== "undefined") {
      try {
        window.speechSynthesis.cancel();
      } catch (_err) {
        // ignore
      }
    }
    this.onSpeakingChange(false);
  }
}
