/* ClipDeck Frontend Application */

function loadSavedPlayerVolume() {
  try {
    const raw = localStorage.getItem("clipdeck_player_vol");
    if (raw !== null) {
      const v = Number(raw);
      if (Number.isFinite(v) && v >= 0 && v <= 1) return v;
    }
  } catch (_) {}
  return 0.8;
}

const state = {
  view: "library",
  clips: [],
  games: [],
  category: "all",
  search: "",
  game: "all",
  sort: "newest",
  selectMode: false,
  selectedIds: new Set(),
  currentClip: null,
  trimStart: 0,
  trimEnd: 0,
  duration: 0,
  playheadTime: 0,
  resumePlayheadTime: null,
  playerVolume: loadSavedPlayerVolume(),
  playerMuted: false,
  audioCtx: null,
  audioSource: null,
  audioGainNode: null,
  dragging: null,
  dragGrabOffsetX: 0,
  dragTargetTime: 0,
  lastSeekTarget: null,
  lastSeekTs: 0,
  seekRetries: 0,
  pendingSeekTimer: null,
  playheadRaf: null,
  filmstripLoadedFor: null,
  status: null,
  settings: null,
  audioGroups: { game: [], chat: [], mic: [], all: [] },
  lastSavedClipId: null,
  statusHydrated: false,
  pollTimer: null,
  pollSeq: 0,
  librarySeq: 0,
  settingsSeq: 0,
};

const $ = (id) => document.getElementById(id);

function applyAccentColor(color) {
  const hex = /^#[0-9a-fA-F]{6}$/.test(String(color || "").trim())
    ? String(color).trim()
    : "#f97316";
  const root = document.documentElement.style;
  root.setProperty("--accent", hex);
  const r = parseInt(hex.slice(1, 3), 16);
  const g = parseInt(hex.slice(3, 5), 16);
  const b = parseInt(hex.slice(5, 7), 16);
  root.setProperty("--accent-soft", `rgba(${r}, ${g}, ${b}, 0.16)`);
  const lr = Math.min(255, Math.round(r + (255 - r) * 0.18));
  const lg = Math.min(255, Math.round(g + (255 - g) * 0.18));
  const lb = Math.min(255, Math.round(b + (255 - b) * 0.18));
  root.setProperty("--accent-hover", `rgb(${lr}, ${lg}, ${lb})`);
  const dr = Math.max(0, Math.round(r * 0.78));
  const dg = Math.max(0, Math.round(g * 0.78));
  const db = Math.max(0, Math.round(b * 0.78));
  root.setProperty("--accent-dark", `rgb(${dr}, ${dg}, ${db})`);
  root.setProperty("--accent-glow", `rgba(${r}, ${g}, ${b}, 0.35)`);
  const luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255;
  root.setProperty("--accent-contrast", luminance > 0.58 ? "#0b0d12" : "#ffffff");
}

function applyAppearanceSettings(settings) {
  applyAccentColor((settings && settings.accent_color) || "#f97316");
}

function applyEditorAudio() {
  const video = $("editorVideo");
  const exportMuteEl = $("exportMute");
  const exportVolEl = $("exportVolume");
  const exportMuted = exportMuteEl ? exportMuteEl.checked : false;
  const exportMult = exportVolEl ? Number(exportVolEl.value) / 100 : 1.0;
  const effectiveMute = Boolean(state.playerMuted || exportMuted);
  const gain = Math.max(0, Math.min(2.0, state.playerVolume * exportMult));

  if (video) {
    video.muted = effectiveMute;

    if (gain > 1.0 && !state.audioGainNode) {
      try {
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (AudioCtx) {
          state.audioCtx = new AudioCtx();
          state.audioSource = state.audioCtx.createMediaElementSource(video);
          state.audioGainNode = state.audioCtx.createGain();
          state.audioSource.connect(state.audioGainNode);
          state.audioGainNode.connect(state.audioCtx.destination);
        }
      } catch (_) {
        state.audioCtx = null;
        state.audioSource = null;
        state.audioGainNode = null;
      }
    }

    if (state.audioGainNode && state.audioCtx) {
      if (state.audioCtx.state === "suspended") {
        state.audioCtx.resume().catch(() => {});
      }
      video.volume = 1.0;
      state.audioGainNode.gain.value = effectiveMute ? 0 : gain;
    } else {
      video.volume = Math.max(0, Math.min(1, gain));
    }
  }

  const muteBtn = $("btnPlayerMute");
  if (muteBtn) {
    const isEffectivelySilent = effectiveMute || gain === 0;
    muteBtn.textContent = isEffectivelySilent ? "Muted" : "Vol";
    muteBtn.classList.toggle("muted-active", isEffectivelySilent);
  }
  const volSlider = $("playerVolume");
  if (volSlider) {
    volSlider.value = String(Math.round(state.playerVolume * 100));
  }
}

async function api(url, opts = {}) {
  const res = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok && !data.error) {
    throw new Error(`HTTP ${res.status}`);
  }
  return data;
}

let toastTimer = null;
function showToast(msg, duration = 3000) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), duration);
}

function fmtTime(sec) {
  const totalCs = Math.round(Math.max(0, Number(sec) || 0) * 100);
  const totalSec = Math.floor(totalCs / 100);
  const cs = totalCs % 100;
  const m = Math.floor(totalSec / 60);
  const r = totalSec % 60;
  return `${String(m).padStart(2, "0")}:${String(r).padStart(2, "0")}.${String(cs).padStart(2, "0")}`;
}

