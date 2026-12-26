import { fetchWithTimeout, validateTranslateBody } from "./_lib.js";

export default async function handler(req, res) {
  if (req.method !== "POST") return res.status(405).json({ error: "POST only" });
  const key = process.env.SARVAM_API_KEY;
  if (!key) return res.status(503).json({ error: "SARVAM_API_KEY not set on server" });
  const invalid = validateTranslateBody(req.body);
  if (invalid) return res.status(400).json({ error: invalid });
  const { texts, source_language = "en-IN", target_language = "ta-IN" } = req.body;
  const out = [];
  try {
    for (const t of texts) {
      const r = await fetchWithTimeout("https://api.sarvam.ai/translate", {
        method: "POST",
        headers: { "Content-Type": "application/json", "api-subscription-key": key },
        body: JSON.stringify({ input: t, source_language_code: source_language,
          target_language_code: target_language, model: "mayura:v1", mode: "modern-colloquial" }),
      });
      const j = await r.json().catch(() => ({}));
      if (!r.ok) return res.status(502).json({ error: "Sarvam translate failed", detail: j });
      out.push(j.translated_text || t);
    }
  } catch (err) {
    const timedOut = err && err.name === "AbortError";
    return res.status(504).json({ error: timedOut ? "Sarvam translate timed out" : "Sarvam translate unreachable" });
  }
  res.json({ translated: out });
}
