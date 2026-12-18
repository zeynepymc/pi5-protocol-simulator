import io
import os
import random
import time

import pytest
import serial
import zmq
from cryptography.exceptions import InvalidTag

from tkn.bus import TknBusProxy, decode_bus_frame, encode_bus_frame, make_pub, make_sub
from tkn.codec import decode_mavlink_frame, encode_tkn_health, encode_tkn_state
from tkn.config import GuardConfig, RadioConfig, ReceiverConfig, SchedulerConfig
from tkn.crypto import derive_session_key, open_envelope, seal_envelope, wire_bytes
from tkn.guard import TelemetryGuard
from tkn.ledger import MAX_SESSION, PersistentLedger, next_session
from tkn.runner import run_tkn_pipeline
from tkn.scheduler import TknScheduler, TxGate, airtime_s
from tkn.uart import TknSocatBridge, UartWriter
from tkn.yki import YkiReceiver

EK_A_PSK = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
EK_A_ENV1 = "a52411000100000001bf39778496f269550d4314e14b1a62f486dfc7e9ebf0d5d4e361eb8944b2943d4992f4c9c9f71eeb91d786bdcdc5799052f7a7ad"
EK_A_ENV2 = "a53011000100000002f6e1ee57e690b2512fa7b121dd3f1d12b27408fa175b215ea4b7e958f61ef73a0da9cdf71e3adede2a3ff739f0fafd40a8c4b8f62901f40803c0a55728509193"
EK_A_ENV3 = "a52011000100000003d369490ee203146ea2ae6353794fa2fcbe1051433890a915e63e5133b713ce1ed3495ab7bdfd12d7f08f24d45f2cacf1"


def _sample_state(t_sample: float, **kw):
    d = {
        "t_sample": t_sample,
        "lat": 39.9334,
        "lon": 32.8597,
        "alt_rel_m": 85.3,
        "roll_deg": 3.25,
        "pitch_deg": -1.5,
        "yaw_deg": 270.0,
        "gs_ms": 18.5,
        "src": "gemini_canli",
        "clk_sync_ok": True,
    }
    d.update(kw)
    return d


def test_ek_a_vectors_and_tamper_invalid_tag():
    ks = derive_session_key(EK_A_PSK, 1)
    assert ks.hex() == "039899323683c5a9339c204f5230166454dd2e9525371393eb0585a96cbc64ed"

    # Ornek 1: 61 B tespitsiz TKN_STATE
    st1 = _sample_state(1797249600, flags_override=0x0400)
    mav1 = encode_tkn_state(st1, None, seq=1)
    env1 = seal_envelope(EK_A_PSK, 1, 1, mav1)
    assert len(env1) == 61
    assert env1.hex() == EK_A_ENV1

    # Ornek 2: 73 B tespitli TKN_STATE
    st2 = _sample_state(1797249630, flags_override=0x0450)
    det2 = {
        "det_lat": 39.934125,
        "det_lon": 32.86025,
        "det_class": 1,
        "det_conf": 87,
        "det_id": 1,
        "t_detect": 1797249626,
    }
    mav2 = encode_tkn_state(st2, det2, seq=2)
    env2 = seal_envelope(EK_A_PSK, 1, 2, mav2)
    assert len(env2) == 73
    assert env2.hex() == EK_A_ENV2

    # Ornek 3: 57 B TKN_HEALTH
    h3 = {
        "uptime_s": 3600,
        "tx_count": 120,
        "airtime_ms_1h": 28400,
        "err_flags": 0,
        "backup_since_s": 0,
        "cpu_temp_c": 54,
        "cpu_load": 23,
        "ram_pct": 31,
        "queue_len": 14,
    }
    mav3 = encode_tkn_health(h3, seq=3)
    env3 = seal_envelope(EK_A_PSK, 1, 3, mav3)
    assert len(env3) == 57
    assert env3.hex() == EK_A_ENV3

    # Cozumleme ve 12. baytta 1 bit degistirme -> InvalidTag
    for expected_ctr, env, expected_type in ((1, env1, "TKN_STATE"), (2, env2, "TKN_STATE"), (3, env3, "TKN_HEALTH")):
        sess, ctr, inner = open_envelope(EK_A_PSK, env)
        assert (sess, ctr) == (1, expected_ctr)
        dec = decode_mavlink_frame(inner)
        assert dec["msg_type"] == expected_type

        for bit_idx in (11, 12):  # 1-tabanli ve 0-tabanli 12. bayt
            tampered = bytearray(env)
            tampered[bit_idx] ^= 0x01
            with pytest.raises(InvalidTag):
                open_envelope(EK_A_PSK, bytes(tampered))

    # Sabit mod on eki (Faz 2): 00 02 12
    assert wire_bytes(env1, fixed_mode_prefix=False) == env1
    assert wire_bytes(env1, fixed_mode_prefix=True) == bytes.fromhex("000212") + env1


