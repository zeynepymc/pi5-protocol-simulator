"""Tam uctan uca coklu surecli simulasyon hatti:
Gemini (gercek/sahte) -> ZeroMQ (HWM sinirli) -> MAVLink v2 -> socat LoRa -> Alici & TUI.

Her surec kendi icinde apply_limits(1024 MB, 2 CPU) uygular ve RSS/limit raporu verir.
"""
import argparse
import json
import multiprocessing as mp
import os
import signal
import sys
import tempfile
import time
from collections import Counter

import serial
import zmq

from .clock import ScaledClock
from .config import Settings
from .fake_gemini import FAILS, SCENARIOS, FakeGemini
from .guard import apply_limits, current_rss_mb, peak_rss_mb
from .lora_link import FaultyWireBridge, LINE_FAULTS, SocatLink, VirtualLoRaSender
from .mavlink_codec import MavlinkDecoder, MavlinkEncoder, airtime_s, duty_cycle_min_interval_s
from .producer import Producer
from .receiver import TelemetryAnalyzer, TerminalDashboard, make_rotating_logger
from .zmq_bus import (
    make_pull,
    make_push,
    packetize_record,
    recv_frame,
    recv_record,
    send_frame_noblock,
    send_record_noblock,
)


def _emit_health(
    report_q,
    role: str,
    limits: dict,
    stats: dict,
    kind: str = "health",
    last_error: str | None = None,
) -> None:
    report_q.put({
        "type": kind,
        "role": role,
        "pid": os.getpid(),
        "limits_applied": limits,
        "rss_mb": round(current_rss_mb(), 2),
        "peak_rss_mb": round(peak_rss_mb(), 2),
        "stats": dict(stats),
        "last_error": last_error,
    })


