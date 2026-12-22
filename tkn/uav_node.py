"""TKN-Link v1.4 Raspberry Pi 5 IHA ucus servisi (tkn-uav).

Pi 5 donanim sinirlarina gore tek surec + hafif is parcaciklari (~50-65 MB RSS, 2 CPU cekirdegi):
  - TknBusProxy: ZeroMQ XSUB/XPUB (ipc:///run/tkn/*, chmod 0700)
  - Pixhawk okuyucu is parcacigi: MAVLink common (/dev/ttyAMA1 veya UDP) -> ZeroMQ telem.state
  - Ana paketleyici dongusu: ZeroMQ (telem.state CONFLATE=1, vision.detection CONFLATE=0, ctl REP)
    -> TelemetryGuard -> TxScheduler -> UartWriter (MAVLink TKN_SECURE + E22 on eki) -> /dev/ttyAMA0
  - Gercek Pi 5 donanim izleme: SoC sicaklik, RAM %, CPU yuk, saat senkronu, donen JSONL loglar
  - Varsayilan field profili: DISARMED baslar (tkn-ctl arm gelene kadar 0 bayt yayin)
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import zmq

from tkn.bus import TknBusProxy, decode_bus_frame, encode_bus_frame, ensure_ipc_dir, make_pub, make_sub
from tkn.codec import HealthPayload, StatePayload, SysErr
from tkn.config import TknConfig, ensure_psk, load_config, next_session
from tkn.guard import TelemetryGuard
from tkn.ledger import AirtimeLedger
from tkn.mavlink import MavlinkFramer
from tkn.pixhawk import FakePixhawk, PixhawkState, parse_stream
from tkn.producer import FakeTknGemini, RealTknGemini, TknProducer
from tkn.rlimit import apply_limits, current_rss_mb
from tkn.scheduler import QueuedDetection, TxScheduler
from tkn.sysmon import read_pi_health
from tkn.transport import open_tx_link
from tkn.uart import UartWriter

_GUARD_SYS_ERR_MASK = (
    SysErr.GEMINI_API_ERR
    | SysErr.BACKUP_ACTIVE
    | SysErr.CLOCK_UNSYNC
    | SysErr.GPS_DEGRADED
    | SysErr.BATT_LOW
    | SysErr.ALT_OVER_120
    | SysErr.GUARD_BLOCKING
)
_HW_SYS_ERR_MASK = SysErr.CPU_THERMAL | SysErr.RAM_HIGH | SysErr.PIXHAWK_LINK_LOST | SysErr.CLOCK_UNSYNC
PIXHAWK_LINK_LOST_S = 5


class _PixhawkThread(threading.Thread):
    """Pixhawk MAVLink akisini okur, kopmada otomatik yeniden baglanir ve ZeroMQ'ya basar."""

    def __init__(self, cfg: TknConfig, stop_ev: threading.Event) -> None:
        super().__init__(name="tkn-pixhawk", daemon=True)
        self.cfg = cfg
        self.stop_ev = stop_ev
        self.state = PixhawkState()

    def run(self) -> None:
        ctx = zmq.Context.instance()
        pub = make_pub(ctx, self.cfg.bus.xsub_endpoint, hwm=50)
        seq = 0
        last_pub = -1e9
        url = self.cfg.pixhawk.url

        try:
            if url == "sim":
                fake = FakePixhawk()
                parser = parse_stream()
                while not self.stop_ev.is_set():
                    now_m = time.monotonic()
                    for m in parser.parse_buffer(fake.burst()) or []:
                        self.state.update(m, now_mono=now_m)
                    if self.state.ready() and (now_m - last_pub) >= 1.0:
                        last_pub = now_m
                        seq += 1
                        pub.send(encode_bus_frame("telem.state", self.state.to_record(time.time(), now_m, seq)))
                    self.stop_ev.wait(0.25)
                return

            from pymavlink import mavutil

            while not self.stop_ev.is_set():
                conn = None
                try:
                    conn = mavutil.mavlink_connection(url, baud=self.cfg.pixhawk.baud, dialect="common")
                    while not self.stop_ev.is_set():
                        m = conn.recv_match(blocking=True, timeout=0.2)
                        now_m = time.monotonic()
                        if m is not None:
                            self.state.update(m, now_mono=now_m)
                        if self.state.ready() and (now_m - last_pub) >= 1.0:
                            last_pub = now_m
                            seq += 1
                            pub.send(encode_bus_frame("telem.state", self.state.to_record(time.time(), now_m, seq)))
                except Exception as e:
                    print(f"[tkn-pixhawk] baglanti hatasi ({url}): {e}; 2s sonra tekrar", file=sys.stderr, flush=True)
                    self.stop_ev.wait(2.0)
                finally:
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
        finally:
            pub.close(linger=200)


