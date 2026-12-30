/* Interactive panel controllers for Performer, Storyteller, Conversation, and Playground. */

export function initPerformerPanel({ api, speech }) {
  const selectEl = document.getElementById("perf-script-select");
  const playBtn = document.getElementById("perf-play-btn");
  const pauseBtn = document.getElementById("perf-pause-btn");
  const resumeBtn = document.getElementById("perf-resume-btn");
  const replayBtn = document.getElementById("perf-replay-btn");
  const previewBtn = document.getElementById("perf-preview-btn");
  const statusEl = document.getElementById("perf-status");
  const previewBox = document.getElementById("perf-preview-box");
  if (!selectEl) return { refresh: () => {}, onEvent: () => {} };

  let activeMissionId = null;

  async function refresh() {
    try {
      const data = await api.request("GET", "/api/performer/scripts");
      const current = selectEl.value;
      selectEl.innerHTML = "";
      (data.scripts || []).forEach((s) => {
        const opt = document.createElement("option");
        opt.value = s.script_id;
        opt.textContent = `${s.title} (${s.step_count} steps)`;
        selectEl.appendChild(opt);
      });
      if (current) selectEl.value = current;
    } catch (_err) {
      statusEl.textContent = "offline / auth needed";
    }
  }

  playBtn.addEventListener("click", async () => {
    speech.unlock();
    const sid = selectEl.value;
    if (!sid) return;
    try {
      const res = await api.request("POST", "/api/performer/play", { script_id: sid });
      activeMissionId = res.mission.mission_id;
      statusEl.textContent = `running (${activeMissionId})`;
    } catch (err) {
      statusEl.textContent = err.message;
    }
  });

  pauseBtn.addEventListener("click", async () => {
    if (!activeMissionId) return;
    try {
      await api.request("POST", `/api/performer/missions/${activeMissionId}/pause`);
      speech.stop();
      statusEl.textContent = "paused";
    } catch (err) {
      statusEl.textContent = err.message;
    }
  });

  resumeBtn.addEventListener("click", async () => {
    if (!activeMissionId) return;
    try {
      await api.request("POST", `/api/performer/missions/${activeMissionId}/resume`);
      statusEl.textContent = "running";
    } catch (err) {
      statusEl.textContent = err.message;
    }
  });

  replayBtn.addEventListener("click", async () => {
    speech.unlock();
    try {
      const res = await api.request("POST", "/api/performer/replay", { script_id: selectEl.value || undefined });
      activeMissionId = res.mission.mission_id;
      statusEl.textContent = `replaying (${activeMissionId})`;
    } catch (err) {
      statusEl.textContent = err.message;
    }
  });

  previewBtn.addEventListener("click", async () => {
    const sid = selectEl.value;
    if (!sid) return;
    try {
      const doc = await api.request("GET", `/api/performer/scripts/${encodeURIComponent(sid)}`);
      const prev = await api.request("POST", "/api/performer/preview", { script: doc.script });
      previewBox.hidden = false;
      previewBox.textContent =
        `Valid: ${prev.valid} | Est. ${(prev.estimated_duration_ms / 1000).toFixed(1)}s | Mode: ${prev.mode}\n` +
        (prev.warnings.length ? `Warnings:\n- ${prev.warnings.join("\n- ")}\n` : "Warnings: none\n") +
        prev.script.steps.map((st) => `${st.index + 1}. ${st.type}${st.skipped ? " [SKIPPED]" : ""}: ${st.text || st.gesture || st.sound || st.media || ""}`).join("\n");
    } catch (err) {
      previewBox.hidden = false;
      previewBox.textContent = `Preview failed: ${err.message}`;
    }
  });

  function onEvent(ev) {
    if (ev.type === "system.stopped" || ev.type === "mission.stopped" || ev.type === "mission.cancelled") {
      if (!activeMissionId || ev.mission_id === activeMissionId || ev.type === "system.stopped") {
        statusEl.textContent = "stopped";
        activeMissionId = null;
      }
      return;
    }
    if (ev.mission_id && ev.mission_id === activeMissionId) {
      if (ev.type === "mission.completed") {
        statusEl.textContent = "completed";
        activeMissionId = null;
      } else if (ev.type === "mission.paused") {
        statusEl.textContent = "paused";
      } else if (ev.type === "mission.resumed") {
        statusEl.textContent = "running";
      } else if (ev.type === "mission.progress" && ev.payload?.step) {
        statusEl.textContent = `running (${ev.payload.step})`;
      }
    }
  }

  return { refresh, onEvent };
}
