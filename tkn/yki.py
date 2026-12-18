"""Bolum 5.5 & 10: YKI bayt akisi ayristirici, kalici 64'lu tekrar penceresi, old_time ve TUI."""
import json
import logging
import os
import struct
import time
from collections import Counter, deque
from datetime import datetime
from logging.handlers import RotatingFileHandler

from cryptography.exceptions import InvalidTag

from .codec import decode_mavlink_frame
from .config import GuardConfig, LimitsConfig, ReceiverConfig, SchedulerConfig, atomic_write_text
from .crypto import (
    HEADER_LEN,
    MAX_INNER_LEN,
    MIN_INNER_LEN,
    SYNC_BYTE,
    TAG_LEN,
    VER_TYPE_V1_DATA,
    derive_session_key,
    open_envelope,
)

MASK_64 = (1 << 64) - 1
MAX_PARSER_BUF = 512
INTER_BYTE_TIMEOUT_S = 0.200


def make_yki_logger(log_dir: str, l_cfg: LimitsConfig) -> logging.Logger:
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, "yki_events.jsonl")
    logger = logging.getLogger(f"tkn.yki.{id(l_cfg)}.{path}")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.handlers.clear()
    h = RotatingFileHandler(path, maxBytes=l_cfg.log_max_bytes, backupCount=l_cfg.log_backup_count, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(h)
    return logger


class PersistentReplayWindow:
    """Kalici SESSION + 64 girisli kayan tekrar penceresi (Bolum 5.3 & 5.5)."""

    def __init__(self, state_file: str):
        self.state_file = state_file
        self.session: int = 0
        self.max_ctr: int = 0
        self.bitmap: int = 0
        self._load()

    def _load(self) -> None:
        if not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                raw = json.load(f)
            self.session = int(raw.get("session", 0))
            self.max_ctr = int(raw.get("max_ctr", 0))
            self.bitmap = int(raw.get("bitmap", 0)) & MASK_64
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            self.session, self.max_ctr, self.bitmap = 0, 0, 0

    def save(self) -> None:
        payload = json.dumps({"session": self.session, "max_ctr": self.max_ctr, "bitmap": self.bitmap})
        atomic_write_text(self.state_file, payload, mode=0o600)

    def check_session_pre_decrypt(self, session: int) -> bool:
        return session >= self.session

    def accept_and_update(self, session: int, ctr: int) -> tuple[bool, str, int]:
        """AEAD dogrulamasindan SONRA pencereyi kontrol edip kalici gunceller.
        Dondurur: (kabul_edildi, durum_kodu, gap_lost)
        """
        if ctr <= 0:
            return False, "bad_ctr", 0

        if session < self.session:
            return False, "old_session", 0

        if session > self.session:
            self.session = session
            self.max_ctr = ctr
            self.bitmap = 1
            self.save()
            return True, "session_changed", max(0, ctr - 1)

        # Ayni session
        if ctr > self.max_ctr:
            shift = ctr - self.max_ctr
            gap = shift - 1
            self.bitmap = ((self.bitmap << shift) & MASK_64) | 1
            self.max_ctr = ctr
            self.save()
            return True, "ok", gap

        delta = self.max_ctr - ctr
        if delta >= 64:
            return False, "ooo_late", 0
        if (self.bitmap >> delta) & 1:
            return False, "dup", 0

        self.bitmap |= 1 << delta
        self.save()
        return True, "ooo", 0


class YkiReceiver:
    """HUNT -> HDR -> BODY -> VERIFY/RESYNC ayristiricisi + replay + old_time + TUI durumu."""

    def __init__(
        self,
        *,
        psk: bytes,
        r_cfg: ReceiverConfig,
        s_cfg: SchedulerConfig,
        g_cfg: GuardConfig,
        yki_clk_sync_ok: bool = True,
    ):
        self.psk = psk
        self.r_cfg = r_cfg
        self.s_cfg = s_cfg
        self.g_cfg = g_cfg
        self.yki_clk_sync_ok = yki_clk_sync_ok

        self.replay = PersistentReplayWindow(r_cfg.replay_state_file)
        self._ks_cache: dict[int, bytes] = {}
        self._buf = bytearray()
        self._last_byte_mono: float | None = None

        self.stats: Counter = Counter()
        self.seen_det_ids: set[int] = set()
        self.last_state: dict | None = None
        self.last_health: dict | None = None
        self.last_rx_mono: float | None = None
        self.events: deque[dict] = deque(maxlen=10)
        self.alerts: deque[str] = deque(maxlen=8)

    def _get_ks(self, session: int) -> bytes:
        if session not in self._ks_cache:
            self._ks_cache[session] = derive_session_key(self.psk, session)
        return self._ks_cache[session]

    def link_status(self, now_mono: float) -> str:
        if self.last_rx_mono is None:
            return "WAITING"
        age = now_mono - self.last_rx_mono
        t = self.s_cfg.state_interval_s
        if age <= 1.5 * t:
            return "LIVE"
        if age <= 3.0 * t:
            return "DEGRADED"
        return "LOST"

    def feed(
        self,
        chunk: bytes,
        *,
        now_mono: float | None = None,
        now_wall: float | None = None,
    ) -> list[dict]:
        """Ham seri port baytlarini besler; cozulen gecerli olaylari dondurur.
        Hicbir bozuk/saldirgan girdide istisna firlatmaz (R-06).
        """
        t_m = time.monotonic() if now_mono is None else now_mono
        t_w = time.time() if now_wall is None else now_wall

        if self._buf and self._last_byte_mono is not None:
            if t_m - self._last_byte_mono > INTER_BYTE_TIMEOUT_S:
                self.stats["sync_discard"] += len(self._buf)
                self._buf.clear()

        if chunk:
            self._buf.extend(chunk)
            self._last_byte_mono = t_m

        if len(self._buf) > MAX_PARSER_BUF:
            overflow = len(self._buf) - MAX_PARSER_BUF
            del self._buf[:overflow]
            self.stats["sync_discard"] += overflow

        accepted: list[dict] = []
        while self._buf:
            # 1. HUNT: 0xA5 ara
            if self._buf[0] != SYNC_BYTE:
                idx = self._buf.find(bytes([SYNC_BYTE]))
                if idx == -1:
                    self.stats["sync_discard"] += len(self._buf)
                    self._buf.clear()
                    break
                self.stats["sync_discard"] += idx
                del self._buf[:idx]

            # 2. HDR: en az 9 bayt bekle
            if len(self._buf) < HEADER_LEN:
                break

            _sync, inner_len, ver_type, session, ctr = struct.unpack(">BBBHI", self._buf[:HEADER_LEN])
            if ver_type != VER_TYPE_V1_DATA or not (MIN_INNER_LEN <= inner_len <= MAX_INNER_LEN):
                # RESYNC: basarisiz 0xA5 konumundan 1 bayt sonrasina don
                self.stats["len_invalid"] += 1
                self.stats["resync"] += 1
                del self._buf[0:1]
                continue

            total_len = HEADER_LEN + inner_len + TAG_LEN
            # 3. BODY: tum zarfi bekle
            if len(self._buf) < total_len:
                break

            envelope = bytes(self._buf[:total_len])

            # 4. VERIFY: pre-decrypt SESSION kontrolu
            if not self.replay.check_session_pre_decrypt(session):
                self.stats["old_session"] += 1
                self.stats["resync"] += 1
                del self._buf[0:1]
                continue

            # AEAD cozme (once dogrula, sonra pencereyi guncelle)
            try:
                ks = self._get_ks(session)
                _sess, _ctr, inner_frame = open_envelope(self.psk, envelope, session_key=ks)
            except InvalidTag:
                self.stats["tag_fail"] += 1
                self.stats["resync"] += 1
                del self._buf[0:1]
                continue
            except Exception:
                self.stats["len_invalid"] += 1
                self.stats["resync"] += 1
                del self._buf[0:1]
                continue

            # Zarf butunlugu gecti; simdi replay penceresi
            ok_rep, rep_status, gap = self.replay.accept_and_update(session, ctr)
            if gap > 0:
                self.stats["gap_lost"] += gap
                self.alerts.append(f"KAYIP: {gap} zarf atlandi (ctr={ctr})")

            if not ok_rep:
                self.stats[rep_status] += 1
                del self._buf[:total_len]
                continue

            if rep_status == "ooo":
                self.stats["ooo"] += 1
                if self.stats["gap_lost"] > 0:
                    self.stats["gap_lost"] -= 1
            elif rep_status == "session_changed":
                self.stats["session_changed"] += 1

            # MAVLink v2 cozumle
            try:
                msg = decode_mavlink_frame(inner_frame)
            except ValueError:
                self.stats["mav_bad"] += 1
                del self._buf[:total_len]
                continue

            # Veri dogrulama & old_time (Bolum 5.3 & 10)
            evt = self._process_decoded(msg, session, ctr, len(envelope), t_m, t_w)
            del self._buf[:total_len]
            if evt is not None:
                accepted.append(evt)

        return accepted

    def _process_decoded(
        self,
        msg: dict,
        session: int,
        ctr: int,
        env_bytes: int,
        now_mono: float,
        now_wall: float,
    ) -> dict | None:
        mtype = msg["msg_type"]
        if mtype == "TKN_STATE":
            clk_ok = self.yki_clk_sync_ok and msg.get("clk_sync_ok", False)
            if clk_ok and (now_wall - msg["t_sample"] > self.r_cfg.replay_time_guard_s):
                self.stats["old_time"] += 1
                self.alerts.append(f"old_time: ctr={ctr} (yas={now_wall - msg['t_sample']:.0f}s)")
                return None

            warns: list[str] = []
            if msg.get("test_mode"):
                warns.append("TEST_MODU")
            if not (-90.0 <= msg["lat"] <= 90.0 and -180.0 <= msg["lon"] <= 180.0 and -50.0 <= msg["alt_rel_m"] <= self.g_cfg.max_alt_invalid_m):
                self.stats["range_invalid"] += 1
                warns.append("ARALIK_DISI")
            elif msg["alt_rel_m"] > self.g_cfg.max_alt_warn_m:
                warns.append("AGL>120M")

            if msg["source"] == "yedek_veri":
                warns.append("YEDEK_VERI")
            if msg.get("validity") == 1 or (clk_ok and (now_wall - msg["t_sample"] > 20.0)):
                self.stats["stale"] += 1
                warns.append("GECIKMELI/BAYAT")

            det = msg.get("detection")
            det_dup = False
            if det is not None:
                did = det["det_id"]
                if did in self.seen_det_ids:
                    det_dup = True
                    self.stats["det_repeat_rx"] += 1
                else:
                    self.seen_det_ids.add(did)
                    self.stats["det_unique_rx"] += 1
                warns.append(f"HEDEF#{did}{'(tekrar)' if det_dup else ''}")

            if self.last_state is None or msg["t_sample"] > self.last_state["t_sample"]:
                self.last_state = msg

            priority = self._alert_priority(msg, warns)
            evt = {
                "msg_type": mtype,
                "session": session,
                "ctr": ctr,
                "bytes": env_bytes,
                "priority": priority,
                "warns": warns,
                "det_dup": det_dup,
                **msg,
            }
            self.stats["rx_ok"] += 1
            self.last_rx_mono = now_mono
            self.events.append(evt)
            if warns:
                self.alerts.append(f"ctr={ctr}: {priority} ({', '.join(warns)})")
            return evt

        if mtype == "TKN_HEALTH":
            self.last_health = msg
            self.stats["rx_ok"] += 1
            self.last_rx_mono = now_mono
            evt = {
                "msg_type": mtype,
                "session": session,
                "ctr": ctr,
                "bytes": env_bytes,
                "priority": "NORMAL",
                "warns": [],
                **msg,
            }
            self.events.append(evt)
            return evt

        self.stats["schema_mismatch"] += 1
        return None

    @staticmethod
    def _alert_priority(msg: dict, warns: list[str]) -> str:
        # Uyari onceligi: TEST MODU > ARALIK DISI > CANLI DEGIL / YEDEK VERI > GECIKMELI / BAYAT > NORMAL
        if msg.get("test_mode"):
            return "TEST MODU"
        if "ARALIK_DISI" in warns:
            return "ARALIK DISI"
        if msg.get("source") == "yedek_veri":
            return "YEDEK VERI"
        if "GECIKMELI/BAYAT" in warns:
            return "GECIKMELI / BAYAT"
        return "NORMAL"


class YkiDashboard:
    """Ekran kaydina uygun yuksek kontrastli, salt okunur YKI TUI (Bolum 10)."""

    def __init__(self, rx_dev: str, interactive: bool = True):
        self.rx_dev = rx_dev
        self.interactive = interactive

    def render(self, yki: YkiReceiver, now_mono: float, proc_health: dict | None = None) -> None:
        if not self.interactive:
            return
        lines = self.build_lines(yki, now_mono, proc_health or {})
        print("\033[2J\033[H" + "\n".join(lines), flush=True)

    @staticmethod
    def print_plain_event(evt: dict) -> None:
        if evt["msg_type"] == "TKN_HEALTH":
            print(
                f"[YKI] HEALTH sess={evt['session']} ctr={evt['ctr']} bytes={evt['bytes']}B "
                f"tx={evt['tx_count']} airtime={evt['airtime_ms_1h']}ms "
                f"cpu={evt['cpu_temp_c']}C/{evt['cpu_load']}% ram={evt['ram_pct']}% q={evt['queue_len']}",
                flush=True,
            )
            return
        det = evt.get("detection")
        det_str = (
            f"det#{det['det_id']}({det['det_lat']:.5f},{det['det_lon']:.5f},conf={det['det_conf']}%)"
            if det
            else "-"
        )
        t_str = datetime.fromtimestamp(evt["t_sample"]).strftime("%H:%M:%S")
        print(
            f"[YKI] STATE  sess={evt['session']} ctr={evt['ctr']} bytes={evt['bytes']}B "
            f"src={evt['source']} t={t_str} uav=({evt['lat']:.5f},{evt['lon']:.5f}) "
            f"alt={evt['alt_rel_m']:.1f}m gs={evt['gs_ms']:.1f}m/s hedef={det_str} "
            f"[{evt['priority']}] {evt['warns']}",
            flush=True,
        )

    def build_lines(self, yki: YkiReceiver, now_mono: float, proc_health: dict) -> list[str]:
        st = yki.stats
        status = yki.link_status(now_mono)
        ls = yki.last_state
        lh = yki.last_health
        out = [
            "=" * 92,
            f" TKN-LINK v1.2 YKI (SALT OKUNUR) | Hat: {status:<8} | Port: {self.rx_dev} | Oturum: {yki.replay.session}",
            "=" * 92,
            f" Sayaclar -> rx_ok:{st['rx_ok']}  gap_lost:{st['gap_lost']}  dup:{st['dup']}  ooo:{st['ooo']}  "
            f"tag_fail:{st['tag_fail']}  old_time:{st['old_time']}  old_sess:{st['old_session']}  resync:{st['resync']}",
            f" Tespit   -> tekil:{st['det_unique_rx']}  tekrar:{st['det_repeat_rx']}  "
            f"stale:{st['stale']}  range_inv:{st['range_invalid']}  mav_bad:{st['mav_bad']}",
        ]
        if ls:
            out.append(
                f" Son Durum -> src={ls['source']} lat={ls['lat']:.5f} lon={ls['lon']:.5f} "
                f"alt={ls['alt_rel_m']:.1f}m gs={ls['gs_ms']:.1f}m/s roll={ls['roll_deg']:.1f}"
            )
        if lh:
            out.append(
                f" Son Saglik-> tx={lh['tx_count']} airtime_1h={lh['airtime_ms_1h']}ms "
                f"cpu={lh['cpu_temp_c']}C/{lh['cpu_load']}% ram={lh['ram_pct']}% err={lh['err_flags']:#x}"
            )
        if proc_health:
            total_rss = sum(h.get("rss_mb", 0.0) for h in proc_health.values())
            parts = " | ".join(f"{r}:{h.get('rss_mb', 0.0):.1f}MB" for r, h in sorted(proc_health.items()))
            out.append(f" Surec RSS -> {parts} (Toplam: {total_rss:.1f} MB)")
        out.append("-" * 108)
        out.append(" SESS/CTR | TIP    | BAYT | KAYNAK       | ZAMAN    | UCAK KONUM / IRTIFA     | HEDEF KONUMU")
        for e in yki.events:
            if e["msg_type"] == "TKN_HEALTH":
                out.append(
                    f" {e['session']:02d}/{e['ctr']:04d}  | HEALTH | {e['bytes']:3d}B | pi5          | "
                    f"up={e['uptime_s']:<4d}s | tx={e['tx_count']} air={e['airtime_ms_1h']}ms err={e['err_flags']:#x}"
                )
            else:
                t_str = datetime.fromtimestamp(e["t_sample"]).strftime("%H:%M:%S")
                det = e.get("detection")
                d_str = f"#{det['det_id']} {det['det_lat']:.5f},{det['det_lon']:.5f}" if det else "-"
                out.append(
                    f" {e['session']:02d}/{e['ctr']:04d}  | STATE  | {e['bytes']:3d}B | {e['source']:<12} | "
                    f"{t_str} | {e['lat']:.5f},{e['lon']:.5f} {e['alt_rel_m']:5.1f}m | {d_str}"
                )
        if yki.alerts:
            out.append("-" * 92)
            for a in list(yki.alerts)[-4:]:
                out.append(f"  ! {a}")
        out.append("=" * 92)
        return out
