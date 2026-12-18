"""Adim 3 & 4 kabul testleri: S-05, S-07, S-08, T-S01, T-S06, T-S07, T-R06, T-A02, T-A03, err_flags, defter."""
import json
import os
import random
import signal
import struct
import subprocess
import sys
import time
import tracemalloc

import pytest

from gemsim.errors import GeminiUnavailable
from tkn.codec import encode_tkn_health, encode_tkn_state
from tkn.config import GuardConfig, RadioConfig, ReceiverConfig, SchedulerConfig, atomic_write_text
from tkn.crypto import EnvelopeLengthError, SYNC_BYTE, VER_TYPE_V1_DATA, parse_header, seal_envelope
from tkn.guard import TelemetryGuard
from tkn.ledger import PersistentLedger, next_session
from tkn.producer import FakeTknGemini, TknProducer
from tkn.scheduler import (
    ERR_BACKUP_ACTIVE,
    ERR_DET_OVERFLOW,
    ERR_GEMINI_API,
    TknScheduler,
    TxGate,
)
from tkn.yki import YkiReceiver

PSK = bytes.fromhex("000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f")
NOW_W = 1_800_000_000.0


def _st(t_sample: float, **kw):
    d = {
        "t_sample": t_sample,
        "lat": 39.9334,
        "lon": 32.8597,
        "alt_rel_m": 85.0,
        "roll_deg": 2.0,
        "pitch_deg": -1.0,
        "yaw_deg": 270.0,
        "gs_ms": 18.5,
        "src": "gemini_canli",
        "clk_sync_ok": True,
    }
    d.update(kw)
    return d


# --- 3.1 Senaryo testleri ---


def test_s05_out_of_order_gap_decrement_and_no_state_overwrite(tmp_path):
    """S-05: CTR 10, 12, 11 -> gap_lost 1->0, ooo=1, last_state 11'in eski t_sample'i ile ezilmez."""
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "replay.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
    )
    e10 = seal_envelope(PSK, 1, 10, encode_tkn_state(_st(NOW_W - 20, alt_rel_m=80.0), None, seq=10))
    e11 = seal_envelope(PSK, 1, 11, encode_tkn_state(_st(NOW_W - 10, alt_rel_m=81.0), None, seq=11))
    e12 = seal_envelope(PSK, 1, 12, encode_tkn_state(_st(NOW_W, alt_rel_m=92.0), None, seq=12))

    assert len(yki.feed(e10, now_mono=1.0, now_wall=NOW_W)) == 1
    assert yki.stats["gap_lost"] == 9  # 1..9 atlandi

    # 12 gelince gap_lost 1 artar (11 eksik)
    before_gap = yki.stats["gap_lost"]
    assert len(yki.feed(e12, now_mono=2.0, now_wall=NOW_W)) == 1
    assert yki.stats["gap_lost"] == before_gap + 1
    assert yki.last_state["t_sample"] == int(NOW_W)
    assert yki.last_state["alt_rel_m"] == 92.0

    # 11 gelince gap_lost 1 azalir (eksik kapandi), ooo=1, ancak last_state 12'de kalir!
    assert len(yki.feed(e11, now_mono=3.0, now_wall=NOW_W)) == 1
    assert yki.stats["gap_lost"] == before_gap
    assert yki.stats["ooo"] == 1
    assert yki.last_state["t_sample"] == int(NOW_W)
    assert yki.last_state["alt_rel_m"] == 92.0


