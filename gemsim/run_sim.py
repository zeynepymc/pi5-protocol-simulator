"""Simulasyon dongusu: API (sahte/gercek) -> denetim -> kuyruk -> kilitli gonderim (sanal).

Ornek:
  uv run python -m gemsim.run_sim --scenario normal --count 30
  uv run python -m gemsim.run_sim --scenario target --count 30
  uv run python -m gemsim.run_sim --fail offline --count 30       # yedek veriye gecis
  uv run python -m gemsim.run_sim --scenario out_of_range --mode inject --count 30
"""
import argparse
import json
import time
from collections import Counter

from .clock import SimClock
from .config import Settings
from .fake_gemini import FAILS, SCENARIOS, FakeGemini
from .guard import apply_limits, peak_rss_mb
from .producer import Producer
from .ratelock import RateLock


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario", default="normal", choices=SCENARIOS)
    ap.add_argument("--mode", default="normal", choices=["normal", "inject"])
    ap.add_argument("--fail", default=None, choices=FAILS)
    ap.add_argument("--count", type=int, default=30, help="gonderilecek paket sayisi")
    ap.add_argument("--speed", type=float, default=200.0, help="zaman hizlandirma; 0 = bekleme yok")
    ap.add_argument("--real", action="store_true", help="gercek Gemini (anahtar + model gerekir)")
    ap.add_argument("--mem-mb", type=int, default=None)
    ap.add_argument("--cpus", type=int, default=None)
    args = ap.parse_args(argv)

    s = Settings()
    limits = apply_limits(args.mem_mb or s.mem_mb, args.cpus or s.cpus)
    clock = SimClock()

    if args.real:
        from .real_gemini import RealGemini
        client = RealGemini()
    else:
        client = FakeGemini(fail=args.fail)

    prod = Producer(client, clock, s, mode=args.mode)
    lock = RateLock(s.min_interval_s, clock.now)

    sent = Counter()
    seq = 0
    ticks = 0
    max_ticks = args.count * 5  # sonsuz donguye karsi emniyet
    while seq < args.count and ticks < max_ticks:
        ticks += 1
        if len(prod.queue) <= s.low_watermark:
            prod.refill(args.scenario)
        if lock.ready():
            rec = prod.next_record()
            if rec is not None:
                lock.mark()
                seq += 1
                sent["backup" if rec.get("backup") else "api"] += 1
                if rec.get("fault"):
                    sent["faulty"] += 1
                print(f"#{seq:03d} {'YEDEK' if rec.get('backup') else 'api  '} "
                      f"target={rec.get('target')} fault={rec.get('fault', [])}")
        clock.advance(s.interval_s)
        if args.speed > 0:
            time.sleep(s.interval_s / args.speed)

    summary = {
        "sent_total": seq,
        "sent": dict(sent),
        "producer": dict(prod.stats),
        "lock_blocked": lock.blocked,
        "peak_rss_mb": round(peak_rss_mb(), 1),
        "limits_applied": limits,
        "queue_cap": s.queue_max,
    }
    print("\nOZET:", json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
