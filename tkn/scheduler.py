from __future__ import annotations

import json
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tkn.codec import (
    BlkFlags, DetectionBlock, HealthPayload, StatePayload, SysErr,
    TxResult, VER_TYPE_HEALTH, VER_TYPE_STATE, flag_names,
    pack_health, pack_state,
)
from tkn.crypto import derive_session_key, seal_envelope
from tkn.ledger import AirtimeLedger, estimate_airtime_s
from tkn.sysmon import append_rotating_jsonl
from tkn.uart import TxGate, UartWriter

MAX_DET_QUEUE = 8


@dataclass(slots=True)
class QueuedDetection:
    det_lat: int
    det_lon: int
    det_class: int
    det_conf: int
    det_id: int
    t_detected_s: int
    det_err_m: int
    cv: bool
    gpsd: bool
    first_tx_mono: float | None = None
    next_rep: int = 0  # 0: ilk yayin, 1: +10s, 2: +25s


@dataclass
class TxScheduler:
    psk: bytes
    session: int
    uart: UartWriter
    ledger: AirtimeLedger
    log_path: Path
    state_interval_s: float = 60.0
    health_every_n: int = 20
    repeat_offsets_s: tuple[float, float] = (10.0, 25.0)
    min_gap_s: float = 5.0

    ctr: int = 0
    tx_count: int = 0
    cycles_since_health: int = 0
    health_sent_once: bool = False
    last_sent_sys_err: int = 0
    last_tx_mono: float = -1e9
    last_state_mono: float = -1e9
    cnt_defer: int = 0
    cnt_guard_block: int = 0
    sys_err: SysErr = SysErr(0)
    blk_flags: BlkFlags = BlkFlags(0)
    det_queue: deque[QueuedDetection] = field(default_factory=deque)
    _ks: bytes = field(init=False)

    def __post_init__(self) -> None:
        self._ks = derive_session_key(self.psk, self.session)

    def enqueue_detection(self, det: QueuedDetection) -> None:
        if len(self.det_queue) >= MAX_DET_QUEUE:
            self.det_queue.popleft()
            self.sys_err |= SysErr.QUEUE_OVERFLOW
        self.det_queue.append(det)

    def _pick_p0(self, now_m: float) -> QueuedDetection | None:
        # 1. Ilk yayinlar (REP=0) tekrarlardan her zaman once gelir
        for item in self.det_queue:
            if item.next_rep == 0:
                return item
        # 2. Vadesi gelmis tekrarlar (+10s, +25s)
        for item in self.det_queue:
            if item.first_tx_mono is None:
                continue
            idx = item.next_rep - 1
            if idx < len(self.repeat_offsets_s):
                due = item.first_tx_mono + self.repeat_offsets_s[idx]
                if now_m >= due:
                    return item
        return None

    def tick(
        self,
        *,
        latest_state: StatePayload | None,
        health_snapshot: HealthPayload,
        clock_synced: bool = True,
        now_mono: float | None = None,
    ) -> dict[str, Any] | None:
        now_m = now_mono if now_mono is not None else time.monotonic()

        if self.uart.gate != TxGate.ARMED:
            return None
        if (now_m - self.last_tx_mono) < self.min_gap_s:
            return None

        # Aday secimi: P0 -> P1 -> P2
        p0_item = self._pick_p0(now_m) if latest_state is not None else None
        p1_due = (latest_state is not None) and ((now_m - self.last_state_mono) >= self.state_interval_s)
        p2_due = (
            (not self.health_sent_once)
            or (int(self.sys_err) != self.last_sent_sys_err)
            or (self.cycles_since_health >= self.health_every_n)
        )

        prio: str
        ver_type: int
        plaintext: bytes
        det_id: int | None = None
        rep: int | None = None

        if p0_item is not None and latest_state is not None:
            prio = "P0"
            ver_type = VER_TYPE_STATE
            dt_s = max(0, min(255, latest_state.t_sample - p0_item.t_detected_s))
            meta = (p0_item.next_rep & 0x03) | ((1 if p0_item.cv else 0) << 2) | ((1 if p0_item.gpsd else 0) << 3)
            det_block = DetectionBlock(
                det_lat=p0_item.det_lat,
                det_lon=p0_item.det_lon,
                det_class=p0_item.det_class,
                det_conf=p0_item.det_conf,
                det_id=p0_item.det_id,
                det_dt_s=dt_s,
                det_err_m=p0_item.det_err_m,
                det_meta=meta,
            )
            st = StatePayload(
                t_sample=latest_state.t_sample,
                lat=latest_state.lat,
                lon=latest_state.lon,
                alt_rel=latest_state.alt_rel,
                roll=latest_state.roll,
                pitch=latest_state.pitch,
                yaw=latest_state.yaw,
                gs=latest_state.gs,
                flags=latest_state.flags | (1 << 4),  # DP = 1
                fc_mode=latest_state.fc_mode,
                gps_fix_sats=latest_state.gps_fix_sats,
                batt_pct=latest_state.batt_pct,
                sys_err=int(self.sys_err),
                det=det_block,
            )
            plaintext = pack_state(st)
            det_id = p0_item.det_id
            rep = p0_item.next_rep
        elif p1_due and latest_state is not None:
            prio = "P1"
            ver_type = VER_TYPE_STATE
            st = StatePayload(
                t_sample=latest_state.t_sample,
                lat=latest_state.lat,
                lon=latest_state.lon,
                alt_rel=latest_state.alt_rel,
                roll=latest_state.roll,
                pitch=latest_state.pitch,
                yaw=latest_state.yaw,
                gs=latest_state.gs,
                flags=latest_state.flags & ~(1 << 4),  # DP = 0
                fc_mode=latest_state.fc_mode,
                gps_fix_sats=latest_state.gps_fix_sats,
                batt_pct=latest_state.batt_pct,
                sys_err=int(self.sys_err),
                det=None,
            )
            plaintext = pack_state(st)
        elif p2_due:
            prio = "P2"
            ver_type = VER_TYPE_HEALTH
            hp = HealthPayload(
                uptime_s=health_snapshot.uptime_s,
                tx_count=self.tx_count,
                airtime_ms_1h=int(round(self.ledger.used_s(clock_synced) * 1000.0)),
                sys_err=int(self.sys_err),
                blk_flags=int(self.blk_flags),
                backup_since_s=health_snapshot.backup_since_s,
                cpu_temp_c=health_snapshot.cpu_temp_c,
                cpu_load=health_snapshot.cpu_load,
                ram_pct=health_snapshot.ram_pct,
                queue_len=len(self.det_queue),
                tx_gate=self.uart.tx_gate_byte(),
                cnt_defer=min(65535, self.cnt_defer),
                cnt_uart_err=self.uart.cnt_uart_err,
                cnt_guard_block=min(65535, self.cnt_guard_block),
                px_age_s=health_snapshot.px_age_s,
            )
            plaintext = pack_health(hp)
        else:
            return None

        next_ctr = self.ctr + 1
        envelope = seal_envelope(
            self.psk, self.session, next_ctr, ver_type, plaintext, session_key=self._ks
        )
        cost_s = estimate_airtime_s(self.uart.wire_len(envelope))

        if not self.ledger.allow(prio, cost_s, clock_synced):
            self.sys_err |= SysErr.LEDGER_DEFERRED
            self.cnt_defer += 1
            return self._log_tx(
                TxResult.DEFER_LEDGER, ctr=next_ctr, ver_type=ver_type,
                env_len=len(envelope), cost_s=cost_s, prio=prio,
                det_id=det_id, rep=rep, clock_synced=clock_synced,
            )

        res, actual_cost = self.uart.send(envelope, session=self.session, clock_synced=clock_synced, now_mono=now_m)
        if res != TxResult.SENT:
            if res == TxResult.UART_ERR:
                self.sys_err |= SysErr.UART_WRITE_ERR
                if self.uart.gate == TxGate.LOCKED:
                    self.sys_err |= SysErr.TX_LOCKED
            return self._log_tx(
                res, ctr=next_ctr, ver_type=ver_type, env_len=len(envelope),
                cost_s=cost_s, prio=prio, det_id=det_id, rep=rep,
                clock_synced=clock_synced,
            )

        # Basarili yayin -> sayaclar ve durum guncellenir
        self.ctr = next_ctr
        self.tx_count += 1
        self.last_tx_mono = now_m
        self.sys_err &= ~SysErr.LEDGER_DEFERRED

        if prio == "P0" and p0_item is not None:
            self.last_state_mono = now_m  # P0 duzenli STATE sayacini sifirlar
            self.cycles_since_health += 1
            if p0_item.next_rep == 0:
                p0_item.first_tx_mono = now_m
            p0_item.next_rep += 1
            if p0_item.next_rep > len(self.repeat_offsets_s):
                self.det_queue.remove(p0_item)
        elif prio == "P1":
            self.last_state_mono = now_m
            self.cycles_since_health += 1
        elif prio == "P2":
            self.health_sent_once = True
            self.cycles_since_health = 0
            self.last_sent_sys_err = int(self.sys_err)
            self.blk_flags = BlkFlags(0)  # Sadece SENT sonrasi temizlenir

        return self._log_tx(
            TxResult.SENT, ctr=self.ctr, ver_type=ver_type, env_len=len(envelope),
            cost_s=actual_cost, prio=prio, det_id=det_id, rep=rep,
            clock_synced=clock_synced,
        )

    def _log_tx(
        self,
        res: TxResult,
        *,
        ctr: int,
        ver_type: int,
        env_len: int,
        cost_s: float,
        prio: str,
        det_id: int | None,
        rep: int | None,
        clock_synced: bool,
    ) -> dict[str, Any]:
        row: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "mono": round(time.monotonic(), 3),
            "dir": "tx",
            "res": f"0x{int(res):02x}",
            "name": res.name,
            "ctr": ctr,
            "type": "STATE" if ver_type == VER_TYPE_STATE else "HEALTH",
            "len": env_len,
            "airtime_est_s": round(cost_s, 3),
            "ledger_used_s": round(self.ledger.used_s(clock_synced), 3),
            "prio": prio,
            "gate": self.uart.gate.name,
            "sys_err": f"0x{int(self.sys_err):04x}",
            "sys_err_names": flag_names(self.sys_err),
            "blk_flags": f"0x{int(self.blk_flags):04x}",
            "blk_flag_names": flag_names(self.blk_flags),
        }
        if det_id is not None:
            row["det_id"] = det_id
            row["rep"] = rep
        label = "STATE+DET" if (ver_type == VER_TYPE_STATE and det_id is not None) else row["type"]
        det_part = f" | tespit=#{det_id} rep={rep}" if det_id is not None else ""
        err_part = f" | hata={','.join(row['sys_err_names'])}" if row["sys_err_names"] else ""
        row["summary"] = (
            f"[TX {res.name}] #{ctr} {prio} {label} ({env_len}B, {cost_s:.3f}s) | "
            f"defter={row['ledger_used_s']:.2f}/36.0s kapi={self.uart.gate.name}{det_part}{err_part}"
        )
        if not append_rotating_jsonl(self.log_path, row):
            self.sys_err |= SysErr.DISK_IO_ERR
        return row