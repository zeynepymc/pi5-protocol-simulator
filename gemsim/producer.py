"""Uretici: API'den toplu kayit alir, denetler, SINIRLI kuyruga koyar.
API hatasi veya tamamen bozuk yanit -> yedek veriye gec (backup=True)."""
from collections import Counter, deque

from .config import Settings
from .errors import GeminiUnavailable
from .fallback import make_fallback
from .validator import parse_batch, validate_record


class Producer:
    def __init__(self, client, clock, settings: Settings, mode: str = "normal"):
        """mode='normal': bozuk kayit atilir.
        mode='inject': bozuk kayit 'fault' etiketiyle kuyruga girer (protokol testi icin)."""
        self.client, self.clock, self.s, self.mode = client, clock, settings, mode
        self.queue: deque[dict] = deque()
        self.stats: Counter = Counter()
        self._last_ts = float("-inf")
        self._fb_index = 0
        self.last_error: str | None = None

    # --- kuyruk (hep sinirli) ---
    def _push(self, d: dict) -> None:
        if len(self.queue) >= self.s.queue_max:
            self.queue.popleft()
            self.stats["queue_dropped_oldest"] += 1
        self.queue.append(d)
        self.stats["queue_max_len"] = max(self.stats["queue_max_len"], len(self.queue))

    def _next_start(self) -> float:
        now = self.clock.now()
        if self._last_ts == float("-inf"):
            return now
        return max(now, self._last_ts + self.s.interval_s)

    def _use_fallback(self) -> str:
        recs = make_fallback(self.s.batch_size, self._next_start(), self.s.interval_s, self._fb_index)
        self._fb_index += self.s.batch_size
        for r in recs:
            self._push(r)
        self._last_ts = recs[-1]["ts"]
        self.stats["fallback_batches"] += 1
        return "fallback"

    # --- API turu ---
    def refill(self, scenario: str) -> str:
        self.stats["api_calls"] += 1
        now = self.clock.now()
        try:
            text = self.client.generate_batch(
                self.s.batch_size, scenario, self._next_start(), self.s.interval_s
            )
        except GeminiUnavailable as e:
            self.stats[f"api_fail:{e.kind}"] += 1
            self.last_error = getattr(self.client, "last_error", e.kind)
            return self._use_fallback()

        raw = parse_batch(text)
        if raw is None:
            self.stats["bad_json"] += 1
            return self._use_fallback()

        accepted = 0
        for item in raw:
            rec, issues = validate_record(item, now, self.s.max_age_s, self.s.ts_future_horizon_s)
            if rec is not None and rec.ts <= self._last_ts:
                issues = issues + ["ts_not_increasing"]
            if issues and self.mode == "normal":
                for i in issues:
                    self.stats[f"dropped:{i}"] += 1
                continue
            d = dict(item) if isinstance(item, dict) else {"raw": repr(item)}
            d["backup"] = False
            if self.mode == "inject":
                d["fault"] = issues
            if rec is not None and not issues:
                self._last_ts = rec.ts
            self._push(d)
            accepted += 1

        if accepted == 0:
            return self._use_fallback()
        self.stats["api_batches_ok"] += 1
        return "api"

    def next_record(self) -> dict | None:
        """Kuyruktan siradaki kaydi alir; kuyrukta beklerken eskiyen kaydi atar."""
        while self.queue:
            d = self.queue.popleft()
            ts = d.get("ts")
            if (self.mode == "normal" and isinstance(ts, (int, float))
                    and self.clock.now() - ts > self.s.max_age_s):
                self.stats["dropped:stale_in_queue"] += 1
                continue
            return d
        return None
