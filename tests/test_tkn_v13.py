from __future__ import annotations

import json
import math
import os
import random
import stat
import time
from pathlib import Path
import pytest

from tkn.bus import ensure_ipc_dir
from tkn.codec import (
    BlkFlags, DetectionBlock, HealthPayload, RangeMask, RxResult, RxWarn,
    SENTINEL_I16, SENTINEL_I32, SENTINEL_U16, SENTINEL_U8,
    StatePayload, SysErr, TxResult, VER_TYPE_HEALTH, VER_TYPE_STATE,
    pack_health, pack_state, unpack_state,
)
from tkn.config import load_config, next_session
from tkn.crypto import seal_envelope, unseal_envelope, wire_bytes
from tkn.guard import CONTRACT_VERSION, TelemetryGuard
from tkn.ledger import AirtimeLedger, MISSING_LEDGER_ASSUMED_S
from tkn.producer import FakeTknGemini, TknProducer
from tkn.runner import run_tkn_pipeline
from tkn.scheduler import QueuedDetection, TxScheduler
from tkn.uart import TxGate, UartWriter
from tkn.yki import ReceiverEngine, ReplayWindow

TEST_PSK = bytes(range(32))


class MemoryPort:
    def __init__(self) -> None:
        self.frames: list[bytes] = []

    def write(self, data: bytes) -> int:
        self.frames.append(data)
        return len(data)

    def flush(self) -> None:
        pass


def _make_rx(tmp_path: Path, rssi_trailer: bool = False) -> ReceiverEngine:
    return ReceiverEngine(
        psk=TEST_PSK,
        replay=ReplayWindow(tmp_path / "replay.json"),
        log_path=tmp_path / "yki.jsonl",
        rssi_trailer=rssi_trailer,
        rx_clock_synced=False,  # Vektor testlerinde zaman kalkanini kapat
    )


def test_section13_vectors_and_every_bit_flip():
    """Bolum 13.1 & 13.2 duz metin hex eslesmesi + her bit cevirme TAG_FAIL."""
    st1 = StatePayload(
        t_sample=1797249600, lat=399334000, lon=328597000, alt_rel=853,
        roll=325, pitch=-150, yaw=27000, gs=1850, flags=0x0402,
        fc_mode=0x8A, gps_fix_sats=0x6C, batt_pct=78, sys_err=0,
    )
    pt1 = pack_state(st1)
    assert pt1.hex() == "6b1fda4017cd5a701395fe0803550145ff6a6978073a04028a6c4e0000"
    env1 = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pt1)
    assert len(env1) == 54
    assert env1[:9].hex() == "a51d21000100000001"
    assert wire_bytes(env1, True)[:3] == b"\x00\x02\x12"
    assert wire_bytes(env1, False) == env1

    # Her biti tek tek cevir -> TAG_FAIL veya baslik reddi
    for byte_i in range(len(env1)):
        for bit_i in range(8):
            mut = bytearray(env1)
            mut[byte_i] ^= (1 << bit_i)
            res, _, _ = unseal_envelope(TEST_PSK, bytes(mut))
            assert res != RxResult.OK

    # Bolum 13.2 tespitli STATE (68 B)
    st2 = StatePayload(
        t_sample=1797249630, lat=399334000, lon=328597000, alt_rel=853,
        roll=325, pitch=-150, yaw=27000, gs=1850, flags=0x0452,
        fc_mode=0x8A, gps_fix_sats=0x6C, batt_pct=78, sys_err=0,
        det=DetectionBlock(399341250, 328602500, 1, 87, 1, 4, 12, 0x04),
    )
    pt2 = pack_state(st2)
    assert pt2[29:].hex() == "17cd76c213961384015701040c04"
    env2 = seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, pt2)
    assert len(env2) == 68
    assert env2[:9].hex() == "a52b21000100000002"


