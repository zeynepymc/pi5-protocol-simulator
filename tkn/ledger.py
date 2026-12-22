from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

HOURLY_LIMIT_S = 36.0
REGULAR_FRAC = 0.75
REGULAR_LIMIT_S = HOURLY_LIMIT_S * REGULAR_FRAC
MISSING_LEDGER_ASSUMED_S = 18.0


def estimate_airtime_s(n_bytes: int, air_rate_bps: int = 2400) -> float:
    raw = (n_bytes * 8.0) / air_rate_bps
    model_a = 0.15 + raw * 1.25
    model_b = raw * 1.50
    return max(model_a, model_b)


def read_boot_id() -> str:
    p = Path("/proc/sys/kernel/random/boot_id")
    return p.read_text(encoding="utf-8").strip() if p.exists() else "no-boot-id"


@dataclass(slots=True)
class LedgerEntry:
    wall_s: float
    mono_s: float
    boot_id: str
    airtime_s: float


class AirtimeLedger:
    def __init__(self, path: Path, clock_synced: bool = True) -> None:
        self.path = path.resolve()
        self.boot_id = read_boot_id()
        self.entries: list[LedgerEntry] = []
        self._load(clock_synced)

    def _load(self, clock_synced: bool) -> None:
        if not self.path.exists():
            now_w, now_m = time.time(), time.monotonic()
            self.entries = [LedgerEntry(now_w, now_m, self.boot_id, MISSING_LEDGER_ASSUMED_S)]
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.entries = [
                LedgerEntry(
                    wall_s=float(e["wall_s"]),
                    mono_s=float(e["mono_s"]),
                    boot_id=str(e["boot_id"]),
                    airtime_s=float(e["airtime_s"]),
                )
                for e in raw.get("entries", [])
            ]
        except (OSError, ValueError, KeyError):
            now_w, now_m = time.time(), time.monotonic()
            self.entries = [LedgerEntry(now_w, now_m, self.boot_id, MISSING_LEDGER_ASSUMED_S)]
        self.prune(clock_synced)

    def prune(self, clock_synced: bool) -> None:
        now_w = time.time()
        now_m = time.monotonic()
        kept: list[LedgerEntry] = []
        for e in self.entries:
            if e.boot_id == self.boot_id:
                if (now_m - e.mono_s) < 3600.0:
                    kept.append(e)
            elif clock_synced:
                if 0.0 <= (now_w - e.wall_s) < 3600.0:
                    kept.append(e)
            else:
                kept.append(e)
        self.entries = kept

    def used_s(self, clock_synced: bool = True) -> float:
        self.prune(clock_synced)
        return sum(e.airtime_s for e in self.entries)

    def allow(self, prio: str, cost_s: float, clock_synced: bool = True) -> bool:
        used = self.used_s(clock_synced)
        limit = HOURLY_LIMIT_S if prio == "P0" else REGULAR_LIMIT_S
        return (used + cost_s) <= limit

    def record(self, cost_s: float) -> None:
        self.entries.append(
            LedgerEntry(time.time(), time.monotonic(), self.boot_id, cost_s)
        )
        self._save_atomic()

    def _save_atomic(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"entries": [{"wall_s": e.wall_s, "mono_s": e.mono_s, "boot_id": e.boot_id, "airtime_s": e.airtime_s} for e in self.entries]},
            separators=(",", ":"),
        ).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(dir=self.path.parent, prefix=".ledger_")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_name, self.path)
        finally:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
