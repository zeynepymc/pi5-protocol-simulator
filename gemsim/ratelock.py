class RateLock:
    """Sert gonderim kilidi: dongu hizlansa bile min_interval_s dolmadan paket cikmaz."""

    def __init__(self, min_interval_s: float, clock_fn):
        self.min_interval_s = min_interval_s
        self._clock = clock_fn
        self._last = None
        self.blocked = 0

    def ready(self) -> bool:
        if self._last is None or self._clock() - self._last >= self.min_interval_s:
            return True
        self.blocked += 1
        return False

    def mark(self) -> None:
        self._last = self._clock()
