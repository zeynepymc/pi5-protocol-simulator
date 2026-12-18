"""ZeroMQ ic hatti (Pi ici surecler arasi): sinirli HWM + bayat kayit eleme + MAVLink v2 paketleme."""
import json
from collections import Counter

import zmq

from .config import Settings
from .mavlink_codec import MavlinkEncoder, PacketTooLarge
from .validator import validate_record


def make_push(ctx: zmq.Context, endpoint: str, hwm: int, bind: bool = True) -> zmq.Socket:
    sock = ctx.socket(zmq.PUSH)
    sock.setsockopt(zmq.SNDHWM, hwm)
    sock.setsockopt(zmq.LINGER, 200)
    if bind:
        sock.bind(endpoint)
    else:
        sock.connect(endpoint)
    return sock


def make_pull(ctx: zmq.Context, endpoint: str, hwm: int, bind: bool = False) -> zmq.Socket:
    sock = ctx.socket(zmq.PULL)
    sock.setsockopt(zmq.RCVHWM, hwm)
    sock.setsockopt(zmq.LINGER, 200)
    if bind:
        sock.bind(endpoint)
    else:
        sock.connect(endpoint)
    return sock


def packetize_record(
    rec: dict,
    seq: int,
    now: float,
    encoder: MavlinkEncoder,
    settings: Settings,
    stats: Counter,
    mode: str = "normal",
) -> tuple[dict, bytes] | None:
    """Tek kaydi son kez denetler, bayatsa atar, MAVLink v2 cercevesine cevirir.

    Kural: Denetimden gecmeyen (normal modda) veya boyut sinirini asan kayit
    seri porta kesinlikle gecmez.
    """
    ts = rec.get("ts")
    if isinstance(ts, (int, float)) and now - ts > settings.max_age_s and mode == "normal":
        stats["dropped:stale_in_zmq"] += 1
        return None

    if mode == "normal" and not rec.get("backup", False):
        check_obj = {k: rec[k] for k in ("ts", "lat", "lon", "alt_m", "speed_ms", "target") if k in rec}
        parsed, issues = validate_record(check_obj, now, settings.max_age_s, settings.ts_future_horizon_s)
        if parsed is None or issues:
            for issue in issues:
                stats[f"dropped:pkt_{issue}"] += 1
            return None

    try:
        frame = encoder.encode(rec, seq)
    except PacketTooLarge:
        stats["dropped:packet_too_large"] += 1
        return None

    meta = {
        "seq": seq,
        "ts": rec.get("ts", now),
        "packet_bytes": len(frame),
        "target": bool(rec.get("target", False)),
        "backup": bool(rec.get("backup", False)),
        "fault": list(rec.get("fault", [])),
    }
    stats["packetized"] += 1
    stats["max_packet_bytes_seen"] = max(stats["max_packet_bytes_seen"], len(frame))
    return meta, frame


def send_record_noblock(sock: zmq.Socket, rec: dict) -> bool:
    """HWM doluysa RAM sisirmeden False dondurur (geri basinc)."""
    payload = json.dumps(rec, separators=(",", ":")).encode("utf-8")
    try:
        sock.send(payload, flags=zmq.NOBLOCK)
        return True
    except zmq.Again:
        return False


def recv_record(sock: zmq.Socket, timeout_ms: int = 100) -> dict | None:
    if sock.poll(timeout=timeout_ms, flags=zmq.POLLIN) == 0:
        return None
    raw = sock.recv()
    return json.loads(raw.decode("utf-8"))


def send_frame_noblock(sock: zmq.Socket, meta: dict, frame: bytes) -> bool:
    meta_bytes = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    try:
        sock.send_multipart([meta_bytes, frame], flags=zmq.NOBLOCK)
        return True
    except zmq.Again:
        return False


def recv_frame(sock: zmq.Socket, timeout_ms: int = 100) -> tuple[dict, bytes] | None:
    if sock.poll(timeout=timeout_ms, flags=zmq.POLLIN) == 0:
        return None
    meta_bytes, frame = sock.recv_multipart()
    return json.loads(meta_bytes.decode("utf-8")), frame
