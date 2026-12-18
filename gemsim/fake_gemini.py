"""Sahte Gemini: kota harcamadan API davranisini taklit eder.

Gercek API gibi METIN (JSON string) dondurur; dogrulama uretici tarafinda yapilir.
"""
import json
import random
import time

from .errors import GeminiUnavailable

SCENARIOS = ("normal", "target", "stale", "out_of_range", "missing_field", "bad_json")
FAILS = ("timeout", "rate_limit", "offline", "flaky")


class FakeGemini:
    def __init__(self, fail: str | None = None, seed: int = 1, latency_s: float = 0.0):
        self.fail = fail
        self.rng = random.Random(seed)
        self.latency_s = latency_s
        self.calls = 0
        self._lat, self._lon = 39.90, 32.80

    def generate_batch(self, n: int, scenario: str, now: float, step_s: float) -> str:
        self.calls += 1
        if self.latency_s:
            time.sleep(self.latency_s)
        if self.fail == "timeout" or (self.fail == "flaky" and self.calls % 3 == 0):
            raise GeminiUnavailable("timeout")
        if self.fail == "rate_limit":
            raise GeminiUnavailable("rate_limit_429")
        if self.fail == "offline":
            raise GeminiUnavailable("offline")

        recs = []
        for i in range(n):
            self._lat += self.rng.uniform(0, 0.0004)
            self._lon += self.rng.uniform(0, 0.0004)
            recs.append({
                "ts": round(now + i * step_s, 3),
                "lat": round(self._lat, 6),
                "lon": round(self._lon, 6),
                "alt_m": round(300 + self.rng.uniform(-5, 5), 1),
                "speed_ms": round(25 + self.rng.uniform(-2, 2), 1),
                "target": False,
            })

        if scenario == "target":
            for i in (3, 4, 5):
                if i < n:
                    recs[i]["target"] = True
        elif scenario == "stale":
            for r in recs:
                r["ts"] -= 600
        elif scenario == "out_of_range":
            recs[min(4, n - 1)]["alt_m"] = 99999.0
        elif scenario == "missing_field":
            recs[min(2, n - 1)].pop("lat")
        elif scenario == "bad_json":
            return json.dumps({"records": recs})[:60]  # yarim kesilmis cikti

        return json.dumps({"records": recs})