class _GeminiThread(threading.Thread):
    """Pi uzerinde Gemini (veya sahte Gemini) ile telem.state + vision.detection uretir."""

    def __init__(
        self,
        cfg: TknConfig,
        stop_ev: threading.Event,
        *,
        real: bool = True,
        scenario: str = "target",
        publish_state: bool = True,
    ) -> None:
        super().__init__(name="tkn-gemini", daemon=True)
        self.cfg = cfg
        self.stop_ev = stop_ev
        self.real = real
        self.scenario = scenario
        self.publish_state = publish_state

    def run(self) -> None:
        client = RealTknGemini() if self.real else FakeTknGemini()
        prod = TknProducer(client, queue_max=100, batch_size=10)
        ctx = zmq.Context.instance()
        pub = make_pub(ctx, self.cfg.bus.xsub_endpoint, hwm=50)
        time.sleep(0.15)
        last_pub = -1e9
        try:
            while not self.stop_ev.is_set():
                now_m = time.monotonic()
                if (now_m - last_pub) >= 1.0:
                    last_pub = now_m
                    state_env, det_env = prod.next_events(time.time(), scenario=self.scenario, now_mono=now_m)
                    if self.publish_state:
                        pub.send(encode_bus_frame("telem.state", state_env))
                    if det_env is not None:
                        pub.send(encode_bus_frame("vision.detection", det_env))
                self.stop_ev.wait(0.2)
        finally:
            pub.close(linger=200)


