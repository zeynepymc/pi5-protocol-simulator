"""TKN-Link v1.4 MAVLink + ZeroMQ hibrit katmani ve Raspberry Pi 5 hazirlik testleri."""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from pymavlink.dialects.v20 import common as mavcommon

from tkn.codec import RxResult, VER_TYPE_HEALTH, VER_TYPE_STATE, DetectionBlock, StatePayload, pack_state
from tkn.config import ensure_psk, load_config
from tkn.crypto import seal_envelope, unseal_envelope
from tkn.ctl import send_ctl
from tkn.guard import TelemetryGuard
from tkn.mavlink import MAVLINK_MSG_ID_TKN_SECURE, MavlinkDeframer, MavlinkFramer
from tkn.pixhawk import FakePixhawk, PixhawkState, parse_stream
from tkn.runner import SocatBridge
from tkn.sysmon import append_rotating_jsonl, is_clock_synced, read_cpu_temp_c, read_pi_health, read_ram_pct
from tkn.uav_node import run_uav_node
from tkn.yki_node import run_yki_node

PSK = bytes(range(32))


def _state(det: bool = False) -> StatePayload:
    return StatePayload(
        1797249630, 399334000, 328597000, 853, 325, -150, 27000, 1850,
        0x0452 if det else 0x0402, 0x8A, 0x6C, 78, 0,
        det=DetectionBlock(399341250, 328602500, 1, 87, 1, 4, 12, 0x04) if det else None,
    )


def test_mavlink_frame_roundtrip_sizes_and_seq():
    env54 = seal_envelope(PSK, 1, 1, VER_TYPE_STATE, pack_state(_state()))
    env68 = seal_envelope(PSK, 1, 2, VER_TYPE_STATE, pack_state(_state(det=True)))
    f = MavlinkFramer()
    fr54, fr68 = f.frame(env54), f.frame(env68)

    # MAVLink v2 basligi: 0xFD, msgid 50010 (0x00C35A, little-endian), sysid=1, compid=191
    assert fr54[0] == 0xFD
    assert int.from_bytes(fr54[7:10], "little") == MAVLINK_MSG_ID_TKN_SECURE
    assert fr54[5] == 1 and fr54[6] == 191
    assert fr54[4] == 0 and fr68[4] == 1  # seq artar
    # Boyut: 12 B MAVLink + 1 B env_len + zarf (sondaki sifirlar kirpilabilir)
    assert len(fr54) == MavlinkFramer.frame_len(env54) <= 12 + 1 + 54
    assert len(fr68) == MavlinkFramer.frame_len(env68) <= 12 + 1 + 68

    d = MavlinkDeframer()
    out = d.feed(b"\x00\x13garbage" + fr54 + fr68)
    assert [o["envelope"] for o in out] == [env54, env68]
    assert [o["mav_seq"] for o in out] == [0, 1]
    assert d.stats["mav_seq_lost"] == 0
    # Ic zarf hala AEAD ile dogrulanir
    assert unseal_envelope(PSK, out[1]["envelope"])[0] == RxResult.OK


def test_mavlink_crc_reject_foreign_sysid_and_seq_loss():
    env = seal_envelope(PSK, 1, 1, VER_TYPE_HEALTH, bytes(29))
    f = MavlinkFramer()
    good = [f.frame(env) for _ in range(4)]

    # Her bit cevirmesi MAVLink CRC'sine takilir (veya cerceve kaybolur), zarf YKI'ye sizmaz
    for i in range(1, len(good[0])):
        bad = bytearray(good[0])
        bad[i] ^= 0x01
        assert MavlinkDeframer().feed(bytes(bad)) == []

    # Yabanci SYSID reddi
    foreign = MavlinkFramer(sysid=7).frame(env)
    d = MavlinkDeframer(expected_sysid=1)
    assert d.feed(foreign) == [] and d.stats["mav_foreign"] == 1

    # seq kaybi: 0, (1 ve 2 kayip), 3
    d2 = MavlinkDeframer()
    d2.feed(good[0] + good[3])
    assert d2.stats["mav_seq_lost"] == 2


