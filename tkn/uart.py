from __future__ import annotations

import time
from enum import IntEnum
from typing import Any, Protocol

from tkn.codec import MAX_ENVELOPE_SIZE, TxResult
from tkn.crypto import wire_bytes
from tkn.ledger import AirtimeLedger, HOURLY_LIMIT_S, estimate_airtime_s


class TxGate(IntEnum):
    DISARMED = 0
    ARMED = 1
    LOCKED = 2


class SerialPort(Protocol):
    def write(self, data: bytes) -> int: ...
    def flush(self) -> None: ...


class UartWriter:
    def __init__(
        self,
        port: SerialPort,
        ledger: AirtimeLedger,
        *,
        profile: str = "field",
        min_gap_s: float = 5.0,
        fixed_mode_prefix: bool = False,
        target_prefix: bytes = b"\x00\x02\x12",
        framer: Any | None = None,
    ) -> None:
        self.framer = framer  # MavlinkFramer: zarfi MAVLink v2 TKN_SECURE ile sarar
        self.port = port
        self.ledger = ledger
        self.profile = profile
        self.gate = TxGate.ARMED if profile == "test" else TxGate.DISARMED
        self.min_gap_s = min_gap_s
        self.fixed_mode_prefix = fixed_mode_prefix
        self.target_prefix = target_prefix
        self.last_tx_mono: float = -1e9
        self.consecutive_uart_errs: int = 0
        self.cnt_uart_err: int = 0

    def wire_len(self, envelope: bytes) -> int:
        """Havaya cikan gercek bayt sayisi (MAVLink cercevesi + sabit mod on eki dahil)."""
        n = self.framer.frame_len(envelope) if self.framer is not None else len(envelope)
        return n + (len(self.target_prefix) if self.fixed_mode_prefix else 0)

    def tx_gate_byte(self) -> int:
        prf = 1 if self.profile == "test" else 0
        return (prf << 2) | int(self.gate)

    def arm(self) -> bool:
        if self.gate == TxGate.LOCKED:
            return False
        self.gate = TxGate.ARMED
        return True

    def disarm(self) -> None:
        if self.gate != TxGate.LOCKED:
            self.gate = TxGate.DISARMED

    def unlock(self) -> None:
        self.consecutive_uart_errs = 0
        self.gate = TxGate.DISARMED

    def send(
        self,
        envelope: bytes,
        *,
        session: int,
        clock_synced: bool = True,
        now_mono: float | None = None,
    ) -> tuple[TxResult, float]:
        if session >= 65535:
            self.gate = TxGate.LOCKED
            return TxResult.REFUSE_SESSION_LIMIT, 0.0
        if self.gate == TxGate.LOCKED:
            return TxResult.LOCKED_SKIP, 0.0
        if self.gate != TxGate.ARMED:
            return TxResult.REFUSE_GATE, 0.0
        if len(envelope) > MAX_ENVELOPE_SIZE:
            return TxResult.REFUSE_SIZE, 0.0

        now_m = now_mono if now_mono is not None else time.monotonic()
        if (now_m - self.last_tx_mono) < self.min_gap_s:
            return TxResult.DEFER_MIN_GAP, 0.0

        cost_s = estimate_airtime_s(self.wire_len(envelope))
        if (self.ledger.used_s(clock_synced) + cost_s) > HOURLY_LIMIT_S:
            return TxResult.DEFER_LEDGER, cost_s

        payload = self.framer.frame(envelope) if self.framer is not None else envelope
        frame = wire_bytes(payload, self.fixed_mode_prefix, self.target_prefix)
        try:
            written = self.port.write(frame)
            self.port.flush()
            if written != len(frame):
                raise OSError(f"Kismi yazma: {written}/{len(frame)}")
        except OSError:
            self.consecutive_uart_errs += 1
            self.cnt_uart_err = min(255, self.cnt_uart_err + 1)
            if self.consecutive_uart_errs >= 3:
                self.gate = TxGate.LOCKED
            return TxResult.UART_ERR, 0.0

        self.consecutive_uart_errs = 0
        self.last_tx_mono = now_m
        self.ledger.record(cost_s)
        return TxResult.SENT, cost_s