class _DummyPort:
    """UART acilamazsa sureci cokertmeden 3-hata LOCKED guvenligini tetiklemek icin."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def write(self, data: bytes) -> int:
        raise OSError(self.reason)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        pass


def run_uav_node(
    cfg: TknConfig,
    *,
    stop_ev: threading.Event | None = None,
    cpus: int = 2,
    mem_mb: int = 256,
    profile_override: str | None = None,
    tx_dev_override: str | None = None,
    gemini_mode: str | None = None,  # None | "real" | "fake"
    scenario: str = "target",
) -> dict[str, Any]:
    """Raspberry Pi 5 uzerinde TKN-Link v1.4 IHA dugumunu calistirir."""
    apply_limits(mem_mb=mem_mb, cpus=cpus, enforce_rlimit_as=False)
    ev = stop_ev or threading.Event()

    psk = ensure_psk(cfg.link.psk_file)
    session = next_session(cfg.link.session_file)
    ledger = AirtimeLedger(Path(cfg.scheduler.ledger_file), clock_synced=read_pi_health().clock_synced)
    guard = TelemetryGuard(allow_test_inject=False)
    profile = profile_override or cfg.scheduler.tx_profile
    tx_dev = tx_dev_override or cfg.radio.uart_dev

    bus = TknBusProxy(cfg.bus.xsub_endpoint, cfg.bus.xpub_endpoint, hwm=100)
    bus.start()

    px_thread: _PixhawkThread | None = None
    gem_thread: _GeminiThread | None = None
    if gemini_mode in ("real", "fake"):
        gem_thread = _GeminiThread(cfg, ev, real=(gemini_mode == "real"), scenario=scenario, publish_state=True)
        gem_thread.start()
    elif cfg.pixhawk.state_source == "pixhawk":
        px_thread = _PixhawkThread(cfg, ev)
        px_thread.start()

    ctx = zmq.Context.instance()
    sub_state = make_sub(ctx, cfg.bus.xpub_endpoint, "telem.state", conflate=True)
    sub_det = make_sub(ctx, cfg.bus.xpub_endpoint, "vision.detection", conflate=False, hwm=100)
    ensure_ipc_dir(cfg.bus.ctl_endpoint)
    ctl_rep = ctx.socket(zmq.REP)
    ctl_rep.setsockopt(zmq.LINGER, 200)
    ctl_rep.bind(cfg.bus.ctl_endpoint)

    poller = zmq.Poller()
    poller.register(sub_state, zmq.POLLIN)
    poller.register(sub_det, zmq.POLLIN)
    poller.register(ctl_rep, zmq.POLLIN)

    ser: Any
    try:
        ser = open_tx_link(tx_dev, cfg.radio.baudrate)
    except OSError as e:
        print(f"[tkn-uav] Iletim hatti acilamadi ({tx_dev}): {e}", file=sys.stderr, flush=True)
        ser = _DummyPort(str(e))

    use_prefix = cfg.radio.fixed_mode_prefix and not tx_dev.startswith("udp://")
    framer = (
        MavlinkFramer(cfg.mavlink.sysid, cfg.mavlink.compid)
        if cfg.mavlink.air_framing == "mavlink"
        else None
    )
    uart = UartWriter(
        ser,
        ledger,
        profile=profile,
        min_gap_s=cfg.scheduler.min_gap_s,
        fixed_mode_prefix=use_prefix,
        target_prefix=cfg.radio.target_prefix_bytes,
        framer=framer,
    )
    sched = TxScheduler(
        psk=psk,
        session=session,
        uart=uart,
        ledger=ledger,
        log_path=Path(cfg.scheduler.tx_log_file),
        state_interval_s=cfg.scheduler.state_interval_s,
        health_every_n=cfg.scheduler.health_every_n,
        repeat_offsets_s=cfg.scheduler.det_repeat_offsets_s,
        min_gap_s=cfg.scheduler.min_gap_s,
    )

    t0_mono = time.monotonic()
    last_hw_poll = -1e9
    last_tick = -1e9
    latest_state: StatePayload | None = None
    hw = read_pi_health()

    try:
        while not ev.is_set():
            events = dict(poller.poll(timeout=100))
            now_m = time.monotonic()
            now_w = time.time()

            if (now_m - last_hw_poll) >= 2.0:
                last_hw_poll = now_m
                hw = read_pi_health()
                hw_err = SysErr(0)
                if hw.thermal_warn:
                    hw_err |= SysErr.CPU_THERMAL
                if hw.ram_warn:
                    hw_err |= SysErr.RAM_HIGH
                if not hw.clock_synced:
                    hw_err |= SysErr.CLOCK_UNSYNC
                px_age = px_thread.state.px_age_s(now_m) if px_thread is not None else 255
                if px_thread is not None and px_age > PIXHAWK_LINK_LOST_S:
                    hw_err |= SysErr.PIXHAWK_LINK_LOST
                sched.sys_err = (sched.sys_err & ~_HW_SYS_ERR_MASK) | hw_err

            if sub_state in events:
                _topic, rec = decode_bus_frame(sub_state.recv())
                gres = guard.process(
                    rec,
                    gemini_api_failed=bool(rec.get("gemini_api_failed", False)),
                    clock_synced=hw.clock_synced,
                    now_wall=now_w,
                )
                if gres.state is not None:
                    latest_state = gres.state
                sched.sys_err = (sched.sys_err & ~_GUARD_SYS_ERR_MASK) | gres.sys_err_delta
                sched.blk_flags |= gres.blk_flags
                if gres.blocked:
                    sched.cnt_guard_block += 1

            if sub_det in events:
                while True:
                    try:
                        raw = sub_det.recv(flags=zmq.NOBLOCK)
                    except zmq.Again:
                        break
                    _topic, d = decode_bus_frame(raw)
                    sched.enqueue_detection(
                        QueuedDetection(
                            det_lat=round(float(d["det_lat_deg"]) * 1e7),
                            det_lon=round(float(d["det_lon_deg"]) * 1e7),
                            det_class=int(d["det_class"]),
                            det_conf=int(d["det_conf"]),
                            det_id=int(d["det_id"]),
                            t_detected_s=int(d["t_detected_s"]),
                            det_err_m=int(d.get("det_err_m", 10)),
                            cv=bool(d.get("cv", True)),
                            gpsd=bool(d.get("gpsd", False)),
                        )
                    )

            if ctl_rep in events:
                cmd = ctl_rep.recv_string().strip().lower()
                if cmd == "arm":
                    ok = uart.arm()
                    ctl_rep.send_string(f"OK:{uart.gate.name}" if ok else f"ERR:{uart.gate.name}")
                elif cmd == "disarm":
                    uart.disarm()
                    ctl_rep.send_string(f"OK:{uart.gate.name}")
                elif cmd == "unlock":
                    uart.unlock()
                    ctl_rep.send_string(f"OK:{uart.gate.name}")
                elif cmd == "status":
                    px_age = px_thread.state.px_age_s(now_m) if px_thread is not None else 255
                    ctl_rep.send_string(
                        f"STATE:{uart.gate.name} SESSION:{session} CTR:{sched.ctr} "
                        f"TEMP:{hw.cpu_temp_c}C RAM:{hw.ram_pct}% RSS:{current_rss_mb():.1f}MB "
                        f"PX_AGE:{px_age}s LEDGER:{ledger.used_s(hw.clock_synced):.2f}s"
                    )
                else:
                    ctl_rep.send_string("ERR:unknown_cmd")

            if (now_m - last_tick) >= 0.5:
                last_tick = now_m
                px_age = px_thread.state.px_age_s(now_m) if px_thread is not None else 255
                hp = HealthPayload(
                    uptime_s=int(max(0.0, now_m - t0_mono)),
                    tx_count=sched.tx_count,
                    airtime_ms_1h=int(round(ledger.used_s(hw.clock_synced) * 1000.0)),
                    sys_err=int(sched.sys_err),
                    blk_flags=int(sched.blk_flags),
                    backup_since_s=0,
                    cpu_temp_c=hw.cpu_temp_c,
                    cpu_load=hw.cpu_load,
                    ram_pct=hw.ram_pct,
                    queue_len=len(sched.det_queue),
                    tx_gate=uart.tx_gate_byte(),
                    cnt_defer=min(65535, sched.cnt_defer),
                    cnt_uart_err=uart.cnt_uart_err,
                    cnt_guard_block=min(65535, sched.cnt_guard_block),
                    px_age_s=px_age,
                )
                tx_ev = sched.tick(
                    latest_state=latest_state,
                    health_snapshot=hp,
                    clock_synced=hw.clock_synced,
                    now_mono=now_m,
                )
                if tx_ev is not None:
                    print(f"{tx_ev['ts']} {tx_ev['summary']}", flush=True)
    finally:
        ev.set()
        if px_thread is not None:
            px_thread.join(timeout=2.0)
        if gem_thread is not None:
            gem_thread.join(timeout=2.0)
        sub_state.close(linger=200)
        sub_det.close(linger=200)
        ctl_rep.close(linger=200)
        try:
            ser.close()
        except Exception:
            pass
        bus.stop()

    return {
        "session": session,
        "tx_count": sched.tx_count,
        "ctr": sched.ctr,
        "gate": uart.gate.name,
        "rss_mb": round(current_rss_mb(), 2),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TKN-Link v1.4 Raspberry Pi 5 IHA ucus servisi (tkn-uav)")
    ap.add_argument("--config", default="/etc/tkn/config.toml")
    ap.add_argument("--cpus", type=int, default=2, help="CPU affinity cekirdek sayisi (Pi 5: 2)")
    ap.add_argument("--mem-mb", type=int, default=256, help="Hedef RAM siniri (MB)")
    ap.add_argument("--profile", default=None, choices=["field", "test"])
    ap.add_argument("--tx", default=None, help="UART veya UDP hedefi (or. /dev/ttyAMA0 veya udp://192.168.1.20:14560)")
    ap.add_argument("--gemini", action="store_true", help="Pi uzerinde gercek Gemini API ile veri uret (GEMINI_API_KEY/MODEL)")
    ap.add_argument("--fake-gemini", action="store_true", help="Pi uzerinde sahte Gemini ile veri uret (kota harcamaz)")
    ap.add_argument("--scenario", default="target", choices=["normal", "target", "multi_target", "alt_warn"])
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    stop_ev = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_ev.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    gemini_mode = "real" if args.gemini else ("fake" if args.fake_gemini else None)
    run_uav_node(
        cfg,
        stop_ev=stop_ev,
        cpus=args.cpus,
        mem_mb=args.mem_mb,
        profile_override=args.profile,
        tx_dev_override=args.tx,
        gemini_mode=gemini_mode,
        scenario=args.scenario,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
