/* DubKaro Demo Stage — offline zero-latency mid-playback language switcher.
 *
 * Architecture:
 * - Single muted <video> acts as the master clock (never restarted on switch).
 * - All caption JSON files and audio tracks are preloaded on startup.
 * - Supports both manifest-driven local server mode and single-file inline
 *   bundle mode (`window.__DUBKARO_INLINE__`) with zero network calls.
 * - Primary audio engine uses Web Audio API (one GainNode per language,
 *   synchronized AudioBufferSourceNodes started together from video.currentTime)
 *   for sample-accurate, click-free 18ms crossfade switching even on servers
 *   without HTTP Range support.
 * - Fallback engine uses preloaded <audio> elements with currentTime transfer
 *   and drift correction in case Web Audio decoding is unavailable.
 */

(() => {
  "use strict";

  const core = window.DubKaroCore;
  if (!core) {
    const fallbackReadout = document.getElementById("readout-line");
    if (fallbackReadout) {
      fallbackReadout.textContent = "Unable to initialize stage core helpers.";
    }
    return;
  }

  const CROSSFADE_SEC = 0.018;
  const SEEK_STEP_SEC = 2;

  const CHECK_SVG =
    '<svg class="lang-pill-check" viewBox="0 0 16 16" aria-hidden="true" focusable="false">' +
    '<path d="M3.2 8.4 6.5 11.7 12.8 4.6" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" />' +
    "</svg>";

  const dom = {
    viewport: document.getElementById("video-viewport"),
    video: document.getElementById("stage-video"),
    captionLayer: document.getElementById("caption-layer"),
    captionBox: document.getElementById("caption-box"),
    captionSpeaker: document.getElementById("caption-speaker"),
    captionText: document.getElementById("caption-text"),
    errorBanner: document.getElementById("error-banner"),
    errorTitle: document.getElementById("error-title"),
    errorDetail: document.getElementById("error-detail"),
    playToggle: document.getElementById("play-toggle"),
    progress: document.getElementById("progress-slider"),
    timeCurrent: document.getElementById("time-current"),
    timeDuration: document.getElementById("time-duration"),
    reelToggle: document.getElementById("reel-toggle"),
    captionsToggle: document.getElementById("captions-toggle"),
    pills: document.getElementById("language-pills"),
    readout: document.getElementById("readout-line"),
    announcer: document.getElementById("live-announcer"),
    fallbackBank: document.getElementById("fallback-audio-bank"),
  };

  const state = {
    manifest: null,
    languages: [],
    activeLangId: null,
    captionsEnabled: true,
    reelMode: false,
    isPlaying: false,
    isSeeking: false,
    duration: 24,
    cuesByLang: new Map(),
    speakers: {},
    pillButtons: new Map(),
    lastCueKey: "",
    rafId: 0,
    driftTimerId: 0,
    missingAssets: {
      videoFailed: false,
      missingAudio: [],
      missingCaptions: [],
    },
    // Web Audio synchronized engine
    audioCtx: null,
    audioBuffers: new Map(),
    activeSources: new Map(),
    activeGains: new Map(),
    webAudioStartCtxTime: 0,
    webAudioStartOffset: 0,
    webAudioActive: false,
    // Fallback <audio> elements
    audioElements: new Map(),
  };

  function announce(message) {
    if (!dom.announcer) return;
    dom.announcer.textContent = "";
    requestAnimationFrame(() => {
      dom.announcer.textContent = message;
    });
  }

  function showError(title, detail) {
    if (!dom.errorBanner) return;
    dom.errorTitle.textContent = title;
    dom.errorDetail.textContent = detail;
    dom.errorBanner.hidden = false;
    announce(`${title}: ${detail}`);
  }

  function clearError() {
    if (!dom.errorBanner) return;
    dom.errorBanner.hidden = true;
    dom.errorTitle.textContent = "";
    dom.errorDetail.textContent = "";
  }

  function getActiveLanguage() {
    return state.languages.find((l) => l.id === state.activeLangId) || null;
  }

  function updateReadout() {
    const lang = getActiveLanguage();
    if (!lang) {
      dom.readout.textContent = "";
      return;
    }
    const base = core.computeReadout(lang, state.manifest);
    const missing = core.summarizeMissingAssets(state.manifest, state.missingAssets);
    if (missing.length > 0) {
      dom.readout.textContent = `${base} · Missing: ${missing.length} asset${missing.length === 1 ? "" : "s"}`;
    } else {
      dom.readout.textContent = base;
    }
  }

  function updateProgressUI(time) {
    const dur = state.duration > 0 ? state.duration : 1;
    const clamped = Math.max(0, Math.min(dur, time));
    const pct = (clamped / dur) * 100;
    dom.progress.max = String(dur);
    dom.progress.value = String(clamped);
    dom.progress.style.setProperty("--progress", `${pct.toFixed(3)}%`);
    dom.progress.setAttribute("aria-valuemax", String(Math.round(dur)));
    dom.progress.setAttribute("aria-valuenow", String(Math.round(clamped * 10) / 10));
    dom.progress.setAttribute(
      "aria-valuetext",
      `${core.formatTime(clamped)} of ${core.formatTime(dur)}`
    );
    dom.timeCurrent.textContent = core.formatTime(clamped);
    dom.timeDuration.textContent = core.formatTime(dur);
  }

  function renderCaption(time) {
    if (!state.captionsEnabled) {
      dom.captionLayer.classList.add("is-hidden");
      dom.captionLayer.setAttribute("aria-hidden", "true");
      return;
    }
    dom.captionLayer.classList.remove("is-hidden");
    dom.captionLayer.setAttribute("aria-hidden", "false");

    const cues = state.cuesByLang.get(state.activeLangId) || [];
    const matched = core.findActiveCue(cues, time);

    const cueKey = matched ? `${state.activeLangId}:${matched.start}:${matched.end}` : "";
    if (cueKey === state.lastCueKey) return;
    state.lastCueKey = cueKey;

    if (!matched) {
      dom.captionBox.classList.add("is-empty");
      dom.captionSpeaker.textContent = "";
      dom.captionText.textContent = "";
      return;
    }

    const lang = getActiveLanguage();
    if (lang) {
      dom.captionBox.setAttribute("lang", lang.id);
    }

    const speakerMeta = matched.speakerId ? state.speakers[matched.speakerId] : null;
    const speakerLabel = matched.speaker || (speakerMeta ? speakerMeta.label : "");
    const speakerAccent = speakerMeta && speakerMeta.accent ? speakerMeta.accent : "speaker-1";

    dom.captionSpeaker.textContent = speakerLabel;
    dom.captionSpeaker.dataset.speaker = speakerAccent;
    dom.captionText.textContent = matched.text;
    dom.captionBox.classList.remove("is-empty");
  }

  function ensureAudioContext() {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return null;
    if (!state.audioCtx) {
      state.audioCtx = new AudioCtx();
    }
    if (state.audioCtx.state === "suspended") {
      state.audioCtx.resume().catch(() => {});
    }
    return state.audioCtx;
  }

  function dataUriToArrayBuffer(dataUri) {
    const commaIdx = dataUri.indexOf(",");
    if (commaIdx === -1) return null;
    const base64 = dataUri.slice(commaIdx + 1);
    const binary = atob(base64);
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i += 1) {
      bytes[i] = binary.charCodeAt(i);
    }
    return bytes.buffer;
  }

  function stopWebAudioSources() {
    for (const src of state.activeSources.values()) {
      try {
        src.stop();
      } catch (_err) {
        // Already stopped
      }
      try {
        src.disconnect();
      } catch (_err) {
        // Ignore disconnect error
      }
    }
    for (const gain of state.activeGains.values()) {
      try {
        gain.disconnect();
      } catch (_err) {
        // Ignore disconnect error
      }
    }
    state.activeSources.clear();
    state.activeGains.clear();
    state.webAudioActive = false;
  }

  function stopAllFallbackAudio() {
    for (const el of state.audioElements.values()) {
      el.pause();
      el.muted = true;
      el.playbackRate = 1;
    }
  }

  function allDecodedBuffersReady() {
    if (state.languages.length === 0) return false;
    return state.languages.every((lang) => state.audioBuffers.has(lang.id));
  }

  function startWebAudioBank(offsetSec) {
    const ctx = ensureAudioContext();
    if (!ctx || !allDecodedBuffersReady()) return false;

    stopAllFallbackAudio();
    stopWebAudioSources();

    const startAt = ctx.currentTime + 0.01;
    const clampedOffset = Math.max(0, offsetSec);
    state.webAudioStartCtxTime = startAt;
    state.webAudioStartOffset = clampedOffset;

    for (const lang of state.languages) {
      const buffer = state.audioBuffers.get(lang.id);
      if (!buffer || clampedOffset >= buffer.duration) continue;

      const source = ctx.createBufferSource();
      source.buffer = buffer;

      const gain = ctx.createGain();
      const targetGain = lang.id === state.activeLangId ? 1 : 0;
      gain.gain.setValueAtTime(targetGain, ctx.currentTime);

      source.connect(gain);
      gain.connect(ctx.destination);
      source.start(startAt, clampedOffset);

      state.activeSources.set(lang.id, source);
      state.activeGains.set(lang.id, gain);
    }

    state.webAudioActive = true;
    return true;
  }

  function crossfadeWebAudio(nextLangId) {
    const ctx = state.audioCtx;
    if (!ctx || !state.webAudioActive) return false;

    const now = ctx.currentTime;
    const fadeEnd = now + CROSSFADE_SEC;

    for (const [id, gainNode] of state.activeGains.entries()) {
      const target = id === nextLangId ? 1 : 0;
      gainNode.gain.cancelScheduledValues(now);
      gainNode.gain.setValueAtTime(gainNode.gain.value, now);
      gainNode.gain.linearRampToValueAtTime(target, fadeEnd);
    }
    return true;
  }

  function startFallbackAudio(langId, offsetSec) {
    stopWebAudioSources();
    for (const [id, el] of state.audioElements.entries()) {
      if (id === langId) {
        try {
          el.currentTime = Math.max(0, Math.min(offsetSec, el.duration || offsetSec));
        } catch (_err) {
          // Wait until metadata available
        }
        el.muted = false;
        el.volume = 1;
        el.playbackRate = 1;
        const p = el.play();
        if (p && typeof p.catch === "function") p.catch(() => {});
      } else {
        el.pause();
        el.muted = true;
        el.volume = 0;
      }
    }
  }

  function syncAudioDrift() {
    if (!state.isPlaying || state.isSeeking) return;
    const videoTime = dom.video.currentTime;

    if (state.webAudioActive && state.audioCtx) {
      const expected =
        state.webAudioStartOffset + (state.audioCtx.currentTime - state.webAudioStartCtxTime);
      if (core.shouldResyncWebAudio(videoTime, expected)) {
        startWebAudioBank(videoTime);
      }
      return;
    }

    const activeEl = state.audioElements.get(state.activeLangId);
    if (!activeEl) return;

    const action = core.computeHtmlAudioDriftAction(videoTime, activeEl.currentTime);
    if (action.action === "seek") {
      try {
        activeEl.currentTime = action.targetTime;
      } catch (_err) {
        // Ignore transient seek error
      }
      activeEl.playbackRate = 1;
    } else if (action.action === "nudge") {
      activeEl.playbackRate = action.playbackRate;
    } else if (activeEl.playbackRate !== 1) {
      activeEl.playbackRate = 1;
    }
  }

  function tick() {
    if (!state.isSeeking) {
      updateProgressUI(dom.video.currentTime);
    }
    renderCaption(dom.video.currentTime);

    if (state.isPlaying) {
      state.rafId = requestAnimationFrame(tick);
    } else {
      state.rafId = 0;
    }
  }

  function startPlaybackLoops() {
    if (!state.rafId) {
      state.rafId = requestAnimationFrame(tick);
    }
    if (!state.driftTimerId) {
      state.driftTimerId = window.setInterval(syncAudioDrift, 250);
    }
  }

  function stopPlaybackLoops() {
    if (state.rafId) {
      cancelAnimationFrame(state.rafId);
      state.rafId = 0;
    }
    if (state.driftTimerId) {
      clearInterval(state.driftTimerId);
      state.driftTimerId = 0;
    }
  }

  function updatePlayButtonUI(playing) {
    dom.playToggle.setAttribute("aria-pressed", playing ? "true" : "false");
    dom.playToggle.setAttribute("aria-label", playing ? "Pause video" : "Play video");
  }

  async function setPlaying(shouldPlay) {
    if (state.missingAssets.videoFailed || !state.manifest) {
      return;
    }

    if (shouldPlay) {
      ensureAudioContext();
      if (dom.video.ended || dom.video.currentTime >= state.duration - 0.05) {
        dom.video.currentTime = 0;
      }

      try {
        await dom.video.play();
      } catch (_err) {
        updatePlayButtonUI(false);
        return;
      }

      state.isPlaying = true;
      updatePlayButtonUI(true);

      const ok = startWebAudioBank(dom.video.currentTime);
      if (!ok) {
        startFallbackAudio(state.activeLangId, dom.video.currentTime);
      }
      startPlaybackLoops();
      announce("Playing");
    } else {
      dom.video.pause();
      state.isPlaying = false;
      stopWebAudioSources();
      stopAllFallbackAudio();
      stopPlaybackLoops();
      updatePlayButtonUI(false);
      updateProgressUI(dom.video.currentTime);
      renderCaption(dom.video.currentTime);
      announce("Paused");
    }
  }

  function seekTo(targetSec) {
    const clamped = Math.max(0, Math.min(state.duration, targetSec));
    dom.video.currentTime = clamped;
    updateProgressUI(clamped);
    state.lastCueKey = "";
    renderCaption(clamped);

    if (state.isPlaying) {
      const ok = startWebAudioBank(clamped);
      if (!ok) {
        startFallbackAudio(state.activeLangId, clamped);
      }
    }
  }

  function selectLanguage(langId, { announceChange = true } = {}) {
    if (!langId || !state.pillButtons.has(langId)) return;
    if (langId === state.activeLangId) return;

    state.activeLangId = langId;

    for (const [id, btn] of state.pillButtons.entries()) {
      const active = id === langId;
      btn.setAttribute("aria-pressed", active ? "true" : "false");
    }

    // Switch audio WITHOUT touching video playback or currentTime
    if (state.isPlaying) {
      if (state.webAudioActive && crossfadeWebAudio(langId)) {
        // Sample-accurate crossfade complete
      } else if (allDecodedBuffersReady()) {
        startWebAudioBank(dom.video.currentTime);
      } else {
        startFallbackAudio(langId, dom.video.currentTime);
      }
    }

    // Immediately swap caption cue at current video timestamp
    state.lastCueKey = "";
    renderCaption(dom.video.currentTime);
    updateReadout();

    if (announceChange) {
      const lang = getActiveLanguage();
      if (lang) {
        const suffix = lang.original ? " (original)" : "";
        announce(`Switched to ${lang.englishName}${suffix} audio and captions`);
      }
    }
  }

  function toggleCaptions() {
    state.captionsEnabled = !state.captionsEnabled;
    dom.captionsToggle.setAttribute("aria-pressed", state.captionsEnabled ? "true" : "false");
    dom.captionsToggle.setAttribute(
      "aria-label",
      state.captionsEnabled ? "Hide captions" : "Show captions"
    );
    state.lastCueKey = "";
    renderCaption(dom.video.currentTime);
    announce(state.captionsEnabled ? "Captions shown" : "Captions hidden");
  }

  function toggleReelMode() {
    state.reelMode = !state.reelMode;
    dom.viewport.dataset.aspect = state.reelMode ? "reel" : "landscape";
    if (dom.reelToggle) {
      dom.reelToggle.setAttribute("aria-pressed", state.reelMode ? "true" : "false");
      dom.reelToggle.setAttribute(
        "aria-label",
        state.reelMode ? "Switch to 16:9 landscape frame" : "Switch to 9:16 vertical reel frame"
      );
    }
    announce(state.reelMode ? "9:16 vertical reel frame" : "16:9 landscape frame");
  }

  function buildLanguagePills() {
    dom.pills.innerHTML = "";
    state.pillButtons.clear();

    for (const lang of state.languages) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "lang-pill";
      btn.dataset.lang = lang.id;
      btn.setAttribute("lang", lang.id);
      btn.setAttribute("aria-pressed", lang.id === state.activeLangId ? "true" : "false");
      btn.setAttribute(
        "aria-label",
        lang.original ? `${lang.englishName} (original)` : lang.englishName
      );
      btn.insertAdjacentHTML("beforeend", CHECK_SVG);
      const labelSpan = document.createElement("span");
      labelSpan.className = "lang-pill-text";
      labelSpan.dataset.label = lang.label;
      labelSpan.textContent = lang.label;
      btn.appendChild(labelSpan);

      btn.addEventListener("click", () => {
        selectLanguage(lang.id);
      });

      dom.pills.appendChild(btn);
      state.pillButtons.set(lang.id, btn);
    }
  }

  function preloadFallbackAudioElements() {
    dom.fallbackBank.innerHTML = "";
    state.audioElements.clear();

    for (const lang of state.languages) {
      const audio = document.createElement("audio");
      audio.src = lang.audioSrc;
      audio.preload = "auto";
      audio.muted = true;
      audio.playsInline = true;
      audio.addEventListener("error", () => {
        if (!state.missingAssets.missingAudio.includes(lang.id)) {
          state.missingAssets.missingAudio.push(lang.id);
          updateReadout();
        }
      });
      audio.load();
      dom.fallbackBank.appendChild(audio);
      state.audioElements.set(lang.id, audio);
    }
  }

  async function preloadWebAudioBuffers(inlineData) {
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;

    const ctx = ensureAudioContext();
    if (!ctx) return;

    await Promise.all(
      state.languages.map(async (lang) => {
        try {
          let arrayBuf = null;
          if (inlineData && lang.audioSrc && lang.audioSrc.startsWith("data:")) {
            arrayBuf = dataUriToArrayBuffer(lang.audioSrc);
          } else {
            const res = await fetch(lang.audioSrc);
            if (!res.ok) {
              if (!state.missingAssets.missingAudio.includes(lang.id)) {
                state.missingAssets.missingAudio.push(lang.id);
                updateReadout();
              }
              return;
            }
            arrayBuf = await res.arrayBuffer();
          }
          if (!arrayBuf) return;
          const decoded = await ctx.decodeAudioData(arrayBuf.slice(0));
          state.audioBuffers.set(lang.id, decoded);
        } catch (_err) {
          // Graceful fallback to preloaded <audio> element
        }
      })
    );

    if (state.isPlaying && !state.webAudioActive && allDecodedBuffersReady()) {
      startWebAudioBank(dom.video.currentTime);
    }
  }

  async function preloadCaptions(inlineData) {
    await Promise.all(
      state.languages.map(async (lang) => {
        if (inlineData && inlineData.captions && inlineData.captions[lang.id]) {
          const data = inlineData.captions[lang.id];
          state.cuesByLang.set(lang.id, Array.isArray(data.cues) ? data.cues : []);
          return;
        }
        try {
          const res = await fetch(lang.captionsSrc);
          if (!res.ok) {
            state.cuesByLang.set(lang.id, []);
            if (!state.missingAssets.missingCaptions.includes(lang.id)) {
              state.missingAssets.missingCaptions.push(lang.id);
              updateReadout();
            }
            return;
          }
          const data = await res.json();
          const cues = Array.isArray(data.cues) ? data.cues : [];
          state.cuesByLang.set(lang.id, cues);
        } catch (_err) {
          state.cuesByLang.set(lang.id, []);
          if (!state.missingAssets.missingCaptions.includes(lang.id)) {
            state.missingAssets.missingCaptions.push(lang.id);
            updateReadout();
          }
        }
      })
    );
  }

  function handleKeydown(event) {
    const target = event.target;
    const isInteractiveButton =
      target instanceof HTMLElement &&
      (target.tagName === "BUTTON" || target.tagName === "INPUT" || target.tagName === "A");
    const inPillGroup = target instanceof HTMLElement && dom.pills.contains(target);

    if (event.key === " " && !event.metaKey && !event.ctrlKey && !event.altKey) {
      if (target instanceof HTMLElement && target.tagName === "BUTTON") {
        return;
      }
      event.preventDefault();
      setPlaying(!state.isPlaying);
      return;
    }

    if ((event.key === "ArrowLeft" || event.key === "ArrowRight") && inPillGroup) {
      event.preventDefault();
      const idx = state.languages.findIndex((l) => l.id === state.activeLangId);
      const delta = event.key === "ArrowRight" ? 1 : -1;
      const nextIdx = (idx + delta + state.languages.length) % state.languages.length;
      const nextLang = state.languages[nextIdx];
      selectLanguage(nextLang.id);
      const nextBtn = state.pillButtons.get(nextLang.id);
      if (nextBtn) nextBtn.focus();
      return;
    }

    if (event.key === "Home" && inPillGroup) {
      event.preventDefault();
      const first = state.languages[0];
      if (first) {
        selectLanguage(first.id);
        state.pillButtons.get(first.id)?.focus();
      }
      return;
    }

    if (event.key === "End" && inPillGroup) {
      event.preventDefault();
      const last = state.languages[state.languages.length - 1];
      if (last) {
        selectLanguage(last.id);
        state.pillButtons.get(last.id)?.focus();
      }
      return;
    }

    if (
      (event.key === "ArrowLeft" || event.key === "ArrowRight") &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey
    ) {
      event.preventDefault();
      const delta = event.key === "ArrowRight" ? SEEK_STEP_SEC : -SEEK_STEP_SEC;
      seekTo(dom.video.currentTime + delta);
      return;
    }

    if (
      event.key.toLowerCase() === "c" &&
      !isInteractiveButton &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey
    ) {
      event.preventDefault();
      toggleCaptions();
      return;
    }

    if (
      event.key.toLowerCase() === "v" &&
      !isInteractiveButton &&
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey
    ) {
      event.preventDefault();
      toggleReelMode();
      return;
    }

    if (
      !event.metaKey &&
      !event.ctrlKey &&
      !event.altKey &&
      /^[1-9]$/.test(event.key)
    ) {
      const idx = Number(event.key) - 1;
      if (idx >= 0 && idx < state.languages.length) {
        selectLanguage(state.languages[idx].id);
      }
    }
  }

  function wireEvents() {
    dom.playToggle.addEventListener("click", () => {
      setPlaying(!state.isPlaying);
    });

    dom.viewport.addEventListener("click", (event) => {
      if (dom.errorBanner && !dom.errorBanner.hidden && dom.errorBanner.contains(event.target)) {
        return;
      }
      setPlaying(!state.isPlaying);
    });

    dom.captionsToggle.addEventListener("click", () => {
      toggleCaptions();
    });

    if (dom.reelToggle) {
      dom.reelToggle.addEventListener("click", () => {
        toggleReelMode();
      });
    }

    dom.progress.addEventListener("input", () => {
      state.isSeeking = true;
      const val = Number(dom.progress.value);
      updateProgressUI(val);
      state.lastCueKey = "";
      renderCaption(val);
    });

    dom.progress.addEventListener("change", () => {
      const val = Number(dom.progress.value);
      state.isSeeking = false;
      seekTo(val);
    });

    dom.video.addEventListener("loadedmetadata", () => {
      state.missingAssets.videoFailed = false;
      clearError();
      if (Number.isFinite(dom.video.duration) && dom.video.duration > 0) {
        state.duration = dom.video.duration;
        updateProgressUI(dom.video.currentTime);
      }
      renderCaption(dom.video.currentTime);
    });

    dom.video.addEventListener("error", () => {
      state.missingAssets.videoFailed = true;
      state.isPlaying = false;
      stopWebAudioSources();
      stopAllFallbackAudio();
      stopPlaybackLoops();
      updatePlayButtonUI(false);
      const src = state.manifest ? state.manifest.videoSrc : "video";
      showError(
        "Video asset missing or unreadable",
        `Could not load "${src}". Run scripts/run_dubkaro_seeded.py and serve via python3 dubkaro_stage/serve.py.`
      );
      updateReadout();
    });

    dom.video.addEventListener("ended", () => {
      state.isPlaying = false;
      stopWebAudioSources();
      stopAllFallbackAudio();
      stopPlaybackLoops();
      updatePlayButtonUI(false);
      updateProgressUI(state.duration);
      renderCaption(state.duration);
      announce("Playback finished");
    });

    document.addEventListener("keydown", handleKeydown);
    document.addEventListener("visibilitychange", () => {
      if (state.isPlaying && !document.hidden) {
        syncAudioDrift();
      }
    });
  }

  async function init() {
    wireEvents();

    const inlineData = window.__DUBKARO_INLINE__ || null;
    let manifest = null;

    if (inlineData && inlineData.manifest) {
      manifest = inlineData.manifest;
    } else {
      let response;
      try {
        response = await fetch("./manifest.json");
      } catch (_err) {
        showError(
          "Stage manifest could not be loaded",
          "Serve this directory over HTTP (python3 dubkaro_stage/serve.py) or open the self-contained dist/dubkaro-demo.html."
        );
        dom.readout.textContent = "Missing manifest.json";
        return;
      }
      if (!response.ok) {
        showError(
          "Stage manifest not found",
          `HTTP ${response.status} while loading manifest.json. Run scripts/run_dubkaro_seeded.py to regenerate stage assets.`
        );
        dom.readout.textContent = "Missing manifest.json";
        return;
      }
      manifest = await response.json();
    }

    state.manifest = manifest;
    state.languages = Array.isArray(manifest.languages) ? manifest.languages : [];
    state.speakers = manifest.speakers || {};
    state.duration = Number(manifest.duration) > 0 ? Number(manifest.duration) : 24;
    state.activeLangId =
      manifest.defaultLanguage && state.languages.some((l) => l.id === manifest.defaultLanguage)
        ? manifest.defaultLanguage
        : state.languages[0]?.id || null;

    if (state.languages.length === 0) {
      showError(
        "No language tracks configured",
        "manifest.json contains an empty languages array."
      );
      dom.readout.textContent = "No languages configured";
      return;
    }

    if (manifest.posterSrc) {
      dom.video.poster = manifest.posterSrc;
    }
    if (manifest.videoSrc) {
      dom.video.src = manifest.videoSrc;
      dom.video.load();
    } else {
      state.missingAssets.videoFailed = true;
      showError("Video asset not configured", "manifest.json is missing videoSrc.");
    }

    buildLanguagePills();
    updateProgressUI(0);
    updateReadout();
    preloadFallbackAudioElements();

    await preloadCaptions(inlineData);
    renderCaption(0);
    preloadWebAudioBuffers(inlineData);
  }

  init().catch(() => {
    showError(
      "Unable to initialize demo stage",
      "Check console logs and ensure manifest.json and stage assets exist."
    );
    dom.readout.textContent = "Unable to initialize demo stage.";
  });
})();
