"""MAVLink v2 paketleyici ve ayristirici (TASLAK - UAV_SIM_TELEMETRY msgid=50001)."""
from .config import Settings
from .mavlink.dialect import MAVLink, MAVLink_uav_sim_telemetry_message
from .schema import FLAG_BACKUP, FLAG_FAULT_INJECTED, FLAG_TARGET


class PacketTooLarge(ValueError):
    """Paket boyutu butceyi veya donanim ust sinirini asti."""


def _safe_float(val, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _clamp_int(val: float, lo: int, hi: int) -> int:
    iv = int(round(val))
    return max(lo, min(hi, iv))


def airtime_s(packet_bytes: int, air_rate_bps: int) -> float:
    """UART 8N1 cercevesiz ham hava suresi tahmini (saniye)."""
    return (packet_bytes * 8.0) / air_rate_bps


def duty_cycle_min_interval_s(packet_bytes: int, air_rate_bps: int, duty_cycle: float) -> float:
    """Verilen gorev cevrimi (ornegin %1 = 0.01) icin gereken en kisa gonderim araligi."""
    return airtime_s(packet_bytes, air_rate_bps) / duty_cycle


class MavlinkEncoder:
    def __init__(self, settings: Settings):
        self.s = settings
        self._mav = MAVLink(None, srcSystem=settings.tx_sys_id, srcComponent=settings.tx_comp_id)

    def encode(self, rec: dict, seq: int) -> bytes:
        flags = 0
        if rec.get("target"):
            flags |= FLAG_TARGET
        if rec.get("backup"):
            flags |= FLAG_BACKUP
        if rec.get("fault"):
            flags |= FLAG_FAULT_INJECTED

        ts_ms = _clamp_int(_safe_float(rec.get("ts")) * 1000.0, 0, (1 << 64) - 1)
        lat_e7 = _clamp_int(_safe_float(rec.get("lat")) * 1e7, -(1 << 31), (1 << 31) - 1)
        lon_e7 = _clamp_int(_safe_float(rec.get("lon")) * 1e7, -(1 << 31), (1 << 31) - 1)
        alt_cm = _clamp_int(_safe_float(rec.get("alt_m")) * 100.0, -(1 << 31), (1 << 31) - 1)
        speed_cms = _clamp_int(_safe_float(rec.get("speed_ms")) * 100.0, 0, 65535)

        msg = MAVLink_uav_sim_telemetry_message(
            ts_ms=ts_ms,
            seq=seq & 0xFFFFFFFF,
            lat_e7=lat_e7,
            lon_e7=lon_e7,
            alt_cm=alt_cm,
            speed_cms=speed_cms,
            flags=flags,
        )
        frame = msg.pack(self._mav)
        limit = min(self.s.max_packet_bytes, self.s.module_max_packet_bytes)
        if len(frame) > limit:
            raise PacketTooLarge(
                f"MAVLink v2 paket boyutu siniri asti: {len(frame)} B > {limit} B"
            )
        return frame


class MavlinkDecoder:
    def __init__(self):
        self._mav = MAVLink(None)
        self._mav.robust_parsing = True
        self.bad_frames = 0

    @property
    def receive_errors(self) -> int:
        return self._mav.total_receive_errors

    def feed(self, chunk: bytes) -> list[dict]:
        """Bayt akisini besler; cozulen UAV_SIM_TELEMETRY kayitlarini dondurur."""
        out: list[dict] = []
        for b in chunk:
            msg = self._mav.parse_char(bytes([b]))
            if msg is None:
                continue
            mtype = msg.get_type()
            if mtype == "BAD_DATA":
                self.bad_frames += 1
                continue
            if mtype != "UAV_SIM_TELEMETRY":
                continue
            flags = int(msg.flags)
            buf = msg.get_msgbuf()
            out.append({
                "seq": int(msg.seq),
                "wire_seq": int(msg.get_seq()),
                "ts": msg.ts_ms / 1000.0,
                "lat": msg.lat_e7 / 1e7,
                "lon": msg.lon_e7 / 1e7,
                "alt_m": msg.alt_cm / 100.0,
                "speed_ms": msg.speed_cms / 100.0,
                "target": bool(flags & FLAG_TARGET),
                "backup": bool(flags & FLAG_BACKUP),
                "fault_injected": bool(flags & FLAG_FAULT_INJECTED),
                "packet_bytes": len(buf) if buf is not None else 0,
            })
        return out
