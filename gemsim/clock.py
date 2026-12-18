import time


class SimClock:
    """Sanal saat: 22 sn'lik araligi gercekte 0.2 sn'de gecirebilmek icin."""

    def __init__(self, start: float | None = None):
        self._t = time.time() if start is None else start

    def now(self) -> float:
        return self._t

    def advance(self, dt: float) -> None:
        self._t += dt


class ScaledClock:
    """Coklu surecler arasi senkronize saat (hiz=1.0 -> gercek duvar saati)."""

    def __init__(self, epoch_t0: float, mono_t0: float, speed: float = 1.0):
        self.epoch_t0 = epoch_t0
        self.mono_t0 = mono_t0
        self.speed = max(0.01, float(speed))

    def now(self) -> float:
        return self.epoch_t0 + (time.monotonic() - self.mono_t0) * self.speed
