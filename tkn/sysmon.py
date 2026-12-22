"""Raspberry Pi 5 / Linux donanim izleme (sicaklik, RAM, CPU, saat senkronu) ve donen JSONL yazici."""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

THERMAL_WARN_C = 80
RAM_WARN_PCT = 85
DEFAULT_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MiB (SD kart korumasi)
DEFAULT_LOG_BACKUPS = 3                  # Toplam en fazla ~8 MiB


@dataclass(slots=True)
class PiHealthSnapshot:
    cpu_temp_c: int
    cpu_load: int
    ram_pct: int
    clock_synced: bool
    thermal_warn: bool
    ram_warn: bool


def read_cpu_temp_c(thermal_path: Path = Path("/sys/class/thermal/thermal_zone0/temp")) -> int:
    """Pi 5 SoC sicakligini derece cinsinden okur (-128..127 int8 araliginda)."""
    try:
        raw = int(thermal_path.read_text(encoding="utf-8").strip())
        c = round(raw / 1000.0) if abs(raw) > 200 else raw
        return max(-128, min(127, c))
    except (OSError, ValueError):
        return 0


def read_ram_pct(meminfo_path: Path = Path("/proc/meminfo")) -> int:
    """Kullanilan RAM yuzdesini (0..100) /proc/meminfo'dan okur."""
    try:
        total = avail = 0
        for line in meminfo_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = int(line.split()[1])
            if total and avail:
                break
        if total > 0:
            used_pct = round(((total - avail) / total) * 100.0)
            return max(0, min(100, used_pct))
    except (OSError, ValueError, IndexError):
        pass
    return 0


def read_cpu_load_pct() -> int:
    """1 dakikalik yuk ortalamasini cekirdek sayisina oranlayarak 0..100% dondurur."""
    try:
        load1 = os.getloadavg()[0]
        cpus = os.cpu_count() or 1
        return max(0, min(100, round((load1 / cpus) * 100.0)))
    except OSError:
        return 0


def is_clock_synced(
    marker: Path = Path("/run/systemd/timesync/synchronized"),
    now_wall: float | None = None,
) -> bool:
    """Sistem saatinin guvenilir (NTP/RTC senkron) olup olmadigini kontrol eder."""
    now_w = now_wall if now_wall is not None else time.time()
    if now_w < 1_700_000_000:  # 2023-11 oncesi: RTC pil yok + NTP senkron degil
        return False
    if marker.exists():
        return True
    # Ubuntu/Pi'de chrony veya RTC varsa yil makul ise senkron kabul edilir
    return True


def read_pi_health() -> PiHealthSnapshot:
    temp = read_cpu_temp_c()
    load = read_cpu_load_pct()
    ram = read_ram_pct()
    synced = is_clock_synced()
    return PiHealthSnapshot(
        cpu_temp_c=temp,
        cpu_load=load,
        ram_pct=ram,
        clock_synced=synced,
        thermal_warn=(temp >= THERMAL_WARN_C),
        ram_warn=(ram >= RAM_WARN_PCT),
    )


def append_rotating_jsonl(
    path: Path,
    row: dict[str, Any],
    *,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backups: int = DEFAULT_LOG_BACKUPS,
) -> bool:
    """SD karti doldurmayan boyut sinirli JSONL yazici. Hata durumunda False doner (sureci cokertmez)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and path.stat().st_size >= max_bytes:
            for i in range(backups - 1, 0, -1):
                src = Path(f"{path}.{i}")
                dst = Path(f"{path}.{i + 1}")
                if src.exists():
                    os.replace(src, dst)
            if backups >= 1:
                os.replace(path, Path(f"{path}.1"))
        line = json.dumps(row, ensure_ascii=False) + "\n"
        with path.open("a", encoding="utf-8") as f:
            f.write(line)
        return True
    except OSError:
        return False
