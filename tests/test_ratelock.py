from gemsim.ratelock import RateLock


def test_lock_blocks_fast_loop():
    t = [0.0]
    lock = RateLock(20, lambda: t[0])
    assert lock.ready()
    lock.mark()
    for _ in range(100):  # dongu cok hizlansa bile
        t[0] += 0.1
        assert not lock.ready()
    t[0] = 20.0
    assert lock.ready()
    assert lock.blocked == 100