def test_p0_reserve_and_detection_queue(tmp_path):
    ledger_path = str(tmp_path / "ledger")
    s_cfg = SchedulerConfig(ledger_file=ledger_path)
    r_cfg = RadioConfig()
    t0 = 1000.0

    # Defteri tam 27.0 sn (%75) kullanimina doldur -> P1/P2 bloke olmali, P0 gecebilmeli
    ledger = PersistentLedger(ledger_path, now_mono=t0, now_wall=1_800_000_000.0)
    ledger.assumed_missing_or_corrupt = False
    ledger._penalty_initial_s = 0.0
    ledger.record(26.8, now_mono=t0, now_wall=1_800_000_000.0, persist=True)

    gate = TxGate("test")
    sched = TknScheduler(
        s_cfg=s_cfg,
        r_cfg=r_cfg,
        psk=EK_A_PSK,
        session=1,
        ledger=ledger,
        gate=gate,
        start_mono=t0,
    )
    sched.first_health_sent = True  # P1 testi icin P2'yi gec
    st = _sample_state(1_800_000_000.0)
    health = {"uptime_s": 10, "cpu_temp_c": 50, "cpu_load": 15, "ram_pct": 20}

    # P1 (0.404s) -> 26.8 + 0.404 = 27.204 > 27.0 -> bloke!
    assert sched.plan_next(t0, st, health) is None
    assert sched.stats["ledger_blocked:P1"] == 1

    # Coklu tespit (det_id=1 ve det_id=2) kuyruga girer, birbirini ezmez
    sched.push_detection(
        {"det_id": 1, "det_lat": 39.934, "det_lon": 32.860, "det_class": "hedef-A", "det_conf": 90, "t_detect": 1_800_000_000.0},
        t0,
    )
    sched.push_detection(
        {"det_id": 2, "det_lat": 39.935, "det_lon": 32.861, "det_class": "hedef-A", "det_conf": 85, "t_detect": 1_800_000_000.0},
        t0,
    )

    # P0 hemen yayinlanir (26.8 + 0.454 <= 36.0)
    p0_1 = sched.plan_next(t0, st, health)
    assert p0_1 is not None and p0_1.tx_class == "P0" and p0_1.det_entry.det_id == 1
    sched.commit_sent(p0_1, t0, 1_800_000_000.0)

    # min_gap_s=5 sn sonra det#2 ilk yayini cikar
    p0_2 = sched.plan_next(t0 + 5.0, st, health)
    assert p0_2 is not None and p0_2.det_entry.det_id == 2
    sched.commit_sent(p0_2, t0 + 5.0, 1_800_000_005.0)

    # det#1 icin +10 sn ve +25 sn tekrarlari
    p0_1_rep1 = sched.plan_next(t0 + 10.0, st, health)
    assert p0_1_rep1 is not None and p0_1_rep1.det_entry.det_id == 1 and p0_1_rep1.det_entry.sent == 1
    sched.commit_sent(p0_1_rep1, t0 + 10.0, 1_800_000_010.0)

    # det#2 icin +10 sn tekrari (t0+15)
    p0_2_rep1 = sched.plan_next(t0 + 15.0, st, health)
    assert p0_2_rep1 is not None and p0_2_rep1.det_entry.det_id == 2 and p0_2_rep1.det_entry.sent == 1
    sched.commit_sent(p0_2_rep1, t0 + 15.0, 1_800_000_015.0)

    # det#1 icin +25 sn (3. ve son gonderim)
    p0_1_rep2 = sched.plan_next(t0 + 25.0, st, health)
    assert p0_1_rep2 is not None and p0_1_rep2.det_entry.det_id == 1 and p0_1_rep2.det_entry.sent == 2
    sched.commit_sent(p0_1_rep2, t0 + 25.0, 1_800_000_025.0)
    assert all(e.det_id != 1 for e in sched.det_queue._items)


def test_persistent_ledger_and_session(tmp_path):
    sess_file = str(tmp_path / "session")
    assert next_session(sess_file) == 1
    assert next_session(sess_file) == 2

    with open(sess_file, "w", encoding="utf-8") as f:
        f.write(str(MAX_SESSION))
    with pytest.raises(RuntimeError):
        next_session(sess_file)

    ledger_file = str(tmp_path / "ledger")
    t_m = 500.0
    t_w = 1_800_000_000.0

    # Defter dosyasi yokken 18.0 s (0.5 * 36s) varsayar ve dogrusal sonumlenir
    missing = PersistentLedger(ledger_file, now_mono=t_m, now_wall=t_w)
    assert missing.assumed_missing_or_corrupt is True
    assert abs(missing.used_s(t_m) - 18.0) < 1e-6
    assert abs(missing.used_s(t_m + 1800.0) - 9.0) < 1e-6
    assert abs(missing.used_s(t_m + 3600.0)) < 1e-6

    # Kayit yaz -> yeniden baslatmada sifirlanmamali
    missing._penalty_initial_s = 0.0
    missing.record(5.5, now_mono=t_m, now_wall=t_w, persist=True)
    reloaded = PersistentLedger(ledger_file, now_mono=t_m + 10.0, now_wall=t_w + 10.0)
    assert reloaded.assumed_missing_or_corrupt is False
    assert abs(reloaded.used_s(t_m + 10.0) - 5.5) < 1e-6


