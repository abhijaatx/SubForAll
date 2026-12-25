/* DubKaro Demo Stage — pure testable core helpers (browser + Node CommonJS).
 *
 * Keeps mid-playback language switching state, cue lookup, cost readout
 * formatting (from UsageLogger JSONL summaries), drift correction math,
 * and keyboard shortcut resolution testable without a headless browser.
 */

(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.DubKaroCore = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const WEB_AUDIO_DRIFT_LIMIT_SEC = 0.14;
  const HTML_AUDIO_NUDGE_MIN_SEC = 0.04;
  const HTML_AUDIO_HARD_SEEK_SEC = 0.25;

  function formatTime(seconds) {
    const safe = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
    const whole = Math.floor(safe);
    const m = Math.floor(whole / 60);
    const s = whole % 60;
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function formatInr(amount) {
    const val = Number.isFinite(Number(amount)) ? Number(amount) : 0;
    return `₹${val.toFixed(2)}`;
  }

  function findActiveCue(cues, timeSec) {
    if (!Array.isArray(cues) || !Number.isFinite(timeSec)) return null;
    for (let i = 0; i < cues.length; i += 1) {
      const cue = cues[i];
      if (!cue) continue;
      if (timeSec >= cue.start && timeSec <= cue.end) {
        return cue;
      }
    }
    return null;
  }

  function computeReadout(lang, manifest) {
    if (!lang) return "";
    const parts = [];
    const usage = manifest && manifest.usageSummary ? manifest.usageSummary : null;
    const totalInr = usage && Number.isFinite(Number(usage.totalInr))
      ? Number(usage.totalInr)
      : null;

    if (lang.original) {
      parts.push(`${lang.englishName} (original)`);
      if (totalInr !== null && totalInr > 0) {
        parts.push(`Pipeline total ${formatInr(totalInr)}`);
      }
    } else {
      const costText = Number.isFinite(Number(lang.estimatedCostInr)) && Number(lang.estimatedCostInr) > 0
        ? `Est. ${formatInr(lang.estimatedCostInr)}`
        : (lang.costNote || "Dubbed");
      parts.push(`${lang.englishName} · ${costText}`);
      if (totalInr !== null && totalInr > 0) {
        parts.push(`Total ${formatInr(totalInr)}`);
      }
    }

    if (manifest && manifest.placeholder) {
      parts.push("Placeholder media");
    }
    return parts.join(" · ");
  }

  function computeHtmlAudioDriftAction(videoTime, audioTime) {
    const drift = audioTime - videoTime;
    const absDrift = Math.abs(drift);
    if (absDrift > HTML_AUDIO_HARD_SEEK_SEC) {
      return { action: "seek", targetTime: videoTime, playbackRate: 1 };
    }
    if (absDrift > HTML_AUDIO_NUDGE_MIN_SEC) {
      return { action: "nudge", targetTime: null, playbackRate: drift > 0 ? 0.97 : 1.03 };
    }
    return { action: "hold", targetTime: null, playbackRate: 1 };
  }

  function shouldResyncWebAudio(videoTime, expectedAudioTime) {
    return Math.abs(expectedAudioTime - videoTime) > WEB_AUDIO_DRIFT_LIMIT_SEC;
  }

  function createSwitchController(languages, initialLangId) {
    const ids = new Set((languages || []).map((l) => l.id));
    let activeLangId = ids.has(initialLangId)
      ? initialLangId
      : (languages && languages[0] ? languages[0].id : null);
    let videoTime = 0;
    let videoResetCount = 0;
    let isPlaying = false;
    let aspectMode = "landscape"; // "landscape" (16:9) | "reel" (9:16)

    return {
      getState() {
        return { activeLangId, videoTime, videoResetCount, isPlaying, aspectMode };
      },
      play(startAt) {
        if (Number.isFinite(startAt)) videoTime = Math.max(0, startAt);
        isPlaying = true;
      },
      advance(deltaSec) {
        if (isPlaying && Number.isFinite(deltaSec) && deltaSec > 0) {
          videoTime += deltaSec;
        }
      },
      pause() {
        isPlaying = false;
      },
      switchLanguage(nextLangId) {
        if (!ids.has(nextLangId) || nextLangId === activeLangId) {
          return { changed: false, activeLangId, videoTime, preserveClock: true };
        }
        activeLangId = nextLangId;
        // Invariant: switching language NEVER restarts or alters videoTime.
        return { changed: true, activeLangId, videoTime, preserveClock: true };
      },
      toggleAspectMode() {
        aspectMode = aspectMode === "reel" ? "landscape" : "reel";
        return aspectMode;
      },
      resetVideoForTest() {
        videoTime = 0;
        videoResetCount += 1;
      },
    };
  }

  function summarizeMissingAssets(manifest, status) {
    const missing = [];
    if (!manifest) {
      return ["manifest.json"];
    }
    if (status && status.videoFailed) missing.push(manifest.videoSrc || "video");
    if (status && Array.isArray(status.missingAudio)) {
      for (const item of status.missingAudio) missing.push(item);
    }
    if (status && Array.isArray(status.missingCaptions)) {
      for (const item of status.missingCaptions) missing.push(item);
    }
    return missing;
  }

  return {
    WEB_AUDIO_DRIFT_LIMIT_SEC,
    HTML_AUDIO_NUDGE_MIN_SEC,
    HTML_AUDIO_HARD_SEEK_SEC,
    formatTime,
    formatInr,
    findActiveCue,
    computeReadout,
    computeHtmlAudioDriftAction,
    shouldResyncWebAudio,
    createSwitchController,
    summarizeMissingAssets,
  };
});
