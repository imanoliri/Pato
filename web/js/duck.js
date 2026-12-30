/* Virtual Duck SVG renderer and gesture/expression state machine. */

export const GESTURES = [
  "idle",
  "wave",
  "nod",
  "flap",
  "bow",
  "curious_tilt",
  "happy_hop",
  "sleepy",
  "celebrate",
  "listen",
  "stopped",
];

export const EXPRESSIONS = [
  "calm",
  "happy",
  "excited",
  "curious",
  "whisper",
  "surprised",
  "listening",
  "stopped",
];

const MOOD_OVERLAYS = {
  calm: "",
  happy: "😊",
  excited: "✨",
  curious: "❓",
  whisper: "🤫",
  surprised: "❗",
  listening: "👂",
  stopped: "⏹",
};

export class VirtualDuck {
  constructor(stageEl, gestureLabelEl, expressionLabelEl) {
    this.stageEl = stageEl;
    this.gestureLabelEl = gestureLabelEl;
    this.expressionLabelEl = expressionLabelEl;
    this.gesture = "idle";
    this.expression = "calm";
    this.speaking = false;
    this._resetTimer = null;
    this._render();
  }

  _render() {
    this.stageEl.innerHTML = `
      <svg class="duck-svg" viewBox="0 0 200 180" role="img" aria-label="Animated Virtual Pato">
        <ellipse cx="96" cy="158" rx="58" ry="10" fill="#dfd5be"/>
        <g class="duck-root">
          <!-- Feet -->
          <ellipse cx="78" cy="152" rx="14" ry="6" fill="#ea6c20"/>
          <ellipse cx="110" cy="152" rx="14" ry="6" fill="#ea6c20"/>
          <!-- Tail -->
          <path d="M52 118 Q36 106 46 128 Z" fill="#f2b705"/>
          <!-- Body -->
          <ellipse cx="94" cy="122" rx="46" ry="32" fill="#f7c638"/>
          <!-- Belly highlight -->
          <ellipse cx="102" cy="128" rx="28" ry="18" fill="#fde48a"/>
          <!-- Wing -->
          <ellipse class="duck-wing" cx="80" cy="124" rx="24" ry="14" fill="#e8aa22"/>
          <!-- Head group -->
          <g class="duck-head">
            <ellipse cx="96" cy="40" rx="8" ry="12" fill="#f7c638" transform="rotate(-12 96 40)"/>
            <ellipse cx="105" cy="42" rx="6" ry="10" fill="#f7c638" transform="rotate(14 105 42)"/>
            <circle cx="102" cy="76" r="31" fill="#fcd34d"/>
            <!-- Beak upper -->
            <path d="M120 74 Q156 76 154 84 Q138 89 120 85 Z" fill="#ea6c20"/>
            <!-- Beak lower -->
            <path class="duck-beak-lower" d="M121 85 Q148 86 146 92 Q132 95 121 89 Z" fill="#cf5715"/>
            <!-- Eye -->
            <circle cx="111" cy="70" r="6" fill="#1a202c"/>
            <circle cx="113" cy="68" r="2.2" fill="#ffffff"/>
            <!-- Eyelid for sleepy -->
            <path class="duck-eye-lid" d="M104 70 Q111 77 118 70" stroke="#9b7300" stroke-width="3" fill="none" stroke-linecap="round"/>
            <!-- Cheek -->
            <ellipse cx="103" cy="83" rx="8" ry="4.5" fill="#f49478" opacity="0.72"/>
          </g>
        </g>
        <text id="duck-mood-badge" x="156" y="42" font-size="22" text-anchor="middle"></text>
      </svg>
    `;
    this.moodBadgeEl = this.stageEl.querySelector("#duck-mood-badge");
    this.apply(this.gesture, this.expression);
  }

  apply(gesture = "idle", expression = "calm", durationMs = 0) {
    if (this._resetTimer) {
      clearTimeout(this._resetTimer);
      this._resetTimer = null;
    }
    this.gesture = GESTURES.includes(gesture) ? gesture : "idle";
    this.expression = EXPRESSIONS.includes(expression) ? expression : "calm";
    this.stageEl.dataset.gesture = this.gesture;
    this.stageEl.dataset.expression = this.expression;
    if (this.moodBadgeEl) {
      this.moodBadgeEl.textContent = MOOD_OVERLAYS[this.expression] || "";
    }
    if (this.gestureLabelEl) {
      this.gestureLabelEl.textContent = `gesture: ${this.gesture}`;
    }
    if (this.expressionLabelEl) {
      this.expressionLabelEl.textContent = `mood: ${this.expression}`;
    }
    if (durationMs > 0 && this.gesture !== "stopped" && this.gesture !== "idle") {
      this._resetTimer = setTimeout(() => {
        if (this.gesture !== "stopped") {
          this.apply("idle", "calm");
        }
      }, durationMs);
    }
  }

  setSpeaking(active) {
    this.speaking = Boolean(active);
    this.stageEl.classList.toggle("speaking", this.speaking);
  }

  stop() {
    this.setSpeaking(false);
    this.apply("stopped", "stopped");
  }
}