def test_tp01_sentinels_and_bounds():
    """T-P01: Sentinel degerler hata sayilmaz, RX_WARN.SENTINEL uretir."""
    st = StatePayload(
        t_sample=1797249600, lat=SENTINEL_I32, lon=SENTINEL_I32,
        alt_rel=SENTINEL_I16, roll=SENTINEL_I16, pitch=SENTINEL_I16,
        yaw=SENTINEL_U16, gs=SENTINEL_U16, flags=0x0402,
        fc_mode=0x7F, gps_fix_sats=0, batt_pct=SENTINEL_U8, sys_err=0,
    )
    res, unpacked, warn, rmask = unpack_state(pack_state(st))
    assert res == RxResult.OK
    assert rmask == RangeMask(0)
    assert RxWarn.SENTINEL in warn
    assert unpacked == st


def test_tp02_and_tp03_reserved_bits_and_dp_mismatch(tmp_path: Path):
    """T-P02 & T-P03: Rezerve bit uyarisi + DP/LEN celiskisi."""
    rx = _make_rx(tmp_path)
    st_rsv = StatePayload(
        1797249600, 399334000, 328597000, 853, 0, 0, 0, 1500,
        flags=0x8402, fc_mode=0x7F, gps_fix_sats=0x6C, batt_pct=80, sys_err=0,
    )
    ev = rx.feed(seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(st_rsv)))[0]
    assert ev["name"] == "OK"
    assert "RSV_BITS" in ev["warn_names"]

    # DP=1 ama 29 B ic yuk (etiket gecerli -> PAYLOAD_LEN_MISMATCH)
    bad_pt = bytearray(pack_state(st_rsv))
    bad_pt[22:24] = (0x0412).to_bytes(2, "big")  # DP=1
    ev2 = rx.feed(seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, bytes(bad_pt)))[0]
    assert ev2["name"] == "PAYLOAD_LEN_MISMATCH"


def test_tp04_tp05_and_ts07_result_codes(tmp_path: Path):
    """T-P04, T-P05, T-S07: Surum/tip/uzunluk reddi, SYS_ERR cozumu, replay ve DUPLICATE."""
    rx = _make_rx(tmp_path)
    # T-S07: LEN=28 red, LEN=104 red, VER=1 red, TYPE=3 red
    assert rx.feed(bytes([0xA5, 28, 0x21, 0, 1, 0, 0, 0, 1]))[0]["name"] == "LEN_INVALID"
    assert rx.feed(bytes([0xA5, 104, 0x21, 0, 1, 0, 0, 0, 1]))[0]["name"] == "LEN_INVALID"
    assert rx.feed(bytes([0xA5, 29, 0x11, 0, 1, 0, 0, 0, 1]))[0]["name"] == "VER_UNSUPPORTED"
    assert rx.feed(bytes([0xA5, 29, 0x23, 0, 1, 0, 0, 0, 1]))[0]["name"] == "TYPE_UNKNOWN"

    # SYS_ERR = 0x0006 (GEMINI_API_ERR | BACKUP_ACTIVE)
    st = StatePayload(
        1797249600, 399334000, 328597000, 853, 0, 0, 0, 1500,
        flags=0x0401, fc_mode=0x7F, gps_fix_sats=0x6C, batt_pct=80,
        sys_err=int(SysErr.GEMINI_API_ERR | SysErr.BACKUP_ACTIVE),
    )
    env = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(st))
    ev = rx.feed(env)[0]
    assert ev["name"] == "OK"
    assert set(ev["sys_err_names"]) == {"GEMINI_API_ERR", "BACKUP_ACTIVE"}
    # Ayni zarf tekrar -> DUPLICATE
    ev_dup = rx.feed(env)[0]
    assert ev_dup["name"] == "DUPLICATE"


