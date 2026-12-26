import { fetchWithTimeout, validateTtsBody } from "./_lib.js";

export default async function handler(req, res) {
  if (req.method !== "POST") return res.status(405).json({ error: "POST only" });
  const key = process.env.SARVAM_API_KEY;
  if (!key) return res.status(503).json({ error: "SARVAM_API_KEY not set on server" });
  const invalid = validateTtsBody(req.body);
  if (invalid) return res.status(400).json({ error: invalid });
  const { text, target_language = "ta-IN", speaker = "simran_en_customer" } = req.body;
  let r;
  try {
    r = await fetchWithTimeout("https://api.sarvam.ai/text-to-speech", {
      method: "POST",
      headers: { "Content-Type": "application/json", "api-subscription-key": key },
      body: JSON.stringify({ inputs: [text], target_language_code: target_language,
        speaker, model: "bulbul:v4-flash" }),
    });
  } catch (err) {
    const timedOut = err && err.name === "AbortError";
    return res.status(504).json({ error: timedOut ? "Sarvam TTS timed out" : "Sarvam TTS unreachable" });
  }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) return res.status(502).json({ error: "Sarvam TTS failed", detail: j });
  res.json({ audio_base64: (j.audios || [])[0] || null });
}
