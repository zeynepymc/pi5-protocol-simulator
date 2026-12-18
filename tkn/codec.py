"""TKN-Link v1.2 Katman 2: MAVLink v2 TKN_STATE (50000) & TKN_HEALTH (50001) kodlayici/cozucu."""
from .mavlink.dialect import (
    MAVError,
    MAVLink,
    MAVLink_tkn_health_message,
    MAVLink_tkn_state_message,
)

SYSID_UAV = 1
COMPID_PI = 191

SOURCE_MAP = {"gemini_canli": 0, "yedek_veri": 1, "pixhawk": 2}
SOURCE_NAMES = {v: k for k, v in SOURCE_MAP.items()}

DET_CLASS_MAP = {"none": 0, "hedef-A": 1, "hedef-B": 2, "bilinmeyen": 3}
DET_CLASS_NAMES = {0: "yok", 1: "hedef-A", 2: "hedef-B", 3: "bilinmeyen"}


def _clamp(val: float, lo: int, hi: int) -> int:
    return max(lo, min(hi, int(round(val))))


def pack_flags(
    *,
    source: str = "gemini_canli",
    validity: int = 0,
    det_present: bool = False,
    test_mode: bool = False,
    scenario_id: int = 0,
    clk_sync_ok: bool = True,
    failsafe_active: bool = False,
) -> int:
    src_code = SOURCE_MAP.get(source, 0) & 0x03
    flags = src_code
    flags |= (validity & 0x03) << 2
    if det_present:
        flags |= 1 << 4
    if test_mode:
        flags |= 1 << 5
    flags |= (scenario_id & 0x0F) << 6
    if clk_sync_ok:
        flags |= 1 << 10
    if failsafe_active:
        flags |= 1 << 11
    return flags


def unpack_flags(flags: int) -> dict:
    src_code = flags & 0x03
    return {
        "source_code": src_code,
        "source": SOURCE_NAMES.get(src_code, "bilinmeyen"),
        "validity": (flags >> 2) & 0x03,
        "det_present": bool(flags & (1 << 4)),
        "test_mode": bool(flags & (1 << 5)),
        "scenario_id": (flags >> 6) & 0x0F,
        "clk_sync_ok": bool(flags & (1 << 10)),
        "failsafe_active": bool(flags & (1 << 11)),
    }


def encode_tkn_state(state: dict, det: dict | None, seq: int) -> bytes:
    """Okunabilir Pi birimlerinden MAVLink v2 TKN_STATE (50000) cercevesi uretir."""
    mav = MAVLink(None, srcSystem=SYSID_UAV, srcComponent=COMPID_PI)
    mav.seq = seq & 0xFF

    det_present = det is not None
    flags = state.get("flags_override")
    if flags is None:
        flags = pack_flags(
            source=state.get("src", "gemini_canli"),
            validity=int(state.get("validity", 0)),
            det_present=det_present,
            test_mode=bool(state.get("test_mode", False)),
            scenario_id=int(state.get("scenario_id", 0)),
            clk_sync_ok=bool(state.get("clk_sync_ok", True)),
            failsafe_active=bool(state.get("failsafe_active", False)),
        )

    if det is not None:
        d_lat = _clamp(float(det["det_lat"]) * 1e7, -(1 << 31), (1 << 31) - 1)
        d_lon = _clamp(float(det["det_lon"]) * 1e7, -(1 << 31), (1 << 31) - 1)
        d_cls = det.get("det_class", 1)
        if isinstance(d_cls, str):
            d_cls = DET_CLASS_MAP.get(d_cls, 3)
        d_conf = _clamp(float(det.get("det_conf", 85)), 0, 100)
        d_id = _clamp(int(det["det_id"]), 1, 255)
        d_dt = _clamp(max(0.0, float(state["t_sample"]) - float(det["t_detect"])), 0, 255)
    else:
        d_lat = d_lon = d_cls = d_conf = d_id = d_dt = 0

    msg = MAVLink_tkn_state_message(
        t_sample=_clamp(float(state["t_sample"]), 0, 0xFFFFFFFF),
        lat=_clamp(float(state["lat"]) * 1e7, -(1 << 31), (1 << 31) - 1),
        lon=_clamp(float(state["lon"]) * 1e7, -(1 << 31), (1 << 31) - 1),
        alt_rel=_clamp(float(state["alt_rel_m"]) * 10.0, -32768, 32767),
        roll=_clamp(float(state.get("roll_deg", 0.0)) * 100.0, -32768, 32767),
        pitch=_clamp(float(state.get("pitch_deg", 0.0)) * 100.0, -32768, 32767),
        yaw=_clamp(float(state.get("yaw_deg", 0.0)) * 100.0, 0, 65535),
        gs=_clamp(float(state.get("gs_ms", 0.0)) * 100.0, 0, 65535),
        flags=flags & 0xFFFF,
        det_lat=d_lat,
        det_lon=d_lon,
        det_class=int(d_cls) & 0xFF,
        det_conf=d_conf & 0xFF,
        det_id=d_id & 0xFF,
        det_dt_s=d_dt & 0xFF,
    )
    return msg.pack(mav)


