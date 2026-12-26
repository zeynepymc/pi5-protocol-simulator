"""TKN-Link v1.2 Faz 1 tam uctan uca Ubuntu + socat calistirici (tkn-bus, producer/guard, packager/uart_writer, yki)."""
import argparse
import dataclasses
import json
import multiprocessing as mp
import os
import signal
import sys
import time
from collections import Counter

import serial
import zmq

from gemsim.guard import apply_limits, current_rss_mb, peak_rss_mb
from .bus import TknBusProxy, decode_bus_frame, encode_bus_frame, ensure_ipc_dir, make_pub, make_sub
from .config import TknConfig, atomic_write_bytes, load_config
from .guard import TelemetryGuard
from .ledger import PersistentLedger, next_session
from .producer import FakeTknGemini, RealTknGemini, TknProducer
from .scheduler import TknScheduler, TxGate
from .uart import TknSocatBridge, UartWriter
from .yki import YkiDashboard, YkiReceiver, make_yki_logger


def _sim_times(run_cfg: dict) -> tuple[float, float]:
    elapsed = (time.monotonic() - run_cfg["mono_t0"]) * run_cfg["speed"]
    return run_cfg["mono_t0"] + elapsed, run_cfg["epoch_t0"] + elapsed


def _emit_health(q, role: str, limits: dict, stats: dict, kind: str = "health", extra: dict | None = None) -> None:
    msg = {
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


def _ensure_psk(psk_file: str) -> bytes:
    if os.path.exists(psk_file):
        with open(psk_file, "rb") as f:
            key = f.read()
        if len(key) == 32:
            return key
    key = os.urandom(32)
    atomic_write_bytes(psk_file, key, mode=0o600)
    return key


def _producer_guard_proc(run_cfg: dict, stop_ev, report_q) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    try:
        client = RealTknGemini() if run_cfg["real"] else FakeTknGemini(fail=run_cfg["fail"])
    except Exception as e:
        report_q.put({"type": "fatal", "role": "producer", "error": f"{type(e).__name__}: {e}"})
        return
    prod = TknProducer(
        client,
        queue_max=cfg.limits.queue_max,
        batch_size=10,
        backup_only=run_cfg.get("backup_only", False),
    )
    guard = TelemetryGuard(cfg.guard, tx_profile=cfg.scheduler.tx_profile)

    ctx = zmq.Context.instance()
    pub = make_pub(ctx, cfg.limits.bus_xsub, hwm=cfg.limits.queue_max)
    _emit_health(report_q, "producer", limits, prod.stats, extra={"last_error": prod.last_error})
    time.sleep(0.15)  # XSUB/XPUB abonelik oturma payi

    last_sample_mono = -1e9
    last_report = time.monotonic()
    last_health_pub = -1e9
    start_mono = run_cfg["mono_t0"]

    try:
        while not stop_ev.is_set():
            now_m, now_w = _sim_times(run_cfg)
            if now_m - last_sample_mono >= 1.0:
                last_sample_mono = now_m
                state_env, det_env = prod.next_events(now_w, scenario=run_cfg["scenario"], now_mono=now_m)
                ok_s, _blk_s, _wrn_s = guard.validate_state(state_env, now_w, mono_sample_age_s=0.0)
                if ok_s:
                    pub.send(encode_bus_frame("telem.state", state_env))
                if det_env is not None:
                    ok_d, _blk_d, _wrn_d = guard.validate_detection(det_env, now_w)
                    if ok_d:
                        pub.send(encode_bus_frame("vision.detection", det_env))

            if now_m - last_health_pub >= 2.0:
                last_health_pub = now_m
                h_env = {
                    "v": 1,
                    "t": now_w,
                    "seq": prod._seq,
                    "src": "gemini_canli" if not prod.in_backup else "yedek_veri",
                    "valid": True,
                    "data": {
                        "uptime_s": int(max(0.0, now_m - start_mono)),
                        "cpu_temp_c": 52,
                        "cpu_load": 18,
                        "ram_pct": 22,
                        "gemini_error": prod.gemini_error,
                        "backup_since_s": int(prod.backup_since_s(now_m)),
                    },
                }
                pub.send(encode_bus_frame("health.state", h_env))

            if time.monotonic() - last_report >= 0.25:
                st = dict(prod.stats)
                st["guard_accepted"] = guard.stats["accepted"]
                st["guard_rejected"] = guard.stats["rejected"]
                _emit_health(report_q, "producer", limits, st, extra={"last_error": prod.last_error})
                last_report = time.monotonic()

            time.sleep(min(0.05, max(0.005, 0.2 / run_cfg["speed"])))
    finally:
        st = dict(prod.stats)
        st["guard_accepted"] = guard.stats["accepted"]
        st["guard_rejected"] = guard.stats["rejected"]
        _emit_health(report_q, "producer", limits, st, kind="done", extra={"last_error": prod.last_error})
        pub.close(linger=200)


def _packager_uart_proc(run_cfg: dict, stop_ev, tx_done_ev, report_q) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    psk = _ensure_psk(cfg.link.psk_file)
    session = next_session(cfg.link.session_file)

    now_m, now_w = _sim_times(run_cfg)
    sched_ledger = PersistentLedger(
        cfg.scheduler.ledger_file,
        duty_cap=cfg.scheduler.duty_cap,
        window_s=cfg.scheduler.ledger_window_s,
        p0_reserve_frac=cfg.scheduler.p0_reserve_frac,
        clk_sync_ok=True,
        now_mono=now_m,
        now_wall=now_w,
    )
    uart_ledger = PersistentLedger(
        cfg.scheduler.ledger_file,
        duty_cap=cfg.scheduler.duty_cap,
        window_s=cfg.scheduler.ledger_window_s,
        p0_reserve_frac=cfg.scheduler.p0_reserve_frac,
        clk_sync_ok=True,
        now_mono=now_m,
        now_wall=now_w,
    )
    gate = TxGate(cfg.scheduler.tx_profile)
    sched = TknScheduler(
        s_cfg=cfg.scheduler,
        r_cfg=cfg.radio,
        psk=psk,
        session=session,
        ledger=sched_ledger,
        gate=gate,
        start_mono=now_m,
    )

    ctx = zmq.Context.instance()
    # Paketleyicide telem.state icin ZMQ_CONFLATE acik, vision.detection icin kapali
    sub_state = make_sub(ctx, cfg.limits.bus_xpub, "telem.state", conflate=True)
    sub_det = make_sub(ctx, cfg.limits.bus_xpub, "vision.detection", conflate=False, hwm=cfg.limits.queue_max)
    sub_health = make_sub(ctx, cfg.limits.bus_xpub, "health.state", conflate=True)

    ensure_ipc_dir(cfg.limits.ctl_endpoint)
    ctl_rep = ctx.socket(zmq.REP)
    ctl_rep.setsockopt(zmq.LINGER, 200)
    ctl_rep.bind(cfg.limits.ctl_endpoint)

    poller = zmq.Poller()
    poller.register(sub_state, zmq.POLLIN)
    poller.register(sub_det, zmq.POLLIN)
    poller.register(sub_health, zmq.POLLIN)
    poller.register(ctl_rep, zmq.POLLIN)

    latest_state: dict | None = None
    latest_state_mono: float | None = None
    latest_health: dict = {"uptime_s": 0, "cpu_temp_c": 50, "cpu_load": 15, "ram_pct": 20}
    last_report = time.monotonic()
    last_tick_m = now_m
    last_block_log = 0.0
    tx_target = run_cfg["count"]
    unlimited = tx_target <= 0
    role_mode = run_cfg.get("role", "both")

    try:
        ser = serial.Serial(cfg.radio.uart_dev, cfg.radio.uart_baud, timeout=0.1)
    except Exception as e:
        report_q.put({
            "type": "fatal",
            "role": "packager",
            "error": f"UART acilamadi ({cfg.radio.uart_dev} @ {cfg.radio.uart_baud} bps): {e}",
        })
        sub_state.close(linger=200)
        sub_det.close(linger=200)
        sub_health.close(linger=200)
        ctl_rep.close(linger=200)
        return

    with ser:
        writer = UartWriter(ser, r_cfg=cfg.radio, s_cfg=cfg.scheduler, ledger=uart_ledger, gate=gate)
        try:
            while not stop_ev.is_set():
                events = dict(poller.poll(timeout=20))
                now_m, now_w = _sim_times(run_cfg)

                if sub_state in events:
                    _topic, env = decode_bus_frame(sub_state.recv())
                    latest_state = {"t_sample": env["t"], "src": env["src"], **env["data"]}
                    latest_state_mono = now_m

                if sub_det in events:
                    while True:
                        try:
                            raw = sub_det.recv(flags=zmq.NOBLOCK)
                        except zmq.Again:
                            break
                        _topic, env = decode_bus_frame(raw)
                        sched.push_detection(env["data"], now_m)

                if sub_health in events:
                    _topic, env = decode_bus_frame(sub_health.recv())
                    latest_health = env["data"]

                if ctl_rep in events:
                    cmd = ctl_rep.recv_string().strip().lower()
                    if cmd == "arm":
                        ctl_rep.send_string(f"OK:{gate.arm()}")
                    elif cmd == "disarm":
                        ctl_rep.send_string(f"OK:{gate.disarm()}")
                    elif cmd == "status":
                        ctl_rep.send_string(f"STATE:{gate.state} SESSION:{session} CTR:{sched.ctr}")
                    else:
                        ctl_rep.send_string("ERR:unknown_cmd")

                # 0.5 sn'de bir zamanlayici adimi (hizlandirmaya olcekli)
                if now_m - last_tick_m >= 0.5:
                    last_tick_m = now_m
                    if unlimited or writer.stats["written_packets"] < tx_target:
                        plan = sched.plan_next(
                            now_m,
                            latest_state,
                            latest_health,
                            latest_state_mono=latest_state_mono,
                            stale_after_s=cfg.guard.stale_after_s,
                        )
                        if plan is not None:
                            ok, reason = writer.write_envelope(plan.envelope, now_mono=now_m, now_wall=now_w)
                            if ok:
                                sched.commit_sent(plan, now_m, now_w)
                                if role_mode == "tx":
                                    report_q.put({
                                        "type": "tx_evt",
                                        "session": plan.session,
                                        "ctr": plan.ctr,
                                        "msg_type": plan.msg_type,
                                        "prio": plan.tx_class,
                                        "bytes": len(plan.envelope),
                                        "dev": cfg.radio.uart_dev,
                                        "baud": cfg.radio.uart_baud,
                                        "ledger_used_s": round(sched_ledger.used_s(now_m), 2),
                                    })
                                if (not unlimited) and writer.stats["written_packets"] >= tx_target:
                                    tx_done_ev.set()
                            elif time.monotonic() - last_block_log >= 2.0:
                                last_block_log = time.monotonic()
                                report_q.put({
                                    "type": "tx_blocked",
                                    "reason": reason,
                                    "gate": gate.state,
                                    "ledger_used_s": round(sched_ledger.used_s(now_m), 2),
                                })

                if time.monotonic() - last_report >= 0.25:
                    st = {
                        **sched.stats,
                        **writer.stats,
                        "session": session,
                        "gate": gate.state,
                        "ledger_used_s": round(sched_ledger.used_s(now_m), 3),
                        "det_queue_len": len(sched.det_queue),
                    }
                    _emit_health(report_q, "packager", limits, st)
                    last_report = time.monotonic()
        finally:
            now_m, _ = _sim_times(run_cfg)
            st = {
                **sched.stats,
                **writer.stats,
                "session": session,
                "gate": gate.state,
                "ledger_used_s": round(sched_ledger.used_s(now_m), 3),
                "det_queue_len": len(sched.det_queue),
            }
            _emit_health(report_q, "packager", limits, st, kind="done")
            sub_state.close(linger=200)
            sub_det.close(linger=200)
            sub_health.close(linger=200)
            ctl_rep.close(linger=200)


def _yki_proc(run_cfg: dict, stop_ev, report_q) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    cfg: TknConfig = run_cfg["tkn_cfg"]
    limits = apply_limits(run_cfg["mem_mb"], run_cfg["cpus"])
    psk = _ensure_psk(cfg.link.psk_file)
    yki = YkiReceiver(
        psk=psk,
        r_cfg=cfg.receiver,
        s_cfg=cfg.scheduler,
        g_cfg=cfg.guard,
        yki_clk_sync_ok=True,
    )
    logger = make_yki_logger(cfg.limits.log_dir, cfg.limits)
    last_report = time.monotonic()

    try:
        ser = serial.Serial(cfg.radio.rx_dev, cfg.radio.uart_baud, timeout=0.05)
    except Exception as e:
        report_q.put({
            "type": "fatal",
            "role": "yki",
            "error": f"RX UART acilamadi ({cfg.radio.rx_dev} @ {cfg.radio.uart_baud} bps): {e}",
        })
        for h in list(logger.handlers):
            h.close()
        return

    with ser:
        try:
            while not stop_ev.is_set():
                try:
                    chunk = ser.read(256)
                except (serial.SerialException, OSError):
                    break
                now_m, now_w = _sim_times(run_cfg)
                if chunk:
                    evts = yki.feed(chunk, now_mono=now_m, now_wall=now_w)
                    for e in evts:
                        logger.info(json.dumps(e, ensure_ascii=False))
                        report_q.put({"type": "yki_evt", "evt": e, "stats": dict(yki.stats)})
                if time.monotonic() - last_report >= 0.25:
                    _emit_health(report_q, "yki", limits, yki.stats)
                    last_report = time.monotonic()

            try:
                tail = ser.read(1024)
            except (serial.SerialException, OSError):
                tail = b""
            if tail:
                now_m, now_w = _sim_times(run_cfg)
                for e in yki.feed(tail, now_mono=now_m, now_wall=now_w):
                    logger.info(json.dumps(e, ensure_ascii=False))
                    report_q.put({"type": "yki_evt", "evt": e, "stats": dict(yki.stats)})
        finally:
            _emit_health(report_q, "yki", limits, yki.stats, kind="done")
            for h in list(logger.handlers):
                h.close()


def run_tkn_pipeline(
    *,
    config_path: str = "config.toml",
    real: bool = False,
    scenario: str = "normal",
    fail: str | None = None,
    count: int = 4,
    speed: float = 20.0,
    mem_mb: int = 512,
    cpus: int = 2,
    use_socat: bool = True,
    plain: bool = False,
    backup_only: bool = False,
    role: str = "both",
    uart_dev: str | None = None,
    rx_dev: str | None = None,
    baud: int | None = None,
) -> dict:
    cfg = load_config(config_path)
    radio_overrides = {}
    if uart_dev is not None:
        radio_overrides["uart_dev"] = uart_dev
    if rx_dev is not None:
        radio_overrides["rx_dev"] = rx_dev
    if baud is not None:
        radio_overrides["uart_baud"] = int(baud)
    if radio_overrides:
        cfg = dataclasses.replace(cfg, radio=dataclasses.replace(cfg.radio, **radio_overrides))

    _ensure_psk(cfg.link.psk_file)

    interactive = (not plain) and (role != "tx") and sys.stdout.isatty()
    dash = YkiDashboard(cfg.radio.rx_dev, interactive=interactive)
    mirror_yki = YkiReceiver(
        psk=_ensure_psk(cfg.link.psk_file),
        r_cfg=cfg.receiver,
        s_cfg=cfg.scheduler,
        g_cfg=cfg.guard,
    )

    need_bus = role in ("both", "tx")
    bus = TknBusProxy(cfg.limits.bus_xsub, cfg.limits.bus_xpub, hwm=cfg.limits.queue_max) if need_bus else None
    if bus is not None:
        bus.start()

    ctx_mp = mp.get_context("spawn")
    stop_ev = ctx_mp.Event()
    tx_done_ev = ctx_mp.Event()
    report_q = ctx_mp.Queue()

    run_cfg = {
        "tkn_cfg": cfg,
        "real": real,
        "scenario": scenario,
        "fail": fail,
        "count": count,
        "speed": max(0.1, float(speed)),
        "mem_mb": mem_mb,
        "cpus": cpus,
        "epoch_t0": time.time(),
        "mono_t0": time.monotonic(),
        "backup_only": backup_only,
        "role": role,
    }

    proc_health: dict[str, dict] = {}
    eff_socat = use_socat and (role == "both")
    socat_cm = TknSocatBridge(cfg.radio.uart_dev, cfg.radio.rx_dev) if eff_socat else None

    try:
        if socat_cm is not None:
            socat_cm.__enter__()

        procs: dict[str, mp.Process] = {}
        if role in ("both", "tx"):
            procs["producer"] = ctx_mp.Process(target=_producer_guard_proc, args=(run_cfg, stop_ev, report_q))
            procs["packager"] = ctx_mp.Process(target=_packager_uart_proc, args=(run_cfg, stop_ev, tx_done_ev, report_q))
        if role in ("both", "rx"):
            procs["yki"] = ctx_mp.Process(target=_yki_proc, args=(run_cfg, stop_ev, report_q))

        for p in procs.values():
            p.start()

        if role == "tx":
            print(
                f"[TX-HAZIR] dev={cfg.radio.uart_dev} baud={cfg.radio.uart_baud} "
                f"fixed_mode={cfg.radio.fixed_mode_prefix} profile={cfg.scheduler.tx_profile} "
                f"(durdurmak icin Ctrl+C)",
                flush=True,
            )
        elif role == "rx" and not interactive:
            print(
                f"[RX-HAZIR] dev={cfg.radio.rx_dev} baud={cfg.radio.uart_baud} (durdurmak icin Ctrl+C)",
                flush=True,
            )

        tx_done_at: float | None = None
        unlimited = (count <= 0) or (role == "rx")
        timeout_s = None if unlimited else max(25.0, (count * cfg.scheduler.state_interval_s / run_cfg["speed"]) + 20.0)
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
                    elif msg["type"] == "tx_evt":
                        print(
                            f"[TX] sess={msg['session']} ctr={msg['ctr']} {msg['prio']} {msg['msg_type']} "
                            f"bytes={msg['bytes']}B dev={msg['dev']}@{msg['baud']} "
                            f"ledger={msg['ledger_used_s']}s/36s",
                            flush=True,
                        )
                    elif msg["type"] == "tx_blocked":
                        print(
                            f"[TX-BLOK] neden={msg['reason']} gate={msg['gate']} "
                            f"ledger={msg['ledger_used_s']}s/36s",
                            file=sys.stderr,
                            flush=True,
                        )
                    elif msg["type"] == "yki_evt":
                        evt = msg["evt"]
                        mirror_yki.stats = Counter(msg["stats"])
                        mirror_yki.events.append(evt)
                        mirror_yki.last_rx_mono = _sim_times(run_cfg)[0]
                        if evt["msg_type"] == "TKN_STATE":
                            mirror_yki.last_state = evt
                        else:
                            mirror_yki.last_health = evt
                        if not interactive:
                            dash.print_plain_event(evt)

                if fatal_error is not None:
                    print(f"\n[HATA] {fatal_error}", file=sys.stderr, flush=True)
                    break

                if interactive:
                    dash.render(mirror_yki, _sim_times(run_cfg)[0], proc_health)

                if tx_done_ev.is_set():
                    if tx_done_at is None:
                        tx_done_at = time.monotonic()
                    elif time.monotonic() - tx_done_at >= 0.4:
                        break

                if timeout_s is not None and time.monotonic() - start_wall > timeout_s:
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
                mirror_yki.stats = Counter(msg["stats"])
                mirror_yki.events.append(evt)
                if not interactive:
                    dash.print_plain_event(evt)

        if interactive:
            dash.render(mirror_yki, _sim_times(run_cfg)[0], proc_health)
        if fatal_error is not None:
            print(f"\n[HATA] {fatal_error}", file=sys.stderr, flush=True)
    finally:
        if socat_cm is not None:
            socat_cm.__exit__(None, None, None)
        if bus is not None:
            bus.stop()

    total_rss = round(sum(h.get("peak_rss_mb", 0.0) for h in proc_health.values()), 2)
    return {
        "protocol": "TKN-Link v1.2",
        "source_mode": "real_gemini" if real else "fake_gemini",
        "fatal_error": fatal_error,
        "scenario": scenario,
        "speed": run_cfg["speed"],
        "producer": proc_health.get("producer", {}).get("stats", {}),
        "producer_last_error": proc_health.get("producer", {}).get("last_error"),
        "packager": proc_health.get("packager", {}).get("stats", {}),
        "yki": proc_health.get("yki", {}).get("stats", {}),
        "pi_limits": {
            "mem_cap_mb_per_proc": mem_mb,
            "cpus_per_proc": cpus,
            "total_peak_rss_mb": total_rss,
            "per_process": {
                r: {"pid": h.get("pid"), "limits": h.get("limits_applied"), "peak_rss_mb": h.get("peak_rss_mb")}
                for r, h in proc_health.items()
            },
        },
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="TKN-Link v1.2 Faz 1 (Ubuntu + socat) tam simulasyon")
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--real", action="store_true", help="gercek Gemini API (GEMINI_API_KEY + GEMINI_MODEL)")
    ap.add_argument("--scenario", default="normal", choices=["normal", "target", "multi_target", "alt_warn", "out_of_range", "bad_json"])
    ap.add_argument("--fail", default=None, choices=["offline", "timeout", "rate_limit"])
    ap.add_argument("--count", type=int, default=4, help="gonderilecek TKN zarf sayisi (0 = Ctrl+C ile durdurana kadar sinirsiz)")
    ap.add_argument("--forever", action="store_true", help="Ctrl+C ile durdurana kadar kesintisiz akis (--count 0)")
    ap.add_argument("--speed", type=float, default=20.0, help="zaman hizlandirma (1.0 = gercek zaman)")
    ap.add_argument("--mem-mb", type=int, default=512)
    ap.add_argument("--cpus", type=int, default=2)
    ap.add_argument("--no-socat", action="store_true", help="disaridan baslatilmis /tmp/tkn_tx <-> /tmp/tkn_rx veya gercek UART kullan")
    ap.add_argument("--role", default="both", choices=["both", "tx", "rx"], help="both=simulasyon, tx=sadece Pi 5 verici, rx=sadece YKI alici")
    ap.add_argument("--uart-dev", default=None, help="verici seri portunu ez (orn. /dev/ttyAMA0 veya /dev/ttyUSB0)")
    ap.add_argument("--rx-dev", default=None, help="alici seri portunu ez (orn. /dev/ttyUSB0)")
    ap.add_argument("--baud", type=int, default=None, help="UART baud hizini ez (E22 fabrika cikisi: 9600)")
    ap.add_argument("--plain", action="store_true", help="TUI yerine duz satir cikti")
    ap.add_argument("--backup-only", action="store_true", help="kasitli yedek veri modu (err_flags=0x4)")
    args = ap.parse_args(argv)

    summary = run_tkn_pipeline(
        config_path=args.config,
        real=args.real,
        scenario=args.scenario,
        fail=args.fail,
        count=0 if args.forever else args.count,
        speed=args.speed,
        mem_mb=args.mem_mb,
        cpus=args.cpus,
        use_socat=(not args.no_socat) and (args.role == "both"),
        plain=args.plain,
        backup_only=args.backup_only,
        role=args.role,
        uart_dev=args.uart_dev,
        rx_dev=args.rx_dev,
        baud=args.baud,
    )
    print("\nOZET:", json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
