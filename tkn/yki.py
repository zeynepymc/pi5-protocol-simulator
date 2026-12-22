from __future__ import annotations

import json
import math
import os
import tempfile
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tkn.codec import (
    BlkFlags, HDR_SIZE, HealthPayload, RangeMask, RxResult, RxWarn,
    SENTINEL_I16, SENTINEL_I32, SENTINEL_U16, SENTINEL_U8, SYNC_BYTE,
    StatePayload, SysErr, TAG_SIZE, VER_TYPE_HEALTH, VER_TYPE_STATE,
    flag_names, unpack_health, unpack_state,
)
from tkn.crypto import check_header, derive_session_key, unseal_envelope
from tkn.sysmon import append_rotating_jsonl

BUF_LIMIT = 512
BODY_TIMEOUT_S = 0.200
JUMP_SPEED_LIMIT_MS = 100.0
MAX_DET_HISTORY_PER_ID = 16
MAX_KS_CACHE = 8

_DET_CLASS_NAMES = {1: "hedef-A", 2: "hedef-B", 3: "hedef-C"}
_TX_GATE_NAMES = {0: "DISARMED", 1: "ARMED", 2: "LOCKED"}


def _decode_state_dict(sp: StatePayload) -> dict[str, Any]:
    return {
        "lat_deg": None if sp.lat == SENTINEL_I32 else round(sp.lat / 1e7, 6),
        "lon_deg": None if sp.lon == SENTINEL_I32 else round(sp.lon / 1e7, 6),
        "alt_rel_m": None if sp.alt_rel == SENTINEL_I16 else round(sp.alt_rel / 10.0, 1),
        "roll_deg": None if sp.roll == SENTINEL_I16 else round(sp.roll / 100.0, 2),
        "pitch_deg": None if sp.pitch == SENTINEL_I16 else round(sp.pitch / 100.0, 2),
        "yaw_deg": None if sp.yaw == SENTINEL_U16 else round(sp.yaw / 100.0, 2),
        "gs_ms": None if sp.gs == SENTINEL_U16 else round(sp.gs / 100.0, 2),
        "batt_pct": None if sp.batt_pct == SENTINEL_U8 else sp.batt_pct,
        "gps_fix": (sp.gps_fix_sats >> 5) & 0x07,
        "sats": sp.gps_fix_sats & 0x1F,
        "armed": bool(sp.fc_mode & 0x80) if sp.fc_mode != 0x7F else None,
        "fc_mode": None if sp.fc_mode == 0x7F else (sp.fc_mode & 0x7F),
    }


def _decode_det_dict(sp: StatePayload) -> dict[str, Any] | None:
    if sp.det is None:
        return None
    d = sp.det
    return {
        "det_id": d.det_id,
        "class": _DET_CLASS_NAMES.get(d.det_class, f"sinif-{d.det_class}"),
        "conf_pct": d.det_conf,
        "lat_deg": round(d.det_lat / 1e7, 6),
        "lon_deg": round(d.det_lon / 1e7, 6),
        "dt_s": d.det_dt_s,
        "err_m": None if d.det_err_m == SENTINEL_U8 else d.det_err_m,
        "rep": d.det_meta & 0x03,
        "cv": bool(d.det_meta & (1 << 2)),
        "gpsd": bool(d.det_meta & (1 << 3)),
    }


def _decode_health_dict(hp: HealthPayload) -> dict[str, Any]:
    return {
        "uptime_s": hp.uptime_s,
        "tx_count": hp.tx_count,
        "airtime_s_1h": round(hp.airtime_ms_1h / 1000.0, 3),
        "cpu_temp_c": hp.cpu_temp_c,
        "cpu_load_pct": hp.cpu_load,
        "ram_pct": hp.ram_pct,
        "queue_len": hp.queue_len,
        "tx_gate": _TX_GATE_NAMES.get(hp.tx_gate & 0x03, "UNKNOWN"),
        "tx_profile": "test" if (hp.tx_gate & (1 << 2)) else "field",
        "cnt_defer": hp.cnt_defer,
        "cnt_uart_err": hp.cnt_uart_err,
        "cnt_guard_block": hp.cnt_guard_block,
        "px_age_s": None if hp.px_age_s == 255 else hp.px_age_s,
    }