def encode_tkn_health(health: dict, seq: int) -> bytes:
    """MAVLink v2 TKN_HEALTH (50001) cercevesi uretir."""
    mav = MAVLink(None, srcSystem=SYSID_UAV, srcComponent=COMPID_PI)
    mav.seq = seq & 0xFF
    msg = MAVLink_tkn_health_message(
        uptime_s=_clamp(float(health.get("uptime_s", 0)), 0, 0xFFFFFFFF),
        tx_count=_clamp(int(health.get("tx_count", 0)), 0, 0xFFFFFFFF),
        airtime_ms_1h=_clamp(float(health.get("airtime_ms_1h", 0)), 0, 0xFFFFFFFF),
        err_flags=_clamp(int(health.get("err_flags", 0)), 0, 0xFFFF),
        backup_since_s=_clamp(float(health.get("backup_since_s", 0)), 0, 0xFFFF),
        cpu_temp_c=_clamp(float(health.get("cpu_temp_c", 45)), -128, 127),
        cpu_load=_clamp(float(health.get("cpu_load", 10)), 0, 100),
        ram_pct=_clamp(float(health.get("ram_pct", 10)), 0, 100),
        queue_len=_clamp(int(health.get("queue_len", 0)), 0, 255),
    )
    return msg.pack(mav)


def decode_mavlink_frame(frame: bytes) -> dict:
    """Tek MAVLink v2 cercevesini cozer; CRC/bicim hatasinda ValueError firlatir."""
    mav = MAVLink(None)
    mav.robust_parsing = False
    msg = None
    for b in frame:
        try:
            m = mav.parse_char(bytes([b]))
        except MAVError as e:
            raise ValueError(f"MAVLink CRC/ayristirma hatasi: {e}") from e
        if m is not None:
            if msg is not None:
                raise ValueError("Tek cercevede birden fazla MAVLink mesaji")
            msg = m
    if msg is None:
        raise ValueError("Tamamlanmamis MAVLink cercevesi")

    mtype = msg.get_type()
    if mtype == "TKN_STATE":
        f_info = unpack_flags(int(msg.flags))
        out = {
            "msg_type": "TKN_STATE",
            "sysid": msg.get_srcSystem(),
            "compid": msg.get_srcComponent(),
            "seq": msg.get_seq(),
            "t_sample": int(msg.t_sample),
            "lat": msg.lat / 1e7,
            "lon": msg.lon / 1e7,
            "alt_rel_m": msg.alt_rel / 10.0,
            "roll_deg": msg.roll / 100.0,
            "pitch_deg": msg.pitch / 100.0,
            "yaw_deg": msg.yaw / 100.0,
            "gs_ms": msg.gs / 100.0,
            "flags": int(msg.flags),
            **f_info,
        }
        if f_info["det_present"]:
            out["detection"] = {
                "det_lat": msg.det_lat / 1e7,
                "det_lon": msg.det_lon / 1e7,
                "det_class": int(msg.det_class),
                "det_class_name": DET_CLASS_NAMES.get(int(msg.det_class), "bilinmeyen"),
                "det_conf": int(msg.det_conf),
                "det_id": int(msg.det_id),
                "det_dt_s": int(msg.det_dt_s),
            }
        else:
            out["detection"] = None
        return out

    if mtype == "TKN_HEALTH":
        return {
            "msg_type": "TKN_HEALTH",
            "sysid": msg.get_srcSystem(),
            "compid": msg.get_srcComponent(),
            "seq": msg.get_seq(),
            "uptime_s": int(msg.uptime_s),
            "tx_count": int(msg.tx_count),
            "airtime_ms_1h": int(msg.airtime_ms_1h),
            "err_flags": int(msg.err_flags),
            "backup_since_s": int(msg.backup_since_s),
            "cpu_temp_c": int(msg.cpu_temp_c),
            "cpu_load": int(msg.cpu_load),
            "ram_pct": int(msg.ram_pct),
            "queue_len": int(msg.queue_len),
        }

    raise ValueError(f"Beklenmeyen MAVLink mesaj tipi: {mtype}")
