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


const STORY_CACHE_KEY = "pato_local_stories_v1";

export function initStoryPanel({ api, speech, duck, speechBubble }) {
  const selectEl = document.getElementById("story-select");
  const startBtn = document.getElementById("story-start-btn");
  const repeatBtn = document.getElementById("story-repeat-btn");
  const nextBtn = document.getElementById("story-next-btn");
  const pauseBtn = document.getElementById("story-pause-btn");
  const resumeBtn = document.getElementById("story-resume-btn");
  const stopBtn = document.getElementById("story-stop-btn");
  const chapterLabel = document.getElementById("story-chapter-label");
  const stateLabel = document.getElementById("story-state-label");
  const clueBox = document.getElementById("story-clue-box");
  const clueText = document.getElementById("story-clue-text");
  const choicesBox = document.getElementById("story-choices-box");
  const choicePrompt = document.getElementById("story-choice-prompt");
  const choicesList = document.getElementById("story-choices-list");
  const offlineCard = document.getElementById("story-offline-card");
  const offlineTitle = document.getElementById("story-offline-title");
  const offlinePrompt = document.getElementById("story-offline-prompt");
  const importTitle = document.getElementById("story-import-title");
  const importText = document.getElementById("story-import-text");
  const importTextBtn = document.getElementById("story-import-text-btn");
  const importUrl = document.getElementById("story-import-url");
  const importUrlBtn = document.getElementById("story-import-url-btn");

  if (!selectEl) return { refresh: () => {}, onEvent: () => {} };

  let sessionId = null;
  let cachedStories = {};
  let offlineMode = false;
  let offlineChapter = null;

  try {
    cachedStories = JSON.parse(window.localStorage.getItem(STORY_CACHE_KEY) || "{}");
  } catch (_err) {
    cachedStories = {};
  }

  function saveCache(storyDoc) {
    if (!storyDoc || !storyDoc.story_id) return;
    cachedStories[storyDoc.story_id] = storyDoc;
    try {
      window.localStorage.setItem(STORY_CACHE_KEY, JSON.stringify(cachedStories));
    } catch (_err) {
      // ignore quota error
    }
  }

  function renderSession(s) {
    if (!s) return;
    chapterLabel.textContent = s.chapter_title || s.story_id || "Story";
    stateLabel.textContent = s.state || "idle";

    if (s.clue) {
      clueBox.hidden = false;
      clueText.textContent = s.clue;
    } else {
      clueBox.hidden = true;
    }

    const choices = Array.isArray(s.choices) ? s.choices : [];
    if (choices.length && (s.state === "awaiting_choice" || s.state === "paused_timeout" || s.state === "playing_chapter" || offlineMode)) {
      choicesBox.hidden = false;
      choicePrompt.textContent = s.choice_prompt || "Parent cue — choose next path:";
      choicesList.innerHTML = "";
      choices.forEach((c) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-choice";
        btn.textContent = c.label;
        btn.dataset.choiceId = c.choice_id;
        btn.addEventListener("click", () => handleChoice(c.choice_id));
        choicesList.appendChild(btn);
      });
    } else {
      choicesBox.hidden = true;
      choicesList.innerHTML = "";
    }

    nextBtn.hidden = s.state !== "awaiting_page_turn";

    if (s.offline_activity && s.state === "finished") {
      offlineCard.hidden = false;
      offlineTitle.textContent = s.offline_activity.title || "Offline Activity";
      offlinePrompt.textContent = s.offline_activity.prompt || "";
    } else {
      offlineCard.hidden = true;
    }
  }

  async function refresh() {
    try {
      const data = await api.request("GET", "/api/stories");
      const current = selectEl.value;
      selectEl.innerHTML = "";
      for (const s of data.stories || []) {
        const opt = document.createElement("option");
        opt.value = s.story_id;
        opt.textContent = `${s.title} (${s.chapter_count} ch)`;
        selectEl.appendChild(opt);
      }
      if (current) selectEl.value = current;
      const selected = selectEl.value;
      if (selected) {
        api.request("GET", `/api/stories/${encodeURIComponent(selected)}`).then((d) => saveCache(d.story)).catch(() => {});
      }
    } catch (_err) {
      // Offline replay fallback from locally cached stories
      const localList = Object.values(cachedStories);
      if (localList.length) {
        selectEl.innerHTML = "";
        localList.forEach((s) => {
          const opt = document.createElement("option");
          opt.value = s.story_id;
          opt.textContent = `${s.title} (local offline cache)`;
          selectEl.appendChild(opt);
        });
        stateLabel.textContent = "local offline cache";
      }
    }
  }

  function playOfflineChapter(story, chapterId) {
    const ch = (story.chapters || []).find((c) => c.chapter_id === chapterId);
    if (!ch) return;
    offlineMode = true;
    offlineChapter = ch;
    const text = (ch.beats || []).map((b) => b.text).join(" ");
    speechBubble.textContent = text;
    duck.apply((ch.beats?.[0]?.gesture) || "wave", (ch.beats?.[0]?.expression) || "happy", 2400);
    speech.speak(text, { durationMs: 2500 });
    renderSession({
      story_id: story.story_id,
      chapter_title: `${ch.title} (Local Offline Replay)`,
      state: ch.choices?.length ? "awaiting_choice" : "finished",
      clue: ch.clue,
      choices: ch.choices || [],
      choice_prompt: ch.choice_prompt,
      offline_activity: ch.offline_activity,
    });
  }

  async function handleChoice(choiceId) {
    speech.unlock();
    if (offlineMode) {
      const story = cachedStories[selectEl.value];
      const match = (offlineChapter?.choices || []).find((c) => c.choice_id === choiceId);
      if (story && match) playOfflineChapter(story, match.next_chapter);
      return;
    }
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/choose`, { choice_id: choiceId });
      renderSession(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  }

  startBtn.addEventListener("click", async () => {
    speech.unlock();
    const sid = selectEl.value;
    if (!sid) return;
    offlineMode = false;
    try {
      const docRes = await api.request("GET", `/api/stories/${encodeURIComponent(sid)}`);
      saveCache(docRes.story);
      const res = await api.request("POST", "/api/stories/start", { story_id: sid });
      sessionId = res.session.story_session_id;
      renderSession(res.session);
    } catch (_err) {
      const cached = cachedStories[sid];
      if (cached) {
        playOfflineChapter(cached, cached.start_chapter || cached.chapters[0].chapter_id);
      } else {
        stateLabel.textContent = "offline / no cached story";
      }
    }
  });

  repeatBtn.addEventListener("click", async () => {
    speech.unlock();
    if (offlineMode && offlineChapter?.clue) {
      speechBubble.textContent = offlineChapter.clue;
      duck.apply("curious_tilt", "curious", 1600);
      speech.speak(offlineChapter.clue, { durationMs: 1800 });
      return;
    }
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/repeat-clue`);
      renderSession(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  nextBtn.addEventListener("click", async () => {
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/next`);
      renderSession(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  pauseBtn.addEventListener("click", async () => {
    speech.stop();
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/pause`);
      renderSession(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  resumeBtn.addEventListener("click", async () => {
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/resume`);
      renderSession(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  stopBtn.addEventListener("click", async () => {
    speech.stop();
    duck.stop();
    offlineMode = false;
    choicesBox.hidden = true;
    if (!sessionId) {
      stateLabel.textContent = "stopped";
      return;
    }
    try {
      const res = await api.request("POST", `/api/stories/sessions/${sessionId}/stop`);
      renderSession(res.session);
      sessionId = null;
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  importTextBtn.addEventListener("click", async () => {
    try {
      const res = await api.request("POST", "/api/stories", {
        title: importTitle.value.trim() || "Imported Story",
        content: importText.value,
      });
      saveCache(res.story);
      importText.value = "";
      await refresh();
      selectEl.value = res.story.story_id;
      stateLabel.textContent = `saved: ${res.story.story_id}`;
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  importUrlBtn.addEventListener("click", async () => {
    try {
      const res = await api.request("POST", "/api/stories/import-url", { url: importUrl.value.trim() });
      saveCache(res.story);
      importUrl.value = "";
      await refresh();
      selectEl.value = res.story.story_id;
      stateLabel.textContent = `imported: ${res.story.story_id}`;
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  function onEvent(ev) {
    if (ev.type === "system.stopped") {
      if (sessionId) {
        stateLabel.textContent = "stopped";
        choicesBox.hidden = true;
        sessionId = null;
      }
      return;
    }
    if (ev.type.startsWith("story.") && ev.payload && (!sessionId || ev.payload.story_session_id === sessionId)) {
      renderSession(ev.payload);
      if (ev.type === "story.stopped") {
        sessionId = null;
      }
    }
  }

  return { refresh, onEvent };
}


export function initTalkPanel({ api, speech, duck }) {
  const providerSel = document.getElementById("talk-provider-select");
  const errorPolicySel = document.getElementById("talk-error-policy");
  const micBtn = document.getElementById("talk-mic-btn");
  const muteBtn = document.getElementById("talk-mute-btn");
  const closeBtn = document.getElementById("talk-close-btn");
  const listeningBadge = document.getElementById("talk-listening-badge");
  const latencyLabel = document.getElementById("talk-latency-label");
  const talkForm = document.getElementById("talk-form");
  const textInput = document.getElementById("talk-text-input");
  const noteEl = document.getElementById("talk-status-note");

  if (!micBtn) return { onEvent: () => {} };

  let sessionId = null;
  let listening = false;
  let muted = false;
  let recognition = null;
  let recognitionActive = false;

  function renderMic() {
    if (muted) {
      listeningBadge.textContent = "Mic: Muted";
      listeningBadge.className = "";
      micBtn.textContent = "Start Listening";
      muteBtn.textContent = "Unmute";
    } else if (listening) {
      listeningBadge.textContent = "● Listening (active)";
      listeningBadge.className = "mic-listening";
      micBtn.textContent = "Stop Listening";
      muteBtn.textContent = "Mute";
    } else {
      listeningBadge.textContent = "Mic: Off (no passive listening)";
      listeningBadge.className = "";
      micBtn.textContent = "Start Listening";
      muteBtn.textContent = "Mute";
    }
  }

  async function ensureSession() {
    if (sessionId) return sessionId;
    const res = await api.request("POST", "/api/conversation/sessions", {
      provider_id: providerSel.value || "deterministic_local",
      on_provider_error: errorPolicySel?.value || "quiet_exit",
      channel: "pwa",
    });
    sessionId = res.session.session_id;
    return sessionId;
  }

  function stopRecognition() {
    recognitionActive = false;
    if (recognition) {
      const rec = recognition;
      recognition = null;
      try {
        rec.stop();
      } catch (_err) {
        // ignore
      }
    }
  }

  async function syncMicOff(permissionState) {
    listening = false;
    renderMic();
    if (sessionId) {
      const payload = { listening: false };
      if (permissionState) payload.permission_state = permissionState;
      await api.request("POST", `/api/conversation/sessions/${sessionId}/mic`, payload).catch(() => {});
    }
  }

  micBtn.addEventListener("click", async () => {
    speech.unlock();
    try {
      const sid = await ensureSession();
      const nextListening = !listening;
      const res = await api.request("POST", `/api/conversation/sessions/${sid}/mic`, {
        listening: nextListening,
        muted: nextListening ? false : muted,
      });
      listening = res.session.listening;
      muted = res.session.muted;
      renderMic();

      if (listening) {
        duck.apply("listen", "listening");
        const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
        if (Rec) {
          const startedAt = performance.now();
          const rec = new Rec();
          recognition = rec;
          recognitionActive = true;
          rec.lang = "en-US";
          rec.interimResults = false;
          rec.onresult = async (evt) => {
            const transcript = evt.results?.[0]?.[0]?.transcript || "";
            const sttMs = Math.round(performance.now() - startedAt);
            if (transcript) {
              await sendUtterance(transcript, sttMs, false, "voice");
            }
          };
          rec.onerror = async (evt) => {
            stopRecognition();
            const errCode = String(evt?.error || "");
            const denied = errCode === "not-allowed" || errCode === "service-not-allowed";
            noteEl.textContent = denied
              ? "Microphone permission denied; use the text box below."
              : "Browser speech recognition unavailable; use the text box below.";
            duck.apply("idle", "calm");
            await syncMicOff(denied ? "denied" : "unavailable");
          };
          rec.onend = async () => {
            const wasActive = recognitionActive;
            recognition = null;
            recognitionActive = false;
            if (wasActive && listening) {
              await syncMicOff();
            }
          };
          try {
            rec.start();
          } catch (_err) {
            stopRecognition();
            await syncMicOff("unavailable");
            duck.apply("idle", "calm");
            noteEl.textContent = "Mic permission unavailable; use the text box below.";
          }
        } else {
          noteEl.textContent = "Mic active in session mode (no browser SpeechRecognition; type below to test).";
        }
      } else {
        stopRecognition();
        duck.apply("idle", "calm");
      }
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  muteBtn.addEventListener("click", async () => {
    stopRecognition();
    try {
      const sid = await ensureSession();
      const res = await api.request("POST", `/api/conversation/sessions/${sid}/mic`, {
        muted: !muted,
      });
      muted = res.session.muted;
      listening = res.session.listening;
      renderMic();
      if (muted) duck.apply("idle", "calm");
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  closeBtn.addEventListener("click", async () => {
    stopRecognition();
    listening = false;
    muted = false;
    if (sessionId) {
      await api.request("POST", `/api/conversation/sessions/${sessionId}/close`).catch(() => {});
      sessionId = null;
    }
    latencyLabel.textContent = "latency: —";
    noteEl.textContent = "Session closed. Zero transcripts retained.";
    renderMic();
  });

  async function sendUtterance(text, sttMs = 0, explicitText = true, source = "text") {
    speech.unlock();
    try {
      const sid = await ensureSession();
      const res = await api.request("POST", `/api/conversation/sessions/${sid}/utterance`, {
        text,
        stt_ms: sttMs,
        explicit_text_turn: explicitText,
        source,
      });
      if (res.latency_ms) {
        latencyLabel.textContent = `latency: ${res.latency_ms.total_turn_ms} ms`;
      }
      if (res.status === "quiet_exit") {
        noteEl.textContent = "Provider unavailable — exited quietly.";
      } else if (res.status === "ignored_feedback") {
        noteEl.textContent = "Ignored acoustic echo from Pato's own reply.";
      } else if (res.status === "ignored_silence") {
        noteEl.textContent = "Silence ignored.";
      } else if (res.status === "awaiting_external_reply") {
        noteEl.textContent = `Awaiting external client reply for turn ${res.turn_id}…`;
      }
    } catch (err) {
      noteEl.textContent = err.message;
    }
  }

  talkForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const val = textInput.value.trim();
    textInput.value = "";
    await sendUtterance(val, 0, true, "text");
  });

  async function resetSession() {
    stopRecognition();
    if (sessionId) {
      await api.request("POST", `/api/conversation/sessions/${sessionId}/close`).catch(() => {});
      sessionId = null;
      listening = false;
      muted = false;
      renderMic();
    }
  }

  providerSel.addEventListener("change", resetSession);
  if (errorPolicySel) {
    errorPolicySel.addEventListener("change", resetSession);
  }

  if (typeof window.addEventListener === "function") {
    window.addEventListener("offline", () => {
      if (listening || recognition) {
        stopRecognition();
        listening = false;
        renderMic();
        noteEl.textContent = "Offline — microphone paused cleanly.";
      }
    });
  }

  function onEvent(ev) {
    if (ev.type === "system.stopped") {
      stopRecognition();
      listening = false;
      renderMic();
      return;
    }
    if (ev.type === "conversation.disconnected") {
      stopRecognition();
      listening = false;
      renderMic();
      noteEl.textContent = "Disconnected — microphone turned off.";
      return;
    }
    if (ev.type === "conversation.reply") {
      // Acoustic feedback prevention: stop active mic recognition while Pato speaks
      if (recognition) {
        stopRecognition();
        listening = false;
        renderMic();
      }
      if (ev.payload?.latency_ms) {
        latencyLabel.textContent = `latency: ${ev.payload.latency_ms.total_turn_ms} ms`;
      }
      return;
    }
    if (ev.type === "mission.progress" && ev.payload?.action?.text && recognition) {
      stopRecognition();
      listening = false;
      renderMic();
    }
  }

  return { onEvent };
}


export function initPlayPanel({ api, speech }) {
  const selectEl = document.getElementById("play-activity-select");
  const startBtn = document.getElementById("play-start-btn");
  const repeatBtn = document.getElementById("play-repeat-btn");
  const hintBtn = document.getElementById("play-hint-btn");
  const doneBtn = document.getElementById("play-done-btn");
  const pauseBtn = document.getElementById("play-pause-btn");
  const resumeBtn = document.getElementById("play-resume-btn");
  const voiceBtn = document.getElementById("play-voice-btn");
  const voiceNote = document.getElementById("play-voice-note");
  const abandonBtn = document.getElementById("play-abandon-btn");
  const roundLabel = document.getElementById("play-round-label");
  const stateLabel = document.getElementById("play-state-label");
  const clueBox = document.getElementById("play-clue-box");
  const clueText = document.getElementById("play-clue-text");
  const offlineAction = document.getElementById("play-offline-action");
  const hintBox = document.getElementById("play-hint-box");
  const hintText = document.getElementById("play-hint-text");

  if (!selectEl) return { refresh: () => {}, onEvent: () => {} };

  let sessionId = null;
  let localSeq = 0;
  let voiceSeq = 0;
  let currentRoundIndex = 0;
  let currentEpoch = null;
  let voiceListening = false;
  let voiceRec = null;

  function renderVoice() {
    if (voiceBtn) {
      voiceBtn.textContent = voiceListening ? "Voice Cue: On" : "Voice Cue: Off";
    }
  }

  function stopVoiceRec() {
    if (voiceRec) {
      const r = voiceRec;
      voiceRec = null;
      try {
        r.stop();
      } catch (_err) {
        // ignore
      }
    }
  }

  function render(s) {
    if (!s) return;
    if (typeof s.round_index === "number") currentRoundIndex = s.round_index;
    if (typeof s.epoch === "number") currentEpoch = s.epoch;
    if (typeof s.voice_listening === "boolean") {
      voiceListening = s.voice_listening;
      renderVoice();
    }
    roundLabel.textContent = s.state === "finished" ? "Finished!" : `${s.round_title} (${s.round_index + 1}/${s.round_total})`;
    stateLabel.textContent = s.state;
    if (s.clue || s.offline_action) {
      clueBox.hidden = false;
      clueText.textContent = s.clue || s.finish_text || "";
      offlineAction.textContent = s.offline_action || "";
    } else {
      clueBox.hidden = true;
    }
    if (s.last_hint) {
      hintBox.hidden = false;
      hintText.textContent = s.last_hint;
    } else {
      hintBox.hidden = true;
    }
  }

  async function refresh() {
    try {
      const data = await api.request("GET", "/api/playground/activities");
      const current = selectEl.value;
      selectEl.innerHTML = "";
      (data.activities || []).forEach((a) => {
        const opt = document.createElement("option");
        opt.value = a.activity_id;
        opt.textContent = `${a.title} (${a.round_count} steps)`;
        selectEl.appendChild(opt);
      });
      if (current) selectEl.value = current;
    } catch (_err) {
      stateLabel.textContent = "offline / auth needed";
    }
  }

  async function syncVoiceOff(permissionState) {
    stopVoiceRec();
    voiceListening = false;
    renderVoice();
    if (sessionId) {
      const body = { listening: false };
      if (permissionState) body.permission_state = permissionState;
      await api.request("POST", `/api/playground/sessions/${sessionId}/voice`, body).catch(() => {});
    }
  }

  startBtn.addEventListener("click", async () => {
    speech.unlock();
    stopVoiceRec();
    const aid = selectEl.value;
    if (!aid) return;
    localSeq = 0;
    voiceSeq = 0;
    try {
      const res = await api.request("POST", "/api/playground/start", { activity_id: aid });
      sessionId = res.session.playground_session_id;
      render(res.session);
      if (voiceNote) voiceNote.textContent = "Optional voice cues off by default.";
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  repeatBtn.addEventListener("click", async () => {
    speech.unlock();
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/repeat-clue`);
      render(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  hintBtn.addEventListener("click", async () => {
    speech.unlock();
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/hint`);
      render(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  doneBtn.addEventListener("click", async () => {
    speech.unlock();
    if (!sessionId) return;
    localSeq += 1;
    const key = `${sessionId}-seq-${localSeq}`;
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/advance`, {
        idempotency_key: key,
        action_seq: localSeq,
        expected_epoch: currentEpoch ?? api.stopEpoch,
        expected_round_index: currentRoundIndex,
      });
      render(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  pauseBtn.addEventListener("click", async () => {
    speech.stop();
    stopVoiceRec();
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/pause`);
      render(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  resumeBtn.addEventListener("click", async () => {
    if (!sessionId) return;
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/resume`);
      render(res.session);
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  if (voiceBtn) {
    voiceBtn.addEventListener("click", async () => {
      speech.unlock();
      if (!sessionId) {
        if (voiceNote) voiceNote.textContent = "Start an activity before enabling voice cues.";
        return;
      }
      const next = !voiceListening;
      try {
        const res = await api.request("POST", `/api/playground/sessions/${sessionId}/voice`, { listening: next });
        render(res.session);
        if (res.session.voice_listening) {
          const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
          if (Rec) {
            const rec = new Rec();
            voiceRec = rec;
            rec.lang = "en-US";
            rec.interimResults = false;
            rec.onresult = async (evt) => {
              const phrase = evt.results?.[0]?.[0]?.transcript || "";
              if (!phrase || !sessionId) return;
              voiceSeq += 1;
              try {
                const vres = await api.request("POST", `/api/playground/sessions/${sessionId}/voice-cue`, {
                  text: phrase,
                  idempotency_key: `${sessionId}-voice-${voiceSeq}`,
                  expected_epoch: currentEpoch ?? api.stopEpoch,
                  expected_round_index: currentRoundIndex,
                });
                if (vres.session) render(vres.session);
                if (voiceNote) {
                  voiceNote.textContent =
                    vres.status === "ignored_unrecognized"
                      ? "Voice cue ignored (unrecognized; no surprise action)."
                      : vres.status === "provider_unavailable_no_action"
                        ? "Voice provider unavailable — no action taken."
                        : `Voice cue: ${vres.action || vres.status}`;
                }
              } catch (err) {
                if (voiceNote) voiceNote.textContent = err.message;
              }
            };
            rec.onerror = async (evt) => {
              const denied = String(evt?.error || "") === "not-allowed" || String(evt?.error || "") === "service-not-allowed";
              await syncVoiceOff(denied ? "denied" : "unavailable");
              if (voiceNote) {
                voiceNote.textContent = denied
                  ? "Mic denied — use tap buttons instead."
                  : "Voice recognition unavailable — use tap buttons instead.";
              }
            };
            rec.onend = () => {
              voiceRec = null;
            };
            try {
              rec.start();
              if (voiceNote) voiceNote.textContent = "Listening for repeat, hint, done, pause, or stop.";
            } catch (_err) {
              await syncVoiceOff("unavailable");
              if (voiceNote) voiceNote.textContent = "Mic unavailable — use tap buttons instead.";
            }
          } else if (voiceNote) {
            voiceNote.textContent = "Voice cue mode active (no browser SpeechRecognition; use tap buttons).";
          }
        } else {
          stopVoiceRec();
          if (voiceNote) voiceNote.textContent = "Optional voice cues off.";
        }
      } catch (err) {
        if (voiceNote) voiceNote.textContent = err.message;
      }
    });
  }

  abandonBtn.addEventListener("click", async () => {
    speech.stop();
    stopVoiceRec();
    if (!sessionId) {
      stateLabel.textContent = "abandoned";
      voiceListening = false;
      renderVoice();
      return;
    }
    try {
      const res = await api.request("POST", `/api/playground/sessions/${sessionId}/abandon`);
      render(res.session);
      sessionId = null;
      voiceListening = false;
      renderVoice();
    } catch (err) {
      stateLabel.textContent = err.message;
    }
  });

  if (typeof window.addEventListener === "function") {
    window.addEventListener("offline", () => {
      if (voiceListening || voiceRec) {
        stopVoiceRec();
        voiceListening = false;
        renderVoice();
        if (voiceNote) voiceNote.textContent = "Offline — voice cues paused.";
      }
    });
  }

  function onEvent(ev) {
    if (ev.type === "system.stopped" || ev.type === "playground.stopped") {
      stopVoiceRec();
      voiceListening = false;
      renderVoice();
      if (sessionId) {
        stateLabel.textContent = "stopped";
        sessionId = null;
      }
      return;
    }
    if (ev.type === "playground.voice.ignored") {
      if (voiceNote) voiceNote.textContent = "Voice cue ignored (no surprise action).";
      return;
    }
    if (ev.type === "playground.voice.provider_unavailable") {
      if (voiceNote) voiceNote.textContent = "Voice provider unavailable — no action taken.";
      return;
    }
    if (ev.type.startsWith("playground.") && ev.payload && (!sessionId || ev.payload.playground_session_id === sessionId)) {
      render(ev.payload);
    }
  }

  return { refresh, onEvent };
}
