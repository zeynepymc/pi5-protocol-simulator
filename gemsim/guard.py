"""Pi 5 kaynak sinirlarini Ubuntu'da taklit eder (surec ici)."""
import os
import resource


def apply_limits(mem_mb: int, cpus: int) -> dict:
    info = {"cpus": None, "mem_mb": None}
    try:
        allowed = sorted(os.sched_getaffinity(0))[:cpus]
        os.sched_setaffinity(0, set(allowed))
        info["cpus"] = len(allowed)
    except (AttributeError, OSError):
        pass
    try:
        limit = mem_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        info["mem_mb"] = mem_mb
    except (ValueError, OSError):
        pass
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
