"""Sanal UART hatti (socat), E22 LoRa tampon/hiz taklidi ve hat bozucu (Asama 5 & 6)."""
import os
import shutil
import subprocess
import tempfile
import threading
import time
from collections import Counter

import serial

from .config import Settings
from .ratelock import RateLock

LINE_FAULTS = ("drop", "dup", "reorder", "corrupt", "split", "all")


class SocatLink:
    """Ubuntu'da iki ucunu pyserial ile acabilecegimiz gercek sanal seri port cifti (A <-> B)."""

    def __init__(self, workdir: str | None = None):
        self._own_dir = workdir is None
        self.workdir = workdir or tempfile.mkdtemp(prefix="pisim_pty_")
        self.port_a = os.path.join(self.workdir, "ttyLoRa_A")
        self.port_b = os.path.join(self.workdir, "ttyLoRa_B")
        self._proc: subprocess.Popen | None = None

    def __enter__(self) -> "SocatLink":
        if shutil.which("socat") is None:
            raise RuntimeError("socat bulunamadi (Ubuntu: sudo apt install socat)")
        os.makedirs(self.workdir, exist_ok=True)
        for p in (self.port_a, self.port_b):
            if os.path.exists(p):
                os.unlink(p)
        cmd = [
            "socat",
            f"pty,raw,echo=0,link={self.port_a}",
            f"pty,raw,echo=0,link={self.port_b}",
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if os.path.exists(self.port_a) and os.path.exists(self.port_b):
                return self
            if self._proc.poll() is not None:
                raise RuntimeError("socat beklenmeden kapandi")
            time.sleep(0.02)
        self.__exit__(None, None, None)
        raise TimeoutError("socat sanal portlari zamaninda olusmadi")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        for p in (self.port_a, self.port_b):
            if os.path.exists(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass
        if self._own_dir and os.path.isdir(self.workdir):
            try:
                os.rmdir(self.workdir)
            except OSError:
                pass


class LineFaultInjector:
    """Hat bozucu: kayip, tekrar, sirasiz, bozuk bayt ve bolunmus paket uretir."""

    def __init__(self, fault: str | None = None):
        self.fault = fault
        self.count = 0
        self.stats: Counter = Counter()
        self._held: bytes | None = None

    def transform(self, frame: bytes) -> list[tuple[bytes, float]]:
        """Bir MAVLink cercevesini (parca, gecikme_sn) listesine donusturur."""
        if not self.fault:
            return [(frame, 0.0)]

        self.count += 1
        if self.fault == "all":
            cycle = ("normal", "drop", "dup", "reorder", "normal", "corrupt", "split")
            kind = cycle[(self.count - 1) % len(cycle)]
            trigger = True
        else:
            kind = self.fault
            trigger = self.count % 3 == 2

        if kind == "drop" and trigger:
            self.stats["injected:drop"] += 1
            return []

        if kind == "dup" and trigger:
            self.stats["injected:dup"] += 1
            return [(frame, 0.0), (frame, 0.005)]

        if kind == "reorder" and self._held is None and trigger:
            self._held = frame
            self.stats["injected:reorder_hold"] += 1
            return []

        if kind == "corrupt" and trigger:
            bad = bytearray(frame)
            idx = min(len(bad) - 3, 12)
            bad[idx] ^= 0xFF
            self.stats["injected:corrupt"] += 1
            return [(bytes(bad), 0.0)]

        if kind == "split":
            self.stats["injected:split"] += 1
            parts: list[tuple[bytes, float]] = []
            step = max(2, len(frame) // 4)
            for i in range(0, len(frame), step):
                parts.append((frame[i : i + step], 0.003 if i > 0 else 0.0))
            if self._held is not None:
                parts.append((self._held, 0.005))
                self._held = None
                self.stats["injected:reorder_emit"] += 1
            return parts

        out = [(frame, 0.0)]
        if self._held is not None:
            out.append((self._held, 0.005))
            self._held = None
            self.stats["injected:reorder_emit"] += 1
        return out

    def flush(self) -> list[tuple[bytes, float]]:
        if self._held is not None:
            held = self._held
            self._held = None
            return [(held, 0.0)]
        return []


class FaultyWireBridge:
    """Iki socat cifti arasinda calisan hat bozucu kopru (mid_a -> injector -> mid_b)."""

    def __init__(self, port_in: str, port_out: str, baud: int, fault: str):
        self.port_in = port_in
        self.port_out = port_out
        self.baud = baud
        self.injector = LineFaultInjector(fault)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)

    def _run(self) -> None:
        from .mavlink.dialect import MAVLink

        parser = MAVLink(None)
        parser.robust_parsing = True
        with (
            serial.Serial(self.port_in, self.baud, timeout=0.05) as ser_in,
            serial.Serial(self.port_out, self.baud, timeout=0.2) as ser_out,
        ):
            while not self._stop.is_set():
                chunk = ser_in.read(256)
                if not chunk:
                    continue
                for b in chunk:
                    msg = parser.parse_char(bytes([b]))
                    if msg is not None and msg.get_type() == "UAV_SIM_TELEMETRY":
                        raw = msg.get_msgbuf()
                        if raw is not None:
                            for part, delay in self.injector.transform(bytes(raw)):
                                if delay > 0:
                                    time.sleep(delay)
                                ser_out.write(part)
                                ser_out.flush()
            for part, delay in self.injector.flush():
                if delay > 0:
                    time.sleep(delay)
                ser_out.write(part)
                ser_out.flush()


class VirtualLoRaSender:
    """Sanal E22-900T22S gonderici: sert aralik kilidi, paket boyutu kilidi, 2.4 kbps hiz ve tampon."""

    def __init__(self, ser, settings: Settings, clock_fn, speed: float = 1.0):
        self.ser = ser
        self.s = settings
        self.clock_fn = clock_fn
        self.speed = max(0.01, float(speed))
        self.lock = RateLock(settings.min_interval_s, clock_fn)
        self.stats: Counter = Counter()
        self._buf_bytes = 0.0
        self._last_drain_t = clock_fn()

    def _drain_buffer(self) -> None:
        now = self.clock_fn()
        dt = max(0.0, now - self._last_drain_t)
        self._last_drain_t = now
        bytes_per_s = self.s.air_rate_bps / 8.0
        self._buf_bytes = max(0.0, self._buf_bytes - dt * bytes_per_s)

    @property
    def buffer_occupancy_bytes(self) -> int:
        self._drain_buffer()
        return int(round(self._buf_bytes))

    def send(self, frame: bytes) -> tuple[bool, str]:
        """Kilidi ve tamponu kontrol ederek cerceveyi sanal seri porta yazar."""
        limit = min(self.s.max_packet_bytes, self.s.module_max_packet_bytes)
        if len(frame) > limit:
            self.stats["blocked:size"] += 1
            return False, "size_locked"

        if not self.lock.ready():
            self.stats["blocked:interval"] += 1
            return False, "interval_locked"

        self._drain_buffer()
        if self._buf_bytes + len(frame) > self.s.lora_buffer_bytes:
            self.stats["blocked:buffer_full"] += 1
            return False, "buffer_full"

        self.lock.mark()
        self._buf_bytes += len(frame)

        # 2.4 kbps hava hizini taklit ederek seri porta parcali/yavas yaz
        bytes_per_s = (self.s.air_rate_bps / 8.0) * self.speed
        chunk_size = 8
        for i in range(0, len(frame), chunk_size):
            part = frame[i : i + chunk_size]
            self.ser.write(part)
            self.ser.flush()
            if bytes_per_s > 0:
                time.sleep(len(part) / bytes_per_s)

        self.stats["tx_packets"] += 1
        self.stats["tx_bytes"] += len(frame)
        self.stats["max_tx_bytes"] = max(self.stats["max_tx_bytes"], len(frame))
        return True, "ok"
