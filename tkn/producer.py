"""TKN-Link v1.3 Asama 1 Uretici (tkn-producer): Gemini API / sahte API + yedek_veri."""
import json
import math
import os
import random
import sys
from collections import Counter, deque

from tkn.codec import SENTINEL_FC_MODE
from tkn.errors import GeminiUnavailable
from tkn.guard import CONTRACT_VERSION
from tkn.validator import parse_batch

DET_CLASS_MAP = {"hedef-A": 1, "hedef-B": 2, "hedef-C": 3}

SCENARIO_TEXT = {
    "normal": "Normal ucus. TUM kayitlarda det=null, alt_rel_m 60..110 arasi olsun.",
    "target": "Hedef tespiti. Ilk 2 kayitta det=null; 3., 4. kayitlarda det dolu olsun; kalanlarda det=null.",
    "multi_target": "Coklu hedef. Kayit 2 ve 5'te farkli koordinatli det dolu olsun.",
    "alt_warn": "Yuksek irtifa. Kayitlardan birinde alt_rel_m=130.0 (120 m AGL ustu) olsun.",
}

PROMPT = """Sentetik sabit kanat IHA telemetri kaydi uret. SADECE su JSON'u dondur, baska metin yok:
{{"records": [{{"lat": float, "lon": float, "alt_rel_m": float, "roll_deg": float, "pitch_deg": float, "yaw_deg": float, "gs_ms": float, "det": null | {{"det_lat": float, "det_lon": float, "det_class": "hedef-A", "det_conf": int}}}}]}}
Kayit sayisi: {n}. Senaryo: {scenario}.
Araliklar: lat 39.85..39.98, lon 32.78..32.92, alt_rel_m 40..115 (senaryo istemedikce <=115), roll_deg -25..25, pitch_deg -15..15, yaw_deg 0..360, gs_ms 14..28.
Her kayit bir oncekinin fiziksel devami olsun."""


def make_tkn_fallback(n: int, start_index: int = 0) -> list[dict]:
    """Kesintide devreye giren dairesel yedek rota (src='yedek_veri', flags.source=1)."""
    out = []
    for i in range(n):
        idx = start_index + i
        a = idx * 0.08
        out.append({
            "lat": round(39.900 + 0.006 * math.sin(a), 6),
            "lon": round(32.800 + 0.006 * math.cos(a), 6),
            "alt_rel_m": 85.0,
            "roll_deg": 4.0,
            "pitch_deg": -0.5,
            "yaw_deg": round((math.degrees(a) + 90.0) % 360.0, 2),
            "gs_ms": 18.5,
            "det": None,
            "src": "yedek_veri",
        })
    return out


class RealTknGemini:
    def __init__(self, model: str | None = None):
        from google import genai

        key = os.environ.get("GEMINI_API_KEY")
        if not key:
            raise RuntimeError("GEMINI_API_KEY ortam degiskeni yok")
        self.model = model or os.environ.get("GEMINI_MODEL")
        if not self.model:
            raise RuntimeError("GEMINI_MODEL ortam degiskeni yok")
        self._client = genai.Client(api_key=key)
        self._key = key
        self.last_error: str | None = None

    def generate_batch(self, n: int, scenario: str) -> str:
        text = SCENARIO_TEXT.get(scenario, SCENARIO_TEXT["normal"])
        prompt = PROMPT.format(n=n, scenario=text)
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
            print(f"[tkn gemini hata] {self.last_error}", file=sys.stderr)
            kind = "rate_limit_429" if "429" in msg else "error"
            raise GeminiUnavailable(kind) from e


