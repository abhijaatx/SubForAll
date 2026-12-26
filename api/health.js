export default function handler(req, res) {
  res.json({ ok: true, sarvam_key_configured: !!process.env.SARVAM_API_KEY, platform: "vercel" });
}
