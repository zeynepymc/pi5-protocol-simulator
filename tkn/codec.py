from __future__ import annotations

import struct
from dataclasses import dataclass
from enum import IntEnum, IntFlag

# --- Katman 1 sabitleri ---
SYNC_BYTE = 0xA5
WIRE_VERSION = 2
TYPE_STATE = 1
TYPE_HEALTH = 2
VER_TYPE_STATE = (WIRE_VERSION << 4) | TYPE_STATE    # 0x21
VER_TYPE_HEALTH = (WIRE_VERSION << 4) | TYPE_HEALTH  # 0x22

HDR_FMT = ">BBBHI"        # SYNC(1), LEN(1), VER_TYPE(1), SESSION(2), CTR(4) = 9 B
HDR_SIZE = 9
TAG_SIZE = 16
LEN_MIN = 29
LEN_MAX = 103
MAX_ENVELOPE_SIZE = 128

# --- Katman 2 yapilari (Big-Endian) ---
STATE_BASE_FMT = ">IiihhhHHHBBBH"  # 29 B
DET_FMT = ">iiBBBBBB"              # 14 B  -> toplam STATE+DET = 43 B
HEALTH_FMT = ">IIIHHHbBBBBHBHB"    # 29 B

STATE_BASE_SIZE = struct.calcsize(STATE_BASE_FMT)  # 29
DET_SIZE = struct.calcsize(DET_FMT)                # 14
STATE_DET_SIZE = STATE_BASE_SIZE + DET_SIZE        # 43
HEALTH_SIZE = struct.calcsize(HEALTH_FMT)          # 29

# --- Sentinel ("bilinmiyor") degerleri ---
SENTINEL_I32 = 0x7FFFFFFF
SENTINEL_I16 = -32768
SENTINEL_U16 = 0xFFFF
SENTINEL_U8 = 0xFF
SENTINEL_FC_MODE = 0x7F


class TxResult(IntEnum):
    SENT = 0x00
    DEFER_LEDGER = 0x80
    DEFER_MIN_GAP = 0x81
    REFUSE_SIZE = 0x82
    REFUSE_GATE = 0x83
    UART_ERR = 0x84
    LOCKED_SKIP = 0x85
    REFUSE_SESSION_LIMIT = 0x86


class RxResult(IntEnum):
    OK = 0x00
    OK_OOO = 0x01
    OK_NEW_SESSION = 0x02
    SYNC_DISCARD = 0x10
    LEN_INVALID = 0x11
    VER_UNSUPPORTED = 0x12
    TYPE_UNKNOWN = 0x13
    BODY_TIMEOUT = 0x14
    BUF_OVERFLOW = 0x15
    TAG_FAIL = 0x20
    DUPLICATE = 0x30
    TOO_OLD = 0x31
    OLD_SESSION = 0x32
    OLD_TIME = 0x33
    PAYLOAD_LEN_MISMATCH = 0x40
    ENUM_INVALID = 0x41
    RANGE_INVALID = 0x50
    STALE = 0x51
    TIME_FUTURE = 0x52
    JUMP = 0x53


class SysErr(IntFlag):
    UART_WRITE_ERR = 1 << 0
    GEMINI_API_ERR = 1 << 1
    BACKUP_ACTIVE = 1 << 2
    QUEUE_OVERFLOW = 1 << 3
    CPU_THERMAL = 1 << 4
    RAM_HIGH = 1 << 5
    CLOCK_UNSYNC = 1 << 6
    LEDGER_DEFERRED = 1 << 7
    PIXHAWK_LINK_LOST = 1 << 8
    GPS_DEGRADED = 1 << 9
    BATT_LOW = 1 << 10
    ALT_OVER_120 = 1 << 11
    GUARD_BLOCKING = 1 << 12
    VISION_ERR = 1 << 13
    DISK_IO_ERR = 1 << 14
    TX_LOCKED = 1 << 15


class BlkFlags(IntFlag):
    D01_SCHEMA = 1 << 0
    D02_CONTRACT_VER = 1 << 1
    D03_NAN_INF = 1 << 2
    D04_RANGE = 1 << 3
    D05_OP_WARN = 1 << 4
    D06_TIME_ORDER = 1 << 5
    D07_STALE = 1 << 6
    D08_CONTINUITY = 1 << 7
    D09_SIZE = 1 << 8
    D10_INVALID_SRC = 1 << 9
    D11_TEST_INJECT = 1 << 10
    D12_NO_VALID_DATA = 1 << 11


