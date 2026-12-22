from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from tkn.codec import (
    BlkFlags, SENTINEL_FC_MODE, SENTINEL_I16, SENTINEL_I32,
    SENTINEL_U16, SENTINEL_U8, StatePayload, SysErr,
)

CONTRACT_VERSION = 2
VALID_SOURCES = {"gemini_canli": 0, "yedek_veri": 1, "pixhawk": 2}
REQUIRED_FIELDS = ("v", "t_sample", "src", "lat_deg", "lon_deg", "alt_rel_m", "roll_deg", "pitch_deg", "yaw_deg", "gs_ms")


def _clamp(val: int, lo: int, hi: int) -> tuple[int, bool]:
    if val < lo:
        return lo, True
    if val > hi:
        return hi, True
    return val, False


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


@dataclass
class GuardResult:
    state: StatePayload | None
    blk_flags: BlkFlags
    sys_err_delta: SysErr
    blocked: bool


class TelemetryGuard:
    """D-01..D-12 denetim katmani ve Bolum 9.1 olcekleme koprusu."""

    def __init__(self, *, allow_test_inject: bool = False, batt_low_pct: int = 20) -> None:
        self.allow_test_inject = allow_test_inject
        self.batt_low_pct = batt_low_pct
        self.last_valid_state: StatePayload | None = None
        self.last_valid_pos: tuple[float, float, int] | None = None  # (lat, lon, t_sample)
        self.last_t_sample: int | None = None

    def process(
        self,
        rec: dict[str, Any],
        *,
        gemini_api_failed: bool = False,
        clock_synced: bool = True,
        now_wall: float | None = None,
    ) -> GuardResult:
        blk = BlkFlags(0)
        err = SysErr(0)
        now_w = now_wall if now_wall is not None else time.time()

        # T-2: Gemini API hatasi + yedek veri birlikte 0x0006 uretir
        if gemini_api_failed:
            err |= SysErr.GEMINI_API_ERR
        if not clock_synced:
            err |= SysErr.CLOCK_UNSYNC

        # D-01: Sema kontrolu
        if not isinstance(rec, dict) or any(k not in rec for k in REQUIRED_FIELDS):
            blk |= BlkFlags.D01_SCHEMA
            return self._fallback_or_none(blk, err)

        # D-02: Sozlesme surumu
        if rec.get("v") != CONTRACT_VERSION:
            blk |= BlkFlags.D02_CONTRACT_VER
            return self._fallback_or_none(blk, err)

        # D-10: Gecersiz src
        src_str = rec.get("src")
        if src_str not in VALID_SOURCES:
            blk |= BlkFlags.D10_INVALID_SRC
            return self._fallback_or_none(blk, err)
        src_code = VALID_SOURCES[src_str]
        if src_code == 1:
            err |= SysErr.BACKUP_ACTIVE

        # D-11: Test enjeksiyonu kilidi
        test_mode = bool(rec.get("test_mode", False))
        if test_mode and not self.allow_test_inject:
            blk |= BlkFlags.D11_TEST_INJECT
            return self._fallback_or_none(blk, err)

        # D-03: NaN / Inf ve tip kontrolu
        num_keys = ("t_sample", "lat_deg", "lon_deg", "alt_rel_m", "roll_deg", "pitch_deg", "yaw_deg", "gs_ms")
        for k in num_keys:
            v = rec[k]
            if v is None:
                continue
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                blk |= BlkFlags.D01_SCHEMA
                return self._fallback_or_none(blk, err)
            if math.isnan(v) or math.isinf(v):
                blk |= BlkFlags.D03_NAN_INF
                return self._fallback_or_none(blk, err)

        t_sample = int(rec["t_sample"])
        val_code = 0  # 0=ok, 1=bayat, 2=aralik disi

        # D-06: Zaman sirasi ve ileri zaman (> +2 s)
        if (self.last_t_sample is not None and t_sample < self.last_t_sample) or (
            clock_synced and (t_sample - now_w) > 2.0
        ):
            blk |= BlkFlags.D06_TIME_ORDER
            if not test_mode:
                return self._fallback_or_none(blk, err)

        # D-07: Bayat veri (> 10 s)
        if clock_synced and (now_w - t_sample) > 10.0:
            blk |= BlkFlags.D07_STALE
            val_code = 1

        # D-08: Sureklilik ihlali (> 100 m/s)
        lat_f, lon_f = rec["lat_deg"], rec["lon_deg"]
        if lat_f is not None and lon_f is not None and self.last_valid_pos is not None:
            dt = t_sample - self.last_valid_pos[2]
            if dt > 0:
                speed = _haversine_m(self.last_valid_pos[0], self.last_valid_pos[1], float(lat_f), float(lon_f)) / dt
                if speed > 100.0:
                    blk |= BlkFlags.D08_CONTINUITY
                    if not test_mode:
                        return self._fallback_or_none(blk, err)

        # Bolum 9.1 olcekleme + D-04 fiziksel aralik / kirpma
        clamped = False
        lat = SENTINEL_I32 if lat_f is None else round(float(lat_f) * 1e7)
        lon = SENTINEL_I32 if lon_f is None else round(float(lon_f) * 1e7)
        if lat != SENTINEL_I32 and not (-900_000_000 <= lat <= 900_000_000):
            blk |= BlkFlags.D04_RANGE
        if lon != SENTINEL_I32 and not (-1_800_000_000 <= lon <= 1_800_000_000):
            blk |= BlkFlags.D04_RANGE

        if rec["alt_rel_m"] is None:
            alt_rel = SENTINEL_I16
        else:
            alt_rel, c = _clamp(round(float(rec["alt_rel_m"]) * 10), -32767, 32767)
            clamped |= c
            if not (-200 <= alt_rel <= 1500):
                blk |= BlkFlags.D04_RANGE
            elif alt_rel > 1200:
                blk |= BlkFlags.D05_OP_WARN
                err |= SysErr.ALT_OVER_120

        if rec["roll_deg"] is None:
            roll = SENTINEL_I16
        else:
            roll, c = _clamp(round(float(rec["roll_deg"]) * 100), -18000, 18000)
            clamped |= c
            if abs(roll) > 7500:
                blk |= BlkFlags.D05_OP_WARN

        if rec["pitch_deg"] is None:
            pitch = SENTINEL_I16
        else:
            pitch, c = _clamp(round(float(rec["pitch_deg"]) * 100), -9000, 9000)
            clamped |= c
            if abs(pitch) > 4500:
                blk |= BlkFlags.D05_OP_WARN

        if rec["yaw_deg"] is None:
            yaw = SENTINEL_U16
        else:
            yaw = round((float(rec["yaw_deg"]) % 360.0) * 100)
            if yaw >= 36000:
                yaw = 0

        if rec["gs_ms"] is None:
            gs = SENTINEL_U16
        else:
            gs, c = _clamp(round(float(rec["gs_ms"]) * 100), 0, 65534)
            clamped |= c
            if gs > 8000:
                blk |= BlkFlags.D04_RANGE
            elif gs > 4000:
                blk |= BlkFlags.D05_OP_WARN

        if clamped:
            blk |= BlkFlags.D04_RANGE

        if (BlkFlags.D04_RANGE in blk) and not test_mode:
            return self._fallback_or_none(blk, err)
        if BlkFlags.D04_RANGE in blk:
            val_code = 2

        # Yavas alanlar: FC_MODE, GPS_FIX_SATS, BATT_PCT
        fc_mode = int(rec.get("fc_mode", SENTINEL_FC_MODE)) & 0xFF
        gps_fix = int(rec.get("gps_fix", 0)) & 0x07
        sats = min(31, max(0, int(rec.get("sats", 0))))
        gps_fix_sats = (gps_fix << 5) | sats
        if gps_fix < 3 and src_code == 2:
            err |= SysErr.GPS_DEGRADED

        batt_raw = rec.get("batt_pct")
        if batt_raw is None:
            batt_pct = SENTINEL_U8
        else:
            batt_pct = max(0, min(100, int(round(float(batt_raw)))))
            if batt_pct < self.batt_low_pct:
                err |= SysErr.BATT_LOW

        scenario = int(rec.get("scenario", 0)) & 0x0F
        flags = (
            (src_code & 0x03)
            | ((val_code & 0x03) << 2)
            | ((1 if test_mode else 0) << 5)
            | (scenario << 6)
            | ((1 if clock_synced else 0) << 10)
        )

        st = StatePayload(
            t_sample=t_sample, lat=lat, lon=lon, alt_rel=alt_rel,
            roll=roll, pitch=pitch, yaw=yaw, gs=gs, flags=flags,
            fc_mode=fc_mode, gps_fix_sats=gps_fix_sats,
            batt_pct=batt_pct, sys_err=int(err), det=None,
        )
        self.last_valid_state = st
        self.last_t_sample = t_sample
        if lat_f is not None and lon_f is not None:
            self.last_valid_pos = (float(lat_f), float(lon_f), t_sample)
        return GuardResult(state=st, blk_flags=blk, sys_err_delta=err, blocked=False)

    def _fallback_or_none(self, blk: BlkFlags, err: SysErr) -> GuardResult:
        err |= SysErr.GUARD_BLOCKING
        if self.last_valid_state is None:
            blk |= BlkFlags.D12_NO_VALID_DATA
            return GuardResult(state=None, blk_flags=blk, sys_err_delta=err, blocked=True)
        # Son gecerli veriyi validity=bayat (1) ile dondur
        prev = self.last_valid_state
        stale_flags = (prev.flags & ~(0x03 << 2)) | (1 << 2)
        stale_state = StatePayload(
            t_sample=prev.t_sample, lat=prev.lat, lon=prev.lon, alt_rel=prev.alt_rel,
            roll=prev.roll, pitch=prev.pitch, yaw=prev.yaw, gs=prev.gs,
            flags=stale_flags, fc_mode=prev.fc_mode, gps_fix_sats=prev.gps_fix_sats,
            batt_pct=prev.batt_pct, sys_err=int(err), det=None,
        )
        return GuardResult(state=stale_state, blk_flags=blk, sys_err_delta=err, blocked=True)