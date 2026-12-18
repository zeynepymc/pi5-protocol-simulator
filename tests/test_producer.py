from dataclasses import replace

from gemsim.clock import SimClock
from gemsim.config import Settings
from gemsim.fake_gemini import FakeGemini
from gemsim.producer import Producer

S = Settings()


def make(scenario_fail=None, mode="normal", settings=S):
    clock = SimClock(1_800_000_000.0)
    return Producer(FakeGemini(fail=scenario_fail), clock, settings, mode=mode), clock


def test_normal_batch_goes_to_queue():
    p, _ = make()
    assert p.refill("normal") == "api"
    assert len(p.queue) == 10
    assert all(r["backup"] is False for r in p.queue)


def test_out_of_range_record_is_dropped():
    p, _ = make()
    p.refill("out_of_range")
    assert len(p.queue) == 9
    assert p.stats["dropped:out_of_range:alt_m"] == 1


def test_missing_field_record_is_dropped():
    p, _ = make()
    p.refill("missing_field")
    assert len(p.queue) == 9


def test_stale_batch_falls_back():
    p, _ = make()
    assert p.refill("stale") == "fallback"
    assert all(r["backup"] is True for r in p.queue)


def test_bad_json_falls_back():
    p, _ = make()
    assert p.refill("bad_json") == "fallback"
    assert p.stats["bad_json"] == 1


def test_api_failures_fall_back():
    for fail in ("timeout", "rate_limit", "offline"):
        p, _ = make(scenario_fail=fail)
        assert p.refill("normal") == "fallback"
        assert len(p.queue) == 10 and p.queue[0]["backup"] is True


def test_queue_is_bounded():
    p, _ = make(settings=replace(S, queue_max=15))
    for _ in range(5):
        p.refill("normal")
    assert len(p.queue) <= 15
    assert p.stats["queue_dropped_oldest"] > 0


def test_inject_mode_keeps_faulty_with_tag():
    p, _ = make(mode="inject")
    p.refill("out_of_range")
    assert len(p.queue) == 10
    assert sum(1 for r in p.queue if r["fault"]) == 1


def test_record_going_stale_in_queue_is_dropped():
    p, clock = make()
    p.refill("normal")
    clock.advance(1000)  # kuyrukta cok beklediler
    assert p.next_record() is None
    assert p.stats["dropped:stale_in_queue"] == 10
