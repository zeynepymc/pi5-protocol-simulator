"""Gercek Gemini istemcisi (ISTEGE BAGLI). DOGRULANMADI: google-genai arayuzunu ve
model adini kurulumdan once resmi Google belgelerinden kontrol et.

Gerekenler:  uv sync --extra gemini
Ortam:       export GEMINI_API_KEY=...   (koda/loga/sohbete ASLA yazma)
             export GEMINI_MODEL=...     (AI Studio'da gordugun model adi)
"""
import os
import sys

from .errors import GeminiUnavailable

SCENARIO_TEXT = {
    "normal": "Normal ucus. TUM kayitlarda target=false.",
    "target": "Hedef tespiti. Ilk 3 kayitta target=false, sonraki 3 ARDISIK kayitta target=true, geri kalan tum kayitlarda target=false.",
}

PROMPT = """Sentetik IHA telemetri kaydi uret. SADECE su JSON'u dondur, baska metin yok:
{{"records": [{{"ts": float, "lat": float, "lon": float, "alt_m": float, "speed_ms": float, "target": bool}}]}}
Kayit sayisi: {n}. Senaryo: {scenario}.
Ilk kayit zamani (epoch saniye): {now}. Kayitlar arasi {step_s} saniye artsin.
Degerler: lat -90..90, lon -180..180, alt_m -100..10000, speed_ms 0..100. Birbirini izleyen kayitlar fiziksel olarak tutarli olsun."""


class RealGemini:
    def __init__(self, model: str | None = None):
        from google import genai  # istege bagli bagimlilik

        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY ortam degiskeni yok")
        self.model = model or os.environ.get("GEMINI_MODEL")
        if not self.model:
            raise RuntimeError("GEMINI_MODEL ortam degiskeni yok (model adini koda sabitleme)")
        self._client = genai.Client(api_key=key)
        self._key = key
        self.last_error: str | None = None

    def generate_batch(self, n: int, scenario: str, now: float, step_s: float) -> str:
        text = SCENARIO_TEXT.get(scenario, SCENARIO_TEXT["normal"])
        prompt = PROMPT.format(n=n, scenario=text, now=now, step_s=step_s)
        try:
            resp = self._client.models.generate_content(
                model=self.model,
                contents=prompt,
                config={"response_mime_type": "application/json", "temperature": 0.4},
            )
            self.last_error = None
            return resp.text or ""
        except Exception as e:
            msg = str(e).replace(self._key, "***")[:300]
            self.last_error = f"{type(e).__name__}: {msg}"
            print(f"[gemini hata] {self.last_error}", file=sys.stderr)
            kind = "rate_limit_429" if "429" in msg else "error"
            raise GeminiUnavailable(kind) from e