def _haversine_m(lat1_e7: int, lon1_e7: int, lat2_e7: int, lon2_e7: int) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1_e7 / 1e7), math.radians(lat2_e7 / 1e7)
    dp = math.radians((lat2_e7 - lat1_e7) / 1e7)
    dl = math.radians((lon2_e7 - lon1_e7) / 1e7)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


class ReplayWindow:
    """64 girisli kalici replay penceresi (SESSION + CTR)."""

    def __init__(self, state_file: Path) -> None:
        self.state_file = state_file.resolve()
        self.session: int = 0
        self.max_ctr: int = 0
        self.bitmap: int = 0
        self.initialized: bool = False
        self._load()

    def _load(self) -> None:
        if not self.state_file.exists():
            return
        try:
            d = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.session = int(d["session"])
            self.max_ctr = int(d["max_ctr"])
            self.bitmap = int(d["bitmap"])
            self.initialized = bool(d["initialized"])
        except (OSError, ValueError, KeyError):
            pass

    def _save_atomic(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({
            "session": self.session,
            "max_ctr": self.max_ctr,
            "bitmap": self.bitmap,
            "initialized": self.initialized,
        }).encode("utf-8")
        fd, tmp = tempfile.mkstemp(dir=self.state_file.parent, prefix=".replay_")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.state_file)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def check_session(self, session: int) -> RxResult:
        if self.initialized and session < self.session:
            return RxResult.OLD_SESSION
        return RxResult.OK

    def accept(self, session: int, ctr: int) -> tuple[RxResult, int]:
        """AEAD dogrulandiktan SONRA cagirilir. (sonuc, gap_lost_artisi) doner."""
        if not self.initialized or session > self.session:
            is_change = self.initialized and (session > self.session)
            self.session = session
            self.max_ctr = ctr
            self.bitmap = 1
            self.initialized = True
            self._save_atomic()
            return (RxResult.OK_NEW_SESSION if is_change else RxResult.OK), 0

        if session < self.session:
            return RxResult.OLD_SESSION, 0

        if ctr > self.max_ctr:
            shift = ctr - self.max_ctr
            gap = shift - 1
            self.bitmap = ((self.bitmap << shift) | 1) & ((1 << 64) - 1) if shift < 64 else 1
            self.max_ctr = ctr
            self._save_atomic()
            return RxResult.OK, gap

        diff = self.max_ctr - ctr
        if diff >= 64:
            return RxResult.TOO_OLD, 0
        if (self.bitmap >> diff) & 1:
            return RxResult.DUPLICATE, 0

        self.bitmap |= (1 << diff)
        self._save_atomic()
        return RxResult.OK_OOO, -1  # kayip sayacini 1 azalt


