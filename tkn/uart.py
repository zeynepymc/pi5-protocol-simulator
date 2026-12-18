"""Bolum 4.3 & 8.3: uart_writer (4 kuralli son savunma hatti) ve SocatBridge yardimcisi."""
import os
import shutil
import subprocess
import tempfile
import time
from collections import Counter

from .config import RadioConfig, SchedulerConfig
from .crypto import MAX_ENVELOPE_BYTES, wire_bytes
from .ledger import PersistentLedger
from .scheduler import TxGate, airtime_s


class UartWriteBlocked(RuntimeError):
    """uart_writer son savunma hatti tarafindan engellendi."""


class UartWriter:
    """Zamanlayicidan bagimsiz 4 sert kurali zorlayan son savunma hatti (Bolum 8.3):
    1. Zarf <= 128 B
    2. Monotonik min_gap_s
    3. Kendi bagimsiz kalici defteri <= 36 s
    4. tx_gate == ARMED
    """

    def __init__(
        self,
        ser,
        *,
        r_cfg: RadioConfig,
        s_cfg: SchedulerConfig,
        ledger: PersistentLedger,
        gate: TxGate,
    ):
        self.ser = ser
        self.r_cfg = r_cfg
        self.s_cfg = s_cfg
        self.ledger = ledger
        self.gate = gate
        self.last_tx_mono: float | None = None
        self.stats: Counter = Counter()

    def write_envelope(
        self,
        envelope: bytes,
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> tuple[bool, str]:
        t_m = time.monotonic() if now_mono is None else now_mono
        t_w = time.time() if now_wall is None else now_wall

        if self.gate.state != "ARMED":
            self.stats["blocked:gate"] += 1
            return False, f"gate_{self.gate.state.lower()}"

        if len(envelope) > MAX_ENVELOPE_BYTES:
            self.stats["blocked:size"] += 1
            return False, "size_exceeded"

        if self.last_tx_mono is not None and t_m - self.last_tx_mono < self.s_cfg.min_gap_s:
            self.stats["blocked:min_gap"] += 1
            return False, "min_gap"

        cost = airtime_s(len(envelope), self.s_cfg, self.r_cfg)
        # Mutlak sinir her zaman 36 s (is_p0=True -> cap_s = duty_cap * window_s)
        if not self.ledger.allowed(cost, is_p0=True, now_mono=t_m):
            self.stats["blocked:ledger_36s"] += 1
            return False, "ledger_cap_36s"

        frame = wire_bytes(
            envelope,
            fixed_mode_prefix=self.r_cfg.fixed_mode_prefix,
            target_addr=self.r_cfg.target_addr,
            target_ch=self.r_cfg.target_ch,
        )
        try:
            self.ser.write(frame)
            self.ser.flush()
        except Exception as e:
            self.stats["uart_error"] += 1
            self.gate.record_error()
            return False, f"uart_error:{e}"

        self.gate.record_ok()
        self.last_tx_mono = t_m
        self.ledger.record(cost, now_mono=t_m, now_wall=t_w, persist=False)
        self.stats["written_packets"] += 1
        self.stats["written_bytes"] += len(frame)
        return True, "ok"


class TknSocatBridge:
    """/tmp/tkn_tx <-> /tmp/tkn_rx sanal seri port cifti (Faz 1)."""

    def __init__(self, tx_link: str = "/tmp/tkn_tx", rx_link: str = "/tmp/tkn_rx"):
        self.tx_link = tx_link
        self.rx_link = rx_link
        self._proc: subprocess.Popen | None = None

    def __enter__(self) -> "TknSocatBridge":
        if shutil.which("socat") is None:
            raise RuntimeError("socat bulunamadi (Ubuntu: sudo apt install socat)")
        for p in (self.tx_link, self.rx_link):
            os.makedirs(os.path.dirname(os.path.abspath(p)), exist_ok=True)
            if os.path.exists(p) or os.path.islink(p):
                os.unlink(p)
        cmd = [
            "socat",
            "-d",
            "-d",
            f"pty,raw,echo=0,link={self.tx_link}",
            f"pty,raw,echo=0,link={self.rx_link}",
        ]
        self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if os.path.exists(self.tx_link) and os.path.exists(self.rx_link):
                return self
            if self._proc.poll() is not None:
                raise RuntimeError("socat beklenmeden kapandi")
            time.sleep(0.02)
        self.__exit__(None, None, None)
        raise TimeoutError("socat /tmp/tkn_tx <-> /tmp/tkn_rx olusmadi")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        for p in (self.tx_link, self.rx_link):
            if os.path.exists(p) or os.path.islink(p):
                try:
                    os.unlink(p)
                except OSError:
                    pass
