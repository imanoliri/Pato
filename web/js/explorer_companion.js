/* Explorer (P6) PWA panel controller. Zero external dependencies. */

const CELL_SIZE = 20;
const SVG_NS = "http://www.w3.org/2000/svg";

function svgEl(tag, attrs = {}) {
  const node = document.createElementNS(SVG_NS, tag);
  Object.entries(attrs).forEach(([k, v]) => node.setAttribute(k, String(v)));
  return node;
}

export function initExplorePanel({ api, duck, speechBubble }) {
  const mapSelect = document.getElementById("explore-map-select");
  const svg = document.getElementById("explore-map-svg");
  const evidenceBadge = document.getElementById("explore-evidence-badge");
  const poseLabel = document.getElementById("explore-pose-label");
  const locLabel = document.getElementById("explore-loc-label");
  const routeLabel = document.getElementById("explore-route-label");
  const cameraLabel = document.getElementById("explore-camera-label");
  const destSelect = document.getElementById("explore-dest-select");
  const gotoBtn = document.getElementById("explore-goto-btn");
  const homeBtn = document.getElementById("explore-home-btn");
  const cancelBtn = document.getElementById("explore-cancel-btn");
  const relocBtn = document.getElementById("explore-reloc-btn");
  const lostBtn = document.getElementById("explore-lost-btn");
  const obsBtn = document.getElementById("explore-obs-btn");
  const clearObsBtn = document.getElementById("explore-clear-obs-btn");
  const noteEl = document.getElementById("explore-note");
  const newDestName = document.getElementById("explore-new-dest-name");
  const newDestX = document.getElementById("explore-new-dest-x");
  const newDestY = document.getElementById("explore-new-dest-y");
  const addDestBtn = document.getElementById("explore-add-dest-btn");
  const mapJson = document.getElementById("explore-map-json");
  const importMapBtn = document.getElementById("explore-import-map-btn");

  if (!svg) return { refresh: () => {}, onEvent: () => {} };

  let currentState = null;
  let activeNavId = null;

  function renderMap(st) {
    if (!st || !st.map) return;
    currentState = st;
    const m = st.map;
    const rows = m.rows || [];
    const w = (m.width || 16) * CELL_SIZE;
    const h = (m.height || 12) * CELL_SIZE;
    svg.setAttribute("viewBox", `0 0 ${w} ${h}`);
    svg.innerHTML = "";

    const obsSet = new Set((st.dynamic_obstacles || []).map(([c, r]) => `${c},${r}`));
    for (let r = 0; r < rows.length; r += 1) {
      const line = rows[r];
      for (let c = 0; c < line.length; c += 1) {
        const ch = line[c];
        let fill = "#fbf8ef";
        if (obsSet.has(`${c},${r}`)) fill = "#d97706";
        else if (ch === "#") fill = "#2c3d37";
        else if (ch === "X") fill = "#b91c1c";
        else if (ch === "C") fill = "#6b21a8";
        svg.appendChild(
          svgEl("rect", {
            x: c * CELL_SIZE,
            y: r * CELL_SIZE,
            width: CELL_SIZE,
            height: CELL_SIZE,
            fill,
            stroke: "#e2dac6",
            "stroke-width": 0.5,
          })
        );
      }
    }

    const res = Number(m.resolution_m || 0.25);
    const ox = Number(m.origin?.x || 0);
    const oy = Number(m.origin?.y || 0);
    const toPx = (wx, wy) => [((wx - ox) / res) * CELL_SIZE, ((wy - oy) / res) * CELL_SIZE];

    const route = st.active_route || [];
    if (route.length > 1) {
      const pts = route.map((wp) => toPx(wp.x, wp.y).join(",")).join(" ");
      svg.appendChild(
        svgEl("polyline", {
          points: pts,
          fill: "none",
          stroke: "#1d4ed8",
          "stroke-width": 3,
          "stroke-dasharray": "5 3",
        })
      );
    }

    (m.destinations || []).forEach((d) => {
      const [dx, dy] = toPx(d.x, d.y);
      svg.appendChild(
        svgEl("circle", {
          cx: dx,
          cy: dy,
          r: 5,
          fill: d.kind === "home" ? "#15803d" : "#0f766e",
          stroke: "#fff",
          "stroke-width": 1.5,
        })
      );
      const lbl = svgEl("text", {
        x: dx + 6,
        y: dy + 3,
        fill: "#111827",
        "font-size": 8,
        "font-weight": 700,
      });
      lbl.textContent = d.dest_id;
      svg.appendChild(lbl);
    });

    if (st.pose) {
      const [px, py] = toPx(st.pose.x, st.pose.y);
      const yaw = Number(st.pose.yaw || 0);
      svg.appendChild(
        svgEl("circle", {
          cx: px,
          cy: py,
          r: 6.5,
          fill: st.localization_state === "lost" ? "#dc2626" : "#f2b705",
          stroke: "#1e2a26",
          "stroke-width": 2,
        })
      );
      svg.appendChild(
        svgEl("line", {
          x1: px,
          y1: py,
          x2: px + Math.cos(yaw) * 11,
          y2: py + Math.sin(yaw) * 11,
          stroke: "#1e2a26",
          "stroke-width": 2,
        })
      );
      poseLabel.textContent = `x=${Number(st.pose.x).toFixed(2)} y=${Number(st.pose.y).toFixed(2)}`;
    }

    const pct = Math.round(Number(st.confidence || 0) * 100);
    locLabel.textContent = `${st.localization_state || "unknown"} (${pct}%)`;
    evidenceBadge.textContent = st.evidence_class || "virtual";
    evidenceBadge.className = `cap-mode ${st.evidence_class === "unavailable" ? "cap-unavailable" : "cap-virtual"}`;
    activeNavId = st.active_nav_mission_id || null;
    routeLabel.textContent = activeNavId
      ? `navigating (${st.active_nav_dest_id || "point"})`
      : st.last_arrival?.arrival_verified
      ? `arrived: ${st.last_arrival.destination_id || "point"}`
      : "idle";

    const curDest = destSelect.value;
    destSelect.innerHTML = "";
    (m.destinations || []).forEach((d) => {
      const opt = document.createElement("option");
      opt.value = d.dest_id;
      opt.textContent = `${d.name} (${d.kind})`;
      destSelect.appendChild(opt);
    });
    if (curDest && (m.destinations || []).some((d) => d.dest_id === curDest)) {
      destSelect.value = curDest;
    }
  }

  async function refresh() {
    try {
      const [mapsRes, stateRes, camRes] = await Promise.all([
        api.request("GET", "/api/explorer/maps"),
        api.request("GET", "/api/explorer/state"),
        api.request("GET", "/api/explorer/camera/status"),
      ]);
      const curMap = stateRes.active_map_id;
      mapSelect.innerHTML = "";
      (mapsRes.maps || []).forEach((item) => {
        const opt = document.createElement("option");
        opt.value = item.map_id;
        opt.textContent = `${item.title}${item.synthetic ? " [synthetic]" : ""}`;
        mapSelect.appendChild(opt);
      });
      if (curMap) mapSelect.value = curMap;
      cameraLabel.textContent = camRes.camera_hardware_supported
        ? `Camera: ${camRes.mode}`
        : `Camera: unavailable (synthetic ToF)`;
      renderMap(stateRes);
    } catch (_err) {
      routeLabel.textContent = "offline / auth needed";
    }
  }

  async function sendNav(destinationId, isReturnHome = false) {
    try {
      const res = await api.request("POST", "/api/explorer/navigate", {
        destination_id: destinationId,
        is_return_home: isReturnHome,
        step_interval_ms: 80,
      });
      activeNavId = res.mission.mission_id;
      routeLabel.textContent = `navigating (${destinationId})`;
      noteEl.textContent = `Started ${isReturnHome ? "return home" : "navigation"} to ${destinationId}.`;
      duck.apply("nod", "curious", 900);
    } catch (err) {
      noteEl.textContent = err.message;
      routeLabel.textContent = err.data?.error || "blocked";
      if (speechBubble) speechBubble.textContent = err.message;
    }
  }

  async function sendTeleop(vx, vy, vyaw) {
    try {
      const res = await api.request("POST", "/api/explorer/teleop", { vx, vy, vyaw, duration_ms: 600, deadman_ms: 900 });
      noteEl.textContent = res.clamped_by_guard
        ? "Teleop step blocked by wall/threshold/cliff guard."
        : res.overrode_navigation
        ? "Manual override halted autonomous navigation."
        : `Moved to (${res.pose.x.toFixed(2)}, ${res.pose.y.toFixed(2)}).`;
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  }

  mapSelect.addEventListener("change", async () => {
    try {
      const st = await api.request("POST", `/api/explorer/maps/${encodeURIComponent(mapSelect.value)}/select`);
      renderMap(st);
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  gotoBtn.addEventListener("click", () => sendNav(destSelect.value || "living_room", false));
  homeBtn.addEventListener("click", () => sendNav("home", true));
  cancelBtn.addEventListener("click", async () => {
    try {
      if (activeNavId) await api.request("POST", `/api/missions/${activeNavId}/cancel`, { reason: "ui_nav_cancel" });
      else await api.stop("ui_explore_stop");
      routeLabel.textContent = "cancelled";
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  relocBtn.addEventListener("click", async () => {
    try {
      const res = await api.request("POST", "/api/explorer/relocalize", { stops: 2 });
      noteEl.textContent = res.relocalized
        ? `Relocalized via 2-stop ToF geometry (${Math.round(res.confidence * 100)}%).`
        : `Relocalization: ${res.localization_state} (${res.reason || "needs more stops"}).`;
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  lostBtn.addEventListener("click", async () => {
    try {
      await api.request("POST", "/api/explorer/sim/event", { event: "localization_loss" });
      noteEl.textContent = "Localization loss simulated — navigation refused until relocalized.";
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  obsBtn.addEventListener("click", async () => {
    try {
      const body = activeNavId ? { event: "obstacle", ahead_steps: 2 } : { event: "obstacle", col: 7, row: 4 };
      await api.request("POST", "/api/explorer/sim/event", body);
      noteEl.textContent = "Dynamic obstacle placed on map.";
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  clearObsBtn.addEventListener("click", async () => {
    try {
      await api.request("POST", "/api/explorer/sim/event", { event: "clear_obstacles" });
      noteEl.textContent = "Cleared dynamic obstacles.";
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  document.getElementById("teleop-fwd-btn")?.addEventListener("click", () => sendTeleop(0.25, 0, 0));
  document.getElementById("teleop-back-btn")?.addEventListener("click", () => sendTeleop(-0.25, 0, 0));
  document.getElementById("teleop-left-btn")?.addEventListener("click", () => sendTeleop(0, 0, -0.6));
  document.getElementById("teleop-right-btn")?.addEventListener("click", () => sendTeleop(0, 0, 0.6));
  document.getElementById("teleop-stop-btn")?.addEventListener("click", () => api.stop("teleop_stop").then(() => refresh()));

  addDestBtn.addEventListener("click", async () => {
    try {
      const mapId = mapSelect.value || "synthetic_apartment";
      await api.request("POST", `/api/explorer/maps/${encodeURIComponent(mapId)}/destinations`, {
        name: newDestName.value.trim(),
        x: Number(newDestX.value),
        y: Number(newDestY.value),
        kind: "waypoint",
      });
      newDestName.value = "";
      noteEl.textContent = "Saved destination into private store.";
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  importMapBtn.addEventListener("click", async () => {
    try {
      const parsed = JSON.parse(mapJson.value);
      const res = await api.request("POST", "/api/explorer/maps/import", { map: parsed });
      mapJson.value = "";
      noteEl.textContent = `Imported map '${res.map.map_id}' to private store.`;
      refresh();
    } catch (err) {
      noteEl.textContent = err.message;
    }
  });

  function onEvent(ev) {
    if (ev.type === "system.stopped" || ev.type === "mission.stopped" || ev.type === "mission.cancelled") {
      activeNavId = null;
      routeLabel.textContent = "stopped";
      if (currentState) refresh();
      return;
    }
    if (ev.type === "explorer.arrived") {
      activeNavId = null;
      routeLabel.textContent = `arrived: ${ev.payload?.destination_id || "point"}`;
      noteEl.textContent = `Verified arrival (${ev.payload?.replans || 0} replans, ${ev.payload?.evidence_class || "virtual"}).`;
      duck.apply("celebrate", "happy", 1200);
      refresh();
      return;
    }
    if (ev.type === "explorer.route.replanned") {
      noteEl.textContent = `Obstacle avoided — replanned route (#${ev.payload?.replans}).`;
      refresh();
      return;
    }
    if (ev.type.startsWith("explorer.")) {
      refresh();
    }
  }

  return { refresh, onEvent };
}
