from collections import Counter
from dataclasses import replace

import zmq

from gemsim.config import Settings
from gemsim.mavlink_codec import (
    MavlinkDecoder,
    MavlinkEncoder,
    PacketTooLarge,
    airtime_s,
    duty_cycle_min_interval_s,
)
from gemsim.zmq_bus import make_pull, make_push, packetize_record, send_record_noblock

S = Settings()
NOW = 1_800_000_000.0


def _rec(**kw):
    base = {
        "ts": NOW,
        "lat": 39.901,
        "lon": 32.802,
        "alt_m": 320.5,
        "speed_ms": 24.5,
        "target": False,
        "backup": False,
    }
    base.update(kw)
    return base


def test_mavlink_packet_budget_and_duty_cycle():
    enc = MavlinkEncoder(S)
    frame = enc.encode(_rec(target=True), seq=7)
    assert frame[0] == 0xFD  # MAVLink v2 magic
    assert len(frame) <= S.max_packet_bytes
    assert len(frame) <= S.module_max_packet_bytes
    assert airtime_s(len(frame), S.air_rate_bps) < 0.25
    assert duty_cycle_min_interval_s(len(frame), S.air_rate_bps, S.duty_cycle_limit) <= S.min_interval_s


def test_mavlink_size_lock_rejects_over_budget():
    tight = replace(S, max_packet_bytes=20)
    enc = MavlinkEncoder(tight)
    try:
        enc.encode(_rec(), seq=1)
        assert False, "PacketTooLarge bekleniyordu"
    except PacketTooLarge:
        pass


def test_mavlink_decoder_reassembles_split_and_catches_crc_error():
    enc = MavlinkEncoder(S)
    frame = enc.encode(_rec(target=True, backup=True), seq=11)

    dec = MavlinkDecoder()
    # Parcali byte akisi
    got = []
    for i in range(0, len(frame), 5):
        got.extend(dec.feed(frame[i : i + 5]))
    assert len(got) == 1
    assert got[0]["seq"] == 11
    assert got[0]["target"] is True
    assert got[0]["backup"] is True
    assert dec.receive_errors == 0

    # Bozuk bayt -> CRC hatasi
    bad = bytearray(frame)
    bad[14] ^= 0xFF
    assert dec.feed(bytes(bad)) == []
    assert dec.receive_errors >= 1


def test_packetize_drops_stale_and_invalid_in_normal_mode():
    enc = MavlinkEncoder(S)
    stats = Counter()

    assert packetize_record(_rec(ts=NOW - 500), 1, NOW, enc, S, stats, mode="normal") is None
    assert stats["dropped:stale_in_zmq"] == 1

    assert packetize_record(_rec(alt_m=99999.0), 2, NOW, enc, S, stats, mode="normal") is None
    assert stats["dropped:pkt_out_of_range:alt_m"] == 1

    # inject modunda fault etiketiyle gecebilir
    pkt = packetize_record(
        _rec(alt_m=99999.0, fault=["out_of_range:alt_m"]),
        3,
        NOW,
        enc,
        S,
        stats,
        mode="inject",
    )
    assert pkt is not None
    meta, frame = pkt
    assert meta["seq"] == 3 and len(frame) <= S.max_packet_bytes


def test_zmq_hwm_prevents_unbounded_queue(tmp_path):
    ctx = zmq.Context()
    ep = f"ipc://{tmp_path}/hwm.ipc"
    push = make_push(ctx, ep, hwm=3, bind=True)
    pull = make_pull(ctx, ep, hwm=3, bind=False)
    try:
        accepted = sum(1 for i in range(50) if send_record_noblock(push, _rec(ts=NOW + i)))
        assert accepted < 50  # HWM doluysa geri basinc uygular
    finally:
        push.close(linger=0)
        pull.close(linger=0)
        ctx.term()
