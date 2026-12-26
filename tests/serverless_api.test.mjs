// Run: node --test tests/serverless_api.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  isSupportedLanguage,
  validateTranslateBody,
  validateTtsBody,
  MAX_TEXTS,
  MAX_TEXT_CHARS,
} from "../api/_lib.js";

test("supported languages are the 10 Indic languages plus English", () => {
  for (const code of ["hi-IN", "ta-IN", "te-IN", "bn-IN", "mr-IN",
                      "kn-IN", "ml-IN", "gu-IN", "pa-IN", "ur-IN", "en-IN"]) {
    assert.equal(isSupportedLanguage(code), true, code);
  }
  assert.equal(isSupportedLanguage("fr-FR"), false);
  assert.equal(isSupportedLanguage(undefined), false);
});

test("translate body validation", () => {
  assert.equal(validateTranslateBody({ texts: ["hello"] }), null);
  assert.match(validateTranslateBody({}), /texts\[\] required/);
  assert.match(validateTranslateBody({ texts: [] }), /texts\[\] required/);
  assert.match(
    validateTranslateBody({ texts: Array(MAX_TEXTS + 1).fill("x") }),
    /capped/);
  assert.match(
    validateTranslateBody({ texts: ["x".repeat(MAX_TEXT_CHARS + 1)] }),
    /at most/);
  assert.match(
    validateTranslateBody({ texts: ["hi"], target_language: "fr-FR" }),
    /unsupported target_language/);
  assert.match(
    validateTranslateBody({ texts: ["hi"], source_language: "ta-IN", target_language: "ta-IN" }),
    /same/);
});

test("tts body validation", () => {
  assert.equal(validateTtsBody({ text: "vanakkam" }), null);
  assert.match(validateTtsBody({}), /text required/);
  assert.match(validateTtsBody({ text: "   " }), /text required/);
  assert.match(
    validateTtsBody({ text: "x".repeat(MAX_TEXT_CHARS + 1) }), /capped/);
  assert.match(
    validateTtsBody({ text: "hi", target_language: "de-DE" }),
    /unsupported target_language/);
});