def test_s07_stale_sender_validity_and_receiver_clock_sync(tmp_path):
    """S-07: Gonderici flags.validity=1, alici >20 sn GECIKMELI/BAYAT, clk_sync_ok=False iken hesap yapilmaz."""
    # 1. Gonderici tarafi: 10 sn'den eski veri -> flags.validity = 1
    ledger = PersistentLedger(str(tmp_path / "ledger"), now_mono=100.0, now_wall=NOW_W)
    ledger._penalty_initial_s = 0.0
    sched = TknScheduler(
        s_cfg=SchedulerConfig(),
        r_cfg=RadioConfig(),
        psk=PSK,
        session=1,
        ledger=ledger,
        gate=TxGate("test"),
        start_mono=100.0,
    )
    sched.first_health_sent = True
    plan = sched.plan_next(
        115.0,
        _st(NOW_W),
        {"uptime_s": 15, "cpu_temp_c": 50, "cpu_load": 10, "ram_pct": 20},
        latest_state_mono=100.0,  # 15 sn eski (> 10 sn)
        stale_after_s=10.0,
    )
    assert plan is not None
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "r1.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
        yki_clk_sync_ok=True,
    )
    evts = yki.feed(plan.envelope, now_mono=115.0, now_wall=NOW_W + 1.0)
    assert len(evts) == 1
    assert evts[0]["validity"] == 1
    assert evts[0]["priority"] == "GECIKMELI / BAYAT"

    # 2. Alici tarafi: clk_sync_ok=True ve rx - t_sample > 20 sn -> GECIKMELI / BAYAT
    e_old = seal_envelope(PSK, 1, 2, encode_tkn_state(_st(NOW_W - 25.0, clk_sync_ok=True), None, seq=2))
    evts2 = yki.feed(e_old, now_mono=120.0, now_wall=NOW_W)
    assert len(evts2) == 1
    assert evts2[0]["priority"] == "GECIKMELI / BAYAT"
    assert "GECIKMELI/BAYAT" in evts2[0]["warns"]

    # 3. Saat senkron degilken alici tarafli stale hesabi YAPILMAMALI
    yki_nosync = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "r2.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
        yki_clk_sync_ok=False,
    )
    e_nosync = seal_envelope(PSK, 1, 1, encode_tkn_state(_st(NOW_W - 50.0, clk_sync_ok=False), None, seq=1))
    evts3 = yki_nosync.feed(e_nosync, now_mono=120.0, now_wall=NOW_W)
    assert len(evts3) == 1
    assert evts3[0]["priority"] == "NORMAL"
    assert yki_nosync.stats["stale"] == 0
    assert yki_nosync.stats["old_time"] == 0


def test_s08_out_of_range_normal_test_and_d11_field_lock(tmp_path):
    """S-08: Normal modda blok, test modunda enjeksiyon -> YKI ARALIK_DISI, field profilinde D-11 kilidi."""
    bad_env = {"v": 1, "t": NOW_W, "seq": 1, "src": "gemini_canli", "data": _st(NOW_W, alt_rel_m=200.0, test_mode=True)}

    # Normal mod (test_injection=False) -> blok
    g_norm = TelemetryGuard(GuardConfig(test_injection=False), tx_profile="test")
    ok, blk, _ = g_norm.validate_state(bad_env, NOW_W)
    assert ok is False and any("D-04" in b for b in blk)

    # Field profilinde test_injection=True olsa bile D-11 kilitli!
    g_field = TelemetryGuard(GuardConfig(test_injection=True), tx_profile="field")
    ok_f, blk_f, _ = g_field.validate_state(bad_env, NOW_W)
    assert ok_f is False and any("D-04" in b for b in blk_f)

    # Test profilinde + test_injection=True + test_mode=True -> gecer, YKI ARALIK_DISI yakalar
    g_test = TelemetryGuard(GuardConfig(test_injection=True), tx_profile="test")
    ok_t, _, _ = g_test.validate_state(bad_env, NOW_W)
    assert ok_t is True

    env_bad = seal_envelope(PSK, 1, 1, encode_tkn_state(_st(NOW_W, alt_rel_m=200.0, test_mode=False), None, seq=1))
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "r.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
    )
    evts = yki.feed(env_bad, now_mono=1.0, now_wall=NOW_W)
    assert len(evts) == 1
    assert yki.stats["range_invalid"] == 1
    assert evts[0]["priority"] == "ARALIK DISI"