def test_yki_persistent_replay_and_old_time(tmp_path):
    replay_file = str(tmp_path / "replay.json")
    r_cfg = ReceiverConfig(replay_state_file=replay_file, replay_time_guard_s=120.0)
    s_cfg = SchedulerConfig()
    g_cfg = GuardConfig()
    now_w = 1_800_000_100.0

    yki1 = YkiReceiver(psk=EK_A_PSK, r_cfg=r_cfg, s_cfg=s_cfg, g_cfg=g_cfg, yki_clk_sync_ok=True)
    env_ctr1 = seal_envelope(EK_A_PSK, 2, 1, encode_tkn_state(_sample_state(now_w), None, seq=1))
    assert len(yki1.feed(env_ctr1, now_mono=10.0, now_wall=now_w)) == 1
    assert os.path.exists(replay_file)

    # YKI yeniden baslatiliyor ve yakalanmis zarf tekrar basiliyor -> dup reddi!
    yki2 = YkiReceiver(psk=EK_A_PSK, r_cfg=r_cfg, s_cfg=s_cfg, g_cfg=g_cfg, yki_clk_sync_ok=True)
    assert yki2.feed(env_ctr1, now_mono=20.0, now_wall=now_w + 5.0) == []
    assert yki2.stats["dup"] == 1

    # Eski session zarfi -> old_session reddi
    env_old_sess = seal_envelope(EK_A_PSK, 1, 5, encode_tkn_state(_sample_state(now_w), None, seq=5))
    assert yki2.feed(env_old_sess, now_mono=21.0, now_wall=now_w + 6.0) == []
    assert yki2.stats["old_session"] == 1

    # Saat senkronken 120 sn'den eski zarf (taze ctr=2 ile bile) -> old_time reddi!
    env_old_time = seal_envelope(EK_A_PSK, 2, 2, encode_tkn_state(_sample_state(now_w - 200.0), None, seq=2))
    assert yki2.feed(env_old_time, now_mono=22.0, now_wall=now_w + 10.0) == []
    assert yki2.stats["old_time"] == 1


def test_yki_fuzz_split_drop_resync(tmp_path):
    r_cfg = ReceiverConfig(replay_state_file=str(tmp_path / "replay.json"))
    yki = YkiReceiver(psk=EK_A_PSK, r_cfg=r_cfg, s_cfg=SchedulerConfig(), g_cfg=GuardConfig())
    now_w = 1_800_000_100.0

    # 1. Rastgele fuzz + sahte 0xA5 basliklari -> hic cokmeden RESYNC
    rng = random.Random(42)
    fuzz = bytes([0xA5, 5, 0x11]) + bytes(rng.randrange(256) for _ in range(300))
    assert yki.feed(fuzz, now_mono=1.0, now_wall=now_w) == []
    assert yki.stats["resync"] >= 1

    # 2. Bozuk tag'li zarf (tag_fail), arkasindan atlanmis ctr=3 parcali gonderim -> gap_lost + resync sonrasi kurtarma
    env1_bad = bytearray(seal_envelope(EK_A_PSK, 1, 1, encode_tkn_state(_sample_state(now_w), None, seq=1)))
    env1_bad[15] ^= 0xFF
    env3_ok = seal_envelope(EK_A_PSK, 1, 3, encode_tkn_state(_sample_state(now_w), None, seq=3))

    stream = bytes(env1_bad) + env3_ok
    got = []
    for i in range(0, len(stream), 3):  # parcalanmis akis
        got.extend(yki.feed(stream[i : i + 3], now_mono=2.0, now_wall=now_w))
    assert len(got) == 1
    assert got[0]["ctr"] == 3
    assert yki.stats["tag_fail"] == 1
    assert yki.stats["gap_lost"] == 2