def test_tp07_det_conflict(tmp_path: Path):
    """T-P07: Ayni det_id farkli koordinatla gelirse DET_CONFLICT."""
    rx = _make_rx(tmp_path)
    base = dict(t_sample=1797249600, lat=399334000, lon=328597000, alt_rel=850,
                roll=0, pitch=0, yaw=0, gs=1500, flags=0x0412,
                fc_mode=0x7F, gps_fix_sats=0x6C, batt_pct=80, sys_err=0)
    s1 = StatePayload(**base, det=DetectionBlock(399341250, 328602500, 1, 90, 5, 1, 10, 0x04))
    s2 = StatePayload(**(base | {"t_sample": 1797249610}), det=DetectionBlock(399350000, 328610000, 1, 90, 5, 11, 10, 0x05))
    rx.feed(seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(s1)))
    ev2 = rx.feed(seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, pack_state(s2)))[0]
    assert ev2.get("det_conflict") is True


def test_tp08_scheduler_p0_repeats_and_reserve(tmp_path: Path):
    """T-P08: +10s/+25s tekrarlar, ilk P0'in tekrardan once gelmesi ve P0 rezervi."""
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text('{"entries":[]}', encoding="utf-8")
    ledger = AirtimeLedger(ledger_file)
    port = MemoryPort()
    uart = UartWriter(port, ledger, profile="test", min_gap_s=5.0)
    sched = TxScheduler(
        psk=TEST_PSK, session=1, uart=uart, ledger=ledger,
        log_path=tmp_path / "tx.jsonl", min_gap_s=5.0,
    )
    st = StatePayload(1797249600, 399334000, 328597000, 850, 0, 0, 0, 1500, 0x0402, 0x7F, 0x6C, 80, 0)
    hp = HealthPayload(10, 0, 0, 0, 0, 0, 45, 20, 30, 0, 0, 0, 0, 0, 255)

    # Tespit 1 ekle -> t=100'de ilk yayin (REP=0)
    sched.enqueue_detection(QueuedDetection(399341250, 328602500, 1, 87, 1, 1797249596, 12, True, False))
    r0 = sched.tick(latest_state=st, health_snapshot=hp, now_mono=100.0)
    assert r0 is not None and r0["prio"] == "P0" and r0["det_id"] == 1 and r0["rep"] == 0

    # t=110'da 1. tekrar vadesi geldi ama yeni tespit 2 de eklendi -> once tespit 2 (REP=0) cikmali
    sched.enqueue_detection(QueuedDetection(399342000, 328603000, 2, 91, 2, 1797249605, 8, True, False))
    r1 = sched.tick(latest_state=st, health_snapshot=hp, now_mono=110.0)
    assert r1 is not None and r1["det_id"] == 2 and r1["rep"] == 0

    # t=116'da tespit 1'in 1. tekrari (REP=1) cikar
    r2 = sched.tick(latest_state=st, health_snapshot=hp, now_mono=116.0)
    assert r2 is not None and r2["det_id"] == 1 and r2["rep"] == 1


def _sample_state(t_sample: int = 1797249600, **overrides) -> StatePayload:
    base = dict(
        t_sample=t_sample,
        lat=399334000,
        lon=328597000,
        alt_rel=850,
        roll=100,
        pitch=-50,
        yaw=18000,
        gs=1850,
        flags=0x0400,  # src=0 (gemini_canli), val=0, CK=1
        fc_mode=0x7F,
        gps_fix_sats=0x6C,
        batt_pct=85,
        sys_err=0,
    )
    base.update(overrides)
    return StatePayload(**base)


def _sample_guard_rec(t_sample: int = 1797249600, **overrides) -> dict:
    base = {
        "v": 2,
        "t_sample": t_sample,
        "src": "gemini_canli",
        "lat_deg": 39.9334,
        "lon_deg": 32.8597,
        "alt_rel_m": 85.0,
        "roll_deg": 1.5,
        "pitch_deg": -0.5,
        "yaw_deg": 180.0,
        "gs_ms": 18.5,
        "fc_mode": 0x7F,
        "gps_fix": 3,
        "sats": 12,
        "batt_pct": 85,
    }
    base.update(overrides)
    return base