def test_pixhawk_mavlink_to_guard_matches_section13_flags():
    fp, parser, st = FakePixhawk(), parse_stream(), PixhawkState()
    for m in parser.parse_buffer(fp.burst()):
        st.update(m)
    assert st.ready()
    rec = st.to_record(time.time(), time.monotonic())
    assert rec["src"] == "pixhawk" and rec["v"] == 2

    g = TelemetryGuard().process(rec, now_wall=time.time())
    assert g.blocked is False and g.state is not None
    assert g.state.fc_mode == 0x8A        # ARMED + ArduPlane AUTO (10)
    assert g.state.gps_fix_sats == 0x6C   # 3D fix + 12 uydu
    assert g.state.batt_pct == 78
    assert (g.state.flags & 0x03) == 2    # src = pixhawk


def test_pixhawk_ignores_gcs_heartbeat_and_reports_age():
    mav = mavcommon.MAVLink(None, srcSystem=255, srcComponent=190)
    hb = mav.heartbeat_encode(mavcommon.MAV_TYPE_GCS, mavcommon.MAV_AUTOPILOT_INVALID, 0, 0, 0)
    st = PixhawkState()
    assert st.update(hb, now_mono=0.0) is False
    assert st.fc_mode == 0x7F
    assert st.px_age_s(10.0) == 255


def test_mavlink_zero_trimming_trailing_zero_poly1305_tag():
    """MAVLink v2 sondaki 0x00 baytlarini kirpar; Poly1305 etiketi 0x00 ile bittiginde
    MavlinkDeframer env_len'e gore eksik sifirlari geri tamamlar ve AEAD OK doner."""
    pt = pack_state(_state(det=True))
    env_zero_tag: bytes | None = None
    for ctr in range(1, 5000):
        cand = seal_envelope(PSK, 1, ctr, VER_TYPE_STATE, pt)
        if cand[-1] == 0x00:
            env_zero_tag = cand
            break
    assert env_zero_tag is not None and env_zero_tag[-1] == 0x00

    f = MavlinkFramer()
    fr = f.frame(env_zero_tag)
    # MAVLink v2 gercekten kirpma yapmis olmali: payload_len < 1 + len(env)
    assert fr[1] < 1 + len(env_zero_tag)
    assert len(fr) == MavlinkFramer.frame_len(env_zero_tag)

    # Normal mod (rssi_trailer=False)
    d = MavlinkDeframer(expected_sysid=1, rssi_trailer=False)
    out = d.feed(fr)
    assert len(out) == 1
    assert len(out[0]["envelope"]) == len(env_zero_tag)
    assert out[0]["envelope"] == env_zero_tag
    assert unseal_envelope(PSK, out[0]["envelope"])[0] == RxResult.OK

    # E22 RSSI trailer modu (rssi_trailer=True) + birden fazla sondaki 0x00 bayti
    env_multi_zero = bytes(range(1, 52)) + b"\x00\x00\x00"  # 54 B, son 3 bayt 0x00
    fr2 = f.frame(env_multi_zero)
    assert fr2[1] == 52  # 1 (env_len) + 51 (sifir olmayan bayt)
    assert len(fr2) == MavlinkFramer.frame_len(env_multi_zero)

    d_rssi = MavlinkDeframer(expected_sysid=1, rssi_trailer=True)
    out_r = d_rssi.feed(fr + bytes([164]) + fr2 + bytes([180]))
    assert len(out_r) == 2
    assert out_r[0]["envelope"] == env_zero_tag and out_r[0]["rssi"] == -92
    assert out_r[1]["envelope"] == env_multi_zero and out_r[1]["rssi"] == -76
    assert unseal_envelope(PSK, out_r[0]["envelope"])[0] == RxResult.OK


def test_mavlink_deframer_e22_rssi_trailer():
    """Faz 2 E22: MAVLink CRC-16 arkasindaki 1 bayt RSSI dogru cozulur ve sonraki cerceveyi bozmaz."""
    env1 = seal_envelope(PSK, 1, 1, VER_TYPE_STATE, pack_state(_state()))
    env2 = seal_envelope(PSK, 1, 2, VER_TYPE_STATE, pack_state(_state(det=True)))
    f = MavlinkFramer()
    stream = f.frame(env1) + bytes([164]) + f.frame(env2) + bytes([186])  # -92 dBm, -70 dBm

    d = MavlinkDeframer(expected_sysid=1, rssi_trailer=True)
    out = d.feed(stream)
    assert len(out) == 2
    assert out[0]["envelope"] == env1 and out[0]["rssi"] == -92
    assert out[1]["envelope"] == env2 and out[1]["rssi"] == -70
    assert d.stats["mav_bad_crc"] == 0


