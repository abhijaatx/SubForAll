#!/usr/bin/env node
/* Headless Node.js logic tests for DubKaro Demo Stage (no browser required). */

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const core = require("../stage-core.js");

const STAGE_DIR = path.resolve(__dirname, "..");
const manifest = JSON.parse(fs.readFileSync(path.join(STAGE_DIR, "manifest.json"), "utf8"));

function run() {
  let passed = 0;
  function test(name, fn) {
    fn();
    passed += 1;
    console.log(`ok - ${name}`);
  }

  test("formatTime formats tabular m:ss values cleanly", () => {
    assert.strictEqual(core.formatTime(0), "0:00");
    assert.strictEqual(core.formatTime(5.9), "0:05");
    assert.strictEqual(core.formatTime(24), "0:24");
    assert.strictEqual(core.formatTime(65.2), "1:05");
    assert.strictEqual(core.formatTime(-3), "0:00");
    assert.strictEqual(core.formatTime(NaN), "0:00");
  });

  test("mid-playback language switching preserves video clock without reset across all 6 languages", () => {
    const ctrl = core.createSwitchController(manifest.languages, manifest.defaultLanguage);
    ctrl.play(2.5);
    assert.strictEqual(ctrl.getState().activeLangId, "hi");

    for (const lang of manifest.languages.slice(1)) {
      ctrl.advance(1.75);
      const before = ctrl.getState().videoTime;
      const res = ctrl.switchLanguage(lang.id);
      assert.strictEqual(res.changed, true);
      assert.strictEqual(res.preserveClock, true);
      assert.strictEqual(res.activeLangId, lang.id);
      assert.strictEqual(res.videoTime, before);
      assert.strictEqual(ctrl.getState().videoResetCount, 0);
      assert.strictEqual(ctrl.getState().isPlaying, true);
    }

    // Re-selecting same language is a no-op
    const noop = ctrl.switchLanguage("en");
    assert.strictEqual(noop.changed, false);
    // Unknown language is ignored
    const unknown = ctrl.switchLanguage("zz");
    assert.strictEqual(unknown.changed, false);
    assert.strictEqual(unknown.activeLangId, "en");
  });

  test("captions switch immediately per language at exact playback timestamps", () => {
    const cuesByLang = new Map();
    for (const lang of manifest.languages) {
      const cap = JSON.parse(fs.readFileSync(path.join(STAGE_DIR, lang.captionsSrc), "utf8"));
      assert.strictEqual(cap.cues.length, 4, `Expected 4 cues for ${lang.id}`);
      cuesByLang.set(lang.id, cap.cues);
    }

    const tSpeaker1 = 2.0;
    const tSpeaker2 = 8.0;
    const tGap = 5.8;

    const hiCue = core.findActiveCue(cuesByLang.get("hi"), tSpeaker1);
    const taCue = core.findActiveCue(cuesByLang.get("ta"), tSpeaker1);
    const teCue = core.findActiveCue(cuesByLang.get("te"), tSpeaker2);
    const enCue = core.findActiveCue(cuesByLang.get("en"), tSpeaker2);

    assert.ok(hiCue && hiCue.speaker === "Aarav" && hiCue.speakerId === "S1");
    assert.ok(taCue && taCue.speaker === "Aarav" && taCue.text !== hiCue.text);
    assert.ok(teCue && teCue.speaker === "Meera" && teCue.speakerId === "S2");
    assert.ok(enCue && enCue.speaker === "Meera" && enCue.text !== teCue.text);
    assert.strictEqual(core.findActiveCue(cuesByLang.get("hi"), tGap), null);
  });

  test("readout displays honest UsageLogger cost totals and placeholder marker", () => {
    const hi = manifest.languages.find((l) => l.id === "hi");
    const ta = manifest.languages.find((l) => l.id === "ta");
    const hiReadout = core.computeReadout(hi, manifest);
    const taReadout = core.computeReadout(ta, manifest);

    assert.ok(hiReadout.includes("Hindi (original)"), hiReadout);
    assert.ok(hiReadout.includes("Pipeline total ₹5.10"), hiReadout);
    assert.ok(hiReadout.includes("Placeholder media"), hiReadout);
    assert.ok(taReadout.includes("Tamil · Est. ₹0.95"), taReadout);
    assert.ok(taReadout.includes("Total ₹5.10"), taReadout);
    assert.ok(taReadout.includes("Placeholder media"), taReadout);

    // When placeholder flag is flipped to false (live swap), notice disappears
    const liveManifest = { ...manifest, placeholder: false };
    assert.ok(!core.computeReadout(ta, liveManifest).includes("Placeholder media"));
  });

  test("drift correction nudges softly and hard-seeks on large drift", () => {
    assert.strictEqual(core.computeHtmlAudioDriftAction(10.0, 10.02).action, "hold");
    assert.strictEqual(core.computeHtmlAudioDriftAction(10.0, 10.10).playbackRate, 0.97);
    assert.strictEqual(core.computeHtmlAudioDriftAction(10.0, 9.90).playbackRate, 1.03);
    const hard = core.computeHtmlAudioDriftAction(10.0, 10.45);
    assert.strictEqual(hard.action, "seek");
    assert.strictEqual(hard.targetTime, 10.0);
    assert.strictEqual(core.shouldResyncWebAudio(10.0, 10.08), false);
    assert.strictEqual(core.shouldResyncWebAudio(10.0, 10.22), true);
  });

  test("reel/vertical mode toggles cleanly between 16:9 and 9:16", () => {
    const ctrl = core.createSwitchController(manifest.languages, "hi");
    assert.strictEqual(ctrl.getState().aspectMode, "landscape");
    assert.strictEqual(ctrl.toggleAspectMode(), "reel");
    assert.strictEqual(ctrl.toggleAspectMode(), "landscape");
  });

  test("missing assets report clearly for error state UI", () => {
    assert.deepStrictEqual(core.summarizeMissingAssets(null, {}), ["manifest.json"]);
    assert.deepStrictEqual(
      core.summarizeMissingAssets(manifest, {
        videoFailed: true,
        missingAudio: ["ta"],
        missingCaptions: ["bn"],
      }),
      [manifest.videoSrc, "ta", "bn"]
    );
    assert.deepStrictEqual(core.summarizeMissingAssets(manifest, {}), []);
  });

  console.log(`\nPASS: ${passed}/${passed} stage logic tests passed.`);
}

run();