def test_field_arm_uart_writer_and_conflate(tmp_path):
    # UartWriter 4 bagimsiz kural + field DISARMED/ARMED/LOCKED
    ledger = PersistentLedger(str(tmp_path / "uledger"), now_mono=100.0, now_wall=1_800_000_000.0)
    ledger._penalty_initial_s = 0.0
    gate = TxGate("field")
    assert gate.state == "DISARMED"

    class FailingSer(io.BytesIO):
        def write(self, b):
            raise OSError("uart down")

    buf = io.BytesIO()
    writer = UartWriter(buf, r_cfg=RadioConfig(), s_cfg=SchedulerConfig(), ledger=ledger, gate=gate)
    env = seal_envelope(EK_A_PSK, 1, 1, encode_tkn_state(_sample_state(1_800_000_000.0), None, seq=1))

    assert writer.write_envelope(env, now_mono=100.0) == (False, "gate_disarmed")
    gate.arm()
    assert writer.write_envelope(b"x" * 129, now_mono=100.0) == (False, "size_exceeded")
    assert writer.write_envelope(env, now_mono=100.0) == (True, "ok")
    assert writer.write_envelope(env, now_mono=102.0) == (False, "min_gap")

    # 3 ardisik UART hatasinda LOCKED
    bad_writer = UartWriter(FailingSer(), r_cfg=RadioConfig(), s_cfg=SchedulerConfig(), ledger=ledger, gate=gate)
    for dt in (10.0, 20.0, 30.0):
        bad_writer.write_envelope(env, now_mono=100.0 + dt)
    assert gate.state == "LOCKED"

    # ZeroMQ ZMQ_CONFLATE testi: telem.state icin acik, vision.detection icin kapali
    xsub = f"ipc://{tmp_path}/xsub"
    xpub = f"ipc://{tmp_path}/xpub"
    bus = TknBusProxy(xsub, xpub)
    bus.start()
    ctx = zmq.Context()
    pub = make_pub(ctx, xsub)
    sub_state = make_sub(ctx, xpub, "telem.state", conflate=True)
    sub_det = make_sub(ctx, xpub, "vision.detection", conflate=False)
    try:
        time.sleep(0.2)
        for i in range(1, 6):
            pub.send(encode_bus_frame("telem.state", {"seq": i}))
            pub.send(encode_bus_frame("vision.detection", {"det_id": i}))
        time.sleep(0.15)

        states = []
        while True:
            try:
                states.append(decode_bus_frame(sub_state.recv(flags=zmq.NOBLOCK))[1]["seq"])
            except zmq.Again:
                break
        dets = []
        while True:
            try:
                dets.append(decode_bus_frame(sub_det.recv(flags=zmq.NOBLOCK))[1]["det_id"])
            except zmq.Again:
                break
        assert states == [5]              # ZMQ_CONFLATE -> sadece en guncel
        assert dets == [1, 2, 3, 4, 5]    # CONFLATE kapali -> hicbir tespit ezilmez
    finally:
        pub.close(linger=0)
        sub_state.close(linger=0)
        sub_det.close(linger=0)
        ctx.term()
        bus.stop()


def test_guard_rules_and_socat_end_to_end(tmp_path):
    guard = TelemetryGuard(GuardConfig(), tx_profile="field")
    now_w = 1_800_000_000.0
    ok, blk, wrn = guard.validate_state(
        {"v": 1, "t": now_w, "seq": 1, "src": "gemini_canli", "data": _sample_state(now_w, alt_rel_m=130.0)}
        , now_w
    )
    assert ok is True and blk == [] and "WARN:AGL_120M" in wrn

    bad_ok, bad_blk, _ = guard.validate_state(
        {"v": 1, "t": now_w + 1.0, "seq": 2, "src": "gemini_canli", "data": _sample_state(now_w, alt_rel_m=200.0)},
        now_w,
    )
    assert bad_ok is False and any("D-04" in b for b in bad_blk)

    # Gecici config.toml ile izole Faz 1 socat tam kosu (sim_state kirletilmez)
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[radio]
uart_dev = "{tmp_path}/tkn_tx"
rx_dev   = "{tmp_path}/tkn_rx"
fixed_mode_prefix = false

[link]
psk_file     = "{tmp_path}/psk"
session_file = "{tmp_path}/session"

[scheduler]
tx_profile = "test"
ledger_file = "{tmp_path}/ledger"

[receiver]
replay_state_file = "{tmp_path}/replay.json"

[limits]
bus_xsub = "ipc://{tmp_path}/xsub"
bus_xpub = "ipc://{tmp_path}/xpub"
ctl_endpoint = "ipc://{tmp_path}/ctl"
log_dir = "{tmp_path}/logs"
""",
        encoding="utf-8",
    )

    # Yedek veri gecisi (--fail offline) ve session artisi dogrulamasi
    s1 = run_tkn_pipeline(config_path=str(cfg_path), fail="offline", count=2, speed=60.0, plain=True)
    assert s1["packager"]["session"] == 1
    assert s1["yki"]["rx_ok"] == 2
    assert os.path.exists(tmp_path / "ledger")
    assert os.path.exists(tmp_path / "replay.json")