# --- 3.2 Guvenlik testleri ---


def test_ts01_full_bit_flip_all_three_envelopes_and_resync(tmp_path):
    """T-S01: 57/61/73 B zarflarin TUM bitlerini tek tek cevir -> red + sonraki gecerli zarf RESYNC ile alinir."""
    env57 = seal_envelope(
        PSK, 1, 1, encode_tkn_health({"uptime_s": 100, "tx_count": 5, "airtime_ms_1h": 1000, "queue_len": 3}, seq=1)
    )
    env61 = seal_envelope(PSK, 1, 2, encode_tkn_state(_st(NOW_W), None, seq=2))
    env73 = seal_envelope(
        PSK,
        1,
        3,
        encode_tkn_state(
            _st(NOW_W),
            {"det_lat": 39.934, "det_lon": 32.860, "det_class": 1, "det_conf": 88, "det_id": 1, "t_detect": NOW_W - 2},
            seq=3,
        ),
    )
    assert (len(env57), len(env61), len(env73)) == (57, 61, 73)

    # Her zarfin her bitini test et
    ctr_ok = 100
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "r.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
    )
    for env in (env57, env61, env73):
        for bit in range(len(env) * 8):
            mut = bytearray(env)
            mut[bit // 8] ^= 1 << (bit % 8)
            assert yki.feed(bytes(mut), now_mono=10.0, now_wall=NOW_W) == []
            # Her 100 bitte bir RESYNC sonrasi gecerli zarf kabulunu dogrula
            if bit % 100 == 0:
                ctr_ok += 1
                good = seal_envelope(PSK, 1, ctr_ok, encode_tkn_state(_st(NOW_W), None, seq=ctr_ok & 0xFF))
                got = yki.feed(good, now_mono=10.0, now_wall=NOW_W)
                assert len(got) == 1 and got[0]["ctr"] == ctr_ok


def _run_fuzz_iters(tmp_path, n_iters: int, seed: int = 20261214):
    rng = random.Random(seed)
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "fuzz_replay.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
    )
    valid_ctrs: set[int] = set()
    next_ctr = 1

    tracemalloc.start()
    mem_start, _ = tracemalloc.get_traced_memory()
    for i in range(n_iters):
        cls = i % 3
        if cls == 0:
            # Tamamen rastgele bayt
            chunk = rng.randbytes(rng.randint(1, 90))
        elif cls == 1:
            # Gecerli zarfin rastgele mutasyonu
            base = bytearray(seal_envelope(PSK, 1, 999999, encode_tkn_state(_st(NOW_W), None, seq=1)))
            pos = rng.randrange(len(base))
            base[pos] ^= rng.randint(1, 255)
            chunk = bytes(base)
        else:
            # Gecerli zarf + cop karisimi
            if i % 30 == 2:
                good = seal_envelope(PSK, 1, next_ctr, encode_tkn_state(_st(NOW_W), None, seq=next_ctr & 0xFF))
                valid_ctrs.add(next_ctr)
                next_ctr += 1
                chunk = rng.randbytes(rng.randint(0, 15)) + good + rng.randbytes(rng.randint(0, 10))
            else:
                chunk = bytes([SYNC_BYTE]) + rng.randbytes(rng.randint(1, 40))

        evts = yki.feed(chunk, now_mono=100.0, now_wall=NOW_W)
        for e in evts:
            assert e["ctr"] in valid_ctrs  # sifir yanlis kabul!

    mem_end, _ = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    # Bellek sabit (buyume < 2 MB)
    assert (mem_end - mem_start) < 2 * 1024 * 1024


def test_ts06_fuzz_smoke(tmp_path):
    """T-S06 hizli duman testi (varsayilan pytest icin 1500 iterasyon)."""
    _run_fuzz_iters(tmp_path, n_iters=1500)


@pytest.mark.slow
def test_ts06_fuzz_one_million(tmp_path):
    """T-S06 tam 10^6 iterasyon fuzz testi (pytest -m slow)."""
    _run_fuzz_iters(tmp_path, n_iters=1_000_000)


