"""TKN-Link v1.4 YKI (Yer Kontrol Istasyonu) alici servisi (tkn-yki).

PC tarafinda E22 USB-UART (/dev/ttyUSB0) uzerinden MAVLink TKN_SECURE cercevelerini (+ E22 RSSI bayti)
okur, ChaCha20-Poly1305 AEAD ve kalici replay penceresi ile dogrular, donen JSONL loga yazar.
Salt okunurdur: hava hattina asla bayt yazmaz.
"""
from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from tkn.config import TknConfig, ensure_psk, load_config
from tkn.mavlink import MavlinkDeframer
from tkn.sysmon import is_clock_synced
from tkn.transport import open_rx_link
from tkn.yki import ReceiverEngine, ReplayWindow, format_rx_summary


def run_yki_node(
    cfg: TknConfig,
    *,
    stop_ev: threading.Event | None = None,
    print_events: bool = True,
    json_output: bool = False,
    rx_dev_override: str | None = None,
) -> dict[str, Any]:
    ev = stop_ev or threading.Event()
    psk = ensure_psk(cfg.link.psk_file)
    use_mav = cfg.mavlink.air_framing == "mavlink"
    rx_dev = rx_dev_override or cfg.receiver.uart_dev
    use_rssi = cfg.receiver.rssi_trailer and not rx_dev.startswith("udp://")

    rx = ReceiverEngine(
        psk=psk,
        replay=ReplayWindow(Path(cfg.receiver.replay_state_file)),
        log_path=Path(cfg.receiver.log_file),
        state_interval_s=cfg.scheduler.state_interval_s,
        time_guard_s=cfg.receiver.replay_time_guard_s,
        stale_limit_s=cfg.receiver.stale_limit_s,
        rssi_trailer=(False if use_mav else use_rssi),
        rx_clock_synced=is_clock_synced(),
    )
    deframer = (
        MavlinkDeframer(
            expected_sysid=cfg.mavlink.yki_expected_sysid,
            rssi_trailer=use_rssi,
        )
        if use_mav
        else None
    )

    while not ev.is_set():
        try:
            with open_rx_link(rx_dev, cfg.radio.baudrate, timeout=0.1) as ser:
                while not ev.is_set():
                    chunk = ser.read(256)
                    if not chunk:
                        continue
                    now_m = time.monotonic()
                    if deframer is None:
                        events = rx.feed(chunk, now_mono=now_m)
                    else:
                        events = []
                        for fr in deframer.feed(chunk):
                            for item in rx.feed(fr["envelope"], now_mono=now_m):
                                item.update(
                                    mav_sysid=fr["sysid"],
                                    mav_compid=fr["compid"],
                                    mav_seq=fr["mav_seq"],
                                )
                                if "rssi" in fr:
                                    item["rssi"] = fr["rssi"]
                                    item["summary"] = format_rx_summary(item)
                                events.append(item)
                    if print_events:
                        for item in events:
                            if json_output:
                                print(json.dumps(item, ensure_ascii=False), flush=True)
                            else:
                                print(f"{item['ts']} {item['summary']}", flush=True)
        except OSError as e:
            print(f"[tkn-yki] baglanti hatasi ({rx_dev}): {e}; 2s sonra tekrar", file=sys.stderr, flush=True)
            ev.wait(2.0)

    stats = dict(rx.counters)
    if deframer is not None:
        stats.update(deframer.stats)
    return stats


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TKN-Link v1.4 PC YKI alici servisi (tkn-yki)")
    ap.add_argument("--config", default="config.yki.toml")
    ap.add_argument("--quiet", action="store_true", help="stdout ciktisini sustur")
    ap.add_argument("--json", action="store_true", help="okunabilir ozet yerine ham JSONL yaz")
    ap.add_argument("--rx", default=None, help="UART veya UDP dinleme adresi (or. /dev/ttyUSB0 veya udp://0.0.0.0:14560)")
    args = ap.parse_args(argv)

    cfg = load_config(args.config)
    stop_ev = threading.Event()

    def _on_signal(_signum: int, _frame: Any) -> None:
        stop_ev.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    run_yki_node(cfg, stop_ev=stop_ev, print_events=not args.quiet, json_output=args.json, rx_dev_override=args.rx)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