def test_ts06_fuzz_stream_resync_and_buf_overflow(tmp_path: Path):
    """T-S06: Rastgele gurultu, 0x00 blok, kesik paket, BUF_OVERFLOW ve SYNC+1 RESYNC."""
    rx = _make_rx(tmp_path)
    rng = random.Random(42)

    env1 = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(_sample_state(1797249600)))
    env2 = seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, pack_state(_sample_state(1797249610)))

    # 1) 0x00 blok, kesik paket ve rastgele gurultu (hic istisna atmamali)
    rx.feed(b"\x00" * 120, now_mono=1.0)
    rx.feed(env1[:15], now_mono=1.01)
    rx.feed(bytes(rng.getrandbits(8) for _ in range(256)), now_mono=1.02)

    # 2) 512 B uzeri tampon tasmasi -> BUF_OVERFLOW
    ev_ovf = rx.feed(bytes(rng.getrandbits(8) for _ in range(600)), now_mono=1.05)
    assert any(e["name"] == "BUF_OVERFLOW" for e in ev_ovf)
    assert rx.counters["buf_overflow"] >= 1

    # 3) SYNC (0xA5) hemen arkasinda gecerli zarf -> 1 bayt kayarak RESYNC ve OK
    rx.buf.clear()
    rx.body_start_mono = None
    ev_resync = rx.feed(b"\xA5" + env1, now_mono=2.0)
    assert any(e["name"] == "OK" and e["ctr"] == 1 for e in ev_resync)

    # 4) Araya gurultu serpistirilmis parcali akis -> gecerli zarf kurtarilir
    stream = bytes(rng.getrandbits(8) for _ in range(37)) + env2 + b"\x00" * 19
    recovered = []
    for i in range(0, len(stream), 7):
        recovered.extend(rx.feed(stream[i:i + 7], now_mono=3.0 + i * 0.001))
    assert any(e["name"] == "OK" and e["ctr"] == 2 for e in recovered)


def test_ts08_body_timeout_200ms(tmp_path: Path):
    """T-S08: 9 B gecerli baslik + eksik govde, 250 ms sonra BODY_TIMEOUT ve kurtarma."""
    rx = _make_rx(tmp_path)
    env1 = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(_sample_state(1797249600)))
    env2 = seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, pack_state(_sample_state(1797249610)))

    # Gecerli baslik + eksik govde (15 B)
    ev0 = rx.feed(env1[:15], now_mono=10.0)
    assert ev0 == []
    assert rx.counters["timeouts"] == 0

    # 250 ms sonra (> 200 ms) yeni gecerli zarf besle -> BODY_TIMEOUT + env2 OK
    ev1 = rx.feed(env2, now_mono=10.25)
    assert any(e["name"] == "BODY_TIMEOUT" for e in ev1)
    assert rx.counters["timeouts"] == 1
    assert any(e["name"] == "OK" and e["ctr"] == 2 for e in ev1)


def test_tr05_uart_disarmed_locked_and_session_limit(tmp_path: Path):
    """T-R05: field profilinde DISARMED -> 0 bayt, 3 OSError -> LOCKED, session=65535 -> REFUSE_SESSION_LIMIT."""
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text('{"entries":[]}', encoding="utf-8")
    ledger = AirtimeLedger(ledger_file)
    port = MemoryPort()
    uart = UartWriter(port, ledger, profile="field", min_gap_s=5.0)

    env = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(_sample_state()))

    # 1) field acilista DISARMED: REFUSE_GATE, 0 bayt, defter degismez
    assert uart.gate == TxGate.DISARMED
    res, cost = uart.send(env, session=1, now_mono=10.0)
    assert res == TxResult.REFUSE_GATE and cost == 0.0
    assert port.frames == []
    assert ledger.used_s() == 0.0

    # 2) Arm + 3 ardisik OSError -> LOCKED, sonraki cagri LOCKED_SKIP
    class FailingPort:
        def __init__(self) -> None:
            self.calls = 0

        def write(self, data: bytes) -> int:
            self.calls += 1
            raise OSError("uart disconnected")

        def flush(self) -> None:
            pass

    fail_port = FailingPort()
    uart_err = UartWriter(fail_port, ledger, profile="field", min_gap_s=5.0)
    assert uart_err.arm() is True
    for i in range(3):
        r, _ = uart_err.send(env, session=1, now_mono=20.0 + i * 10.0)
        assert r == TxResult.UART_ERR
    assert uart_err.gate == TxGate.LOCKED
    assert uart_err.arm() is False  # LOCKED iken arm edilemez

    calls_before = fail_port.calls
    r_skip, _ = uart_err.send(env, session=1, now_mono=60.0)
    assert r_skip == TxResult.LOCKED_SKIP
    assert fail_port.calls == calls_before  # 0 bayt yazildi

    # unlock -> DISARMED
    uart_err.unlock()
    assert uart_err.gate == TxGate.DISARMED

    # 3) session=65535 -> REFUSE_SESSION_LIMIT + LOCKED, 0 bayt
    uart2 = UartWriter(port, ledger, profile="test", min_gap_s=5.0)
    r_lim, _ = uart2.send(env, session=65535, now_mono=100.0)
    assert r_lim == TxResult.REFUSE_SESSION_LIMIT
    assert uart2.gate == TxGate.LOCKED
    assert port.frames == []


