"""Bolum 5.3 & 8.4: Kalici oturum sayaci (SESSION) ve kalici saatlik airtime defteri (ledger)."""
import json
import math
import os
import time

from .config import atomic_write_text

MAX_SESSION = 65535


def next_session(session_file: str) -> int:
    """Kalici SESSION sayacini 1 artirir ve ilk yayindan once atomik diske yazar."""
    cur = 0
    if os.path.exists(session_file):
        try:
            with open(session_file, "r", encoding="utf-8") as f:
                cur = int(f.read().strip())
        except (OSError, ValueError):
            cur = 0
    nxt = cur + 1
    if nxt > MAX_SESSION:
        raise RuntimeError(f"SESSION {MAX_SESSION} sinirini asti; yeni PSK uretilmeli")
    atomic_write_text(session_file, f"{nxt}\n", mode=0o600)
    return nxt


class PersistentLedger:
    """Kayan 1 saatlik kalici airtime defteri (monotonik sure + duvar saati kaydi)."""

    def __init__(
        self,
        ledger_file: str,
        *,
        duty_cap: float = 0.01,
        window_s: float = 3600.0,
        p0_reserve_frac: float = 0.25,
        clk_sync_ok: bool = True,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ):
        self.ledger_file = ledger_file
        self.duty_cap = duty_cap
        self.window_s = window_s
        self.p0_reserve_frac = p0_reserve_frac
        self.cap_s = duty_cap * window_s                      # 36.0 s
        self.p1p2_cap_s = (1.0 - p0_reserve_frac) * self.cap_s  # 27.0 s

        t_m = time.monotonic() if now_mono is None else now_mono
        t_w = time.time() if now_wall is None else now_wall

        self._mono_entries: list[tuple[float, float]] = []  # (mono_t, cost_s)
        self._wall_entries: list[tuple[float, float]] = []  # (wall_utc, cost_s)
        self._penalty_initial_s: float = 0.0
        self._penalty_start_mono: float = t_m
        self.assumed_missing_or_corrupt: bool = False

        self._load(t_m, t_w, clk_sync_ok)

    def _load(self, now_mono: float, now_wall: float, clk_sync_ok: bool) -> None:
        if not os.path.exists(self.ledger_file):
            self.assumed_missing_or_corrupt = True
            self._penalty_initial_s = 0.5 * self.cap_s  # 18.0 s varsayilan
            self._penalty_start_mono = now_mono
            return
        try:
            with open(self.ledger_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, list):
                raise ValueError("Defter liste degil")
            parsed: list[tuple[float, float]] = []
            for item in raw:
                if not isinstance(item, (list, tuple)) or len(item) != 2:
                    raise ValueError("Bozuk defter satiri")
                w_t, cost = float(item[0]), float(item[1])
                if not (math.isfinite(w_t) and math.isfinite(cost)) or cost < 0:
                    raise ValueError("Gecersiz airtime/zaman")
                parsed.append((w_t, cost))
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.assumed_missing_or_corrupt = True
            self._penalty_initial_s = 0.5 * self.cap_s
            self._penalty_start_mono = now_mono
            return

        if not parsed:
            return

        if clk_sync_ok:
            for w_t, cost in parsed:
                # Saat geriye giderse gelecekteki damgalari simdiye kirp (sonsuz sisirme onlenir)
                eff_w = min(w_t, now_wall)
                age = now_wall - eff_w
                if 0.0 <= age <= self.window_s:
                    self._mono_entries.append((now_mono - age, cost))
                    self._wall_entries.append((eff_w, cost))
        else:
            # Saat guvenilir degilse tum kayitlar tam sayilir ve pencere boyunca sonumlenir
            self._penalty_initial_s = sum(cost for _, cost in parsed)
            self._penalty_start_mono = now_mono
            self._wall_entries = list(parsed)

    def _prune(self, now_mono: float) -> None:
        cutoff = now_mono - self.window_s
        self._mono_entries = [(t, c) for t, c in self._mono_entries if t >= cutoff]

    def _penalty_s(self, now_mono: float) -> float:
        if self._penalty_initial_s <= 0.0:
            return 0.0
        elapsed = max(0.0, now_mono - self._penalty_start_mono)
        if elapsed >= self.window_s:
            self._penalty_initial_s = 0.0
            return 0.0
        return self._penalty_initial_s * (1.0 - elapsed / self.window_s)

    def used_s(self, now_mono: float | None = None) -> float:
        t_m = time.monotonic() if now_mono is None else now_mono
        self._prune(t_m)
        return sum(c for _, c in self._mono_entries) + self._penalty_s(t_m)

    def allowed(self, cost_s: float, *, is_p0: bool, now_mono: float | None = None) -> bool:
        t_m = time.monotonic() if now_mono is None else now_mono
        cap = self.cap_s if is_p0 else self.p1p2_cap_s
        return self.used_s(t_m) + cost_s <= cap + 1e-9

    def record(self, cost_s: float, *, now_mono: float | None = None, now_wall: float | None = None, persist: bool = True) -> None:
        t_m = time.monotonic() if now_mono is None else now_mono
        t_w = time.time() if now_wall is None else now_wall
        self._prune(t_m)
        self._mono_entries.append((t_m, cost_s))
        self._wall_entries = [(w, c) for w, c in self._wall_entries if t_w - w <= self.window_s]
        self._wall_entries.append((t_w, cost_s))
        if persist:
            self.save()

    def reload(self, *, clk_sync_ok: bool = True, now_mono: float | None = None, now_wall: float | None = None) -> None:
        t_m = time.monotonic() if now_mono is None else now_mono
        t_w = time.time() if now_wall is None else now_wall
        self._mono_entries.clear()
        self._wall_entries.clear()
        self._penalty_initial_s = 0.0
        self.assumed_missing_or_corrupt = False
        self._load(t_m, t_w, clk_sync_ok)

    def save(self) -> None:
        payload = json.dumps([[round(w, 3), round(c, 6)] for w, c in self._wall_entries])
        atomic_write_text(self.ledger_file, payload, mode=0o600)
