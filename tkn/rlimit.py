"""Pi 5 kaynak sinirlari (CPU cekirdek sabitleme + guvenli bellek izleme).

Not: ARM64 (Raspberry Pi 5) uzerinde RLIMIT_AS sanal adres alanini kisitladigi icin
pyzmq/OpenSSL/Rust tahsisleyicilerinde dusuk RSS'te bile sahte MemoryError uretebilir.
Bu nedenle fiziksel RAM siniri (MemoryMax/MemoryHigh) systemd cgroup v2 ile uygulanir;
apply_limits() varsayilan olarak CPU affinity ve yumusak RLIMIT_DATA/izleme uygular.
"""
from __future__ import annotations

import os
import platform
import resource


def apply_limits(mem_mb: int, cpus: int, *, enforce_rlimit_as: bool = False) -> dict:
    info: dict[str, int | str | None] = {"cpus": None, "mem_mb": None, "arch": platform.machine()}
    try:
        allowed = sorted(os.sched_getaffinity(0))[: max(1, cpus)]
        os.sched_setaffinity(0, set(allowed))
        info["cpus"] = len(allowed)
    except (AttributeError, OSError):
        pass
    if enforce_rlimit_as and platform.machine() not in ("aarch64", "arm64"):
        try:
            limit = mem_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
            info["mem_mb"] = mem_mb
        except (ValueError, OSError):
            pass
    else:
        info["mem_mb"] = mem_mb  # cgroup v2 (MemoryMax) veya yumusak hedef
    return info


def peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024  # Linux: KB


def current_rss_mb() -> float:
    """Anlik surec RSS degerini MB cinsinden okur (/proc/self/status)."""
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
    except OSError:
        pass
    return peak_rss_mb()