function fmtDurationShort(sec) {
  const s = Math.max(0, Math.floor(Number(sec) || 0));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${String(r).padStart(2, "0")}`;
}

function getCurrentTime() {
  const video = $("editorVideo");
  return Number.isFinite(state.playheadTime) ? state.playheadTime : (video ? video.currentTime : 0);
}

function fmtBytes(bytes) {
  const b = Number(bytes) || 0;
  if (b < 1024 * 1024) return `${(b / 1024).toFixed(0)} KB`;
  if (b < 1024 * 1024 * 1024) return `${(b / (1024 * 1024)).toFixed(1)} MB`;
  return `${(b / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

function fmtDate(ts) {
  if (!ts) return "";
  const d = new Date(ts * 1000);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) + " " +
    d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

function escapeHtml(str) {
  return String(str || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function detachEditorVideo() {
  clearTimeout(state.pendingSeekTimer);
  state.pendingSeekTimer = null;
  state.dragging = null;
  state.dragGrabOffsetX = 0;
  state.resumePlayheadTime = state.playheadTime;
  stopPlayheadLoop();
  const bufEl = $("videoBuffering");
  if (bufEl) bufEl.classList.add("hidden");
  const vid = $("editorVideo");
  if (vid) {
    vid.pause();
    vid.removeAttribute("src");
    vid.load();
  }
}

function switchView(name) {
  state.view = name;
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.querySelectorAll(".nav-btn").forEach((b) => b.classList.remove("active"));
  const target = $(`view-${name}`);
  if (target) target.classList.add("active");
  const nav = document.querySelector(`.nav-btn[data-view="${name}"]`);
  if (nav) nav.classList.add("active");

  if (name === "library") loadLibrary();
  if (name === "settings") loadSettings();
  if (name !== "editor") {
    detachEditorVideo();
  } else if (state.currentClip) {
    const vid = $("editorVideo");
    if (vid && !vid.getAttribute("src")) {
      vid.src = `/api/clips/${state.currentClip.id}/stream?v=${Date.now()}`;
      vid.load();
      applyEditorAudio();
    }
  }
}

/* ---------------- VISIBILITY-AWARE STATUS POLLING ---------------- */
function schedulePoll() {
  clearTimeout(state.pollTimer);
  if (document.hidden) return;
  const active = state.status && state.status.recorder &&
    (state.status.recorder.buffer_active || state.status.recorder.recording_active);
  const delay = active ? 2000 : 4500;
  state.pollTimer = setTimeout(async () => {
    await pollStatus();
    schedulePoll();
  }, delay);
}

async function pollStatus() {
  if (document.hidden) return;
  const seq = ++state.pollSeq;
  try {
    const data = await api("/api/status");
    if (seq !== state.pollSeq) return;
    state.status = data;
    const rec = data.recorder || {};
    const caps = data.capabilities || {};
    const stats = data.stats || {};

    $("statCount").textContent = String(stats.count || 0);
    $("statSize").textContent = fmtBytes(stats.total_bytes || 0);
    $("statEncoder").textContent = rec.active_encoder || caps.recommended_encoder || "libx264";

    $("ffmpegWarn").classList.toggle("hidden", !!caps.available);

    const bufPill = $("bufferPill");
    const bufText = $("bufferPillText");
    const emptyStartBtn = $("btnEmptyStart");
    if (rec.buffer_active) {
      bufPill.className = "status-pill active";
      bufText.textContent = `Replay Buffer: On (${Math.floor(rec.buffer_uptime)}s)`;
      $("btnQuickBuffer").textContent = "Stop Buffer";
      $("btnCapToggleBuffer").textContent = "Stop Buffer";
      if (emptyStartBtn) {
        emptyStartBtn.textContent = "Stop Buffer";
        emptyStartBtn.classList.remove("btn-primary");
        emptyStartBtn.classList.add("btn-secondary");
      }
      $("capBufBadge").textContent = "Active";
      $("capBufBadge").className = "badge on";
    } else {
      bufPill.className = "status-pill standby";
      bufText.textContent = "Replay Buffer: Off";
      $("btnQuickBuffer").textContent = "Start Replay Buffer";
      $("btnCapToggleBuffer").textContent = "Start Buffer";
      if (emptyStartBtn) {
        emptyStartBtn.textContent = "Start Replay Buffer";
        emptyStartBtn.classList.remove("btn-secondary", "btn-danger");
        emptyStartBtn.classList.add("btn-primary");
      }
      $("capBufBadge").textContent = "Standby";
      $("capBufBadge").className = "badge";
    }

    const recPill = $("recPill");
    if (rec.recording_active) {
      recPill.className = "status-pill recording";
      $("recPillText").textContent = `REC ${fmtDurationShort(rec.recording_uptime)}`;
      $("btnCapToggleManual").textContent = "Stop Recording";
      $("capRecBadge").textContent = "Recording";
      $("capRecBadge").className = "badge rec";
    } else {
      recPill.className = "status-pill standby hidden";
      $("btnCapToggleManual").textContent = "Start Recording";
      $("capRecBadge").textContent = "Idle";
      $("capRecBadge").className = "badge";
    }

    $("capReplayLen").textContent = String(rec.replay_seconds || 60);
    $("capEncoder").textContent = rec.active_encoder || "auto";
    $("capBackend").textContent = rec.capture_backend || "auto";
    $("capBufUptime").textContent = rec.buffer_active ? `${Math.floor(rec.buffer_uptime)}s` : "0s";
    $("capRecUptime").textContent = rec.recording_active ? fmtDurationShort(rec.recording_uptime) : "0s";
    const zeroCopyEnabled = !state.settings || state.settings.zero_copy_gpu !== false;
    $("capZeroCopy").textContent = rec.zero_copy_active
      ? "Active"
      : (!zeroCopyEnabled ? "Disabled" : (caps.supports_d3d11va ? "Ready" : "Software Copy"));

    const audioDisabled = state.settings && state.settings.capture_audio === false;
    const configuredCh = state.settings && !audioDisabled
      ? [state.settings.game_audio_device, state.settings.chat_audio_device, state.settings.mic_audio_device].filter(Boolean).length
      : 0;
    if (audioDisabled && !rec.active_audio_channels) {
      $("capAudioCount").textContent = "Off";
    } else {
      $("capAudioCount").textContent = `${rec.active_audio_channels || configuredCh} ch`;
    }

    if (rec.last_error) {
      $("captureErrorBox").textContent = rec.last_error;
      $("captureErrorBox").classList.remove("hidden");
    } else {
      $("captureErrorBox").classList.add("hidden");
    }

    const latestClip = rec.last_saved_clip;
    const latestId = latestClip ? latestClip.id : null;
    if (latestClip && latestId !== state.lastSavedClipId) {
      const prev = state.lastSavedClipId;
      state.lastSavedClipId = latestId;
      $("lastSavedCard").classList.remove("hidden");
      $("lastSavedInfo").textContent = `${latestClip.title} (${fmtDurationShort(latestClip.duration)}, ${fmtBytes(latestClip.size_bytes)})`;
      if (state.statusHydrated && latestId && latestId !== prev && state.view === "library") {
        loadLibrary();
      }
    }
    state.statusHydrated = true;
  } catch (e) {
    // Ignore transient poll errors
  }
}

/* ---------------- LIBRARY ---------------- */
async function loadLibrary(retried = false) {
  const seq = ++state.librarySeq;
  const params = new URLSearchParams();
  if (state.search) params.set("search", state.search);
  if (state.game && state.game !== "all") params.set("game", state.game);
  if (state.category === "favorites") {
    params.set("favorite", "1");
  } else if (state.category !== "all") {
    params.set("category", state.category);
  }
  params.set("sort", state.sort);

  let data;
  try {
    data = await api(`/api/library?${params.toString()}`);
  } catch (err) {
    if (seq === state.librarySeq) showToast(err.message || "Could not load library.");
    return;
  }
  if (seq !== state.librarySeq) return;
  state.clips = data.clips || [];
  state.games = data.games || [];

  const gameNames = state.games.map((g) => (typeof g === "string" ? g : g.game));
  if (state.game !== "all" && !gameNames.includes(state.game)) {
    state.game = "all";
    if (!retried) {
      return loadLibrary(true);
    }
  }

  const visibleIds = new Set(state.clips.map((c) => c.id));
  for (const id of [...state.selectedIds]) {
    if (!visibleIds.has(id)) {
      state.selectedIds.delete(id);
    }
  }
  $("mergeCount").textContent = `${state.selectedIds.size} selected`;

  const sel = $("gameFilter");
  const prevVal = state.game;
  sel.innerHTML = `<option value="all">All Games</option>` +
    state.games.map((g) => `<option value="${escapeHtml(g.game)}">${escapeHtml(g.game)} (${g.count})</option>`).join("");
  sel.value = [...sel.options].some((o) => o.value === prevVal) ? prevVal : "all";

  renderLibrary();

  if (state.currentClip && state.search === "" && state.game === "all" && state.category === "all") {
    if (!visibleIds.has(state.currentClip.id)) {
      state.currentClip = null;
      detachEditorVideo();
      state.resumePlayheadTime = null;
      $("editorWorkspace").classList.add("hidden");
      $("editorEmpty").classList.remove("hidden");
    }
  }
}

function renderLibrary() {
  const grid = $("clipGrid");
  const empty = $("emptyLibrary");

  if (!state.clips.length) {
    grid.innerHTML = "";
    empty.classList.remove("hidden");
    const hasFilter = Boolean(state.search || state.game !== "all" || state.category !== "all");
    const onboardingEl = $("emptyOnboarding");
    const filteredEl = $("emptyFiltered");
    if (onboardingEl && filteredEl) {
      onboardingEl.classList.toggle("hidden", hasFilter);
      filteredEl.classList.toggle("hidden", !hasFilter);
    }
    return;
  }
  empty.classList.add("hidden");

  grid.innerHTML = state.clips.map((c) => {
    const isSel = state.selectedIds.has(c.id);
    const resTag = c.height ? `${c.height}p${c.fps ? " " + Math.round(c.fps) + "fps" : ""}` : "";
    return `
      <div class="clip-card ${isSel ? "selected" : ""}" data-id="${c.id}">
        <div class="thumb-box" onclick="onClipThumbClick('${c.id}')">
          <img src="/api/clips/${c.id}/thumbnail?v=${c.size_bytes || 0}_${Math.round((c.duration || 0) * 10)}" alt="" loading="lazy" onerror="this.style.display='none'" />
          ${resTag ? `<span class="thumb-res">${escapeHtml(resTag)}</span>` : ""}
          <span class="thumb-badge">${fmtDurationShort(c.duration)}</span>
          ${state.selectMode ? `<div class="select-check">${isSel ? "&#10003;" : ""}</div>` : ""}
        </div>
        <div class="clip-body">
          <div class="clip-title-row">
            <div class="clip-title" title="${escapeHtml(c.title)}" onclick="openEditor('${c.id}')">${escapeHtml(c.title)}</div>
            <button class="icon-btn ${c.favorite ? "fav-on" : ""}" title="Favorite" onclick="toggleFavorite('${c.id}', ${!c.favorite})">
              ${c.favorite ? "&#9733;" : "&#9734;"}
            </button>
          </div>
          <div class="clip-meta">
            <span class="game-tag" title="${escapeHtml(c.game)}">${escapeHtml(c.game)}</span>
            <span>${fmtBytes(c.size_bytes)} &middot; ${fmtDate(c.created_at)}</span>
          </div>
          <div class="clip-actions">
            <button class="btn btn-secondary btn-sm" onclick="openEditor('${c.id}')">Edit / Trim</button>
            <button class="btn btn-ghost btn-sm" onclick="revealClip('${c.id}')" title="Show in Explorer">Folder</button>
            <button class="btn btn-ghost btn-sm" onclick="deleteClip('${c.id}')" title="Delete clip">Delete</button>
          </div>
        </div>
      </div>
    `;
  }).join("");
}

function onClipThumbClick(clipId) {
  if (state.selectMode) {
    if (state.selectedIds.has(clipId)) state.selectedIds.delete(clipId);
    else state.selectedIds.add(clipId);
    $("mergeCount").textContent = `${state.selectedIds.size} selected`;
    renderLibrary();
  } else {
    openEditor(clipId);
  }
}

async function toggleFavorite(clipId, favVal) {
  try {
    const res = await api(`/api/clips/${clipId}`, {
      method: "PATCH",
      body: JSON.stringify({ favorite: favVal }),
    });
    if (res && res.ok && res.clip && state.currentClip && state.currentClip.id === clipId) {
      state.currentClip.favorite = res.clip.favorite;
      updateEditorFavButton(res.clip.favorite);
    }
    await loadLibrary();
  } catch (err) {
    showToast(err.message || "Could not update favorite.");
  }
}

async function revealClip(clipId) {
  try {
    const res = await api(`/api/clips/${clipId}/reveal`, { method: "POST" });
    if (res && res.ok === false) showToast(res.error || "Could not open folder.");
  } catch (err) {
    showToast(err.message || "Could not open folder.");
  }
}

async function deleteClip(clipId) {
  const clip = state.clips.find((c) => c.id === clipId);
  if (!confirm(`Delete "${clip ? clip.title : "this clip"}" from disk?`)) return;
  try {
    if (state.currentClip && state.currentClip.id === clipId) {
      detachEditorVideo();
      await new Promise((r) => setTimeout(r, 80));
    }
    const res = await api(`/api/clips/${clipId}`, { method: "DELETE" });
    if (res.ok) {
      showToast("Clip deleted.");
      state.selectedIds.delete(clipId);
      $("mergeCount").textContent = `${state.selectedIds.size} selected`;
      if (state.currentClip && state.currentClip.id === clipId) {
        state.currentClip = null;
        state.resumePlayheadTime = null;
        $("editorWorkspace").classList.add("hidden");
        $("editorEmpty").classList.remove("hidden");
      }
      await loadLibrary();
      pollStatus();
    } else {
      showToast(res.error || "Could not delete clip.");
    }
  } catch (err) {
    showToast(err.message || "Could not delete clip.");
  }
}

/* ---------------- EDITOR & TRIMMER ---------------- */
function stopPlayheadLoop() {
  if (state.playheadRaf) {
    cancelAnimationFrame(state.playheadRaf);
    state.playheadRaf = null;
  }
}

function startPlayheadLoop() {
  stopPlayheadLoop();
  const video = $("editorVideo");
  const tick = () => {
    if (!video || video.paused || state.dragging) {
      state.playheadRaf = null;
      return;
    }
    const t = video.currentTime;
    if (!video.seeking && $("chkLoopSelection").checked && state.trimEnd > state.trimStart + 0.05 && t >= state.trimEnd - 0.03) {
      video.currentTime = state.trimStart;
      state.playheadTime = state.trimStart;
      updatePlayheadUI(state.trimStart);
    } else {
      state.playheadTime = t;
      updatePlayheadUI(t);
    }
    state.playheadRaf = requestAnimationFrame(tick);
  };
  state.playheadRaf = requestAnimationFrame(tick);
}

function seekVideoExact(targetTime) {
  const video = $("editorVideo");
  const clamped = Math.max(0, Math.min(state.duration || 0, Number(targetTime) || 0));
  state.playheadTime = clamped;
  updatePlayheadUI(clamped);
  if (video && video.readyState >= 1) {
    video.currentTime = clamped;
  }
}

function schedulePreviewSeek(targetTime) {
  const video = $("editorVideo");
  state.dragTargetTime = Math.max(0, Math.min(state.duration || 0, Number(targetTime) || 0));
  if (!video || video.readyState < 1) return;

  const now = performance.now();
  const elapsed = now - state.lastSeekTs;

  const doSeek = () => {
    if (!state.dragging || !video || video.readyState < 1) return;
    if (video.seeking) {
      if (state.seekRetries >= 12) return;
      state.seekRetries += 1;
      clearTimeout(state.pendingSeekTimer);
      state.pendingSeekTimer = setTimeout(doSeek, 70);
      return;
    }
    state.seekRetries = 0;
    state.lastSeekTs = performance.now();
    const t = state.dragTargetTime;
    state.lastSeekTarget = t;
    if (typeof video.fastSeek === "function") {
      try {
        video.fastSeek(t);
        return;
      } catch (e) {
        // Fallback to currentTime
      }
    }
    video.currentTime = t;
  };

  if (!video.seeking && elapsed >= 110) {
    clearTimeout(state.pendingSeekTimer);
    doSeek();
  } else {
    clearTimeout(state.pendingSeekTimer);
    state.pendingSeekTimer = setTimeout(doSeek, Math.max(40, 110 - elapsed));
  }
}

async function openEditor(clipId) {
  let clip;
  try {
    clip = await api(`/api/clips/${clipId}`);
  } catch (err) {
    showToast(err.message || "Could not load clip.");
    return;
  }
  if (!clip || clip.error) {
    showToast("Could not load clip.");
    return;
  }
  detachEditorVideo();
  state.resumePlayheadTime = null;
  state.lastSeekTarget = null;
  state.seekRetries = 0;
  state.currentClip = null;
  state.filmstripLoadedFor = null;
  switchView("editor");
  state.currentClip = clip;

  $("editorEmpty").classList.add("hidden");
  $("editorWorkspace").classList.remove("hidden");

  $("editTitle").value = clip.title || "";
  $("editGame").value = clip.game || "";
  $("editTags").value = (clip.tags || []).join(", ");
  $("editNotes").value = clip.notes || "";
  $("exportTitle").value = "";
  $("exportStatus").textContent = "";
  $("exportOverwrite").checked = false;
  $("exportMute").checked = false;
  $("exportVolume").value = "100";
  $("volLabel").textContent = "100%";
  $("exportFadeIn").value = "0";
  $("exportFadeOut").value = "0";
  $("videoBuffering").classList.add("hidden");

  const defaultPreset = (state.settings && state.settings.default_export_preset) || "discord_10mb";
  const presetSel = $("exportPreset");
  presetSel.value = [...presetSel.options].some((o) => o.value === defaultPreset) ? defaultPreset : "discord_10mb";
  $("chkLoopSelection").checked = !state.settings || state.settings.default_loop_trim !== false;

  updateEditorFavButton(clip.favorite);
  applyEditorAudio();

  // Clear old filmstrip while the new video loads first (avoids competing with video stream)
  $("timelineFilmstrip").style.backgroundImage = "none";

  state.duration = clip.duration || 0;
  state.trimStart = 0;
  state.trimEnd = state.duration;
  state.playheadTime = 0;
  updateTimelineUI();
  updatePlayheadUI(0);

  const video = $("editorVideo");
  video.pause();
  video.src = `/api/clips/${clip.id}/stream?v=${Date.now()}`;
  video.load();
  if (state.settings && state.settings.editor_autoplay) {
    video.play().catch(() => {});
  }
}

function updateEditorFavButton(isFav) {
  const btn = $("btnEditorFav");
  btn.innerHTML = isFav ? "&#9733;" : "&#9734;";
  btn.classList.toggle("fav-on", !!isFav);
}

function updateTimelineUI() {
  const dur = Math.max(state.duration, 0.01);
  const startPct = Math.max(0, Math.min(100, (state.trimStart / dur) * 100));
  const endPct = Math.max(startPct, Math.min(100, (state.trimEnd / dur) * 100));

  $("shadeLeft").style.width = `${startPct}%`;
  $("shadeRight").style.width = `${100 - endPct}%`;
  $("trimSelection").style.left = `${startPct}%`;
  $("trimSelection").style.width = `${Math.max(0, endPct - startPct)}%`;

  $("trimInReadout").textContent = fmtTime(state.trimStart);
  $("trimOutReadout").textContent = fmtTime(state.trimEnd);
  $("trimDurReadout").textContent = fmtTime(Math.max(0, state.trimEnd - state.trimStart));
  $("timeTotal").textContent = fmtTime(state.duration);
}

function updatePlayheadUI(currentTime) {
  const dur = Math.max(state.duration, 0.01);
  const pct = Math.max(0, Math.min(100, (currentTime / dur) * 100));
  $("playhead").style.left = `${pct}%`;
  $("timeCurrent").textContent = fmtTime(currentTime);
}

function timelineClientXToTime(clientX) {
  const rect = $("timelineTrack").getBoundingClientRect();
  if (!rect.width) return 0;
  const ratio = Math.max(0, Math.min(1, (clientX - rect.left) / rect.width));
  return ratio * state.duration;
}

function setupEditorEvents() {
  const video = $("editorVideo");
  applyEditorAudio();

  video.addEventListener("loadedmetadata", () => {
    if (video.duration && isFinite(video.duration)) {
      const wasFull = state.trimEnd <= 0 || Math.abs(state.trimEnd - state.duration) < 0.15;
      state.duration = video.duration;
      if (wasFull || state.trimEnd > state.duration) {
        state.trimEnd = state.duration;
      }
      if (state.trimStart >= state.trimEnd) {
        state.trimStart = 0;
      }
      updateTimelineUI();
    }
    if (state.resumePlayheadTime !== null && Number.isFinite(state.resumePlayheadTime)) {
      const target = Math.max(0, Math.min(state.duration || video.duration || 0, state.resumePlayheadTime));
      state.resumePlayheadTime = null;
      video.currentTime = target;
      state.playheadTime = target;
      updatePlayheadUI(target);
    }
    applyEditorAudio();
    // Load filmstrip after metadata so it never competes with initial video buffering
    if (state.currentClip && state.filmstripLoadedFor !== state.currentClip.id) {
      state.filmstripLoadedFor = state.currentClip.id;
      const cid = state.currentClip.id;
      setTimeout(() => {
        if (state.currentClip && state.currentClip.id === cid) {
          $("timelineFilmstrip").style.backgroundImage = `url('/api/clips/${cid}/filmstrip?v=${Date.now()}')`;
        }
      }, 150);
    }
  });

  video.addEventListener("waiting", () => { $("videoBuffering").classList.remove("hidden"); });
  video.addEventListener("canplay", () => { $("videoBuffering").classList.add("hidden"); });
  video.addEventListener("playing", () => { $("videoBuffering").classList.add("hidden"); });
  video.addEventListener("seeked", () => {
    $("videoBuffering").classList.add("hidden");
    if (
      state.dragging &&
      Number.isFinite(state.dragTargetTime) &&
      state.lastSeekTarget !== null &&
      Math.abs(state.dragTargetTime - state.lastSeekTarget) > 0.06
    ) {
      schedulePreviewSeek(state.dragTargetTime);
    } else if (!state.dragging) {
      state.playheadTime = video.currentTime;
      updatePlayheadUI(video.currentTime);
    }
  });
  video.addEventListener("ended", () => {
    if ($("chkLoopSelection").checked && state.trimEnd > state.trimStart + 0.05) {
      video.currentTime = state.trimStart;
      video.play().catch(() => {});
    }
  });

  video.addEventListener("timeupdate", () => {
    if (state.dragging) return;
    state.playheadTime = video.currentTime;
    updatePlayheadUI(video.currentTime);
    if (!video.seeking && $("chkLoopSelection").checked && !video.paused && state.trimEnd > state.trimStart + 0.05) {
      if (video.currentTime >= state.trimEnd - 0.03) {
        video.currentTime = state.trimStart;
      }
    }
  });

  video.addEventListener("play", () => {
    $("btnPlayPause").textContent = "Pause";
    applyEditorAudio();
    startPlayheadLoop();
  });

  video.addEventListener("pause", () => {
    $("btnPlayPause").textContent = "Play";
    stopPlayheadLoop();
  });

  $("btnPlayPause").addEventListener("click", () => {
    if (video.paused) {
      const cur = getCurrentTime();
      if ($("chkLoopSelection").checked && (cur < state.trimStart - 0.02 || cur >= state.trimEnd - 0.08)) {
        seekVideoExact(state.trimStart);
      } else if (cur >= state.duration - 0.08) {
        seekVideoExact(0);
      }
      applyEditorAudio();
      video.play().catch(() => {});
    } else {
      video.pause();
    }
  });

  $("btnPlayerMute").addEventListener("click", (e) => {
    const exportMuteEl = $("exportMute");
    const exportVolEl = $("exportVolume");
    let unmutedAny = false;
    if (exportMuteEl && exportMuteEl.checked) {
      exportMuteEl.checked = false;
      unmutedAny = true;
    }
    if (exportVolEl && Number(exportVolEl.value) === 0) {
      exportVolEl.value = "100";
      $("volLabel").textContent = "100%";
      unmutedAny = true;
    }
    if (state.playerVolume === 0) {
      state.playerVolume = 0.5;
      try {
        localStorage.setItem("clipdeck_player_vol", String(state.playerVolume));
      } catch (_) {}
      unmutedAny = true;
    }
    state.playerMuted = unmutedAny ? false : !state.playerMuted;
    applyEditorAudio();
    if (e.currentTarget) e.currentTarget.blur();
  });

  $("playerVolume").addEventListener("input", (e) => {
    state.playerVolume = Math.max(0, Math.min(1, Number(e.target.value) / 100));
    if (state.playerVolume > 0 && state.playerMuted) {
      state.playerMuted = false;
    }
    try {
      localStorage.setItem("clipdeck_player_vol", String(state.playerVolume));
    } catch (_) {}
    applyEditorAudio();
  });

  $("playerVolume").addEventListener("change", (e) => e.target.blur());

  const stepFrame = (delta) => {
    const fps = (state.currentClip && state.currentClip.fps) ? state.currentClip.fps : 60;
    video.pause();
    seekVideoExact(getCurrentTime() + delta / fps);
  };

  $("btnStepBackFrame").addEventListener("click", () => stepFrame(-1));
  $("btnStepFwdFrame").addEventListener("click", () => stepFrame(1));
  $("btnStepBackSec").addEventListener("click", () => seekVideoExact(getCurrentTime() - 1));
  $("btnStepFwdSec").addEventListener("click", () => seekVideoExact(getCurrentTime() + 1));

  $("btnSetIn").addEventListener("click", () => {
    const cur = getCurrentTime();
    state.trimStart = Math.max(0, Math.min(cur, state.trimEnd - 0.1));
    updateTimelineUI();
  });

  $("btnSetOut").addEventListener("click", () => {
    const cur = getCurrentTime();
    state.trimEnd = Math.min(state.duration, Math.max(cur, state.trimStart + 0.1));
    updateTimelineUI();
  });

  $("btnJumpIn").addEventListener("click", () => {
    video.pause();
    seekVideoExact(state.trimStart);
  });

  $("btnJumpOut").addEventListener("click", () => {
    video.pause();
    seekVideoExact(state.trimEnd);
  });

  $("btnResetTrim").addEventListener("click", () => {
    state.trimStart = 0;
    state.trimEnd = state.duration;
    updateTimelineUI();
    seekVideoExact(0);
  });

  // Pointer-capture drag handlers (zero-lag 144Hz visual drag + throttled preview seek)
  const beginDrag = (mode, e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    video.pause();
    state.dragging = mode;
    const rect = $("timelineTrack").getBoundingClientRect();
    const dur = Math.max(state.duration, 0.01);
    if (mode === "start" && rect.width) {
      const edgeX = rect.left + (state.trimStart / dur) * rect.width;
      state.dragGrabOffsetX = e.clientX - edgeX;
    } else if (mode === "end" && rect.width) {
      const edgeX = rect.left + (state.trimEnd / dur) * rect.width;
      state.dragGrabOffsetX = e.clientX - edgeX;
    } else {
      state.dragGrabOffsetX = 0;
    }
    if (e.currentTarget && e.currentTarget.setPointerCapture) {
      try { e.currentTarget.setPointerCapture(e.pointerId); } catch (_) {}
    }
    if (mode === "playhead") {
      const t = timelineClientXToTime(e.clientX);
      state.playheadTime = t;
      updatePlayheadUI(t);
      schedulePreviewSeek(t);
    }
  };

  const moveDrag = (e) => {
    if (!state.dragging) return;
    const t = timelineClientXToTime(e.clientX - state.dragGrabOffsetX);
    if (state.dragging === "start") {
      state.trimStart = Math.max(0, Math.min(t, state.trimEnd - 0.15));
      state.playheadTime = state.trimStart;
      updateTimelineUI();
      updatePlayheadUI(state.trimStart);
      schedulePreviewSeek(state.trimStart);
    } else if (state.dragging === "end") {
      state.trimEnd = Math.min(state.duration, Math.max(t, state.trimStart + 0.15));
      state.playheadTime = state.trimEnd;
      updateTimelineUI();
      updatePlayheadUI(state.trimEnd);
      schedulePreviewSeek(state.trimEnd);
    } else if (state.dragging === "playhead") {
      state.playheadTime = t;
      updatePlayheadUI(t);
      schedulePreviewSeek(t);
    }
  };

  const endDrag = () => {
    if (!state.dragging) return;
    const mode = state.dragging;
    state.dragging = null;
    state.dragGrabOffsetX = 0;
    clearTimeout(state.pendingSeekTimer);
    if (mode === "start") {
      seekVideoExact(state.trimStart);
    } else if (mode === "end") {
      seekVideoExact(state.trimEnd);
    } else {
      seekVideoExact(state.playheadTime);
    }
  };

  $("handleStart").addEventListener("pointerdown", (e) => beginDrag("start", e));
  $("handleEnd").addEventListener("pointerdown", (e) => beginDrag("end", e));
  $("timelineTrack").addEventListener("pointerdown", (e) => {
    if (e.target === $("handleStart") || e.target === $("handleEnd")) return;
    beginDrag("playhead", e);
  });

  window.addEventListener("pointermove", moveDrag);
  window.addEventListener("pointerup", endDrag);
  window.addEventListener("pointercancel", endDrag);

  window.addEventListener("keydown", (e) => {
    if (state.view !== "editor" || !state.currentClip) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const el = document.activeElement;
    const tag = el ? el.tagName : "";
    const isTextInput =
      tag === "TEXTAREA" ||
      tag === "SELECT" ||
      (tag === "INPUT" && !["checkbox", "range", "button", "submit"].includes((el.type || "").toLowerCase()));
    if (isTextInput) return;

    if (
      el &&
      el.tagName === "INPUT" &&
      (el.type || "").toLowerCase() === "range" &&
      (e.key === "ArrowLeft" || e.key === "ArrowRight")
    ) {
      return;
    }

    if (e.code === "Space") {
      e.preventDefault();
      if (el && (el.tagName === "INPUT" || el.tagName === "BUTTON")) el.blur();
      $("btnPlayPause").click();
    } else if (e.key === "m" || e.key === "M") {
      $("btnPlayerMute").click();
    } else if (e.key === "i" || e.key === "I") {
      $("btnSetIn").click();
    } else if (e.key === "o" || e.key === "O") {
      $("btnSetOut").click();
    } else if (e.key === ",") {
      stepFrame(-1);
    } else if (e.key === ".") {
      stepFrame(1);
    } else if (e.key === "ArrowLeft") {
      e.preventDefault();
      seekVideoExact(getCurrentTime() - 1);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      seekVideoExact(getCurrentTime() + 1);
    }
  });

  $("chkLoopSelection").addEventListener("change", (e) => e.target.blur());
  $("exportMute").addEventListener("change", (e) => {
    applyEditorAudio();
    e.target.blur();
  });
  $("exportOverwrite").addEventListener("change", (e) => e.target.blur());
  $("exportVolume").addEventListener("input", (e) => {
    $("volLabel").textContent = `${e.target.value}%`;
    applyEditorAudio();
  });
  $("exportVolume").addEventListener("change", (e) => e.target.blur());

  $("btnEditorFav").addEventListener("click", async () => {
    if (!state.currentClip) return;
    const next = !state.currentClip.favorite;
    try {
      const res = await api(`/api/clips/${state.currentClip.id}`, {
        method: "PATCH",
        body: JSON.stringify({ favorite: next }),
      });
      if (res.ok) {
        state.currentClip = res.clip;
        updateEditorFavButton(res.clip.favorite);
      } else {
        showToast(res.error || "Could not update favorite.");
      }
    } catch (err) {
      showToast(err.message || "Could not update favorite.");
    }
  });

  $("btnEditorReveal").addEventListener("click", () => {
    if (state.currentClip) revealClip(state.currentClip.id);
  });

  $("btnSaveMeta").addEventListener("click", async () => {
    if (!state.currentClip) return;
    try {
      const res = await api(`/api/clips/${state.currentClip.id}`, {
        method: "PATCH",
        body: JSON.stringify({
          title: $("editTitle").value,
          game: $("editGame").value,
          tags: $("editTags").value,
          notes: $("editNotes").value,
        }),
      });
      if (res.ok) {
        state.currentClip = res.clip;
        showToast("Clip details saved.");
      } else {
        showToast(res.error || "Could not save clip details.");
      }
    } catch (err) {
      showToast(err.message || "Could not save clip details.");
    }
  });

  $("btnExportTrim").addEventListener("click", async () => {
    if (!state.currentClip) return;
    const clipId = state.currentClip.id;
    const preset = $("exportPreset").value;
    const overwrite = preset !== "gif" && $("exportOverwrite").checked;
    const btn = $("btnExportTrim");
    const statusEl = $("exportStatus");
    btn.disabled = true;
    statusEl.textContent = "Exporting clip with FFmpeg...";

    try {
      if (overwrite) {
        detachEditorVideo();
        await new Promise((r) => setTimeout(r, 80));
      }
      const res = await api(`/api/clips/${clipId}/trim`, {
        method: "POST",
        body: JSON.stringify({
          start: state.trimStart,
          end: state.trimEnd,
          preset,
          title: $("exportTitle").value,
          mute: $("exportMute").checked,
          overwrite,
          volume: Number($("exportVolume").value) / 100,
          fade_in: Number($("exportFadeIn").value) || 0,
          fade_out: Number($("exportFadeOut").value) || 0,
        }),
      });
      if (!res.ok) {
        const errMsg = `Error: ${res.error || "Export failed"}`;
        if (state.currentClip && state.currentClip.id === clipId) {
          statusEl.textContent = errMsg;
        }
        showToast(res.error || "Export failed.");
        if (overwrite && state.currentClip && state.currentClip.id === clipId && state.view === "editor") {
          const video = $("editorVideo");
          if (video) {
            video.src = `/api/clips/${clipId}/stream?v=${Date.now()}`;
            video.load();
          }
        }
      } else if (res.is_gif) {
        if (state.currentClip && state.currentClip.id === clipId) {
          statusEl.textContent = `GIF saved (${fmtBytes(res.size_bytes)}): ${res.output_path}`;
        }
        showToast("GIF exported to your clips folder.");
      } else {
        const exportedId = res.clip.id;
        const savedMsg = `Saved "${res.clip.title}" (${fmtBytes(res.clip.size_bytes)})`;
        const renderExportActions = () => {
          statusEl.textContent = "";
          const msgSpan = document.createElement("span");
          msgSpan.textContent = savedMsg + " ";
          statusEl.appendChild(msgSpan);

          const actionsWrap = document.createElement("div");
          actionsWrap.style.display = "flex";
          actionsWrap.style.gap = "8px";
          actionsWrap.style.marginTop = "6px";
          actionsWrap.style.flexWrap = "wrap";

          const btnCopy = document.createElement("button");
          btnCopy.type = "button";
          btnCopy.className = "btn btn-primary btn-sm";
          btnCopy.textContent = "Copy File (Paste in Discord)";
          btnCopy.addEventListener("click", async () => {
            try {
              const cr = await api(`/api/clips/${exportedId}/copy-file`, { method: "POST" });
              if (cr.ok) showToast("Copied exported MP4! Press Ctrl+V in Discord to paste.");
              else showToast(cr.error || "Could not copy file.");
            } catch (e) {
              showToast(e.message || "Could not copy file.");
            }
          });

          const btnShow = document.createElement("button");
          btnShow.type = "button";
          btnShow.className = "btn btn-secondary btn-sm";
          btnShow.textContent = "Show Export in Folder";
          btnShow.addEventListener("click", () => revealClip(exportedId));

          actionsWrap.appendChild(btnCopy);
          actionsWrap.appendChild(btnShow);
          statusEl.appendChild(actionsWrap);
        };
        if (state.currentClip && state.currentClip.id === clipId) {
          renderExportActions();
        }
        showToast("Export ready! Use Copy File to paste straight into Discord.");
        pollStatus();
        if (overwrite && state.currentClip && state.currentClip.id === clipId) {
          if (state.view === "editor") {
            await openEditor(exportedId);
            if (state.currentClip && state.currentClip.id === exportedId) {
              renderExportActions();
            }
          } else {
            state.currentClip = res.clip;
            state.duration = res.clip.duration || 0;
            state.trimStart = 0;
            state.trimEnd = state.duration;
            state.playheadTime = 0;
            state.resumePlayheadTime = null;
            state.filmstripLoadedFor = null;
            $("timelineFilmstrip").style.backgroundImage = "none";
            updateTimelineUI();
            updatePlayheadUI(0);
            if (state.view === "library") loadLibrary();
          }
        } else if (state.view === "library") {
          loadLibrary();
        }
      }
    } catch (err) {
      if (state.currentClip && state.currentClip.id === clipId) {
        statusEl.textContent = `Error: ${err.message}`;
      }
      showToast(err.message || "Export failed.");
      if (overwrite && state.currentClip && state.currentClip.id === clipId && state.view === "editor") {
        const video = $("editorVideo");
        if (video) {
          video.src = `/api/clips/${clipId}/stream?v=${Date.now()}`;
          video.load();
        }
      }
    } finally {
      btn.disabled = false;
    }
  });
}

/* ---------------- CAPTURE CONTROLS ---------------- */
let bufferToggleInFlight = false;
async function toggleBuffer() {
  if (bufferToggleInFlight) return;
  bufferToggleInFlight = true;
  const btns = [$("btnQuickBuffer"), $("btnEmptyStart"), $("btnCapToggleBuffer")].filter(Boolean);
  btns.forEach((b) => { b.disabled = true; });
  try {
    const active = state.status && state.status.recorder && state.status.recorder.buffer_active;
    const res = await api(active ? "/api/recorder/buffer/stop" : "/api/recorder/buffer/start", { method: "POST" });
    if (!res.ok) showToast(res.error || "Buffer toggle failed.");
    else showToast(res.message || (active ? "Buffer stopped." : "Buffer started."));
    await pollStatus();
    schedulePoll();
  } catch (err) {
    showToast(err.message || "Buffer toggle failed.");
  } finally {
    btns.forEach((b) => { b.disabled = false; });
    bufferToggleInFlight = false;
  }
}

let saveReplayInFlight = false;
async function saveReplayNow() {
  if (saveReplayInFlight) return;
  saveReplayInFlight = true;
  const btns = [$("btnQuickSave"), $("btnCapSaveReplay")].filter(Boolean);
  btns.forEach((b) => { b.disabled = true; });
  try {
    const res = await api("/api/recorder/save-replay", { method: "POST" });
    if (!res.ok) {
      showToast(res.error || "Could not save replay.");
    } else {
      showToast(`Saved clip: ${res.clip.title}`);
      pollStatus();
      if (state.view === "library") loadLibrary();
    }
  } catch (err) {
    showToast(err.message || "Could not save replay.");
  } finally {
    btns.forEach((b) => { b.disabled = false; });
    saveReplayInFlight = false;
  }
}

let manualRecInFlight = false;
async function toggleManualRec() {
  if (manualRecInFlight) return;
  manualRecInFlight = true;
  const btn = $("btnCapToggleManual");
  if (btn) btn.disabled = true;
  try {
    const active = state.status && state.status.recorder && state.status.recorder.recording_active;
    const res = await api(active ? "/api/recorder/manual/stop" : "/api/recorder/manual/start", { method: "POST" });
    if (!res.ok) {
      showToast(res.error || "Recording error.");
    } else if (active && res.clip) {
      showToast(`Recording saved: ${res.clip.title}`);
      if (state.view === "library") loadLibrary();
    } else {
      showToast(res.message || "Recording started.");
    }
    await pollStatus();
    schedulePoll();
  } catch (err) {
    showToast(err.message || "Recording error.");
  } finally {
    if (btn) btn.disabled = false;
    manualRecInFlight = false;
  }
}

/* ---------------- SETTINGS & 3-CHANNEL WASAPI AUDIO ---------------- */
function renderAudioSelects(selGame, selChat, selMic) {
  const showAll = $("setShowAllAudio").checked;
  const gameList = showAll ? state.audioGroups.all : state.audioGroups.game;
  const chatList = showAll ? state.audioGroups.all : state.audioGroups.chat;
  const micList = showAll ? state.audioGroups.all : state.audioGroups.mic;

  const allById = new Map((state.audioGroups.all || []).map((d) => [d.id, d]));
  const buildOpts = (list, selectedId, savedName, emptyLabel) => {
    const items = [`<option value="">${emptyLabel}</option>`];
    const seen = new Set();
    for (const d of list) {
      if (seen.has(d.id)) continue;
      seen.add(d.id);
      const tag = d.is_virtual ? "[Bus] " : (d.flow === "capture" ? "[Mic] " : "[Out] ");
      items.push(`<option value="${escapeHtml(d.id)}">${escapeHtml(tag + d.name)}</option>`);
    }
    if (selectedId && !seen.has(selectedId)) {
      const known = allById.get(selectedId);
      let label = selectedId;
      if (known && known.name) {
        const tag = known.is_virtual ? "[Bus] " : (known.flow === "capture" ? "[Mic] " : "[Out] ");
        label = tag + known.name;
      } else if (savedName) {
        label = `[Offline] ${savedName}`;
      }
      items.push(`<option value="${escapeHtml(selectedId)}">${escapeHtml(label)}</option>`);
    }
    return items.join("");
  };

  const s = state.settings || {};
  $("setGameAudio").innerHTML = buildOpts(gameList, selGame, s.game_audio_device_name || "", "None");
  $("setGameAudio").value = selGame || "";

  $("setChatAudio").innerHTML = buildOpts(chatList, selChat, s.chat_audio_device_name || "", "None");
  $("setChatAudio").value = selChat || "";

  $("setMicAudio").innerHTML = buildOpts(micList, selMic, s.mic_audio_device_name || "", "None");
  $("setMicAudio").value = selMic || "";

  const vCount = (state.audioGroups.game || []).filter((d) => d.is_virtual).length;
  $("audioHint").textContent = `Detected ${state.audioGroups.game.length} playback buses (${vCount} virtual cables) and ${state.audioGroups.mic.length} microphones via WASAPI.`;
}

function autoMatchAudioBuses() {
  const buses = state.audioGroups.game || [];
  const mics = state.audioGroups.mic || [];

  const findBy = (list, pred) => list.find((d) => pred(d.name.toLowerCase()));

  // Match Game -> VoiceMeeter Input (VAIO, not VAIO3 and not AUX)
  const gameMatch =
    findBy(buses, (n) => n.includes("voicemeeter") && !n.includes("vaio3") && !n.includes("aux")) ||
    findBy(buses, (n) => n.includes("game")) ||
    buses[0];

  // Match Discord Chat -> VM VAIO3 / VAIO3 / Chat / AUX, excluding gameMatch by id or lowercase name
  const chatBuses = (state.audioGroups.chat && state.audioGroups.chat.length) ? state.audioGroups.chat : buses;
  const isNotGame = (d) => !gameMatch || (d.id !== gameMatch.id && d.name.toLowerCase() !== gameMatch.name.toLowerCase());
  const findChatBy = (list, pred) => list.find((d) => isNotGame(d) && pred(d.name.toLowerCase()));
  const chatMatch =
    findChatBy(chatBuses, (n) => n.includes("vaio3")) ||
    findChatBy(chatBuses, (n) => n.includes("chat")) ||
    findChatBy(chatBuses, (n) => n.includes("aux"));

  // Match Mic -> Windows default microphone or first physical microphone
  const micMatch =
    mics.find((d) => d.is_default) ||
    mics[0];

  const matched = [];
  const applySelect = (selId, match, label) => {
    if (!match) return;
    const sel = $(selId);
    const hasOpt = [...sel.options].some((o) => o.value === match.id);
    if (!hasOpt) {
      const opt = document.createElement("option");
      opt.value = match.id;
      const tag = match.is_virtual ? "[Bus] " : (match.flow === "capture" ? "[Mic] " : "[Out] ");
      opt.textContent = tag + match.name;
      sel.appendChild(opt);
    }
    sel.value = match.id;
    matched.push(label);
  };

  applySelect("setGameAudio", gameMatch, "Game");
  applySelect("setChatAudio", chatMatch, "Discord Chat");
  applySelect("setMicAudio", micMatch, "Mic");

  if (!matched.length) {
    showToast("No matching audio devices found. Try Re-scan or Show All Endpoints.");
  } else {
    const listText =
      matched.length === 1
        ? matched[0]
        : matched.length === 2
          ? `${matched[0]} and ${matched[1]}`
          : `${matched.slice(0, -1).join(", ")}, and ${matched[matched.length - 1]}`;
    showToast(`Auto-matched ${listText}. Click Save Settings to apply.`);
  }
}

function setSelectSafe(id, value, fallback) {
  const el = $(id);
  if (!el) return;
  const strVal = String(value);
  if ([...el.options].some((o) => o.value === strVal)) {
    el.value = strVal;
  } else if (fallback !== undefined) {
    el.value = String(fallback);
  }
}

async function loadSettings() {
  const seq = ++state.settingsSeq;
  let data;
  try {
    data = await api("/api/settings");
  } catch (err) {
    if (seq === state.settingsSeq) showToast(err.message || "Could not load settings.");
    return;
  }
  if (seq !== state.settingsSeq) return;
  const s = data.settings || {};
  state.settings = s;
  state.audioGroups = {
    game: data.game_audio_devices || [],
    chat: data.chat_audio_devices || [],
    mic: data.mic_audio_devices || [],
    all: data.all_audio_devices || [],
  };

  $("setClipsDir").value = s.clips_dir || "";
  setSelectSafe("setReplaySec", s.replay_seconds ?? 60, 60);
  setSelectSafe("setFps", s.fps ?? 60, 60);
  setSelectSafe("setResolution", s.resolution || "native", "native");
  $("setBitrate").value = String(s.video_bitrate_kbps || 16000);
  setSelectSafe("setEncoder", s.encoder || "auto", "auto");
  setSelectSafe("setBackend", s.capture_backend || "auto", "auto");
  $("setZeroCopy").checked = s.zero_copy_gpu !== false;
  $("setLowPriority").checked = Boolean(s.low_priority_capture);
  $("setCaptureAudio").checked = s.capture_audio !== false;
  $("setMicVoiceBoost").checked = s.mic_voice_boost !== false;
  $("setDuckGame").checked = !!s.duck_game_on_mic;
  $("setShowAllAudio").checked = !!s.show_all_audio_devices;
  $("setHkSave").value = s.hotkey_save_replay || "Alt+F10";
  $("setHkRec").value = s.hotkey_toggle_record || "Alt+F9";
  $("setSoundCue").checked = s.play_sound_cue !== false;
  $("setAutoStart").checked = !!s.auto_start_buffer;

  // v1.5.0 Notification Sound
  setSelectSafe("setSoundStyle", s.sound_cue_style || s.sound_style || "soft_chime", "soft_chime");
  const rawSoundVol = s.sound_cue_volume ?? s.sound_volume ?? 0.25;
  const soundVolPct = Math.max(0, Math.min(100, rawSoundVol > 1 ? Math.round(rawSoundVol) : Math.round(rawSoundVol * 100)));
  $("setSoundVol").value = String(soundVolPct);
  $("soundVolLabel").textContent = `${soundVolPct}%`;

  // v1.5.0 Advanced Capture & Video
  setSelectSafe("setDisplayIndex", s.display_index ?? 0, 0);
  setSelectSafe("setAudioBitrate", s.audio_bitrate_kbps ?? 192, 192);
  setSelectSafe("setSegmentSec", s.segment_seconds ?? 5, 5);
  setSelectSafe("setEncoderPreset", s.encoder_preset || "speed", "speed");
  $("setDrawMouse").checked = s.draw_mouse !== false;

  // v1.5.0 Storage & Naming
  setSelectSafe("setFilenameTemplate", s.filename_template || "{game}_{date}_{time}", "{game}_{date}_{time}");
  $("setAutoSubfolder").checked = Boolean(s.auto_subfolder_by_game ?? s.auto_subfolder ?? false);
  $("setMaxStorageGb").value = String(s.max_storage_gb ?? 0);

  // v1.5.0 Editor & Theme Defaults
  setSelectSafe("setDefaultPreset", s.default_export_preset || "discord_10mb", "discord_10mb");
  $("setDefaultLoop").checked = s.default_loop_trim !== false;
  $("setEditorAutoplay").checked = Boolean(s.editor_autoplay);
  setSelectSafe("setAccentColor", s.accent_color || "#f97316", "#f97316");
  applyAppearanceSettings(s);

  const gVol = Math.round((s.game_audio_volume ?? 0.75) * 100);
  const cVol = Math.round((s.chat_audio_volume ?? 1.0) * 100);
  const mVol = Math.round((s.mic_audio_volume ?? 1.8) * 100);
  $("setGameVol").value = String(gVol);
  $("gameVolLabel").textContent = `${gVol}%`;
  $("setChatVol").value = String(cVol);
  $("chatVolLabel").textContent = `${cVol}%`;
  $("setMicVol").value = String(mVol);
  $("micVolLabel").textContent = `${mVol}%`;

  $("kbdSave").textContent = s.hotkey_save_replay || "Alt+F10";
  $("emptyHotkey").textContent = s.hotkey_save_replay || "Alt+F10";
  $("capSaveHotkey").textContent = s.hotkey_save_replay || "Alt+F10";
  $("capRecHotkey").textContent = s.hotkey_toggle_record || "Alt+F9";

  renderAudioSelects(s.game_audio_device || "", s.chat_audio_device || "", s.mic_audio_device || "");
}

async function runDiagnostics() {
  const btn = $("btnRunDiagnostics");
  btn.disabled = true;
  btn.textContent = "Testing...";
  try {
    const res = await api("/api/diagnostics");
    const list = $("diagList");
    list.innerHTML = (res.checks || []).map((c) => `
      <div class="diag-item">
        <div>
          <strong>${escapeHtml(c.name)}</strong>
          <div class="muted">${escapeHtml(c.detail)}</div>
        </div>
        <span class="${c.ok ? "diag-ok" : "diag-warn"}">${c.ok ? "OK" : "CHECK"}</span>
      </div>
    `).join("");
    $("diagPanel").classList.remove("hidden");
  } catch (err) {
    showToast(err.message || "Self-test failed.");
  } finally {
    btn.disabled = false;
    btn.textContent = "Run Self-Test";
  }
}

/* ---------------- INIT ---------------- */
document.addEventListener("DOMContentLoaded", () => {
  document.querySelectorAll(".nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });

  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) {
      pollStatus().then(schedulePoll);
    } else {
      clearTimeout(state.pollTimer);
    }
  });

  let searchTimer = null;
  $("searchInput").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      state.search = e.target.value;
      loadLibrary();
    }, 180);
  });

  $("gameFilter").addEventListener("change", (e) => {
    state.game = e.target.value;
    loadLibrary();
  });

  $("sortSelect").addEventListener("change", (e) => {
    state.sort = e.target.value;
    loadLibrary();
  });

  document.querySelectorAll("#categoryChips .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      document.querySelectorAll("#categoryChips .chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      state.category = chip.dataset.cat;
      loadLibrary();
    });
  });

  $("btnSelectMode").addEventListener("click", () => {
    state.selectMode = !state.selectMode;
    state.selectedIds.clear();
    $("mergeBar").classList.toggle("hidden", !state.selectMode);
    $("mergeCount").textContent = "0 selected";
    renderLibrary();
  });

  $("btnCancelMerge").addEventListener("click", () => {
    state.selectMode = false;
    state.selectedIds.clear();
    $("mergeBar").classList.add("hidden");
    renderLibrary();
  });

  $("btnDoMerge").addEventListener("click", async () => {
    if (state.selectedIds.size < 2) {
      showToast("Select at least 2 clips to merge.");
      return;
    }
    const btn = $("btnDoMerge");
    btn.disabled = true;
    showToast("Merging selected clips...");
    try {
      const res = await api("/api/clips/merge", {
        method: "POST",
        body: JSON.stringify({ clip_ids: [...state.selectedIds] }),
      });
      if (res.ok) {
        showToast(`Merged into "${res.clip.title}"`);
        state.selectMode = false;
        state.selectedIds.clear();
        $("mergeBar").classList.add("hidden");
        $("mergeCount").textContent = "0 selected";
        loadLibrary();
        pollStatus();
      } else {
        showToast(res.error || "Merge failed.");
      }
    } catch (err) {
      showToast(err.message || "Merge failed.");
    } finally {
      btn.disabled = false;
    }
  });

  $("btnRescan").addEventListener("click", async () => {
    try {
      const res = await api("/api/library/scan", { method: "POST" });
      showToast(`Library synced (${res.total || 0} clips).`);
      loadLibrary();
      pollStatus();
    } catch (err) {
      showToast(err.message || "Could not sync library.");
    }
  });

  $("btnOpenFolder").addEventListener("click", async () => {
    try {
      await api("/api/open-folder", { method: "POST" });
    } catch (err) {
      showToast(err.message || "Could not open clips folder.");
    }
  });

  const openImport = () => { $("importPath").value = ""; $("importGame").value = ""; $("importModal").classList.remove("hidden"); };
  const closeImport = () => $("importModal").classList.add("hidden");
  $("btnImportOpen").addEventListener("click", openImport);
  $("btnEmptyImport").addEventListener("click", openImport);
  $("btnImportClose").addEventListener("click", closeImport);
  $("btnImportCancel").addEventListener("click", closeImport);
  $("btnImportConfirm").addEventListener("click", async () => {
    const btn = $("btnImportConfirm");
    btn.disabled = true;
    try {
      const res = await api("/api/library/import", {
        method: "POST",
        body: JSON.stringify({ path: $("importPath").value, game: $("importGame").value }),
      });
      if (res.ok) {
        closeImport();
        showToast(`Imported "${res.clip.title}"`);
        loadLibrary();
        pollStatus();
      } else {
        showToast(res.error || "Import failed.");
      }
    } catch (err) {
      showToast(err.message || "Import failed.");
    } finally {
      btn.disabled = false;
    }
  });

  $("btnQuickBuffer").addEventListener("click", toggleBuffer);
  $("btnEmptyStart").addEventListener("click", toggleBuffer);
  $("btnCapToggleBuffer").addEventListener("click", toggleBuffer);
  $("btnQuickSave").addEventListener("click", saveReplayNow);
  $("btnCapSaveReplay").addEventListener("click", saveReplayNow);
  $("btnCapToggleManual").addEventListener("click", toggleManualRec);
  $("btnOpenLastSaved").addEventListener("click", () => {
    if (state.lastSavedClipId) openEditor(state.lastSavedClipId);
  });

  $("setShowAllAudio").addEventListener("change", () => {
    renderAudioSelects($("setGameAudio").value, $("setChatAudio").value, $("setMicAudio").value);
  });
  $("btnRescanAudio").addEventListener("click", async () => {
    try {
      const data = await api("/api/settings");
      const s = data.settings || state.settings || {};
      state.settings = s;
      state.audioGroups = {
        game: data.game_audio_devices || [],
        chat: data.chat_audio_devices || [],
        mic: data.mic_audio_devices || [],
        all: data.all_audio_devices || [],
      };
      const allIds = new Set(state.audioGroups.all.map((d) => d.id));
      const pick = (domVal, srvVal) => {
        if (domVal && allIds.has(domVal)) return domVal;
        if (srvVal && allIds.has(srvVal)) return srvVal;
        return domVal || srvVal || "";
      };
      renderAudioSelects(
        pick($("setGameAudio").value, s.game_audio_device),
        pick($("setChatAudio").value, s.chat_audio_device),
        pick($("setMicAudio").value, s.mic_audio_device),
      );
      showToast("Audio devices re-scanned.");
    } catch (err) {
      showToast(err.message || "Failed to re-scan audio devices.");
    }
  });
  $("btnAutoMatchAudio").addEventListener("click", autoMatchAudioBuses);

  $("setGameVol").addEventListener("input", (e) => { $("gameVolLabel").textContent = `${e.target.value}%`; });
  $("setChatVol").addEventListener("input", (e) => { $("chatVolLabel").textContent = `${e.target.value}%`; });
  $("setMicVol").addEventListener("input", (e) => { $("micVolLabel").textContent = `${e.target.value}%`; });
  $("setSoundVol").addEventListener("input", (e) => { $("soundVolLabel").textContent = `${e.target.value}%`; });

  $("setAccentColor").addEventListener("change", (e) => {
    applyAccentColor(e.target.value);
  });

  // v1.6.0 Click-to-bind hotkey recorder
  const BARE_HOTKEY_KEYS = new Set([
    ...Array.from({ length: 24 }, (_, i) => `F${i + 1}`),
    "Pause", "Insert", "Home", "End", "PageUp", "PageDown", "PrintScreen",
  ]);
  const CODE_TO_KEY = {
    Space: "Space",
    Tab: "Tab",
    Enter: "Enter",
    Backspace: "Backspace",
    Delete: "Delete",
    Insert: "Insert",
    Home: "Home",
    End: "End",
    PageUp: "PageUp",
    PageDown: "PageDown",
    Pause: "Pause",
    PrintScreen: "PrintScreen",
    ArrowUp: "Up",
    ArrowDown: "Down",
    ArrowLeft: "Left",
    ArrowRight: "Right",
    Backquote: "`",
    Minus: "-",
    Equal: "=",
    BracketLeft: "[",
    BracketRight: "]",
    Slash: "/",
  };
  function mapKeyboardEventToKey(e) {
    const code = e.code || "";
    if (/^F([1-9]|1[0-9]|2[0-4])$/.test(code)) return code;
    if (/^Key[A-Z]$/.test(code)) return code.slice(3);
    if (/^Digit[0-9]$/.test(code)) return code.slice(5);
    if (/^Numpad[0-9]$/.test(code)) return code;
    if (CODE_TO_KEY[code]) return CODE_TO_KEY[code];
    return null;
  }
  function bindHotkeyRecorder(inputId) {
    const el = $(inputId);
    if (!el) return;
    let prevVal = "";
    let recording = false;

    const startRecording = () => {
      if (recording) return;
      recording = true;
      prevVal = el.value;
      el.classList.add("recording-hotkey");
      el.value = "Press keys... (Esc to cancel)";
    };
    const cancelRecording = () => {
      if (!recording) return;
      recording = false;
      el.classList.remove("recording-hotkey");
      el.value = prevVal;
    };

    el.addEventListener("click", startRecording);
    el.addEventListener("focus", startRecording);
    el.addEventListener("blur", cancelRecording);
    el.addEventListener("keydown", (e) => {
      if (!recording) return;
      e.preventDefault();
      e.stopPropagation();

      if (e.key === "Escape") {
        cancelRecording();
        el.blur();
        return;
      }

      const mods = [];
      if (e.ctrlKey) mods.push("Ctrl");
      if (e.altKey) mods.push("Alt");
      if (e.shiftKey) mods.push("Shift");
      if (e.metaKey) mods.push("Win");

      if (["Control", "Alt", "AltGraph", "Shift", "Meta", "OS"].includes(e.key)) {
        el.value = mods.length ? `${mods.join("+")}+...` : "Press keys... (Esc to cancel)";
        return;
      }

      const keyName = mapKeyboardEventToKey(e);
      if (!keyName) {
        showToast("Unsupported key for Windows global hotkeys. Try F1-F24, letters, numbers, or arrows.");
        return;
      }
      if (!mods.length && !BARE_HOTKEY_KEYS.has(keyName)) {
        showToast("Hold Ctrl, Alt, or Shift with regular keys (or press F1-F24 alone).");
        return;
      }

      const combo = mods.length ? `${mods.join("+")}+${keyName}` : keyName;
      const otherId = inputId === "setHkSave" ? "setHkRec" : "setHkSave";
      const otherVal = ($(otherId)?.value || "").trim().toLowerCase();
      if (otherVal && otherVal === combo.toLowerCase()) {
        showToast("That hotkey is already assigned to the other action.");
        return;
      }
      recording = false;
      el.classList.remove("recording-hotkey");
      el.value = combo;
      el.blur();
      showToast(`Hotkey set to ${combo}. Click Save Settings to apply.`);
    });
  }
  bindHotkeyRecorder("setHkSave");
  bindHotkeyRecorder("setHkRec");

  $("btnTestSound").addEventListener("click", async () => {
    const btn = $("btnTestSound");
    btn.disabled = true;
    try {
      const res = await api("/api/sound/test", {
        method: "POST",
        body: JSON.stringify({
          style: $("setSoundStyle").value,
          volume: Number($("setSoundVol").value) / 100,
        }),
      });
      if (res && res.ok === false) {
        showToast(res.error || "Could not play test sound.");
      } else {
        showToast("Played test notification sound.");
      }
    } catch (err) {
      showToast(err.message || "Could not play test sound.");
    } finally {
      btn.disabled = false;
    }
  });

  const btnQuitApp = $("btnQuitApp");
  if (btnQuitApp) {
    btnQuitApp.addEventListener("click", async () => {
      if (!confirm("Quit ClipDeck and stop the background replay buffer?")) return;
      try {
        await api("/api/shutdown", { method: "POST" });
      } catch (_) {}
      showToast("ClipDeck is shutting down...");
      setTimeout(() => { try { window.close(); } catch (_) {} }, 300);
    });
  }

  $("btnResetSettings").addEventListener("click", async () => {
    if (!confirm("Reset all ClipDeck settings to their default values?")) return;
    const btn = $("btnResetSettings");
    btn.disabled = true;
    try {
      const res = await api("/api/settings/reset", { method: "POST" });
      if (res && res.ok !== false) {
        if (res.settings) {
          state.settings = res.settings;
          applyAppearanceSettings(res.settings);
        }
        showToast("Settings reset to defaults.");
        await loadSettings();
        pollStatus();
        loadLibrary();
      } else {
        showToast(res.error || "Could not reset settings.");
      }
    } catch (err) {
      showToast(err.message || "Could not reset settings.");
    } finally {
      btn.disabled = false;
    }
  });

  $("btnRunDiagnostics").addEventListener("click", runDiagnostics);
  $("btnCreateShortcut").addEventListener("click", async () => {
    const btn = $("btnCreateShortcut");
    const origLabel = btn.textContent;
    btn.disabled = true;
    btn.textContent = "Creating...";
    try {
      const res = await api("/api/shortcut", { method: "POST" });
      if (res.ok) showToast(res.message || "Desktop shortcut created on your Desktop!");
      else showToast(res.error || "Could not create desktop shortcut.");
    } catch (err) {
      showToast(err.message || "Could not create desktop shortcut.");
    } finally {
      btn.disabled = false;
      btn.textContent = origLabel;
    }
  });
  $("btnDiagClose").addEventListener("click", () => $("diagPanel").classList.add("hidden"));

  $("settingsForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const prevClipsDir = state.settings ? state.settings.clips_dir : "";
    const autoSub = $("setAutoSubfolder").checked;
    const payload = {
      clips_dir: $("setClipsDir").value.trim(),
      replay_seconds: Number($("setReplaySec").value),
      segment_seconds: Number($("setSegmentSec").value),
      fps: Number($("setFps").value),
      resolution: $("setResolution").value,
      video_bitrate_kbps: Number($("setBitrate").value),
      audio_bitrate_kbps: Number($("setAudioBitrate").value),
      display_index: Number($("setDisplayIndex").value),
      encoder: $("setEncoder").value,
      encoder_preset: $("setEncoderPreset").value,
      capture_backend: $("setBackend").value,
      draw_mouse: $("setDrawMouse").checked,
      zero_copy_gpu: $("setZeroCopy").checked,
      low_priority_capture: $("setLowPriority").checked,
      capture_audio: $("setCaptureAudio").checked,
      show_all_audio_devices: $("setShowAllAudio").checked,
      game_audio_device: $("setGameAudio").value,
      chat_audio_device: $("setChatAudio").value,
      mic_audio_device: $("setMicAudio").value,
      game_audio_volume: Number($("setGameVol").value) / 100,
      chat_audio_volume: Number($("setChatVol").value) / 100,
      mic_audio_volume: Number($("setMicVol").value) / 100,
      mic_voice_boost: $("setMicVoiceBoost").checked,
      duck_game_on_mic: $("setDuckGame").checked,
      hotkey_save_replay: $("setHkSave").value.trim() || "Alt+F10",
      hotkey_toggle_record: $("setHkRec").value.trim() || "Alt+F9",
      play_sound_cue: $("setSoundCue").checked,
      sound_cue_style: $("setSoundStyle").value,
      sound_cue_volume: Number($("setSoundVol").value) / 100,
      auto_start_buffer: $("setAutoStart").checked,
      filename_template: $("setFilenameTemplate").value,
      auto_subfolder_by_game: autoSub,
      max_storage_gb: Math.max(0, Number($("setMaxStorageGb").value) || 0),
      default_export_preset: $("setDefaultPreset").value,
      default_loop_trim: $("setDefaultLoop").checked,
      editor_autoplay: $("setEditorAutoplay").checked,
      accent_color: $("setAccentColor").value,
    };
    if (payload.hotkey_save_replay.toLowerCase() === payload.hotkey_toggle_record.toLowerCase()) {
      showToast("Save Replay and Toggle Recording must use different hotkeys.");
      return;
    }
    const submitBtn = $("settingsForm").querySelector('button[type="submit"]');
    if (submitBtn) submitBtn.disabled = true;
    try {
      const res = await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      if (res.ok) {
        if (res.settings) {
          state.settings = res.settings;
        }
        const failedHotkeys = res.hotkeys
          ? Object.entries(res.hotkeys).filter(([, ok]) => ok === false).map(([combo]) => combo)
          : [];
        if (failedHotkeys.length) {
          const hkLabel = failedHotkeys.length === 1
            ? `hotkey ${failedHotkeys[0]}`
            : `hotkeys ${failedHotkeys.join(", ")}`;
          const restartNote = res.buffer_restarted ? " Replay buffer restarted with new settings." : "";
          showToast(`Settings saved, but ${hkLabel} could not be registered (may be used by another app).${restartNote}`, 6000);
        } else if (res.buffer_restarted) {
          showToast("Settings saved. Replay buffer restarted with new settings.", 4000);
        } else {
          showToast("Settings saved.");
        }
        applyAppearanceSettings(res.settings || state.settings);
        pollStatus();
        await loadSettings();
        if (res.settings && res.settings.clips_dir !== prevClipsDir) {
          loadLibrary();
        }
      } else {
        showToast(res.error || "Could not save settings.");
      }
    } catch (err) {
      showToast(err.message || "Could not save settings.");
    } finally {
      if (submitBtn) submitBtn.disabled = false;
    }
  });

  setupEditorEvents();
  loadSettings();
  loadLibrary();
  pollStatus().then(schedulePoll);
});
