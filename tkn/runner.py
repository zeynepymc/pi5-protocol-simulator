"""TKN-Link v1.4 Faz 1 uctan uca calistirici (MAVLink + ZeroMQ hibrit).

Pixhawk (MAVLink common) -> tkn-pixhawk -> ZeroMQ telem.state
Gemini/vision -> tkn-producer -> ZeroMQ vision.detection
ZeroMQ -> Guard/Scheduler -> muhurlu TKN zarfi -> MAVLink v2 TKN_SECURE -> UART (socat)
UART -> MAVLink deframer -> TKN ReceiverEngine (AEAD + replay) -> YKI
"""
from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

import serial
import zmq

from tkn.bus import TknBusProxy, decode_bus_frame, encode_bus_frame, ensure_ipc_dir, make_pub, make_sub
from tkn.codec import HealthPayload, StatePayload, SysErr, TxResult
from tkn.config import TknConfig, ensure_psk, load_config, next_session
from tkn.guard import TelemetryGuard
from tkn.ledger import AirtimeLedger
from tkn.mavlink import MavlinkDeframer, MavlinkFramer
from tkn.pixhawk import FakePixhawk, PixhawkState, parse_stream
from tkn.producer import FakeTknGemini, RealTknGemini, TknProducer
from tkn.rlimit import apply_limits, current_rss_mb, peak_rss_mb
from tkn.scheduler import QueuedDetection, TxScheduler
from tkn.uart import UartWriter
from tkn.yki import ReceiverEngine, ReplayWindow, format_rx_summary

_GUARD_SYS_ERR_MASK = (
    SysErr.GEMINI_API_ERR
    | SysErr.BACKUP_ACTIVE
    | SysErr.CLOCK_UNSYNC
    | SysErr.GPS_DEGRADED
    | SysErr.BATT_LOW
    | SysErr.ALT_OVER_120
    | SysErr.GUARD_BLOCKING
)


