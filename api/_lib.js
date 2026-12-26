// Shared validation for DubKaro's serverless Sarvam endpoints.
// Files prefixed with "_" are helpers, not routes, on Vercel.

// The 10 Indian languages DubKaro ships, plus English.
export const SUPPORTED_LANGUAGES = new Set([
  "hi-IN", "ta-IN", "te-IN", "bn-IN", "mr-IN",
  "kn-IN", "ml-IN", "gu-IN", "pa-IN", "ur-IN", "en-IN",
]);

export const MAX_TEXTS = 120;        // caption lines per translate call
export const MAX_TEXT_CHARS = 2000;  // per line / per TTS input
export const UPSTREAM_TIMEOUT_MS = 25_000;

export function isSupportedLanguage(code) {
  return typeof code === "string" && SUPPORTED_LANGUAGES.has(code);
}

// Returns an error string, or null when the translate payload is usable.
export function validateTranslateBody(body) {
  const { texts, source_language = "en-IN", target_language = "ta-IN" } = body || {};
  if (!Array.isArray(texts) || texts.length === 0) return "texts[] required";
  if (texts.length > MAX_TEXTS) return `texts[] capped at ${MAX_TEXTS} lines`;
  if (texts.some((t) => typeof t !== "string" || t.length > MAX_TEXT_CHARS)) {
    return `each text must be a string of at most ${MAX_TEXT_CHARS} characters`;
  }
  if (!isSupportedLanguage(source_language)) return `unsupported source_language: ${source_language}`;
  if (!isSupportedLanguage(target_language)) return `unsupported target_language: ${target_language}`;
  if (source_language === target_language) return "source and target language are the same";
  return null;
}

// Returns an error string, or null when the TTS payload is usable.
export function validateTtsBody(body) {
  const { text, target_language = "ta-IN" } = body || {};
  if (typeof text !== "string" || !text.trim()) return "text required";
  if (text.length > MAX_TEXT_CHARS) return `text capped at ${MAX_TEXT_CHARS} characters`;
  if (!isSupportedLanguage(target_language)) return `unsupported target_language: ${target_language}`;
  return null;
}

// fetch with a hard timeout so a hung upstream cannot hold the function open.
export async function fetchWithTimeout(url, options, timeoutMs = UPSTREAM_TIMEOUT_MS) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    clearTimeout(timer);
  }
}