def test_pi5_configs_sysmon_and_log_rotation(tmp_path: Path):
    """Pi 5/YKI config profilleri, gercek /proc-/sys izleme ve SD kart log rotasyonu."""
    pi_cfg = load_config("config.pi5.toml")
    assert pi_cfg.radio.uart_dev == "/dev/ttyAMA0"
    assert pi_cfg.radio.fixed_mode_prefix is True
    assert pi_cfg.radio.tx_power_dbm in (10, 13)  # Yasal 25 mW e.r.p. siniri
    assert pi_cfg.scheduler.tx_profile == "field"
    assert pi_cfg.mavlink.air_framing == "mavlink"
    assert pi_cfg.pixhawk.state_source == "pixhawk"

    yki_cfg = load_config("config.yki.toml")
    assert yki_cfg.receiver.rssi_trailer is True
    assert yki_cfg.mavlink.air_framing == "mavlink"

    # Donanim izleme (sahte thermal/meminfo + saat kalkanı)
    therm = tmp_path / "temp"
    therm.write_text("82500\n", encoding="utf-8")
    assert read_cpu_temp_c(therm) == 82

    mem = tmp_path / "meminfo"
    mem.write_text("MemTotal:        4000000 kB\nMemAvailable:     400000 kB\n", encoding="utf-8")
    assert read_ram_pct(mem) == 90

    assert is_clock_synced(now_wall=1_600_000_000.0) is False
    hw = read_pi_health()
    assert 0 <= hw.ram_pct <= 100 and 0 <= hw.cpu_load <= 100

    # Donen JSONL log (SD kart tasmasi onlenir)
    log_file = tmp_path / "events.jsonl"
    for i in range(20):
        assert append_rotating_jsonl(log_file, {"i": i, "pad": "x" * 60}, max_bytes=200, backups=2)
    assert log_file.exists()
    assert Path(f"{log_file}.1").exists()
    assert not Path(f"{log_file}.3").exists()


def test_pi5_uav_node_disarmed_then_ctl_arm_to_yki(tmp_path: Path):
    """Tek surecli tkn-uav: field profilinde DISARMED baslar (0 B), tkn-ctl arm ile YKI'ye paket ulastirir."""
    tx_dev = str(tmp_path / "tkn_tx")
    rx_dev = str(tmp_path / "tkn_rx")
    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text('{"entries":[]}', encoding="utf-8")
    yki_log = tmp_path / "yki_events.jsonl"
    cfg_path = tmp_path / "pi5_test.toml"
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
socket_dir = "{tmp_path / 'run'}"

[link]
psk_file = "{tmp_path / 'psk'}"
session_file = "{tmp_path / 'session'}"

[scheduler]
tx_profile = "field"
state_interval_s = 1
health_every_n = 20
min_gap_s = 0.2
p0_reserve_frac = 0.25
det_repeat_offsets_s = [10, 25]
ledger_file = "{ledger_file}"
tx_log_file = "{tmp_path / 'tx.jsonl'}"

[receiver]
uart_dev = "{rx_dev}"
rssi_trailer = false
replay_state_file = "{tmp_path / 'replay.json'}"
replay_time_guard_s = 120
stale_limit_s = 10
log_file = "{yki_log}"

[mavlink]
air_framing = "mavlink"
sysid = 1
compid = 191
yki_expected_sysid = 1

