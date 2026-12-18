import math


def make_fallback(n: int, now: float, step_s: float, start_index: int = 0) -> list[dict]:
    """Yedek veri: deterministik dairesel rota. Her kayit backup=True isaretli."""
    out = []
    for i in range(n):
        a = (start_index + i) * 0.05
        out.append({
            "ts": round(now + i * step_s, 3),
            "lat": round(39.90 + 0.01 * math.sin(a), 6),
            "lon": round(32.80 + 0.01 * math.cos(a), 6),
            "alt_m": 300.0,
            "speed_ms": 25.0,
            "target": False,
            "backup": True,
        })
    return out