class RangeMask(IntFlag):
    LAT = 1 << 0
    LON = 1 << 1
    ALT_REL = 1 << 2
    ROLL = 1 << 3
    PITCH = 1 << 4
    YAW = 1 << 5
    GS = 1 << 6
    BATT_PCT = 1 << 7
    DET_LAT = 1 << 8
    DET_LON = 1 << 9
    DET_CONF = 1 << 10
    DET_CLASS = 1 << 11
    DET_ID = 1 << 12
    DET_ERR_M = 1 << 13
    T_SAMPLE = 1 << 14


class RxWarn(IntFlag):
    RSV_BITS = 1 << 0
    STALE = 1 << 1
    TIME_FUTURE = 1 << 2
    JUMP = 1 << 3
    OP_ALT = 1 << 4
    OP_ATT = 1 << 5
    OP_SPEED = 1 << 6
    SENTINEL = 1 << 7
    SRC_BACKUP = 1 << 8
    TEST_MODE = 1 << 9
    VAL_NOT_OK = 1 << 10
    TX_CLK_UNSYNC = 1 << 11
    DET_UNTRUSTED = 1 << 12
    TX_SYS_ERR = 1 << 13


def flag_names(mask: IntFlag) -> list[str]:
    return [f.name for f in type(mask) if f in mask and f.name is not None]


@dataclass(slots=True)
class DetectionBlock:
    det_lat: int
    det_lon: int
    det_class: int
    det_conf: int
    det_id: int
    det_dt_s: int
    det_err_m: int
    det_meta: int  # bit 1-0: REP, bit 2: CV, bit 3: GPSD, bit 7-4: rsv


@dataclass(slots=True)
class StatePayload:
    t_sample: int
    lat: int
    lon: int
    alt_rel: int
    roll: int
    pitch: int
    yaw: int
    gs: int
    flags: int
    fc_mode: int
    gps_fix_sats: int
    batt_pct: int
    sys_err: int
    det: DetectionBlock | None = None


@dataclass(slots=True)
class HealthPayload:
    uptime_s: int
    tx_count: int
    airtime_ms_1h: int
    sys_err: int
    blk_flags: int
    backup_since_s: int
    cpu_temp_c: int
    cpu_load: int
    ram_pct: int
    queue_len: int
    tx_gate: int
    cnt_defer: int
    cnt_uart_err: int
    cnt_guard_block: int
    px_age_s: int


def pack_state(p: StatePayload) -> bytes:
    dp = bool(p.flags & (1 << 4))
    if dp != (p.det is not None):
        raise ValueError("flags.DP ile det blogu tutarsiz")
    raw = struct.pack(
        STATE_BASE_FMT,
        p.t_sample, p.lat, p.lon, p.alt_rel, p.roll, p.pitch, p.yaw,
        p.gs, p.flags, p.fc_mode, p.gps_fix_sats, p.batt_pct, p.sys_err,
    )
    if p.det is not None:
        raw += struct.pack(
            DET_FMT,
            p.det.det_lat, p.det.det_lon, p.det.det_class, p.det.det_conf,
            p.det.det_id, p.det.det_dt_s, p.det.det_err_m, p.det.det_meta,
        )
    return raw


def unpack_state(data: bytes) -> tuple[RxResult, StatePayload | None, RxWarn, RangeMask]:
    if len(data) not in (STATE_BASE_SIZE, STATE_DET_SIZE):
        return RxResult.PAYLOAD_LEN_MISMATCH, None, RxWarn(0), RangeMask(0)

    fields = struct.unpack_from(STATE_BASE_FMT, data, 0)
    flags = fields[8]
    dp = bool(flags & (1 << 4))
    has_det = len(data) == STATE_DET_SIZE
    if dp != has_det:
        return RxResult.PAYLOAD_LEN_MISMATCH, None, RxWarn(0), RangeMask(0)

    det = None
    if has_det:
        det = DetectionBlock(*struct.unpack_from(DET_FMT, data, STATE_BASE_SIZE))

    payload = StatePayload(*fields, det=det)
    res, warn, rmask = validate_state(payload)
    return res, payload, warn, rmask