def _producer_proc(
    cfg: dict,
    prod_ep: str,
    stop_ev,
    report_q,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    s = Settings()
    limits = apply_limits(cfg["mem_mb"], cfg["cpus"])
    clock = ScaledClock(cfg["epoch_t0"], cfg["mono_t0"], cfg["speed"])

    if cfg["real"]:
        from .real_gemini import RealGemini
        client = RealGemini()
    else:
        client = FakeGemini(fail=cfg["fail"])

    prod = Producer(client, clock, s, mode=cfg["mode"])
    ctx = zmq.Context.instance()
    push = make_push(ctx, prod_ep, s.zmq_hwm, bind=True)

    sent_to_bus = 0
    target_count = cfg["count"]
    unlimited = target_count <= 0
    last_report = time.monotonic()
    last_emit_sim_t: float | None = None

    try:
        while not stop_ev.is_set():
            if unlimited or sent_to_bus < target_count:
                # Ilk 2 kaydi hemen tamponla; sonrasinda gonderim hizina esit ver ki
                # sonraki toplu istekler ts_future_horizon_s (300 sn) sinirini asmasin.
                if sent_to_bus >= 2 and last_emit_sim_t is not None:
                    elapsed_sim = clock.now() - last_emit_sim_t
                    if elapsed_sim < s.interval_s:
                        rem_real = (s.interval_s - elapsed_sim) / cfg["speed"]
                        time.sleep(min(0.05, max(0.002, rem_real)))
                        if time.monotonic() - last_report >= 0.25:
                            _emit_health(report_q, "producer", limits, prod.stats, last_error=prod.last_error)
                            last_report = time.monotonic()
                        continue

                if len(prod.queue) <= s.low_watermark:
                    prod.refill(cfg["scenario"])
                rec = prod.next_record()
                if rec is not None:
                    while not stop_ev.is_set():
                        if send_record_noblock(push, rec):
                            sent_to_bus += 1
                            last_emit_sim_t = clock.now()
                            prod.stats["bus_sent"] += 1
                            break
                        prod.stats["zmq_hwm_waits"] += 1
                        time.sleep(0.01)
            else:
                time.sleep(0.05)

            if time.monotonic() - last_report >= 0.25:
                _emit_health(report_q, "producer", limits, prod.stats, last_error=prod.last_error)
                last_report = time.monotonic()
    finally:
        _emit_health(report_q, "producer", limits, prod.stats, kind="done", last_error=prod.last_error)
        push.close(linger=200)


def _packetizer_proc(
    cfg: dict,
    prod_ep: str,
    pkt_ep: str,
    stop_ev,
    report_q,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    s = Settings()
    limits = apply_limits(cfg["mem_mb"], cfg["cpus"])
    clock = ScaledClock(cfg["epoch_t0"], cfg["mono_t0"], cfg["speed"])
    encoder = MavlinkEncoder(s)
    stats: Counter = Counter()

    ctx = zmq.Context.instance()
    pull = make_pull(ctx, prod_ep, s.zmq_hwm, bind=False)
    push = make_push(ctx, pkt_ep, s.zmq_hwm, bind=True)

    seq = 0
    last_report = time.monotonic()
    try:
        while not stop_ev.is_set():
            rec = recv_record(pull, timeout_ms=50)
            if rec is not None:
                seq += 1
                pkt = packetize_record(rec, seq, clock.now(), encoder, s, stats, mode=cfg["mode"])
                if pkt is not None:
                    meta, frame = pkt
                    while not stop_ev.is_set():
                        if send_frame_noblock(push, meta, frame):
                            break
                        stats["zmq_hwm_waits"] += 1
                        time.sleep(0.01)

            if time.monotonic() - last_report >= 0.25:
                _emit_health(report_q, "packetizer", limits, stats)
                last_report = time.monotonic()
    finally:
        _emit_health(report_q, "packetizer", limits, stats, kind="done")
        pull.close(linger=200)
        push.close(linger=200)


def _sender_proc(
    cfg: dict,
    pkt_ep: str,
    port_a: str,
    stop_ev,
    tx_done_ev,
    report_q,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    s = Settings()
    limits = apply_limits(cfg["mem_mb"], cfg["cpus"])
    clock = ScaledClock(cfg["epoch_t0"], cfg["mono_t0"], cfg["speed"])

    ctx = zmq.Context.instance()
    pull = make_pull(ctx, pkt_ep, s.zmq_hwm, bind=False)

    last_tx_sim_t: float | None = None
    last_report = time.monotonic()

    unlimited = cfg["count"] <= 0
    with serial.Serial(port_a, s.serial_baud, timeout=0.1) as ser:
        lora = VirtualLoRaSender(ser, s, clock.now, speed=cfg["speed"])
        try:
            while not stop_ev.is_set():
                if (not unlimited) and lora.stats["tx_packets"] >= cfg["count"]:
                    tx_done_ev.set()
                    time.sleep(0.05)
                    continue

                item = recv_frame(pull, timeout_ms=50)
                if item is None:
                    if time.monotonic() - last_report >= 0.25:
                        st = dict(lora.stats)
                        st["lock_blocked"] = lora.lock.blocked
                        _emit_health(report_q, "sender", limits, st)
                        last_report = time.monotonic()
                    continue

                meta, frame = item
                if cfg["mode"] == "normal" and clock.now() - float(meta.get("ts", clock.now())) > s.max_age_s:
                    lora.stats["dropped:stale_before_tx"] += 1
                    continue

                if last_tx_sim_t is not None:
                    while not stop_ev.is_set():
                        elapsed_sim = clock.now() - last_tx_sim_t
                        if elapsed_sim >= s.interval_s:
                            break
                        rem_real = (s.interval_s - elapsed_sim) / cfg["speed"]
                        time.sleep(min(0.05, max(0.002, rem_real)))
                if stop_ev.is_set():
                    break

                ok, reason = lora.send(frame)
                while not ok and reason == "interval_locked" and not stop_ev.is_set():
                    time.sleep(0.01)
                    ok, reason = lora.send(frame)

                if ok:
                    last_tx_sim_t = clock.now()
                    if (not unlimited) and lora.stats["tx_packets"] >= cfg["count"]:
                        tx_done_ev.set()

                st = dict(lora.stats)
                st["lock_blocked"] = lora.lock.blocked
                _emit_health(report_q, "sender", limits, st)
                last_report = time.monotonic()
        finally:
            st = dict(lora.stats)
            st["lock_blocked"] = lora.lock.blocked
            _emit_health(report_q, "sender", limits, st, kind="done")
            pull.close(linger=200)


def _receiver_proc(
    cfg: dict,
    port_b: str,
    log_path: str,
    stop_ev,
    report_q,
) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    s = Settings()
    limits = apply_limits(cfg["mem_mb"], cfg["cpus"])
    clock = ScaledClock(cfg["epoch_t0"], cfg["mono_t0"], cfg["speed"])

    decoder = MavlinkDecoder()
    analyzer = TelemetryAnalyzer(s)
    logger = make_rotating_logger(log_path, s)

    last_report = time.monotonic()
    with serial.Serial(port_b, s.serial_baud, timeout=0.05) as ser:
        try:
            while not stop_ev.is_set():
                try:
                    chunk = ser.read(256)
                except (serial.SerialException, OSError):
                    break
                if chunk:
                    recs = decoder.feed(chunk)
                    analyzer.sync_crc_errors(decoder.receive_errors)
                    for rec in recs:
                        row, _ = analyzer.process(rec, clock.now())
                        logger.info(json.dumps(row, ensure_ascii=False))
                        report_q.put({"type": "rx_row", "row": row, "stats": dict(analyzer.stats)})

                if time.monotonic() - last_report >= 0.25:
                    analyzer.sync_crc_errors(decoder.receive_errors)
                    _emit_health(report_q, "receiver", limits, analyzer.stats)
                    last_report = time.monotonic()

            # Kalan baytlari bosalt
            try:
                tail = ser.read(1024)
            except (serial.SerialException, OSError):
                tail = b""
            if tail:
                recs = decoder.feed(tail)
                analyzer.sync_crc_errors(decoder.receive_errors)
                for rec in recs:
                    row, _ = analyzer.process(rec, clock.now())
                    logger.info(json.dumps(row, ensure_ascii=False))
                    report_q.put({"type": "rx_row", "row": row, "stats": dict(analyzer.stats)})
        finally:
            _emit_health(report_q, "receiver", limits, analyzer.stats, kind="done")
            for h in list(logger.handlers):
                h.close()


def run_pipeline(
    *,
    real: bool = False,
    scenario: str = "normal",
    mode: str = "normal",
    fail: str | None = None,
    line_fault: str | None = None,
    count: int = 12,
    speed: float | None = None,
    mem_mb: int | None = None,
    cpus: int | None = None,
    plain: bool = False,
    log_path: str | None = None,
    max_restarts: int = 2,
) -> dict:
    s = Settings()
    eff_speed = speed if speed is not None else (10.0 if real else 200.0)
    eff_speed = max(0.01, float(eff_speed))
    eff_mem = mem_mb or s.mem_mb
    eff_cpus = cpus or s.cpus

    interactive = (not plain) and sys.stdout.isatty()
    mode_label = "GERCEK GEMINI" if real else f"SAHTE GEMINI (fail={fail or 'yok'})"
    dash = TerminalDashboard(s, mode_label, scenario, interactive=interactive)

    ctx_mp = mp.get_context("spawn")
    stop_ev = ctx_mp.Event()
    tx_done_ev = ctx_mp.Event()
    report_q = ctx_mp.Queue()

    with tempfile.TemporaryDirectory(prefix="pisim_run_") as workdir:
        prod_ep = f"ipc://{workdir}/prod.ipc"
        pkt_ep = f"ipc://{workdir}/pkt.ipc"
        eff_log = log_path or os.path.join(workdir, "rx_events.jsonl")

        cfg = {
            "real": real,
            "scenario": scenario,
            "mode": mode,
            "fail": fail,
            "count": count,
            "speed": eff_speed,
            "mem_mb": eff_mem,
            "cpus": eff_cpus,
            "epoch_t0": time.time(),
            "mono_t0": time.monotonic(),
        }

        analyzer_mirror = TelemetryAnalyzer(s)
        proc_health: dict[str, dict] = {}
        restarts: Counter = Counter()

        with SocatLink(os.path.join(workdir, "pty_a")) as link_a:
            link_b_cm = SocatLink(os.path.join(workdir, "pty_b")) if line_fault else None
            bridge: FaultyWireBridge | None = None
            try:
                if link_b_cm is not None:
                    link_b = link_b_cm.__enter__()
                    port_tx = link_a.port_a
                    port_rx = link_b.port_b
                    bridge = FaultyWireBridge(link_a.port_b, link_b.port_a, s.serial_baud, line_fault)
                    bridge.start()
                else:
                    port_tx = link_a.port_a
                    port_rx = link_a.port_b

                specs = {
                    "producer": (_producer_proc, (cfg, prod_ep, stop_ev, report_q)),
                    "packetizer": (_packetizer_proc, (cfg, prod_ep, pkt_ep, stop_ev, report_q)),
                    "sender": (_sender_proc, (cfg, pkt_ep, port_tx, stop_ev, tx_done_ev, report_q)),
                    "receiver": (_receiver_proc, (cfg, port_rx, eff_log, stop_ev, report_q)),
                }

                procs: dict[str, mp.Process] = {}
                for role, (fn, args) in specs.items():
                    p = ctx_mp.Process(target=fn, args=args, name=f"pisim-{role}")
                    p.start()
                    procs[role] = p

                tx_done_at: float | None = None
                unlimited = count <= 0
                timeout_s = None if unlimited else max(30.0, (count * s.interval_s / eff_speed) + 45.0)
                start_mono = time.monotonic()

                try:
                    while True:
                        while not report_q.empty():
                            msg = report_q.get_nowait()
                            if msg["type"] in ("health", "done"):
                                proc_health[msg["role"]] = msg
                            elif msg["type"] == "rx_row":
                                row = msg["row"]
                                analyzer_mirror.recent_rows.append(row)
                                analyzer_mirror.stats = Counter(msg["stats"])
                                if row["alerts"]:
                                    analyzer_mirror.alerts.append(f"seq={row['seq']}: {', '.join(row['alerts'])}")
                                if not interactive:
                                    dash.print_plain_row(row)

                        if interactive:
                            dash.render(
                                analyzer_mirror,
                                proc_health,
                                proc_health.get("sender", {}).get("stats", {}),
                            )

                        # Otomatik yeniden baslatma (Asama 9)
                        if not stop_ev.is_set():
                            for role, p in list(procs.items()):
                                if not p.is_alive() and p.exitcode not in (0, None):
                                    if restarts[role] < max_restarts:
                                        restarts[role] += 1
                                        fn, args = specs[role]
                                        np = ctx_mp.Process(target=fn, args=args, name=f"pisim-{role}")
                                        np.start()
                                        procs[role] = np
                                    else:
                                        stop_ev.set()

                        if tx_done_ev.is_set():
                            if tx_done_at is None:
                                tx_done_at = time.monotonic()
                            elif time.monotonic() - tx_done_at >= max(0.35, 1.5 / eff_speed):
                                if bridge is not None:
                                    bridge.stop()
                                    bridge = None
                                    time.sleep(0.15)
                                break

                        if timeout_s is not None and time.monotonic() - start_mono > timeout_s:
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
                    elif msg["type"] == "rx_row":
                        row = msg["row"]
                        analyzer_mirror.recent_rows.append(row)
                        analyzer_mirror.stats = Counter(msg["stats"])
                        if not interactive:
                            dash.print_plain_row(row)

                if interactive:
                    dash.render(
                        analyzer_mirror,
                        proc_health,
                        proc_health.get("sender", {}).get("stats", {}),
                        final=True,
                    )
            finally:
                if bridge is not None:
                    bridge.stop()
                if link_b_cm is not None:
                    link_b_cm.__exit__(None, None, None)

        max_seen_bytes = proc_health.get("packetizer", {}).get("stats", {}).get("max_packet_bytes_seen", 0)
        total_peak_rss = round(sum(h.get("peak_rss_mb", 0.0) for h in proc_health.values()), 2)
        all_limited = all(
            h.get("limits_applied", {}).get("mem_mb") == eff_mem
            and h.get("limits_applied", {}).get("cpus") is not None
            and h.get("limits_applied", {}).get("cpus") <= eff_cpus
            for h in proc_health.values()
        ) and len(proc_health) == 4

        summary = {
            "mode_source": "real_gemini" if real else "fake_gemini",
            "scenario": scenario,
            "mode_validation": mode,
            "line_fault": line_fault,
            "speed": eff_speed,
            "radio_budget": {
                "max_packet_bytes": s.max_packet_bytes,
                "module_max_packet_bytes": s.module_max_packet_bytes,
                "max_seen_bytes": max_seen_bytes,
                "within_budget": max_seen_bytes <= s.max_packet_bytes,
                "airtime_s": round(airtime_s(max_seen_bytes, s.air_rate_bps), 4) if max_seen_bytes else 0.0,
                "duty_cycle_1pct_min_interval_s": (
                    round(duty_cycle_min_interval_s(max_seen_bytes, s.air_rate_bps, s.duty_cycle_limit), 2)
                    if max_seen_bytes else 0.0
                ),
                "configured_min_interval_s": s.min_interval_s,
            },
            "producer": proc_health.get("producer", {}).get("stats", {}),
            "producer_last_error": proc_health.get("producer", {}).get("last_error"),
            "packetizer": proc_health.get("packetizer", {}).get("stats", {}),
            "sender": proc_health.get("sender", {}).get("stats", {}),
            "receiver": proc_health.get("receiver", {}).get("stats", {}),
            "restarts": dict(restarts),
            "pi_limits_guarantee": {
                "all_processes_limited": all_limited,
                "total_peak_rss_mb": total_peak_rss,
                "within_mem_limit": total_peak_rss < eff_mem,
                "per_process": {
                    role: {
                        "pid": h.get("pid"),
                        "limits_applied": h.get("limits_applied"),
                        "peak_rss_mb": h.get("peak_rss_mb"),
                    }
                    for role, h in proc_health.items()
                },
            },
        }
        return summary


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="Tam uctan uca Gemini -> ZeroMQ -> MAVLink v2 -> socat LoRa -> Alici simulasyonu"
    )
    ap.add_argument("--real", action="store_true", help="gercek Gemini API kullan (GEMINI_API_KEY + GEMINI_MODEL gerekir)")
    ap.add_argument("--scenario", default="normal", choices=SCENARIOS)
    ap.add_argument("--mode", default="normal", choices=["normal", "inject"])
    ap.add_argument("--fail", default=None, choices=FAILS, help="sahte Gemini hata enjeksiyonu")
    ap.add_argument("--line-fault", default=None, choices=LINE_FAULTS, help="seri hat bozucu")
    ap.add_argument("--count", type=int, default=12, help="gonderilecek paket sayisi (0 = Ctrl+C ile durdurana kadar sinirsiz)")
    ap.add_argument("--forever", action="store_true", help="Ctrl+C ile durdurana kadar kesintisiz akis (--count 0)")
    ap.add_argument("--speed", type=float, default=None, help="zaman hizlandirma (1.0 = gercek zaman)")
    ap.add_argument("--mem-mb", type=int, default=None)
    ap.add_argument("--cpus", type=int, default=None)
    ap.add_argument("--plain", action="store_true", help="canli ekran yerine duz satir ciktisi")
    ap.add_argument("--log-path", default=None, help="donen JSONL alici log dosyasi")
    args = ap.parse_args(argv)

    summary = run_pipeline(
        real=args.real,
        scenario=args.scenario,
        mode=args.mode,
        fail=args.fail,
        line_fault=args.line_fault,
        count=0 if args.forever else args.count,
        speed=args.speed,
        mem_mb=args.mem_mb,
        cpus=args.cpus,
        plain=args.plain,
        log_path=args.log_path,
    )
    print("\nOZET:", json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