@dataclass
class ReceiverEngine:
    psk: bytes
    replay: ReplayWindow
    log_path: Path
    state_interval_s: float = 60.0
    time_guard_s: float = 120.0
    stale_limit_s: float = 10.0
    rssi_trailer: bool = False
    rx_clock_synced: bool = True

    buf: bytearray = field(default_factory=bytearray)
    body_start_mono: float | None = None
    ks_cache: dict[int, bytes] = field(default_factory=dict)
    counters: Counter[str] = field(default_factory=Counter)
    latest_state: StatePayload | None = None
    latest_health: HealthPayload | None = None
    last_verified_mono: float | None = None
    detections: dict[int, list[dict[str, Any]]] = field(default_factory=dict)

    def link_status(self, now_mono: float | None = None) -> str:
        if self.last_verified_mono is None:
            return "LOST"
        age = (now_mono or time.monotonic()) - self.last_verified_mono
        if age <= 1.5 * self.state_interval_s:
            return "LIVE"
        if age <= 3.0 * self.state_interval_s:
            return "DEGRADED"
        return "LOST"

    def feed(self, chunk: bytes, now_mono: float | None = None) -> list[dict[str, Any]]:
        now_m = now_mono if now_mono is not None else time.monotonic()
        events: list[dict[str, Any]] = []

        # 200 ms govde zaman asimi kontrolu
        if self.body_start_mono is not None and (now_m - self.body_start_mono) > BODY_TIMEOUT_S:
            self.counters["timeouts"] += 1
            events.append(self._emit(RxResult.BODY_TIMEOUT, head=bytes(self.buf[:HDR_SIZE])))
            del self.buf[0]
            self.body_start_mono = None

        self.buf.extend(chunk)
        if len(self.buf) > BUF_LIMIT:
            overflow = len(self.buf) - BUF_LIMIT
            del self.buf[:overflow]
            self.counters["buf_overflow"] += 1
            events.append(self._emit(RxResult.BUF_OVERFLOW, discard=overflow))

        while True:
            # 1. HUNT
            idx = self.buf.find(SYNC_BYTE)
            if idx == -1:
                if self.buf:
                    n = len(self.buf)
                    self.buf.clear()
                    self.counters["sync_discard"] += n
                    events.append(self._emit(RxResult.SYNC_DISCARD, discard=n))
                self.body_start_mono = None
                break
            if idx > 0:
                del self.buf[:idx]
                self.counters["sync_discard"] += idx
                events.append(self._emit(RxResult.SYNC_DISCARD, discard=idx))

            # 2. HDR
            if len(self.buf) < HDR_SIZE:
                break
            header = bytes(self.buf[:HDR_SIZE])
            hdr_res, parsed = check_header(header)
            if hdr_res != RxResult.OK or parsed is None:
                self._count_res(hdr_res)
                events.append(self._emit(hdr_res, head=header))
                del self.buf[0]  # RESYNC: SYNC'ten 1 bayt ileri
                self.body_start_mono = None
                continue

            _, length, ver_type, session, ctr = parsed
            env_len = HDR_SIZE + length + TAG_SIZE
            need = env_len + (1 if self.rssi_trailer else 0)

            # 3. BODY
            if len(self.buf) < need:
                if self.body_start_mono is None:
                    self.body_start_mono = now_m
                break

            envelope = bytes(self.buf[:env_len])
            rssi_dbm = -(256 - self.buf[env_len]) if self.rssi_trailer else None
            self.body_start_mono = None

            # 4. VERIFY
            ev, consumed = self._verify(envelope, header, ver_type, session, ctr, rssi_dbm, now_m)
            events.append(ev)
            if consumed:
                del self.buf[:need]
            else:
                del self.buf[0]  # RESYNC

        return events

    def _verify(
        self,
        envelope: bytes,
        header: bytes,
        ver_type: int,
        session: int,
        ctr: int,
        rssi_dbm: int | None,
        now_m: float,
    ) -> tuple[dict[str, Any], bool]:
        if self.replay.check_session(session) == RxResult.OLD_SESSION:
            self.counters["old_session"] += 1
            return self._emit(RxResult.OLD_SESSION, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm), True

        ks = self.ks_cache.get(session)
        if ks is None:
            if len(self.ks_cache) >= MAX_KS_CACHE:
                self.ks_cache.pop(next(iter(self.ks_cache)))
            ks = derive_session_key(self.psk, session)
            self.ks_cache[session] = ks

        res, _, pt = unseal_envelope(self.psk, envelope, session_key=ks)
        if res != RxResult.OK or pt is None:
            self.counters["tag_fail"] += 1
            return self._emit(RxResult.TAG_FAIL, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm), False

        rep_res, gap = self.replay.accept(session, ctr)
        if rep_res in (RxResult.DUPLICATE, RxResult.TOO_OLD, RxResult.OLD_SESSION):
            self._count_res(rep_res)
            return self._emit(rep_res, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm), True

        if gap > 0:
            self.counters["gap_lost"] += gap
        elif gap == -1 and self.counters["gap_lost"] > 0:
            self.counters["gap_lost"] -= 1

        self.last_verified_mono = now_m
        if ver_type == VER_TYPE_HEALTH:
            h_res, hp, warn = unpack_health(pt)
            if h_res != RxResult.OK or hp is None:
                self._count_res(h_res)
                return self._emit(h_res, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm), True
            self.latest_health = hp
            self._count_res(rep_res)
            return self._emit(
                rep_res, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope),
                head=header, rssi=rssi_dbm, gap=max(0, gap), warn=warn,
                sys_err=SysErr(hp.sys_err), blk_flags=BlkFlags(hp.blk_flags),
                health_data=_decode_health_dict(hp),
            ), True

        # STATE
        s_res, sp, warn, rmask = unpack_state(pt)
        if sp is None or s_res in (RxResult.PAYLOAD_LEN_MISMATCH, RxResult.ENUM_INVALID):
            self._count_res(s_res)
            return self._emit(s_res, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm), True

        final_res = rep_res
        now_w = time.time()
        tx_clk_ok = bool(sp.flags & (1 << 10))
        if self.rx_clock_synced and tx_clk_ok:
            delta = sp.t_sample - now_w
            if delta < -self.time_guard_s:
                self.counters["old_time"] += 1
                return self._emit(RxResult.OLD_TIME, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope), head=header, rssi=rssi_dbm, t_sample=sp.t_sample), True
            if delta > self.time_guard_s:
                rmask |= RangeMask.T_SAMPLE
                s_res = RxResult.RANGE_INVALID
            elif delta > 2.0:
                warn |= RxWarn.TIME_FUTURE
                final_res = RxResult.TIME_FUTURE
            elif -delta > self.stale_limit_s:
                warn |= RxWarn.STALE
                final_res = RxResult.STALE

        if s_res == RxResult.RANGE_INVALID:
            final_res = RxResult.RANGE_INVALID

        # Sureklilik (D-08: > 100 m/s) ve durum guncelleme (t_sample artiyorsa)
        if self.latest_state is not None and sp.t_sample > self.latest_state.t_sample:
            if SENTINEL_I32 not in (self.latest_state.lat, self.latest_state.lon, sp.lat, sp.lon):
                dt = sp.t_sample - self.latest_state.t_sample
                dist = _haversine_m(self.latest_state.lat, self.latest_state.lon, sp.lat, sp.lon)
                if (dist / dt) > JUMP_SPEED_LIMIT_MS:
                    warn |= RxWarn.JUMP
                    if final_res == RxResult.OK:
                        final_res = RxResult.JUMP

        if rep_res != RxResult.OK_OOO and (self.latest_state is None or sp.t_sample > self.latest_state.t_sample):
            self.latest_state = sp

        # Tespit tekillestirme ve DET_CONFLICT kontrolu
        det_conflict = False
        det_id = sp.det.det_id if sp.det else None
        if sp.det is not None:
            rec = {"lat": sp.det.det_lat, "lon": sp.det.det_lon, "conf": sp.det.det_conf, "rep": sp.det.det_meta & 0x03, "t": sp.t_sample}
            prev = self.detections.setdefault(sp.det.det_id, [])
            if prev and any((r["lat"], r["lon"]) != (rec["lat"], rec["lon"]) for r in prev):
                det_conflict = True
            prev.append(rec)
            if len(prev) > MAX_DET_HISTORY_PER_ID:
                del prev[:-MAX_DET_HISTORY_PER_ID]

        self._count_res(final_res)
        return self._emit(
            final_res, sess=session, ctr=ctr, ver_type=ver_type, env_len=len(envelope),
            head=header, rssi=rssi_dbm, gap=max(0, gap), warn=warn, rmask=rmask,
            sys_err=SysErr(sp.sys_err), t_sample=sp.t_sample, det_id=det_id,
            src=(sp.flags & 0x03), det_conflict=det_conflict,
            state_data=_decode_state_dict(sp), det_data=_decode_det_dict(sp),
        ), True

    def _count_res(self, res: RxResult) -> None:
        key_map = {
            RxResult.OK: "rx_ok", RxResult.OK_OOO: "ooo", RxResult.OK_NEW_SESSION: "session_changed",
            RxResult.LEN_INVALID: "len_invalid", RxResult.VER_UNSUPPORTED: "ver_unsupported",
            RxResult.TYPE_UNKNOWN: "type_unknown", RxResult.DUPLICATE: "dup",
            RxResult.TOO_OLD: "ooo_late", RxResult.OLD_SESSION: "old_session",
            RxResult.PAYLOAD_LEN_MISMATCH: "payload_len_mismatch", RxResult.ENUM_INVALID: "enum_invalid",
            RxResult.RANGE_INVALID: "range_invalid", RxResult.STALE: "stale",
            RxResult.TIME_FUTURE: "time_future", RxResult.JUMP: "jump",
        }
        if res in key_map:
            self.counters[key_map[res]] += 1

    def _emit(
        self,
        res: RxResult,
        *,
        sess: int | None = None,
        ctr: int | None = None,
        ver_type: int | None = None,
        env_len: int | None = None,
        head: bytes | None = None,
        rssi: int | None = None,
        gap: int = 0,
        warn: RxWarn = RxWarn(0),
        rmask: RangeMask = RangeMask(0),
        sys_err: SysErr = SysErr(0),
        blk_flags: BlkFlags = BlkFlags(0),
        t_sample: int | None = None,
        det_id: int | None = None,
        src: int | None = None,
        discard: int | None = None,
        det_conflict: bool = False,
        state_data: dict[str, Any] | None = None,
        det_data: dict[str, Any] | None = None,
        health_data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        src_names = {0: "gemini_canli", 1: "yedek_veri", 2: "pixhawk"}
        row: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "mono": round(time.monotonic(), 3),
            "dir": "rx",
            "res": f"0x{int(res):02x}",
            "name": res.name,
        }
        if sess is not None:
            row["sess"] = sess
        if ctr is not None:
            row["ctr"] = ctr
        if ver_type is not None:
            row["type"] = "STATE" if ver_type == VER_TYPE_STATE else ("HEALTH" if ver_type == VER_TYPE_HEALTH else f"0x{ver_type:02x}")
        if env_len is not None:
            row["len"] = env_len
        if gap:
            row["gap"] = gap
        if rssi is not None:
            row["rssi"] = rssi
        if warn:
            row["warn"] = f"0x{int(warn):04x}"
            row["warn_names"] = flag_names(warn)
        if rmask:
            row["range_mask"] = f"0x{int(rmask):04x}"
            row["range_fields"] = flag_names(rmask)
        if sys_err:
            row["sys_err"] = f"0x{int(sys_err):04x}"
            row["sys_err_names"] = flag_names(sys_err)
        if blk_flags:
            row["blk_flags"] = f"0x{int(blk_flags):04x}"
            row["blk_flag_names"] = flag_names(blk_flags)
        if src is not None:
            row["src"] = src_names.get(src, f"unknown({src})")
        if t_sample is not None:
            row["t_sample"] = t_sample
        if det_id is not None:
            row["det_id"] = det_id
        if det_conflict:
            row["det_conflict"] = True
        if state_data is not None:
            row["state"] = state_data
        if det_data is not None:
            row["det"] = det_data
        if health_data is not None:
            row["health"] = health_data
        if head is not None:
            row["head"] = head.hex()
        if discard is not None:
            row["discard"] = discard
        row["summary"] = format_rx_summary(row)

        append_rotating_jsonl(self.log_path, row)
        return row