class FakeTknGemini:
    def __init__(self, fail: str | None = None, seed: int = 1):
        self.fail = fail
        self.rng = random.Random(seed)
        self.calls = 0
        self.last_error: str | None = None
        self._lat, self._lon = 39.9334, 32.8597

    def generate_batch(self, n: int, scenario: str) -> str:
        self.calls += 1
        if self.fail == "offline":
            self.last_error = "offline"
            raise GeminiUnavailable("offline")
        if self.fail == "timeout":
            self.last_error = "timeout"
            raise GeminiUnavailable("timeout")
        if self.fail == "rate_limit":
            self.last_error = "rate_limit_429"
            raise GeminiUnavailable("rate_limit_429")
        if scenario == "bad_json":
            return '{"records": [{"lat": 39.9'

        recs = []
        for _ in range(n):
            self._lat += self.rng.uniform(0.0001, 0.0004)
            self._lon += self.rng.uniform(0.0001, 0.0004)
            recs.append({
                "lat": round(self._lat, 6),
                "lon": round(self._lon, 6),
                "alt_rel_m": round(85.0 + self.rng.uniform(-5.0, 5.0), 1),
                "roll_deg": round(self.rng.uniform(-5.0, 5.0), 2),
                "pitch_deg": round(self.rng.uniform(-2.0, 2.0), 2),
                "yaw_deg": round(self.rng.uniform(250.0, 290.0), 2),
                "gs_ms": round(18.5 + self.rng.uniform(-1.5, 1.5), 2),
                "det": None,
            })

        if scenario == "target" and n >= 3:
            recs[2]["det"] = {
                "det_lat": round(recs[2]["lat"] + 0.0007, 6),
                "det_lon": round(recs[2]["lon"] + 0.0005, 6),
                "det_class": "hedef-A",
                "det_conf": 87,
            }
        elif scenario == "multi_target" and n >= 5:
            for idx in (1, 4):
                recs[idx]["det"] = {
                    "det_lat": round(recs[idx]["lat"] + 0.0005 * idx, 6),
                    "det_lon": round(recs[idx]["lon"] + 0.0004 * idx, 6),
                    "det_class": "hedef-A",
                    "det_conf": 85 + idx,
                }
        elif scenario == "alt_warn" and n >= 2:
            recs[1]["alt_rel_m"] = 132.0
        elif scenario == "out_of_range" and n >= 2:
            recs[1]["alt_rel_m"] = 220.0
        return json.dumps({"records": recs})