def test_ts07_len_boundaries_and_d09(tmp_path):
    """T-S07: LEN = 0, 12, 13, 103, 104, 255 -> sadece 13 ve 103 gecerli; D-09 104 B ic cerceveyi reddeder."""
    for length in (0, 12, 104, 255):
        hdr = struct.pack(">BBBHI", SYNC_BYTE, length, VER_TYPE_V1_DATA, 1, 1)
        with pytest.raises(EnvelopeLengthError):
            parse_header(hdr)
        with pytest.raises(EnvelopeLengthError):
            seal_envelope(PSK, 1, 1, b"\x00" * length)

    for length in (13, 103):
        env = seal_envelope(PSK, 1, 1, b"\x42" * length)
        assert len(env) == 9 + length + 16
        hdr = env[:9]
        inner_len, _, _, _ = parse_header(hdr)
        assert inner_len == length

    # Alici tarafinda gecersiz LEN -> len_invalid artar
    yki = YkiReceiver(
        psk=PSK,
        r_cfg=ReceiverConfig(replay_state_file=str(tmp_path / "r.json")),
        s_cfg=SchedulerConfig(),
        g_cfg=GuardConfig(),
    )
    for bad_len in (0, 12, 104, 255):
        hdr = struct.pack(">BBBHI", SYNC_BYTE, bad_len, VER_TYPE_V1_DATA, 1, 1)
        assert yki.feed(hdr + b"\x00" * 30, now_mono=1.0, now_wall=NOW_W) == []
    assert yki.stats["len_invalid"] >= 4


