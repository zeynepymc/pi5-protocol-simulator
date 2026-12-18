"""Alici, protokol/sira denetimi, donen log ve salt okunur canli terminal arayuzu (Asama 7)."""
import json
import logging
from collections import Counter, deque
from datetime import datetime
from logging.handlers import RotatingFileHandler

from .config import Settings
from .schema import ALT_M_RANGE, LAT_RANGE, LON_RANGE, SPEED_MS_RANGE


def make_rotating_logger(log_path: str, settings: Settings) -> logging.Logger:
    logger = logging.getLogger(f"pisim.rx.{id(settings)}.{log_path}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    handler = RotatingFileHandler(
        log_path,
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    return logger


class TelemetryAnalyzer:
    """MAVLink v2'den cozulen paketlerde kayip, tekrar, sirasiz ve deger ihlallerini yakalar."""

    def __init__(self, settings: Settings):
        self.s = settings
        self.stats: Counter = Counter()
        self.seen_seqs: set[int] = set()
        self.expected_seq: int = 1
        self.max_seq: int = 0
        self._last_crc_errs: int = 0
        self.recent_rows: deque[dict] = deque(maxlen=10)
        self.alerts: deque[str] = deque(maxlen=8)

    def sync_crc_errors(self, total_receive_errors: int) -> int:
        delta = max(0, total_receive_errors - self._last_crc_errs)
        if delta:
            self._last_crc_errs = total_receive_errors
            self.stats["rx_crc_errors"] += delta
            self.alerts.append(f"[CRC HATASI] {delta} bozuk MAVLink cercevesi atildi")
        return delta

    def process(self, rec: dict, now: float) -> tuple[dict, list[str]]:
        alerts: list[str] = []
        seq = int(rec["seq"])

        if seq in self.seen_seqs:
            self.stats["rx_duplicate"] += 1
            alerts.append("TEKRAR")
        else:
            if seq > self.expected_seq:
                lost = seq - self.expected_seq
                self.stats["rx_lost"] += lost
                alerts.append(f"KAYIP({lost})")
            if seq < self.max_seq:
                self.stats["rx_out_of_order"] += 1
                alerts.append("SIRASIZ")
            self.seen_seqs.add(seq)
            self.max_seq = max(self.max_seq, seq)
            self.expected_seq = max(self.expected_seq, seq + 1)

        ts = float(rec["ts"])
        if now - ts > self.s.max_age_s:
            self.stats["rx_stale"] += 1
            alerts.append("ESKI_VERI")
        elif ts - now > self.s.ts_future_horizon_s:
            self.stats["rx_future_ts"] += 1
            alerts.append("ILERI_ZAMAN")

        lat, lon, alt_m, speed_ms = rec["lat"], rec["lon"], rec["alt_m"], rec["speed_ms"]
        if not (
            LAT_RANGE[0] <= lat <= LAT_RANGE[1]
            and LON_RANGE[0] <= lon <= LON_RANGE[1]
            and ALT_M_RANGE[0] <= alt_m <= ALT_M_RANGE[1]
            and SPEED_MS_RANGE[0] <= speed_ms <= SPEED_MS_RANGE[1]
        ):
            self.stats["rx_out_of_range"] += 1
            alerts.append("ARALIK_DISI")

        if rec.get("backup"):
            self.stats["rx_backup"] += 1
            alerts.append("YEDEK_VERI")
        else:
            self.stats["rx_api"] += 1

        if rec.get("fault_injected"):
            self.stats["rx_fault_injected"] += 1
            alerts.append("ENJEKTE_HATA")

        if rec.get("target"):
            self.stats["rx_target"] += 1
            alerts.append("HEDEF")

        self.stats["rx_ok"] += 1
        row = {**rec, "alerts": alerts}
        self.recent_rows.append(row)
        if alerts:
            self.alerts.append(f"seq={seq}: {', '.join(alerts)}")
        return row, alerts


class TerminalDashboard:
    """Salt okunur canli terminal arayuzu (TTY'de tam ekran yenileme, aksi halde duz satir)."""

    def __init__(self, settings: Settings, mode_label: str, scenario: str, interactive: bool):
        self.s = settings
        self.mode_label = mode_label
        self.scenario = scenario
        self.interactive = interactive

    def render(
        self,
        analyzer: TelemetryAnalyzer,
        proc_health: dict[str, dict],
        sender_stats: dict,
        final: bool = False,
    ) -> None:
        if not self.interactive:
            return
        lines = self._build_lines(analyzer, proc_health, sender_stats)
        prefix = "\033[2J\033[H"
        suffix = "\n" if final else ""
        print(prefix + "\n".join(lines) + suffix, flush=True)

    def print_plain_row(self, row: dict) -> None:
        src = "YEDEK" if row["backup"] else "API  "
        t_str = datetime.fromtimestamp(row["ts"]).strftime("%H:%M:%S")
        print(
            f"[ALICI] seq={row['seq']:03d} {src} t={t_str} "
            f"lat={row['lat']:.5f} lon={row['lon']:.5f} alt={row['alt_m']:.1f}m "
            f"spd={row['speed_ms']:.1f}m/s bytes={row['packet_bytes']}B "
            f"target={row['target']} uyarilar={row['alerts']}",
            flush=True,
        )

    def _build_lines(self, analyzer: TelemetryAnalyzer, proc_health: dict, sender_stats: dict) -> list[str]:
        st = analyzer.stats
        prod_h = proc_health.get("producer", {})
        prod_st = prod_h.get("stats", {})
        prod_err = prod_h.get("last_error")
        total_rss = sum(h.get("rss_mb", 0.0) for h in proc_health.values())
        max_peak = max((h.get("peak_rss_mb", 0.0) for h in proc_health.values()), default=0.0)
        out = [
            "=" * 88,
            f" PISIM SALT OKUNUR DEMO ARAYUZU | Kaynak: {self.mode_label} | Senaryo: {self.scenario}",
            f" Radyo(TASLAK): E22-900T22S | {self.s.air_rate_bps} bps | Butce <= {self.s.max_packet_bytes} B | Kilit >= {self.s.min_interval_s:.0f} sn",
            "=" * 88,
            f" Alinan: {st['rx_ok']} (API: {st['rx_api']} | Yedek: {st['rx_backup']})  Hedef: {st['rx_target']}  Kilit Blok: {sender_stats.get('lock_blocked', 0)}",
            f" Uretici-> API Paket: {prod_st.get('api_batches_ok', 0)}  Yedek: {prod_st.get('fallback_batches', 0)}  429: {prod_st.get('api_fail:rate_limit_429', 0)}  Hata: {prod_st.get('api_fail:error', 0)}  BozukJSON: {prod_st.get('bad_json', 0)}",
            f" Hatalar -> Kayip: {st['rx_lost']}  Tekrar: {st['rx_duplicate']}  Sirasiz: {st['rx_out_of_order']}  CRC: {st['rx_crc_errors']}  Bayat: {st['rx_stale']}  AralikDisi: {st['rx_out_of_range']}",
            "-" * 88,
            " Pi 5 Donanim Sinirlari (Surec Basi 1024 MB RLIMIT_AS & 2 CPU):",
        ]
        for role in ("producer", "packetizer", "sender", "receiver"):
            h = proc_health.get(role, {})
            lim = h.get("limits_applied", {})
            out.append(
                f"   - {role:<10} pid={str(h.get('pid', '-')):<7} "
                f"cpu={lim.get('cpus', '-')} mem_cap={lim.get('mem_mb', '-')}MB "
                f"rss={h.get('rss_mb', 0.0):5.1f}MB peak={h.get('peak_rss_mb', 0.0):5.1f}MB"
            )
        out.append(
            f"   TOPLAM RSS: {total_rss:5.1f} MB / {self.s.mem_mb} MB | En Yuksek Surec: {max_peak:5.1f} MB"
        )
        if prod_err:
            out.append(f" Son Gemini Hatasi: {prod_err[:70]}")
        out.append("-" * 88)
        out.append(" SEQ | KAYNAK | ZAMAN    | ENLEM     | BOYLAM    | IRTIFA  | HIZ    | B  | UYARILAR")
        for r in analyzer.recent_rows:
            src = "YEDEK" if r["backup"] else "API  "
            t_str = datetime.fromtimestamp(r["ts"]).strftime("%H:%M:%S")
            al = ",".join(r["alerts"]) if r["alerts"] else "-"
            out.append(
                f" {r['seq']:03d} | {src}  | {t_str} | {r['lat']:9.5f} | {r['lon']:9.5f} | "
                f"{r['alt_m']:7.1f} | {r['speed_ms']:6.1f} | {r['packet_bytes']:2d} | {al}"
            )
        if analyzer.alerts:
            out.append("-" * 88)
            out.append(" Son Uyarilar:")
            for a in list(analyzer.alerts)[-4:]:
                out.append(f"   * {a}")
        out.append("=" * 88)
        return out