def format_rx_summary(row: dict[str, Any]) -> str:
    """Alinan olayi insan tarafindan okunabilir tek satirlik Turkce ozete cevirir."""
    name = row.get("name", "?")
    ctr = row.get("ctr")
    typ = row.get("type", "")
    ln = row.get("len")
    src = row.get("src")
    prefix = f"[RX {name}]"
    if ctr is not None:
        prefix += f" #{ctr}"
    if typ:
        label = "STATE+DET" if (typ == "STATE" and "det" in row) else typ
        prefix += f" {label}"
    if ln is not None:
        prefix += f" ({ln}B{f', {src}' if src else ''})"

    parts = [prefix]
    if "state" in row:
        s = row["state"]
        pos = f"{s['lat_deg']},{s['lon_deg']}" if s["lat_deg"] is not None else "konum=?"
        alt = f"{s['alt_rel_m']}m" if s["alt_rel_m"] is not None else "?"
        gs = f"{s['gs_ms']}m/s" if s["gs_ms"] is not None else "?"
        batt = f"%{s['batt_pct']}" if s["batt_pct"] is not None else "?"
        parts.append(f"konum={pos} irtifa={alt} hiz={gs} pil={batt} gps={s['gps_fix']}D/{s['sats']}uydu")
    if "det" in row:
        d = row["det"]
        parts.append(
            f"TESPIT #{d['det_id']} {d['class']} guven=%{d['conf_pct']} rep={d['rep']} ({d['lat_deg']},{d['lon_deg']})"
        )
    if "health" in row:
        h = row["health"]
        px = f"{h['px_age_s']}s" if h["px_age_s"] is not None else "YOK"
        parts.append(
            f"calisma={h['uptime_s']}s tx={h['tx_count']} hava={h['airtime_s_1h']:.2f}s/36s "
            f"Pi={h['cpu_temp_c']}C cpu=%{h['cpu_load_pct']} ram=%{h['ram_pct']} kapi={h['tx_gate']} px_yas={px}"
        )
    if row.get("rssi") is not None:
        parts.append(f"RSSI={row['rssi']}dBm")
    if row.get("discard") is not None:
        parts.append(f"atilan={row['discard']}B")
    if row.get("warn_names"):
        parts.append("uyari=" + ",".join(row["warn_names"]))
    if row.get("sys_err_names"):
        parts.append("hata=" + ",".join(row["sys_err_names"]))
    if row.get("det_conflict"):
        parts.append("TESPIT_CAKISMASI")
    return " | ".join(parts)