def test_tr06_power_cut_session_atomicity_and_kill9(tmp_path, monkeypatch):
    """T-R06: fsync/rename kesintilerinde dosya bozulmaz, ayni SESSION asla iki kez kullanilmaz + kill -9 dongusu."""
    sess_file = str(tmp_path / "session")
    assert next_session(sess_file) == 1

    # 1. fsync oncesi hata -> eski deger (1) korunur, yazim basarisizsa yayin yapilmaz
    def fail_fsync(_fd):
        raise OSError("simulated power loss before fsync")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    with pytest.raises(OSError):
        next_session(sess_file)
    monkeypatch.undo()
    assert int(open(sess_file).read().strip()) == 1

    # 2. os.replace oncesi hata -> eski deger (1) korunur
    def fail_replace(_src, _dst):
        raise OSError("simulated power loss before rename")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        next_session(sess_file)
    monkeypatch.undo()
    assert int(open(sess_file).read().strip()) == 1

    # 3. Normal yazim -> 2 olur
    assert next_session(sess_file) == 2

    # 4. Gercek SIGKILL (kill -9) dongusu (30 tekrar) -> dosya asla bos veya bozuk olmaz
    worker_code = (
        "import sys; from tkn.ledger import next_session\n"
        "for _ in range(50): next_session(sys.argv[1])\n"
    )
    prev_val = 2
    for _ in range(25):
        p = subprocess.Popen([sys.executable, "-c", worker_code, sess_file])
        time.sleep(0.005)
        try:
            os.kill(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        p.wait()
        val = int(open(sess_file).read().strip())
        assert val >= prev_val
        prev_val = val


def test_ta02_24_hour_virtual_clock_and_ta03_p0_storm(tmp_path):
    """T-A02 (24 saat sanal saat) ve T-A03 (100 ardisik P0 tespit firtinasi): her saat <= 36 s, kuyruk sinirli."""
    ledger = PersistentLedger(str(tmp_path / "l24"), now_mono=0.0, now_wall=NOW_W)
    ledger._penalty_initial_s = 0.0
    sched = TknScheduler(
        s_cfg=SchedulerConfig(ledger_file=str(tmp_path / "l24")),
        r_cfg=RadioConfig(),
        psk=PSK,
        session=1,
        ledger=ledger,
        gate=TxGate("test"),
        start_mono=0.0,
    )
    health = {"uptime_s": 0, "cpu_temp_c": 50, "cpu_load": 15, "ram_pct": 20}

    # T-A03: 100 ardisik tespit firtinasi -> kuyruk <= 8 ve ERR_DET_OVERFLOW set
    for det_id in range(1, 101):
        sched.push_detection(
            {"det_id": det_id, "det_lat": 39.93, "det_lon": 32.86, "det_class": 1, "det_conf": 90, "t_detect": NOW_W},
            0.0,
        )
    assert len(sched.det_queue) <= 8
    assert bool(sched.err_flags & ERR_DET_OVERFLOW)

    # T-A02: 24 saat (86400 s) boyunca her 5 sn'de bir sanal saatle calistir
    next_det_id = 101
    for t in range(0, 86400, 5):
        now_m = float(t)
        now_w = NOW_W + now_m
        if t > 0 and t % 900 == 0:  # 15 dk'da bir yeni hedef
            sched.push_detection(
                {"det_id": (next_det_id % 255) + 1, "det_lat": 39.93, "det_lon": 32.86, "det_class": 1, "det_conf": 85, "t_detect": now_w},
                now_m,
            )
            next_det_id += 1
        plan = sched.plan_next(now_m, _st(now_w), health)
        if plan is not None:
            # Performans icin 24 saat dongusunde diske sadece her 20 pakette bir yaz (bellek defteri ayni)
            sched.ledger.record(plan.cost_s, now_mono=now_m, now_wall=now_w, persist=(t % 100 == 0))
            sched.last_tx_mono = now_m
            sched.ctr += 1
            if plan.tx_class == "P0" and plan.det_entry is not None:
                sched.det_queue.mark_sent(plan.det_entry, now_m)
                sched.next_state_due_mono = now_m + sched.s_cfg.state_interval_s
            elif plan.tx_class == "P1":
                sched.next_state_due_mono = now_m + sched.s_cfg.state_interval_s
            elif plan.tx_class == "P2":
                sched.first_health_sent = True
                sched.state_tx_since_health = 0
                sched.last_health_err_flags = sched.err_flags
        # Her kayan 1 saatlik pencerede toplam airtime <= 36.0 s!
        assert ledger.used_s(now_m) <= 36.0 + 1e-6


# --- Adim 4: err_flags (0x6 vs 0x4), canliya donus ve defter kenar durumlari ---


def test_step4_err_flags_0x6_vs_0x4_and_two_success_recovery(tmp_path):
    """Adim 4.1: Gemini hatasinda 0x6 (bit1|bit2), backup-only'de 0x4; 2 basarili yanitta canliya donus."""
    class FlakyClient:
        def __init__(self):
            self.fail_kind: str | None = "error"
            self.bad_json = False

        def generate_batch(self, n, scenario):
            if self.fail_kind:
                raise GeminiUnavailable(self.fail_kind)
            if self.bad_json:
                return "{bad"
            return FakeTknGemini().generate_batch(n, scenario)

    fc = FlakyClient()
    prod = TknProducer(fc, batch_size=2, recovery_successes=2)

    # 503/429/404/offline/bad_json -> gemini_error=True, in_backup=True -> err_flags=0x6
    for kind in ("error", "rate_limit_429", "offline"):
        fc.fail_kind = kind
        prod.refill("normal", now_mono=10.0)
        assert prod.gemini_error is True and prod.in_backup is True

    fc.fail_kind = None
    fc.bad_json = True
    prod.refill("normal", now_mono=20.0)
    assert prod.gemini_error is True and prod.in_backup is True

    # Scheduler uzerinden err_flags == 0x6 kontrolu
    ledger = PersistentLedger(str(tmp_path / "l"), now_mono=20.0, now_wall=NOW_W)
    ledger._penalty_initial_s = 0.0
    sched = TknScheduler(
        s_cfg=SchedulerConfig(), r_cfg=RadioConfig(), psk=PSK, session=1, ledger=ledger, gate=TxGate("test"), start_mono=20.0
    )
    sched.plan_next(20.0, _st(NOW_W, src="yedek_veri"), {"gemini_error": prod.gemini_error})
    assert (sched.err_flags & (ERR_GEMINI_API | ERR_BACKUP_ACTIVE)) == 0x6

    # 1. basarili yanit -> henuz yedekte kalir; 2. basarili yanit -> gemini_canli'ya doner ve kuyruk temizlenir
    fc.bad_json = False
    assert prod.refill("normal", now_mono=30.0) == "yedek_veri"
    assert prod.in_backup is True
    assert prod.refill("normal", now_mono=35.0) == "gemini_canli"
    assert prod.in_backup is False and prod.gemini_error is False
    assert all(r["src"] == "gemini_canli" for r in prod.queue)

    # Kasitli --backup-only modu -> yalnizca bit 2 (0x4), bit 1 (Gemini hata) kapali!
    prod_bo = TknProducer(fc, backup_only=True)
    prod_bo.refill("normal", now_mono=40.0)
    assert prod_bo.in_backup is True and prod_bo.gemini_error is False
    sched.plan_next(40.0, _st(NOW_W, src="yedek_veri"), {"gemini_error": prod_bo.gemini_error})
    assert (sched.err_flags & (ERR_GEMINI_API | ERR_BACKUP_ACTIVE)) == 0x4


def test_step4_ledger_decay_corrupt_downtime_and_clock_jump_back(tmp_path):
    """Adim 4.2: 0/30/60 dk sonumlenme, bozuk dosyalar, 2 dk kapali kalma ve geri giden duvar saati."""
    t_m, t_w = 1000.0, NOW_W

    # 1. Bozuk defter turleri (bos, yarim JSON, NaN, negatif) -> cokmeden 18.0 s varsayima duser
    for idx, content in enumerate(("", '{"bad', '[[1800000000, NaN]]', '[[1800000000, -5.0]]')):
        p = str(tmp_path / f"corrupt_{idx}")
        atomic_write_text(p, content)
        l = PersistentLedger(p, now_mono=t_m, now_wall=t_w)
        assert l.assumed_missing_or_corrupt is True
        assert abs(l.used_s(t_m) - 18.0) < 1e-6
        assert abs(l.used_s(t_m + 1800.0) - 9.0) < 1e-6
        assert abs(l.used_s(t_m + 3600.0)) < 1e-6

    # 2. Pi 2 dk kapali kalip acilinca defter 2 dk eskimis olarak devam eder (sifirlanmaz)
    p_ok = str(tmp_path / "ok_ledger")
    l1 = PersistentLedger(p_ok, now_mono=t_m, now_wall=t_w)
    l1._penalty_initial_s = 0.0
    l1.record(10.0, now_mono=t_m, now_wall=t_w, persist=True)

    l2 = PersistentLedger(p_ok, now_mono=50.0, now_wall=t_w + 120.0)  # 2 dk sonra yeniden baslatma
    assert abs(l2.used_s(50.0) - 10.0) < 1e-6
    # 58 dk + 1 sn daha gecince (toplam 60 dk + 1 sn) kayit pencereden dusmeli!
    assert abs(l2.used_s(50.0 + 3481.0)) < 1e-6

    # 3. Saat geriye giderse (gelecekteki damga) simdiye kirpilir, pencereyi sonsuz sisirmez
    p_future = str(tmp_path / "future_ledger")
    atomic_write_text(p_future, json.dumps([[t_w + 5000.0, 8.0]]))
    lf = PersistentLedger(p_future, now_mono=t_m, now_wall=t_w, clk_sync_ok=True)
    assert abs(lf.used_s(t_m) - 8.0) < 1e-6
    assert abs(lf.used_s(t_m + 3601.0)) < 1e-6  # 1 saat sonra duser (sonsuz kalmaz)
