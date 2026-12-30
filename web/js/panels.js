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