def test_guard_d01_to_d12_and_backup_flags():
    """TelemetryGuard D-01..D-12, T-2 (0x0006) ve son gecerli durumun bayat (validity=1) donmesi."""
    now_w = 1797249600.0

    # D-12: Hic gecerli veri yokken bozuk kayit -> state=None + D12_NO_VALID_DATA
    g = TelemetryGuard(allow_test_inject=False)
    r_d01 = g.process({"v": 2}, now_wall=now_w)
    assert r_d01.blocked is True
    assert r_d01.state is None
    assert BlkFlags.D01_SCHEMA in r_d01.blk_flags
    assert BlkFlags.D12_NO_VALID_DATA in r_d01.blk_flags

    # D-02: Yanlis sozlesme surumu
    r_d02 = g.process(_sample_guard_rec(int(now_w), v=1), now_wall=now_w)
    assert r_d02.blocked and BlkFlags.D02_CONTRACT_VER in r_d02.blk_flags

    # D-10: Gecersiz src
    r_d10 = g.process(_sample_guard_rec(int(now_w), src="sahte_kaynak"), now_wall=now_w)
    assert r_d10.blocked and BlkFlags.D10_INVALID_SRC in r_d10.blk_flags

    # D-11: allow_test_inject=False iken test_mode=True bloklanir
    r_d11 = g.process(_sample_guard_rec(int(now_w), test_mode=True), now_wall=now_w)
    assert r_d11.blocked and BlkFlags.D11_TEST_INJECT in r_d11.blk_flags

    # D-03: NaN / Inf
    r_nan = g.process(_sample_guard_rec(int(now_w), lat_deg=math.nan), now_wall=now_w)
    assert r_nan.blocked and BlkFlags.D03_NAN_INF in r_nan.blk_flags
    r_inf = g.process(_sample_guard_rec(int(now_w), gs_ms=math.inf), now_wall=now_w)
    assert r_inf.blocked and BlkFlags.D03_NAN_INF in r_inf.blk_flags

    # T-2: gemini_api_failed=True + src="yedek_veri" -> SysErr = 0x0006 (GEMINI_API_ERR | BACKUP_ACTIVE)
    r_ok = g.process(
        _sample_guard_rec(int(now_w), src="yedek_veri"),
        gemini_api_failed=True,
        now_wall=now_w,
    )
    assert r_ok.blocked is False and r_ok.state is not None
    assert int(r_ok.sys_err_delta) == 0x0006
    assert SysErr.GEMINI_API_ERR in r_ok.sys_err_delta
    assert SysErr.BACKUP_ACTIVE in r_ok.sys_err_delta

    # D-05: alt_rel > 120 m -> ALT_OVER_120 ve D05_OP_WARN (bloklanmaz)
    r_d05 = g.process(_sample_guard_rec(int(now_w) + 1, alt_rel_m=130.0), now_wall=now_w + 1)
    assert r_d05.blocked is False and r_d05.state is not None
    assert BlkFlags.D05_OP_WARN in r_d05.blk_flags
    assert SysErr.ALT_OVER_120 in r_d05.sys_err_delta

    # D-04: Aralik disi (alt_rel_m=220.0 > 150 m) -> bloklanir ve son gecerli durum validity=1 (bayat) doner
    r_d04 = g.process(_sample_guard_rec(int(now_w) + 2, alt_rel_m=220.0), now_wall=now_w + 2)
    assert r_d04.blocked is True
    assert BlkFlags.D04_RANGE in r_d04.blk_flags
    assert r_d04.state is not None
    assert ((r_d04.state.flags >> 2) & 0x03) == 1  # validity=1 (bayat)

    # D-06: Zamanin geriye gitmesi -> bloklanir, son gecerli durum validity=1 ile doner
    r_d06 = g.process(_sample_guard_rec(int(now_w)), now_wall=now_w + 3)
    assert r_d06.blocked is True
    assert BlkFlags.D06_TIME_ORDER in r_d06.blk_flags
    assert r_d06.state is not None and ((r_d06.state.flags >> 2) & 0x03) == 1

    # D-07: > 10 s bayat veri -> kabul edilir ama D07_STALE ve validity=1
    r_d07 = g.process(_sample_guard_rec(int(now_w) + 2), now_wall=now_w + 20.0)
    assert r_d07.blocked is False and r_d07.state is not None
    assert BlkFlags.D07_STALE in r_d07.blk_flags
    assert ((r_d07.state.flags >> 2) & 0x03) == 1

    # D-08: Ardisik konum hizi > 100 m/s -> bloklanir (1 saniyede ~11 km)
    r_d08 = g.process(
        _sample_guard_rec(int(now_w) + 3, lat_deg=40.0334, lon_deg=32.8597),
        now_wall=now_w + 3.0,
    )
    assert r_d08.blocked is True
    assert BlkFlags.D08_CONTINUITY in r_d08.blk_flags
    assert r_d08.state is not None and ((r_d08.state.flags >> 2) & 0x03) == 1