[pixhawk]
state_source = "pixhawk"
url = "sim"
baud = 921600
""".strip() + "\n",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    ensure_psk(cfg.link.psk_file)
    stop_ev = threading.Event()
    uav_res: dict = {}
    yki_res: dict = {}

    with SocatBridge(tx_dev, rx_dev):
        t_uav = threading.Thread(target=lambda: uav_res.update(run_uav_node(cfg, stop_ev=stop_ev)))
        t_yki = threading.Thread(target=lambda: yki_res.update(run_yki_node(cfg, stop_ev=stop_ev, print_events=False)))
        t_uav.start()
        t_yki.start()
        try:
            # 1) field profili acilista DISARMED olmali ve 0 bayt gondermeli
            time.sleep(0.4)
            st0 = send_ctl(cfg.bus.ctl_endpoint, "status")
            assert "STATE:DISARMED" in st0
            assert "CTR:0" in st0

            # 2) tkn-ctl arm ile yayini ac -> HEALTH + STATE YKI'ye ulasmali
            assert send_ctl(cfg.bus.ctl_endpoint, "arm") == "OK:ARMED"
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if yki_log.exists():
                    lines = [ln for ln in yki_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    if len(lines) >= 2:
                        break
                time.sleep(0.1)
        finally:
            stop_ev.set()
            t_uav.join(timeout=4.0)
            t_yki.join(timeout=4.0)

    assert uav_res["rss_mb"] < 180.0
    assert yki_res.get("rx_ok", 0) >= 2
    assert yki_res.get("mav_ok", 0) >= 2
    assert yki_res.get("mav_bad_crc", 0) == 0
    rows = [json.loads(ln) for ln in yki_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r.get("type") == "STATE" and r.get("src") == "pixhawk" for r in rows)


def test_udp_lan_uav_gemini_to_pc_yki(tmp_path: Path):
    """Ayni ag (UDP) uzerinden Pi (tkn-uav + gemini modu) -> PC (tkn-yki) sifreli MAVLink akisi."""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()

    ledger_file = tmp_path / "ledger.json"
    ledger_file.write_text('{"entries":[]}', encoding="utf-8")
    yki_log = tmp_path / "yki_udp.jsonl"
    cfg_path = tmp_path / "udp_test.toml"
    cfg_path.write_text(
        f"""
[protocol]
wire_version = 2

[radio]
uart_dev = "udp://127.0.0.1:{port}"
baudrate = 115200
air_rate_bps = 2400
tx_power_dbm = 10
fixed_mode_prefix = true
target_prefix_hex = "000212"

[bus]
socket_dir = "{tmp_path / 'run'}"

[link]
psk_file = "{tmp_path / 'psk'}"
session_file = "{tmp_path / 'session'}"

[scheduler]
tx_profile = "test"
state_interval_s = 1
health_every_n = 20
min_gap_s = 0.2
p0_reserve_frac = 0.25
det_repeat_offsets_s = [10, 25]
ledger_file = "{ledger_file}"
tx_log_file = "{tmp_path / 'tx.jsonl'}"

[receiver]
uart_dev = "udp://127.0.0.1:{port}"
rssi_trailer = true
replay_state_file = "{tmp_path / 'replay.json'}"
replay_time_guard_s = 120
stale_limit_s = 10
log_file = "{yki_log}"

[mavlink]
air_framing = "mavlink"
sysid = 1
compid = 191
yki_expected_sysid = 1

[pixhawk]
state_source = "gemini"
url = "sim"
baud = 921600
""".strip() + "\n",
        encoding="utf-8",
    )

    cfg = load_config(cfg_path)
    ensure_psk(cfg.link.psk_file)
    stop_ev = threading.Event()
    yki_res: dict = {}

    t_yki = threading.Thread(target=lambda: yki_res.update(run_yki_node(cfg, stop_ev=stop_ev, print_events=False)))
    t_uav = threading.Thread(
        target=lambda: run_uav_node(cfg, stop_ev=stop_ev, gemini_mode="fake", scenario="target")
    )
    t_yki.start()
    time.sleep(0.15)
    t_uav.start()
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if yki_log.exists():
                lines = [ln for ln in yki_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 2:
                    break
            time.sleep(0.1)
    finally:
        stop_ev.set()
        t_uav.join(timeout=4.0)
        t_yki.join(timeout=4.0)

    assert yki_res.get("rx_ok", 0) >= 2
    assert yki_res.get("mav_ok", 0) >= 2
    assert yki_res.get("mav_bad_crc", 0) == 0
    rows = [json.loads(ln) for ln in yki_log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(r.get("type") == "STATE" and r.get("src") == "gemini_canli" for r in rows)
