import io
from dataclasses import replace

from gemsim.clock import SimClock
from gemsim.config import Settings
from gemsim.lora_link import LineFaultInjector, VirtualLoRaSender
from gemsim.mavlink_codec import MavlinkDecoder, MavlinkEncoder
from gemsim.receiver import TelemetryAnalyzer, make_rotating_logger

S = Settings()
NOW = 1_800_000_000.0


def _frame(seq: int, **kw):
    rec = {
        "ts": NOW + seq * 22.0,
        "lat": 39.901,
        "lon": 32.802,
        "alt_m": 320.0,
        "speed_ms": 25.0,
        "target": False,
        "backup": False,
    }
    rec.update(kw)
    return MavlinkEncoder(S).encode(rec, seq=seq)


def test_virtual_lora_sender_locks_and_buffer():
    buf = io.BytesIO()
    clock = SimClock(NOW)
    lora = VirtualLoRaSender(buf, S, clock.now, speed=1000.0)

    f1 = _frame(1)
    assert lora.send(f1) == (True, "ok")

    # Sert aralik kilidi (20 sn dolmadan bloke)
    clock.advance(5.0)
    assert lora.send(_frame(2)) == (False, "interval_locked")
    assert lora.lock.blocked == 1

    # Boyut kilidi (> 60 B bloke)
    clock.advance(20.0)
    assert lora.send(b"x" * (S.max_packet_bytes + 1)) == (False, "size_locked")

    # Sanal tampon doluysa bloke
    tiny_buf_settings = replace(S, lora_buffer_bytes=30)
    lora2 = VirtualLoRaSender(io.BytesIO(), tiny_buf_settings, clock.now, speed=1000.0)
    assert lora2.send(f1) == (False, "buffer_full")


def test_line_fault_injector_and_receiver_detections():
    inj = LineFaultInjector("all")
    dec = MavlinkDecoder()
    an = TelemetryAnalyzer(S)

    for seq in range(1, 8):
        f = _frame(seq)
        for part, _ in inj.transform(f):
            for rec in dec.feed(part):
                an.sync_crc_errors(dec.receive_errors)
                an.process(rec, NOW + 7 * 22.0)
    for part, _ in inj.flush():
        for rec in dec.feed(part):
            an.sync_crc_errors(dec.receive_errors)
            an.process(rec, NOW + 7 * 22.0)
    an.sync_crc_errors(dec.receive_errors)

    assert an.stats["rx_lost"] >= 2          # drop + corrupt
    assert an.stats["rx_duplicate"] == 1
    assert an.stats["rx_out_of_order"] == 1
    assert an.stats["rx_crc_errors"] == 1


def test_receiver_alerts_stale_out_of_range_backup_target():
    dec = MavlinkDecoder()
    an = TelemetryAnalyzer(S)

    frames = [
        _frame(1, ts=NOW - 500.0),                        # stale
        _frame(2, alt_m=99999.0, fault=["out_of_range"]), # out_of_range + fault_injected
        _frame(3, backup=True, target=True),              # backup + target
    ]
    for f in frames:
        for rec in dec.feed(f):
            an.process(rec, NOW + 100.0)

    assert an.stats["rx_stale"] == 1
    assert an.stats["rx_out_of_range"] == 1
    assert an.stats["rx_fault_injected"] == 1
    assert an.stats["rx_backup"] == 1
    assert an.stats["rx_target"] == 1


def test_rotating_logger_caps_file_size(tmp_path):
    log_file = tmp_path / "rx.jsonl"
    tight = replace(S, log_max_bytes=200, log_backup_count=2)
    logger = make_rotating_logger(str(log_file), tight)
    for i in range(40):
        logger.info('{"seq": %d, "msg": "telemetry_event_padding_12345"}', i)
    for h in logger.handlers:
        h.close()
    files = list(tmp_path.glob("rx.jsonl*"))
    assert 2 <= len(files) <= 3
    assert all(p.stat().st_size <= 300 for p in files)