def test_persistent_replay_time_guards_and_ok_ooo(tmp_path: Path):
    """Kalici ReplayWindow, OLD_TIME, TIME_FUTURE, RANGE_INVALID(T_SAMPLE) ve OK_OOO."""
    replay_path = tmp_path / "replay.json"
    rw1 = ReplayWindow(replay_path)
    res, gap = rw1.accept(session=5, ctr=10)
    assert res == RxResult.OK and gap == 0

    # Dosyadan yeniden yukle
    rw2 = ReplayWindow(replay_path)
    assert rw2.accept(session=5, ctr=10)[0] == RxResult.DUPLICATE
    assert rw2.accept(session=4, ctr=99)[0] == RxResult.OLD_SESSION
    assert rw2.accept(session=6, ctr=1)[0] == RxResult.OK_NEW_SESSION

    # rx_clock_synced=True ve CK=1 zaman kalkanlari
    rx = ReceiverEngine(
        psk=TEST_PSK,
        replay=ReplayWindow(tmp_path / "rx_replay.json"),
        log_path=tmp_path / "rx_time.jsonl",
        rx_clock_synced=True,
    )
    now_s = int(time.time())

    # 1) Normal paket (ctr=5) -> OK, latest_state guncellenir
    st_now = _sample_state(t_sample=now_s, lat=399334000)
    ev_ok = rx.feed(seal_envelope(TEST_PSK, 1, 5, VER_TYPE_STATE, pack_state(st_now)))[0]
    assert ev_ok["name"] == "OK"
    assert rx.latest_state is not None and rx.latest_state.t_sample == now_s

    # 2) Sirasiz ama pencere ici paket (ctr=3, daha eski t_sample) -> OK_OOO, latest_state geri alinmaz
    st_ooo = _sample_state(t_sample=now_s - 5, lat=399330000)
    ev_ooo = rx.feed(seal_envelope(TEST_PSK, 1, 3, VER_TYPE_STATE, pack_state(st_ooo)))[0]
    assert ev_ooo["name"] == "OK_OOO"
    assert rx.latest_state.t_sample == now_s  # geri alinmadi

    # 3) t_sample < now - 120 -> OLD_TIME (red)
    st_old = _sample_state(t_sample=now_s - 150)
    ev_old = rx.feed(seal_envelope(TEST_PSK, 1, 6, VER_TYPE_STATE, pack_state(st_old)))[0]
    assert ev_old["name"] == "OLD_TIME"

    # 4) now + 2 < t_sample <= now + 120 -> TIME_FUTURE (uyarili kabul)
    st_fut = _sample_state(t_sample=now_s + 30)
    ev_fut = rx.feed(seal_envelope(TEST_PSK, 1, 7, VER_TYPE_STATE, pack_state(st_fut)))[0]
    assert ev_fut["name"] == "TIME_FUTURE"
    assert "TIME_FUTURE" in ev_fut["warn_names"]

    # 5) t_sample > now + 120 -> RANGE_INVALID (RangeMask.T_SAMPLE)
    st_far = _sample_state(t_sample=now_s + 200)
    ev_far = rx.feed(seal_envelope(TEST_PSK, 1, 8, VER_TYPE_STATE, pack_state(st_far)))[0]
    assert ev_far["name"] == "RANGE_INVALID"
    assert "T_SAMPLE" in ev_far["range_fields"]