class SocatBridge:
    """Faz 1 sanal seri port koprusu: socat pty <-> pty."""

    def __init__(self, tx_dev: str, rx_dev: str, timeout_s: float = 3.0) -> None:
        self.tx_dev = tx_dev
        self.rx_dev = rx_dev
        self.timeout_s = timeout_s
        self._proc: subprocess.Popen[bytes] | None = None

    def __enter__(self) -> SocatBridge:
        for p in (self.tx_dev, self.rx_dev):
            try:
                if os.path.lexists(p):
                    os.unlink(p)
            except OSError:
                pass
        cmd = [
            "socat", "-d", "-d",
            f"pty,raw,echo=0,link={self.tx_dev}",
            f"pty,raw,echo=0,link={self.rx_dev}",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            if os.path.exists(self.tx_dev) and os.path.exists(self.rx_dev):
                return self
            if self._proc.poll() is not None:
                raise RuntimeError(f"socat erken sonlandi (kod={self._proc.returncode})")
            time.sleep(0.02)
        self.__exit__(None, None, None)
        raise TimeoutError(f"socat portlari acilmadi: {self.tx_dev}, {self.rx_dev}")

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._proc is not None:
            if self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    self._proc.kill()
                    self._proc.wait(timeout=1.0)
            self._proc = None


def _sim_mono(run_cfg: dict[str, Any]) -> float:
    elapsed = (time.monotonic() - run_cfg["mono_t0"]) * run_cfg["speed"]
    return run_cfg["mono_t0"] + elapsed


def _emit_health(
    q: Any,
    role: str,
    limits: dict[str, Any],
    stats: dict[str, Any],
    kind: str = "health",
    extra: dict[str, Any] | None = None,
) -> None:
    msg: dict[str, Any] = {
        "type": kind,
        "role": role,
        "pid": os.getpid(),
        "limits_applied": limits,
        "rss_mb": round(current_rss_mb(), 2),
        "peak_rss_mb": round(peak_rss_mb(), 2),
        "stats": dict(stats),
    }
    if extra:
        msg.update(extra)
    q.put(msg)


def _pixhawk_proc(run_cfg: dict[str, Any], stop_ev: Any, report_q: Any) -> None:
    """Pixhawk MAVLink akisini okur ve ZeroMQ telem.state (src=pixhawk) olarak basar."""
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    state = PixhawkState()
    stats: Counter[str] = Counter()
    url = cfg.pixhawk.url

    fake: FakePixhawk | None = None
    parser = None
    conn = None
    if url == "sim":
        fake = FakePixhawk()
        parser = parse_stream()
    else:
        try:
            from pymavlink import mavutil
            conn = mavutil.mavlink_connection(url, baud=cfg.pixhawk.baud, dialect="common")
        except Exception as e:
            report_q.put({"type": "fatal", "role": "pixhawk", "error": f"{type(e).__name__}: {e}"})
            return

    ctx = zmq.Context.instance()
    pub = make_pub(ctx, cfg.bus.xsub_endpoint, hwm=100)
    time.sleep(0.15)
    last_pub_mono = -1e9
    last_burst_mono = -1e9
    last_report = time.monotonic()
    seq = 0
    try:
        while not stop_ev.is_set():
            now_m = _sim_mono(run_cfg)
            if fake is not None and parser is not None:
                if now_m - last_burst_mono >= 1.0:
                    last_burst_mono = now_m
                    for m in parser.parse_buffer(fake.burst()) or []:
                        stats[f"rx_{m.get_type()}"] += 1
                        state.update(m, now_mono=now_m)
            elif conn is not None:
                m = conn.recv_match(blocking=True, timeout=0.05)
                if m is not None:
                    stats[f"rx_{m.get_type()}"] += 1
                    state.update(m, now_mono=now_m)

            if state.ready() and now_m - last_pub_mono >= 1.0:
                last_pub_mono = now_m
                seq += 1
                pub.send(encode_bus_frame("telem.state", state.to_record(time.time(), now_m, seq)))
                stats["published"] += 1

            if time.monotonic() - last_report >= 0.25:
                _emit_health(report_q, "pixhawk", limits, stats)
                last_report = time.monotonic()
            if fake is not None:
                time.sleep(min(0.05, max(0.005, 0.2 / run_cfg["speed"])))
    finally:
        _emit_health(report_q, "pixhawk", limits, stats, kind="done")
        pub.close(linger=200)
        if conn is not None:
            conn.close()


def _producer_proc(run_cfg: dict[str, Any], stop_ev: Any, report_q: Any) -> None:
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    try:
        client = RealTknGemini() if run_cfg["real"] else FakeTknGemini(fail=run_cfg["fail"])
    except Exception as e:
        report_q.put({"type": "fatal", "role": "producer", "error": f"{type(e).__name__}: {e}"})
        return

    prod = TknProducer(
        client,
        queue_max=100,
        batch_size=10,
        backup_only=run_cfg.get("backup_only", False),
    )

    ctx = zmq.Context.instance()
    pub = make_pub(ctx, cfg.bus.xsub_endpoint, hwm=100)
    _emit_health(report_q, "producer", limits, prod.stats, extra={"last_error": prod.last_error})
    time.sleep(0.15)  # XSUB/XPUB abonelik oturma payi

    last_sample_mono = -1e9
    last_health_pub = -1e9
    last_report = time.monotonic()
    start_mono = run_cfg["mono_t0"]

    try:
        while not stop_ev.is_set():
            now_m = _sim_mono(run_cfg)
            now_w = time.time()
            if now_m - last_sample_mono >= 1.0:
                last_sample_mono = now_m
                state_env, det_env = prod.next_events(now_w, scenario=run_cfg["scenario"], now_mono=now_m)
                if not run_cfg["pixhawk_state"]:
                    pub.send(encode_bus_frame("telem.state", state_env))
                if det_env is not None:
                    pub.send(encode_bus_frame("vision.detection", det_env))

            if now_m - last_health_pub >= 2.0:
                last_health_pub = now_m
                h_env = {
                    "uptime_s": int(max(0.0, now_m - start_mono)),
                    "cpu_temp_c": 52,
                    "cpu_load": 18,
                    "ram_pct": 22,
                    "backup_since_s": int(prod.backup_since_s(now_m)),
                    "px_age_s": 255,
                }
                if run_cfg["pixhawk_state"]:
                    h_env.pop("px_age_s")  # Pixhawk sureci telem.state icinde tasir
                pub.send(encode_bus_frame("health.state", h_env))

            if time.monotonic() - last_report >= 0.25:
                _emit_health(report_q, "producer", limits, prod.stats, extra={"last_error": prod.last_error})
                last_report = time.monotonic()

            time.sleep(min(0.05, max(0.005, 0.2 / run_cfg["speed"])))
    finally:
        _emit_health(report_q, "producer", limits, prod.stats, kind="done", extra={"last_error": prod.last_error})
        pub.close(linger=200)


def _packager_uart_proc(run_cfg: dict[str, Any], stop_ev: Any, tx_done_ev: Any, report_q: Any) -> None:
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    psk = ensure_psk(cfg.link.psk_file)
    session = next_session(cfg.link.session_file)

    ledger = AirtimeLedger(Path(cfg.scheduler.ledger_file), clock_synced=True)
    guard = TelemetryGuard(allow_test_inject=run_cfg.get("allow_test_inject", False))
    profile = run_cfg.get("profile_override") or cfg.scheduler.tx_profile

    ctx = zmq.Context.instance()
    # Paketleyicide telem.state icin ZMQ_CONFLATE=1, vision.detection icin ZMQ_CONFLATE=0 (ayri soket)
    sub_state = make_sub(ctx, cfg.bus.xpub_endpoint, "telem.state", conflate=True)
    sub_det = make_sub(ctx, cfg.bus.xpub_endpoint, "vision.detection", conflate=False, hwm=100)
    sub_health = make_sub(ctx, cfg.bus.xpub_endpoint, "health.state", conflate=True)

    ensure_ipc_dir(cfg.bus.ctl_endpoint)
    ctl_rep = ctx.socket(zmq.REP)
    ctl_rep.setsockopt(zmq.LINGER, 200)
    ctl_rep.bind(cfg.bus.ctl_endpoint)

    poller = zmq.Poller()
    poller.register(sub_state, zmq.POLLIN)
    poller.register(sub_det, zmq.POLLIN)
    poller.register(sub_health, zmq.POLLIN)
    poller.register(ctl_rep, zmq.POLLIN)

    latest_state: StatePayload | None = None
    latest_health_meta: dict[str, int] = {
        "uptime_s": 0,
        "cpu_temp_c": 50,
        "cpu_load": 15,
        "ram_pct": 20,
        "backup_since_s": 0,
        "px_age_s": 255,
    }
    tx_stats: Counter[str] = Counter()
    last_report = time.monotonic()
    now_m = _sim_mono(run_cfg)
    last_tick_m = now_m - 1.0
    tx_target = run_cfg["count"]

    with serial.Serial(cfg.radio.uart_dev, cfg.radio.baudrate, timeout=0.1, write_timeout=1.0) as ser:
        uart = UartWriter(
            ser,
            ledger,
            profile=profile,
            min_gap_s=cfg.scheduler.min_gap_s,
            fixed_mode_prefix=cfg.radio.fixed_mode_prefix,
            target_prefix=cfg.radio.target_prefix_bytes,
            framer=(MavlinkFramer(cfg.mavlink.sysid, cfg.mavlink.compid)
                    if cfg.mavlink.air_framing == "mavlink" else None),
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
        try:
            while not stop_ev.is_set():
                events = dict(poller.poll(timeout=20))
                now_m = _sim_mono(run_cfg)
                now_w = time.time()

                if sub_state in events:
                    _topic, rec = decode_bus_frame(sub_state.recv())
                    if "px_age_s" in rec:
                        latest_health_meta["px_age_s"] = int(rec["px_age_s"])
                    gres = guard.process(
                        rec,
                        gemini_api_failed=bool(rec.get("gemini_api_failed", False)),
                        clock_synced=True,
                        now_wall=now_w,
                    )
                    if gres.state is not None:
                        latest_state = gres.state
                    sched.sys_err = (sched.sys_err & ~_GUARD_SYS_ERR_MASK) | gres.sys_err_delta
                    sched.blk_flags |= gres.blk_flags
                    if gres.blocked:
                        sched.cnt_guard_block += 1
                        tx_stats["guard_blocked"] += 1
                    else:
                        tx_stats["guard_accepted"] += 1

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
                        tx_stats["det_enqueued"] += 1

                if sub_health in events:
                    _topic, h = decode_bus_frame(sub_health.recv())
                    latest_health_meta.update(h)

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
                        ctl_rep.send_string(f"STATE:{uart.gate.name} SESSION:{session} CTR:{sched.ctr}")
                    else:
                        ctl_rep.send_string("ERR:unknown_cmd")

                if now_m - last_tick_m >= 0.5:
                    last_tick_m = now_m
                    if tx_target <= 0 or sched.tx_count < tx_target:
                        hp = HealthPayload(
                            uptime_s=int(latest_health_meta["uptime_s"]),
                            tx_count=sched.tx_count,
                            airtime_ms_1h=int(round(ledger.used_s(True) * 1000.0)),
                            sys_err=int(sched.sys_err),
                            blk_flags=int(sched.blk_flags),
                            backup_since_s=int(latest_health_meta["backup_since_s"]),
                            cpu_temp_c=int(latest_health_meta["cpu_temp_c"]),
                            cpu_load=int(latest_health_meta["cpu_load"]),
                            ram_pct=int(latest_health_meta["ram_pct"]),
                            queue_len=len(sched.det_queue),
                            tx_gate=uart.tx_gate_byte(),
                            cnt_defer=min(65535, sched.cnt_defer),
                            cnt_uart_err=uart.cnt_uart_err,
                            cnt_guard_block=min(65535, sched.cnt_guard_block),
                            px_age_s=int(latest_health_meta["px_age_s"]),
                        )
                        tx_ev = sched.tick(
                            latest_state=latest_state,
                            health_snapshot=hp,
                            clock_synced=True,
                            now_mono=now_m,
                        )
                        if tx_ev is not None:
                            tx_stats[tx_ev["name"]] += 1
                            if tx_ev["name"] == TxResult.SENT.name:
                                tx_stats[f"sent_{tx_ev['type'].lower()}"] += 1
                                if tx_target > 0 and sched.tx_count >= tx_target:
                                    tx_done_ev.set()

                if time.monotonic() - last_report >= 0.25:
                    st = {
                        **tx_stats,
                        "tx_count": sched.tx_count,
                        "ctr": sched.ctr,
                        "session": session,
                        "gate": uart.gate.name,
                        "ledger_used_s": round(ledger.used_s(True), 3),
                        "det_queue_len": len(sched.det_queue),
                    }
                    _emit_health(report_q, "packager", limits, st)
                    last_report = time.monotonic()
        finally:
            st = {
                **tx_stats,
                "tx_count": sched.tx_count,
                "ctr": sched.ctr,
                "session": session,
                "gate": uart.gate.name,
                "ledger_used_s": round(ledger.used_s(True), 3),
                "det_queue_len": len(sched.det_queue),
            }
            _emit_health(report_q, "packager", limits, st, kind="done")
            sub_state.close(linger=200)
            sub_det.close(linger=200)
            sub_health.close(linger=200)
            ctl_rep.close(linger=200)


def _yki_proc(run_cfg: dict[str, Any], stop_ev: Any, report_q: Any) -> None:
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    psk = ensure_psk(cfg.link.psk_file)
    use_mav = cfg.mavlink.air_framing == "mavlink"
    rx = ReceiverEngine(
        psk=psk,
        replay=ReplayWindow(Path(cfg.receiver.replay_state_file)),
        log_path=Path(cfg.receiver.log_file),
        state_interval_s=cfg.scheduler.state_interval_s,
        time_guard_s=cfg.receiver.replay_time_guard_s,
        stale_limit_s=cfg.receiver.stale_limit_s,
        rssi_trailer=(False if use_mav else cfg.receiver.rssi_trailer),
        rx_clock_synced=True,
    )
    last_report = time.monotonic()

    deframer = (
        MavlinkDeframer(
            expected_sysid=cfg.mavlink.yki_expected_sysid,
            rssi_trailer=cfg.receiver.rssi_trailer,
        )
        if use_mav
        else None
    )

    def _rx(chunk: bytes) -> list[dict[str, Any]]:
        if deframer is None:
            return rx.feed(chunk, now_mono=time.monotonic())
        out: list[dict[str, Any]] = []
        for fr in deframer.feed(chunk):
            for e in rx.feed(fr["envelope"], now_mono=time.monotonic()):
                e.update(mav_sysid=fr["sysid"], mav_compid=fr["compid"], mav_seq=fr["mav_seq"])
                if "rssi" in fr:
                    e["rssi"] = fr["rssi"]
                    e["summary"] = format_rx_summary(e)
                out.append(e)
        return out

    def _stats() -> dict[str, Any]:
        st = dict(rx.counters)
        if deframer is not None:
            st.update(deframer.stats)
        return st

    with serial.Serial(cfg.receiver.uart_dev, cfg.radio.baudrate, timeout=0.05) as ser:
        try:
            while not stop_ev.is_set():
                chunk = ser.read(256)
                if chunk:
                    for e in _rx(chunk):
                        report_q.put({"type": "yki_evt", "evt": e, "stats": _stats()})
                if time.monotonic() - last_report >= 0.25:
                    _emit_health(report_q, "yki", limits, _stats())
                    last_report = time.monotonic()

            tail = ser.read(1024)
            if tail:
                for e in _rx(tail):
                    report_q.put({"type": "yki_evt", "evt": e, "stats": _stats()})
        finally:
            _emit_health(report_q, "yki", limits, _stats(), kind="done")


def run_tkn_pipeline(
    *,
    config_path: str | Path = "config.toml",
    real: bool = False,
    scenario: str = "normal",
    fail: str | None = None,
    count: int = 5,
    speed: float = 20.0,
    mem_mb: int = 512,
    cpus: int = 2,
    use_socat: bool = True,
    plain: bool = False,
    backup_only: bool = False,
    profile_override: str | None = None,
    allow_test_inject: bool = False,
    state_source: str | None = None,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    ensure_psk(cfg.link.psk_file)

    bus = TknBusProxy(cfg.bus.xsub_endpoint, cfg.bus.xpub_endpoint, hwm=100)
    bus.start()

    ctx_mp = mp.get_context("spawn")
    stop_ev = ctx_mp.Event()
    tx_done_ev = ctx_mp.Event()
    report_q = ctx_mp.Queue()

    run_cfg: dict[str, Any] = {
        "tkn_cfg": cfg,
        "real": real,
        "scenario": scenario,
        "fail": fail,
        "count": count,
        "speed": max(0.1, float(speed)),
        "mem_mb": mem_mb,
        "cpus": cpus,
        "mono_t0": time.monotonic(),
        "backup_only": backup_only,
        "profile_override": profile_override,
        "allow_test_inject": allow_test_inject,
        "pixhawk_state": (state_source or cfg.pixhawk.state_source) == "pixhawk",
    }

    proc_health: dict[str, dict[str, Any]] = {}
    yki_events: list[dict[str, Any]] = []
    socat_cm = SocatBridge(cfg.radio.uart_dev, cfg.receiver.uart_dev) if use_socat else None

    try:
        if socat_cm is not None:
            socat_cm.__enter__()

        procs = {
            "producer": ctx_mp.Process(target=_producer_proc, args=(run_cfg, stop_ev, report_q)),
            "packager": ctx_mp.Process(target=_packager_uart_proc, args=(run_cfg, stop_ev, tx_done_ev, report_q)),
            "yki": ctx_mp.Process(target=_yki_proc, args=(run_cfg, stop_ev, report_q)),
        }
        if run_cfg["pixhawk_state"]:
            procs["pixhawk"] = ctx_mp.Process(target=_pixhawk_proc, args=(run_cfg, stop_ev, report_q))
        for p in procs.values():
            p.start()

        tx_done_at: float | None = None
        timeout_s = None if count <= 0 else max(20.0, (count * cfg.scheduler.state_interval_s / run_cfg["speed"]) + 15.0)
        start_wall = time.monotonic()
        fatal_error: str | None = None

        try:
            while True:
                while not report_q.empty():
                    msg = report_q.get_nowait()
                    if msg["type"] == "fatal":
                        fatal_error = f"[{msg['role']}] {msg['error']}"
                    elif msg["type"] in ("health", "done"):
                        proc_health[msg["role"]] = msg
                    elif msg["type"] == "yki_evt":
                        evt = msg["evt"]
                        yki_events.append(evt)
                        if count <= 0 and len(yki_events) > 200:
                            del yki_events[:-200]
                        if plain:
                            print(f"{evt['ts']} {evt.get('summary', json.dumps(evt, ensure_ascii=False))}", flush=True)

                if fatal_error is not None:
                    print(f"\n[HATA] {fatal_error}", file=sys.stderr, flush=True)
                    break

                if tx_done_ev.is_set():
                    if tx_done_at is None:
                        tx_done_at = time.monotonic()
                    elif time.monotonic() - tx_done_at >= 0.4:
                        break

                if timeout_s is not None and (time.monotonic() - start_wall > timeout_s):
                    break
                time.sleep(0.05)
        except KeyboardInterrupt:
            pass

        stop_ev.set()
        for p in procs.values():
            p.join(timeout=3.0)
            if p.is_alive():
                p.terminate()
                p.join(timeout=1.0)

        while not report_q.empty():
            msg = report_q.get_nowait()
            if msg["type"] in ("health", "done"):
                proc_health[msg["role"]] = msg
            elif msg["type"] == "yki_evt":
                evt = msg["evt"]
                yki_events.append(evt)
                if plain:
                    print(f"{evt['ts']} {evt.get('summary', json.dumps(evt, ensure_ascii=False))}", flush=True)
    finally:
        if socat_cm is not None:
            socat_cm.__exit__(None, None, None)
        bus.stop()

    total_rss = round(sum(h.get("peak_rss_mb", 0.0) for h in proc_health.values()), 2)
    return {
        "protocol": "TKN-Link v1.4 (MAVLink + ZeroMQ)",
        "air_framing": cfg.mavlink.air_framing,
        "state_source": "pixhawk" if run_cfg["pixhawk_state"] else "gemini",
        "pixhawk": proc_health.get("pixhawk", {}).get("stats", {}),
        "source_mode": "real_gemini" if real else "fake_gemini",
        "fatal_error": fatal_error,
        "scenario": scenario,
        "speed": run_cfg["speed"],
        "producer": proc_health.get("producer", {}).get("stats", {}),
        "producer_last_error": proc_health.get("producer", {}).get("last_error"),
        "packager": proc_health.get("packager", {}).get("stats", {}),
        "yki": proc_health.get("yki", {}).get("stats", {}),
        "yki_events": yki_events,
        "pi_limits": {
            "mem_cap_mb_per_proc": mem_mb,
            "cpus_per_proc": cpus,
            "total_peak_rss_mb": total_rss,
        },
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TKN-Link v1.4 Faz 1 (Ubuntu + socat) MAVLink+ZeroMQ hibrit simulasyon")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--real", action="store_true", help="gercek Gemini API (GEMINI_API_KEY + GEMINI_MODEL)")
    ap.add_argument("--scenario", default="target", choices=["normal", "target", "multi_target", "alt_warn", "out_of_range", "bad_json"])
    ap.add_argument("--fail", default=None, choices=["offline", "timeout", "rate_limit"])
    ap.add_argument("--count", type=int, default=6, help="gonderilecek TKN zarf sayisi (0 = Ctrl+C'ye kadar surekli)")
    ap.add_argument("--speed", type=float, default=20.0, help="zaman hizlandirma (1.0 = gercek zaman)")
    ap.add_argument("--mem-mb", type=int, default=512)
    ap.add_argument("--cpus", type=int, default=2)
    ap.add_argument("--no-socat", action="store_true", help="disaridan baslatilmis /tmp/tkn_tx <-> /tmp/tkn_rx kullan")
    ap.add_argument("--plain", action="store_true", help="yki olaylarini stdout'a JSONL yaz")
    ap.add_argument("--backup-only", action="store_true", help="kasitli yedek veri modu")
    ap.add_argument("--profile", default=None, choices=["field", "test"], help="tx_profile gecersiz kilma")
    ap.add_argument("--state-source", default=None, choices=["pixhawk", "gemini"], help="telem.state kaynagi")
    args = ap.parse_args(argv)

    summary = run_tkn_pipeline(
        config_path=args.config,
        real=args.real,
        scenario=args.scenario,
        fail=args.fail,
        count=args.count,
        speed=args.speed,
        mem_mb=args.mem_mb,
        cpus=args.cpus,
        use_socat=not args.no_socat,
        plain=args.plain,
        backup_only=args.backup_only,
        profile_override=args.profile,
        state_source=args.state_source,
    )
    out = {k: v for k, v in summary.items() if k != "yki_events"}
    out["yki_event_count"] = len(summary["yki_events"])
    print("\nOZET:", json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