class TknProducer:
    """Sinirli kuyruklu (50..100 kayit) uretici; hata/kesintide yedek_veri'ye gecer."""

    def __init__(
        self,
        client,
        queue_max: int = 100,
        batch_size: int = 10,
        *,
        backup_only: bool = False,
        recovery_successes: int = 2,
    ):
        self.client = client
        self.queue_max = queue_max
        self.batch_size = batch_size
        self.backup_only = backup_only
        self.recovery_successes = recovery_successes
        self.queue: deque[dict] = deque()
        self.stats: Counter = Counter()
        self._fb_idx = 0
        self._seq = 0
        self._det_id = 0
        self.last_error: str | None = None
        self.in_backup = backup_only
        self.gemini_error = False
        self._ok_streak = 0
        self._backup_started_mono: float | None = None

    def _push(self, item: dict) -> None:
        if len(self.queue) >= self.queue_max:
            self.queue.popleft()
            self.stats["queue_dropped_oldest"] += 1
        self.queue.append(item)

    def _fallback(self, now_mono: float | None = None, *, reset_streak: bool = True) -> str:
        if not self.in_backup and now_mono is not None:
            self._backup_started_mono = now_mono
        self.in_backup = True
        if reset_streak:
            self._ok_streak = 0
        self.stats["fallback_batches"] += 1
        for r in make_tkn_fallback(self.batch_size, self._fb_idx):
            self._push(r)
        self._fb_idx += self.batch_size
        return "yedek_veri"

    def backup_since_s(self, now_mono: float) -> float:
        if not self.in_backup or self._backup_started_mono is None:
            return 0.0
        return max(0.0, now_mono - self._backup_started_mono)

    def refill(self, scenario: str = "normal", *, now_mono: float | None = None) -> str:
        if self.backup_only:
            self.gemini_error = False
            if self._backup_started_mono is None and now_mono is not None:
                self._backup_started_mono = now_mono
            return self._fallback(now_mono)

        self.stats["api_calls"] += 1
        try:
            text = self.client.generate_batch(self.batch_size, scenario)
        except GeminiUnavailable as e:
            self.stats[f"api_fail:{e.kind}"] += 1
            self.last_error = getattr(self.client, "last_error", e.kind)
            self.gemini_error = True
            return self._fallback(now_mono)

        raw = parse_batch(text)
        if not raw:
            self.stats["bad_json"] += 1
            self.last_error = "bad_json"
            self.gemini_error = True
            return self._fallback(now_mono)

        self.stats["api_batches_ok"] += 1
        self.last_error = None

        if self.in_backup:
            self._ok_streak += 1
            if self._ok_streak < self.recovery_successes:
                # 2 ardisik basarili yanit dolmadan yedekten cikilmaz
                return self._fallback(now_mono, reset_streak=False)
            # Canliya donus: eski yedek/bayat kuyruk kayitlarini temizle
            self.queue.clear()
            self.in_backup = False
            self.gemini_error = False
            self._backup_started_mono = None
            self.stats["recovered_to_live"] += 1
        else:
            self.gemini_error = False

        for r in raw:
            if isinstance(r, dict):
                r = dict(r)
                r["src"] = "gemini_canli"
                self._push(r)
        return "gemini_canli"

    def next_events(
        self,
        now_unix: float,
        scenario: str = "normal",
        *,
        now_mono: float | None = None,
    ) -> tuple[dict, dict | None]:
        """Bir ZeroMQ telem.state (v=2) kaydi ve varsa bir vision.detection (v=2) kaydi uretir."""
        if not self.queue:
            self.refill(scenario, now_mono=now_mono)
        rec = self.queue.popleft()
        self._seq += 1
        src = rec.get("src", "gemini_canli")
        t_sample = int(now_unix)

        state_env = {
            "v": CONTRACT_VERSION,
            "t_sample": t_sample,
            "seq": self._seq,
            "src": src,
            "lat_deg": rec.get("lat_deg", rec.get("lat")),
            "lon_deg": rec.get("lon_deg", rec.get("lon")),
            "alt_rel_m": rec.get("alt_rel_m"),
            "roll_deg": rec.get("roll_deg", 0.0),
            "pitch_deg": rec.get("pitch_deg", 0.0),
            "yaw_deg": rec.get("yaw_deg", 0.0),
            "gs_ms": rec.get("gs_ms", 18.5),
            "fc_mode": rec.get("fc_mode", SENTINEL_FC_MODE),
            "gps_fix": rec.get("gps_fix", 3),
            "sats": rec.get("sats", 12),
            "batt_pct": rec.get("batt_pct", 85),
            "gemini_api_failed": bool(self.gemini_error),
        }
        det_env = None
        det = rec.get("det")
        if isinstance(det, dict):
            self._det_id = (self._det_id % 255) + 1
            raw_cls = det.get("det_class", 1)
            det_class = DET_CLASS_MAP.get(raw_cls, 1) if isinstance(raw_cls, str) else int(raw_cls)
            det_env = {
                "v": CONTRACT_VERSION,
                "t_detected_s": t_sample,
                "seq": self._seq,
                "src": src,
                "det_id": self._det_id,
                "det_lat_deg": det.get("det_lat_deg", det.get("det_lat", state_env["lat_deg"])),
                "det_lon_deg": det.get("det_lon_deg", det.get("det_lon", state_env["lon_deg"])),
                "det_class": det_class,
                "det_conf": int(det.get("det_conf", 85)),
                "det_err_m": int(det.get("det_err_m", 10)),
                "cv": bool(det.get("cv", True)),
                "gpsd": bool(det.get("gpsd", False)),
            }
        return state_env, det_env