def test_persistent_ledger_and_rssi_trailer(tmp_path: Path):
    """Defter yokken 18 s varsayimi, kalicilik ve rssi_trailer=True dBm kaydi."""
    # 1) Dosya yokken 18 s varsayimi
    missing_path = tmp_path / "no_ledger.json"
    l_missing = AirtimeLedger(missing_path)
    assert l_missing.used_s() == pytest.approx(MISSING_LEDGER_ASSUMED_S, abs=0.01)

    # 2) Dosya varken yeniden baslatmada kayitlar korunur
    persisted_path = tmp_path / "ledger.json"
    persisted_path.write_text('{"entries":[]}', encoding="utf-8")
    l1 = AirtimeLedger(persisted_path)
    l1.record(0.45)
    l1.record(0.55)
    l2 = AirtimeLedger(persisted_path)
    assert l2.used_s() == pytest.approx(1.00, abs=0.01)

    # 3) rssi_trailer=True iken zarf sonundaki 1 bayt dBm olarak loglanir ve ayristiriciyi bozmaz
    rx = _make_rx(tmp_path, rssi_trailer=True)
    env1 = seal_envelope(TEST_PSK, 1, 1, VER_TYPE_STATE, pack_state(_sample_state(1797249600)))
    env2 = seal_envelope(TEST_PSK, 1, 2, VER_TYPE_STATE, pack_state(_sample_state(1797249610)))
    # E22 RSSI bayti: 256 - 92 = 164 (0xA4) -> -92 dBm; 256 - 70 = 186 (0xBA) -> -70 dBm
    evts = rx.feed(env1 + bytes([164]) + env2 + bytes([186]))
    assert len(evts) == 2
    assert evts[0]["name"] == "OK" and evts[0]["rssi"] == -92
    assert evts[1]["name"] == "OK" and evts[1]["rssi"] == -70


def test_config_bus_producer_v2_and_backup_0x0006(tmp_path: Path):
    """v1.3 config.toml, 0700 socket_dir, atomik session artisi ve Producer v=2 -> Guard 0x0006."""
    cfg = load_config("config.toml")
    assert cfg.protocol.wire_version == 2
    assert cfg.radio.fixed_mode_prefix is False
    assert cfg.receiver.rssi_trailer is False

    # socket_dir izinleri 0700
    sock_dir = tmp_path / "tkn_sock"
    ensure_ipc_dir(f"ipc://{sock_dir}/xsub")
    assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700

    # Atomik session artisi
    sess_file = tmp_path / "session"
    assert next_session(sess_file) == 1
    assert next_session(sess_file) == 2

    # Producer v=2 sozlesmesi + Gemini hatasinda 0x0006 (GEMINI_API_ERR | BACKUP_ACTIVE)
    prod = TknProducer(FakeTknGemini(fail="offline"), batch_size=5)
    now_w = time.time()
    state_env, det_env = prod.next_events(now_w, scenario="normal", now_mono=1.0)
    assert state_env["v"] == CONTRACT_VERSION
    assert state_env["src"] == "yedek_veri"
    assert state_env["gemini_api_failed"] is True
    assert det_env is None

    guard = TelemetryGuard()
    gres = guard.process(
        state_env,
        gemini_api_failed=state_env["gemini_api_failed"],
        clock_synced=True,
        now_wall=now_w,
    )
    assert gres.blocked is False and gres.state is not None
    assert int(gres.sys_err_delta) == 0x0006