def validate_state(p: StatePayload) -> tuple[RxResult, RxWarn, RangeMask]:
    warn = RxWarn(0)
    rmask = RangeMask(0)

    # Rezerve bitler (flags bit 12-15, det_meta bit 4-7)
    if (p.flags & 0xF000) or (p.det and (p.det.det_meta & 0xF0)):
        warn |= RxWarn.RSV_BITS

    # Enum / tutarlilik
    src = p.flags & 0x03
    val = (p.flags >> 2) & 0x03
    if src == 3 or val == 3:
        return RxResult.ENUM_INVALID, warn, rmask
    if p.det is not None:
        if p.det.det_class not in (1, 2, 3) or p.det.det_id == 0:
            return RxResult.ENUM_INVALID, warn, rmask
        if (p.det.det_meta & 0x03) == 3:
            return RxResult.ENUM_INVALID, warn, rmask

    # Bayrak bazli uyarilar
    if src == 1:
        warn |= RxWarn.SRC_BACKUP
    if val != 0:
        warn |= RxWarn.VAL_NOT_OK
    if p.flags & (1 << 5):
        warn |= RxWarn.TEST_MODE
    if not (p.flags & (1 << 10)):
        warn |= RxWarn.TX_CLK_UNSYNC
    if p.sys_err != 0:
        warn |= RxWarn.TX_SYS_ERR
    if p.det is not None:
        cv = bool(p.det.det_meta & (1 << 2))
        gpsd = bool(p.det.det_meta & (1 << 3))
        if (not cv) or gpsd:
            warn |= RxWarn.DET_UNTRUSTED

    # Fiziksel araliklar + sentineller + operasyonel uyarilar
    if p.lat == SENTINEL_I32:
        warn |= RxWarn.SENTINEL
    elif not (-900_000_000 <= p.lat <= 900_000_000):
        rmask |= RangeMask.LAT

    if p.lon == SENTINEL_I32:
        warn |= RxWarn.SENTINEL
    elif not (-1_800_000_000 <= p.lon <= 1_800_000_000):
        rmask |= RangeMask.LON

    if p.alt_rel == SENTINEL_I16:
        warn |= RxWarn.SENTINEL
    elif not (-200 <= p.alt_rel <= 1500):
        rmask |= RangeMask.ALT_REL
    elif p.alt_rel > 1200:
        warn |= RxWarn.OP_ALT

    if p.roll == SENTINEL_I16:
        warn |= RxWarn.SENTINEL
    elif not (-18000 <= p.roll <= 18000):
        rmask |= RangeMask.ROLL
    elif abs(p.roll) > 7500:
        warn |= RxWarn.OP_ATT

    if p.pitch == SENTINEL_I16:
        warn |= RxWarn.SENTINEL
    elif not (-9000 <= p.pitch <= 9000):
        rmask |= RangeMask.PITCH
    elif abs(p.pitch) > 4500:
        warn |= RxWarn.OP_ATT

    if p.yaw == SENTINEL_U16:
        warn |= RxWarn.SENTINEL
    elif not (0 <= p.yaw <= 35999):
        rmask |= RangeMask.YAW

    if p.gs == SENTINEL_U16:
        warn |= RxWarn.SENTINEL
    elif not (0 <= p.gs <= 8000):
        rmask |= RangeMask.GS
    elif p.gs > 4000:
        warn |= RxWarn.OP_SPEED

    if p.batt_pct == SENTINEL_U8:
        warn |= RxWarn.SENTINEL
    elif p.batt_pct > 100:
        rmask |= RangeMask.BATT_PCT

    if p.det is not None:
        if p.det.det_lat == SENTINEL_I32 or not (-900_000_000 <= p.det.det_lat <= 900_000_000):
            rmask |= RangeMask.DET_LAT
        if p.det.det_lon == SENTINEL_I32 or not (-1_800_000_000 <= p.det.det_lon <= 1_800_000_000):
            rmask |= RangeMask.DET_LON
        if p.det.det_conf > 100:
            rmask |= RangeMask.DET_CONF
        if p.det.det_err_m == SENTINEL_U8:
            warn |= RxWarn.SENTINEL

    if rmask:
        return RxResult.RANGE_INVALID, warn, rmask
    return RxResult.OK, warn, rmask


def pack_health(p: HealthPayload) -> bytes:
    return struct.pack(
        HEALTH_FMT,
        p.uptime_s, p.tx_count, p.airtime_ms_1h, p.sys_err, p.blk_flags,
        p.backup_since_s, p.cpu_temp_c, p.cpu_load, p.ram_pct, p.queue_len,
        p.tx_gate, p.cnt_defer, p.cnt_uart_err, p.cnt_guard_block, p.px_age_s,
    )


def unpack_health(data: bytes) -> tuple[RxResult, HealthPayload | None, RxWarn]:
    if len(data) != HEALTH_SIZE:
        return RxResult.PAYLOAD_LEN_MISMATCH, None, RxWarn(0)
    p = HealthPayload(*struct.unpack_from(HEALTH_FMT, data, 0))
    warn = RxWarn(0)
    if (p.blk_flags & 0xF000) or (p.tx_gate & 0xF8):
        warn |= RxWarn.RSV_BITS
    if (p.tx_gate & 0x03) == 3:
        return RxResult.ENUM_INVALID, p, warn
    if p.sys_err != 0:
        warn |= RxWarn.TX_SYS_ERR
    return RxResult.OK, p, warn