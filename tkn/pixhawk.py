"""TKN-Link v1.4 Pixhawk koprusu: MAVLink (common dialect) -> ZeroMQ telem.state (v=2, src=pixhawk).

Pixhawk/ArduPilot'tan standart MAVLink v2 mesajlari okunur, birlestirilir ve Pi ici
ZeroMQ olay yoluna TelemetryGuard sozlesmesiyle (CONTRACT_VERSION=2) basilir.
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any

from pymavlink.dialects.v20 import common as mavcommon

from tkn.codec import SENTINEL_FC_MODE
from tkn.guard import CONTRACT_VERSION

MAV_MODE_FLAG_SAFETY_ARMED = 0x80


class _NullFile:
    def write(self, _data: bytes) -> None:
        pass


@dataclass
class PixhawkState:
    """Pixhawk MAVLink mesajlarindan son bilinen durumu toplar."""

    lat_deg: float | None = None
    lon_deg: float | None = None
    alt_rel_m: float | None = None
    roll_deg: float | None = None
    pitch_deg: float | None = None
    yaw_deg: float | None = None
    gs_ms: float | None = None
    fc_mode: int = SENTINEL_FC_MODE
    gps_fix: int = 0
    sats: int = 0
    batt_pct: int | None = None
    last_msg_mono: float | None = None
    msg_count: int = 0

    def update(self, msg: Any, now_mono: float | None = None) -> bool:
        """Bir MAVLink mesajini isler. Konum/tutum guncellendiyse True."""
        t = msg.get_type()
        changed = False
        if t == "HEARTBEAT":
            if msg.autopilot == mavcommon.MAV_AUTOPILOT_INVALID:
                return False  # GCS/companion heartbeat'i
            armed = bool(msg.base_mode & MAV_MODE_FLAG_SAFETY_ARMED)
            self.fc_mode = ((1 if armed else 0) << 7) | min(0x7E, int(msg.custom_mode))
        elif t == "GLOBAL_POSITION_INT":
            self.lat_deg = msg.lat / 1e7
            self.lon_deg = msg.lon / 1e7
            self.alt_rel_m = msg.relative_alt / 1000.0
            if self.gs_ms is None:
                self.gs_ms = math.hypot(msg.vx, msg.vy) / 100.0
            if msg.hdg != 0xFFFF and self.yaw_deg is None:
                self.yaw_deg = msg.hdg / 100.0
            changed = True
        elif t == "ATTITUDE":
            self.roll_deg = math.degrees(msg.roll)
            self.pitch_deg = math.degrees(msg.pitch)
            self.yaw_deg = math.degrees(msg.yaw) % 360.0
            changed = True
        elif t == "VFR_HUD":
            self.gs_ms = float(msg.groundspeed)
        elif t == "GPS_RAW_INT":
            self.gps_fix = max(0, min(7, int(msg.fix_type)))
            self.sats = 0 if msg.satellites_visible == 255 else min(31, int(msg.satellites_visible))
        elif t == "SYS_STATUS":
            self.batt_pct = None if msg.battery_remaining < 0 else int(msg.battery_remaining)
        else:
            return False
        self.msg_count += 1
        self.last_msg_mono = now_mono if now_mono is not None else time.monotonic()
        return changed

    def ready(self) -> bool:
        return self.lat_deg is not None and self.roll_deg is not None

    def px_age_s(self, now_mono: float) -> int:
        if self.last_msg_mono is None:
            return 255
        return int(max(0, min(254, now_mono - self.last_msg_mono)))

    def to_record(self, now_unix: float, now_mono: float, seq: int = 0) -> dict[str, Any]:
        return {
            "v": CONTRACT_VERSION,
            "t_sample": int(now_unix),
            "seq": seq,
            "src": "pixhawk",
            "lat_deg": self.lat_deg,
            "lon_deg": self.lon_deg,
            "alt_rel_m": self.alt_rel_m,
            "roll_deg": self.roll_deg,
            "pitch_deg": self.pitch_deg,
            "yaw_deg": self.yaw_deg,
            "gs_ms": self.gs_ms,
            "fc_mode": self.fc_mode,
            "gps_fix": self.gps_fix,
            "sats": self.sats,
            "batt_pct": self.batt_pct,
            "gemini_api_failed": False,
            "px_age_s": self.px_age_s(now_mono),
        }


class FakePixhawk:
    """Faz 1 simulasyonu: ArduPlane benzeri standart MAVLink v2 akisi uretir."""

    def __init__(self, sysid: int = 1, compid: int = 1) -> None:
        self._mav = mavcommon.MAVLink(_NullFile(), srcSystem=sysid, srcComponent=compid)
        self._i = 0
        self._t0 = time.monotonic()

    def burst(self) -> bytes:
        """Tek bir 1 Hz telemetri demeti (HEARTBEAT..SYS_STATUS) dondurur."""
        self._i += 1
        a = self._i * 0.02
        lat = 39.9334 + 0.004 * math.sin(a)
        lon = 32.8597 + 0.004 * math.cos(a)
        yaw = (math.degrees(a) + 90.0) % 360.0
        boot_ms = int((time.monotonic() - self._t0) * 1000) & 0xFFFFFFFF
        m = self._mav
        msgs = [
            m.heartbeat_encode(mavcommon.MAV_TYPE_FIXED_WING, mavcommon.MAV_AUTOPILOT_ARDUPILOTMEGA,
                               MAV_MODE_FLAG_SAFETY_ARMED | 0x01, 10, mavcommon.MAV_STATE_ACTIVE),
            m.global_position_int_encode(boot_ms, int(lat * 1e7), int(lon * 1e7), 935000, 85000,
                                         1300, 1300, 0, int(yaw * 100)),
            m.attitude_encode(boot_ms, math.radians(4.0), math.radians(-0.5), math.radians(yaw), 0, 0, 0),
            m.vfr_hud_encode(19.0, 18.5, int(yaw), 55, 85.0, 0.0),
            m.gps_raw_int_encode(boot_ms * 1000, 3, int(lat * 1e7), int(lon * 1e7), 935000, 90, 120, 1850, 9000, 12),
            m.sys_status_encode(0, 0, 0, 300, 12000, 1500, 78, 0, 0, 0, 0, 0, 0),
        ]
        return b"".join(bytes(x.pack(m)) for x in msgs)


def parse_stream() -> Any:
    """Pixhawk akisi icin robust MAVLink (common) ayristirici dondurur."""
    p = mavcommon.MAVLink(_NullFile())
    p.robust_parsing = True
    return p