def test_faz1_socat_end_to_end_pipeline(tmp_path: Path):
    """Faz 1 uctan uca socat kosusu: HEALTH (54B), STATE (54B) ve STATE+DET (68B + tekrarlar)."""
    tx_dev = str(tmp_path / "tkn_tx")
    rx_dev = str(tmp_path / "tkn_rx")
    sock_dir = str(tmp_path / "run")
    psk_file = str(tmp_path / "psk")
    sess_file = str(tmp_path / "session")
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text('{"entries":[]}', encoding="utf-8")
    tx_log = str(tmp_path / "logs" / "tx_events.jsonl")
    replay_file = str(tmp_path / "replay.json")
    yki_log = tmp_path / "logs" / "yki_events.jsonl"

    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f"""
[protocol]
wire_version = 2

[radio]
uart_dev = "{tx_dev}"
baudrate = 115200
air_rate_bps = 2400
fixed_mode_prefix = false
target_prefix_hex = "000212"

[bus]
socket_dir = "{sock_dir}"

[link]
psk_file = "{psk_file}"
session_file = "{sess_file}"

[scheduler]
tx_profile = "test"
state_interval_s = 6
health_every_n = 20
min_gap_s = 5
p0_reserve_frac = 0.25
det_repeat_offsets_s = [10, 25]
ledger_file = "{ledger_file}"
tx_log_file = "{tx_log}"

[receiver]
uart_dev = "{rx_dev}"
rssi_trailer = false
replay_state_file = "{replay_file}"
replay_time_guard_s = 120
stale_limit_s = 10
log_file = "{yki_log}"
""".strip() + "\n",
        encoding="utf-8",
    )

    summary = run_tkn_pipeline(
        config_path=cfg_path,
        scenario="target",
        count=6,
        speed=25.0,
        use_socat=True,
    )
    assert summary["fatal_error"] is None
    assert yki_log.exists()

    rows = [json.loads(line) for line in yki_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    ok_rows = [r for r in rows if r.get("res") == "0x00" and r.get("name") == "OK"]

    health_54 = [r for r in ok_rows if r.get("type") == "HEALTH" and r.get("len") == 54]
    state_54 = [r for r in ok_rows if r.get("type") == "STATE" and r.get("len") == 54]
    state_det_68 = [r for r in ok_rows if r.get("type") == "STATE" and r.get("len") == 68]

    assert len(health_54) >= 1
    assert len(state_54) >= 1
    assert len(state_det_68) >= 2  # ilk yayin + en az 1 tekrar

    yki_stats = summary["yki"]
    assert yki_stats.get("tag_fail", 0) == 0
    assert yki_stats.get("payload_len_mismatch", 0) == 0
    assert yki_stats.get("gap_lost", 0) == 0
    # v1.4 hibrit: hava hatti MAVLink TKN_SECURE, durum kaynagi Pixhawk MAVLink
    assert summary["air_framing"] == "mavlink"
    assert yki_stats.get("mav_ok", 0) == len(rows)
    assert yki_stats.get("mav_bad_crc", 0) == 0
    assert all(r.get("src") == "pixhawk" for r in rows if r.get("type") == "STATE")
    assert summary["pixhawk"].get("rx_GLOBAL_POSITION_INT", 0) >= 1