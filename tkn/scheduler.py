"""Bolum 8: Gonderim zamanlayicisi, tespit kuyrugu, TX kapisi ve P0 butce rezervi."""
from collections import Counter, deque
from dataclasses import dataclass

from .codec import encode_tkn_health, encode_tkn_state
from .config import RadioConfig, SchedulerConfig
from .crypto import derive_session_key, seal_envelope
from .ledger import PersistentLedger


def airtime_s(n_bytes: int, s_cfg: SchedulerConfig, r_cfg: RadioConfig) -> float:
    """v1.2 modeli: airtime_fixed_s + (n_bytes * 8 / air_rate_bps) * airtime_k."""
    return s_cfg.airtime_fixed_s + (n_bytes * 8.0 / r_cfg.air_rate_bps) * s_cfg.airtime_k


@dataclass
class DetectionEntry:
    det_id: int
    det_lat: float
    det_lon: float
    det_class: str | int
    det_conf: int
    t_detect: float
    t_detect_mono: float
    sent: int = 0
    t_first_tx_mono: float | None = None


class DetectionQueue:
    """Tespit basina kuyruk; coklu tespitlerin birbirini ezmesini onler."""

    def __init__(
        self,
        *,
        max_len: int = 8,
        ttl_s: float = 240.0,
        repeat: int = 3,
        offsets_s: tuple[float, ...] = (10.0, 25.0),
    ):
        self.max_len = max_len
        self.ttl_s = ttl_s
        self.repeat = repeat
        self.offsets_s = offsets_s
        self._items: deque[DetectionEntry] = deque()
        self.overflow_count = 0
        self.ttl_dropped = 0

    def __len__(self) -> int:
        return len(self._items)

    def push(self, det_data: dict, now_mono: float) -> None:
        det_id = int(det_data["det_id"])
        for existing in self._items:
            if existing.det_id == det_id:
                return
        if len(self._items) >= self.max_len:
            # Once gonderimi tamamlanmis varsa onu, yoksa en eskiyi at
            done_idx = next((i for i, e in enumerate(self._items) if e.sent >= self.repeat), None)
            if done_idx is not None:
                del self._items[done_idx]
            else:
                self._items.popleft()
            self.overflow_count += 1

        self._items.append(
            DetectionEntry(
                det_id=det_id,
                det_lat=float(det_data["det_lat"]),
                det_lon=float(det_data["det_lon"]),
                det_class=det_data.get("det_class", "hedef-A"),
                det_conf=int(det_data.get("det_conf", 85)),
                t_detect=float(det_data["t_detect"]),
                t_detect_mono=now_mono,
            )
        )

    def cleanup_ttl(self, now_mono: float) -> int:
        before = len(self._items)
        self._items = deque(e for e in self._items if now_mono - e.t_detect_mono <= self.ttl_s)
        dropped = before - len(self._items)
        self.ttl_dropped += dropped
        return dropped

    def due_entry(self, now_mono: float) -> DetectionEntry | None:
        for e in self._items:
            if e.sent == 0:
                return e
            if e.sent < self.repeat and e.t_first_tx_mono is not None:
                offset_idx = e.sent - 1
                if offset_idx < len(self.offsets_s):
                    if now_mono >= e.t_first_tx_mono + self.offsets_s[offset_idx]:
                        return e
        return None

    def mark_sent(self, entry: DetectionEntry, now_mono: float) -> None:
        if entry.t_first_tx_mono is None:
            entry.t_first_tx_mono = now_mono
        entry.sent += 1
        if entry.sent >= self.repeat:
            try:
                self._items.remove(entry)
            except ValueError:
                pass


class TxGate:
    """Alan profilinde (field) DISARMED acilir; 3 ardisik UART hatasinda LOCKED olur."""

    def __init__(self, tx_profile: str = "field"):
        self.tx_profile = tx_profile
        self.state = "ARMED" if tx_profile == "test" else "DISARMED"
        self.consec_errors = 0

    def arm(self) -> str:
        self.consec_errors = 0
        self.state = "ARMED"
        return self.state

    def disarm(self) -> str:
        self.state = "DISARMED"
        return self.state

    def record_error(self) -> str:
        self.consec_errors += 1
        if self.consec_errors >= 3:
            self.state = "LOCKED"
        return self.state

    def record_ok(self) -> None:
        self.consec_errors = 0


# err_flags bit eslemleri (Spesifikasyon 11.1):
# bit 0 (0x01): ledger_limited
# bit 1 (0x02): gemini_api_error
# bit 2 (0x04): backup_active (Gemini hatasinda bit1|bit2 = 0x06; kasitli --backup-only modda 0x04)
# bit 3 (0x08): det_overflow
# bit 4 (0x10): uart_locked
ERR_LEDGER_LIMITED = 1 << 0
ERR_GEMINI_API = 1 << 1
ERR_BACKUP_ACTIVE = 1 << 2
ERR_DET_OVERFLOW = 1 << 3
ERR_UART_LOCKED = 1 << 4


@dataclass
class ScheduledEnvelope:
    tx_class: str       # "P0" | "P1" | "P2"
    msg_type: str       # "TKN_STATE" | "TKN_HEALTH"
    session: int
    ctr: int
    envelope: bytes
    cost_s: float
    det_entry: DetectionEntry | None = None


class TknScheduler:
    """P0/P1/P2 oncelikli, P0 rezervli ve kalici defterli TKN-Link v1.2 zamanlayicisi."""

    def __init__(
        self,
        *,
        s_cfg: SchedulerConfig,
        r_cfg: RadioConfig,
        psk: bytes,
        session: int,
        ledger: PersistentLedger,
        gate: TxGate,
        start_mono: float,
    ):
        self.s_cfg = s_cfg
        self.r_cfg = r_cfg
        self.psk = psk
        self.session = session
        self.ks = derive_session_key(psk, session)
        self.ledger = ledger
        self.gate = gate
        self.ctr = 1
        self.stats: Counter = Counter()

        self.det_queue = DetectionQueue(
            max_len=s_cfg.det_queue_max,
            ttl_s=s_cfg.det_ttl_s,
            repeat=s_cfg.det_repeat,
            offsets_s=s_cfg.det_repeat_offsets_s,
        )
        self.last_tx_mono: float | None = None
        self.next_state_due_mono: float = start_mono
        self.state_tx_since_health: int = 0
        self.first_health_sent: bool = False
        self.last_health_err_flags: int = 0
        self.err_flags: int = 0

    def push_detection(self, det_data: dict, now_mono: float) -> None:
        self.det_queue.push(det_data, now_mono)
        if self.det_queue.overflow_count > 0:
            self.err_flags |= ERR_DET_OVERFLOW

    def plan_next(
        self,
        now_mono: float,
        latest_state: dict | None,
        health_info: dict,
        *,
        latest_state_mono: float | None = None,
        stale_after_s: float = 10.0,
    ) -> ScheduledEnvelope | None:
        """Yayin vadesi ve butce uygunsa gonderilecek zarfi olusturur (commit etmez)."""
        if self.gate.state != "ARMED":
            return None
        if self.last_tx_mono is not None and now_mono - self.last_tx_mono < self.s_cfg.min_gap_s:
            return None

        self.det_queue.cleanup_ttl(now_mono)
        if latest_state is None:
            return None

        if latest_state.get("src") == "yedek_veri":
            self.err_flags |= ERR_BACKUP_ACTIVE
        else:
            self.err_flags &= ~ERR_BACKUP_ACTIVE

        if health_info.get("gemini_error"):
            self.err_flags |= ERR_GEMINI_API
        else:
            self.err_flags &= ~ERR_GEMINI_API

        if self.gate.state == "LOCKED":
            self.err_flags |= ERR_UART_LOCKED
        else:
            self.err_flags &= ~ERR_UART_LOCKED

        det_entry = self.det_queue.due_entry(now_mono)
        p1_due = now_mono >= self.next_state_due_mono
        p2_due = (
            not self.first_health_sent
            or self.state_tx_since_health >= self.s_cfg.health_every_n
            or self.err_flags != self.last_health_err_flags
        )

        # Ilk yayinda TKN_HEALTH tercih edilir (ancak P0 tespit varsa P0 one gecer)
        if det_entry is not None:
            tx_class = "P0"
            msg_type = "TKN_STATE"
        elif not self.first_health_sent:
            tx_class = "P2"
            msg_type = "TKN_HEALTH"
        elif p1_due:
            tx_class = "P1"
            msg_type = "TKN_STATE"
        elif p2_due:
            tx_class = "P2"
            msg_type = "TKN_HEALTH"
        else:
            return None

        if msg_type == "TKN_STATE":
            state_to_encode = dict(latest_state)
            if latest_state_mono is not None and (now_mono - latest_state_mono) > stale_after_s:
                state_to_encode["validity"] = 1
            det_payload = (
                {
                    "det_lat": det_entry.det_lat,
                    "det_lon": det_entry.det_lon,
                    "det_class": det_entry.det_class,
                    "det_conf": det_entry.det_conf,
                    "det_id": det_entry.det_id,
                    "t_detect": det_entry.t_detect,
                }
                if det_entry is not None
                else None
            )
            inner = encode_tkn_state(state_to_encode, det_payload, self.ctr & 0xFF)
        else:
            h = dict(health_info)
            h["tx_count"] = self.ctr - 1
            h["airtime_ms_1h"] = int(round(self.ledger.used_s(now_mono) * 1000.0))
            h["err_flags"] = self.err_flags
            h["queue_len"] = len(self.det_queue)
            inner = encode_tkn_health(h, self.ctr & 0xFF)

        env = seal_envelope(self.psk, self.session, self.ctr, inner, session_key=self.ks)
        cost = airtime_s(len(env), self.s_cfg, self.r_cfg)

        is_p0 = tx_class == "P0"
        if not self.ledger.allowed(cost, is_p0=is_p0, now_mono=now_mono):
            self.err_flags |= ERR_LEDGER_LIMITED
            self.stats[f"ledger_blocked:{tx_class}"] += 1
            return None

        self.err_flags &= ~ERR_LEDGER_LIMITED
        return ScheduledEnvelope(
            tx_class=tx_class,
            msg_type=msg_type,
            session=self.session,
            ctr=self.ctr,
            envelope=env,
            cost_s=cost,
            det_entry=det_entry,
        )

    def commit_sent(self, item: ScheduledEnvelope, now_mono: float, now_wall: float) -> None:
        self.ledger.record(item.cost_s, now_mono=now_mono, now_wall=now_wall, persist=True)
        self.last_tx_mono = now_mono
        self.ctr += 1
        self.stats[f"tx:{item.tx_class}"] += 1
        self.stats[f"tx_msg:{item.msg_type}"] += 1

        if item.tx_class == "P0" and item.det_entry is not None:
            self.det_queue.mark_sent(item.det_entry, now_mono)
            self.next_state_due_mono = now_mono + self.s_cfg.state_interval_s
            self.state_tx_since_health += 1
        elif item.tx_class == "P1":
            self.next_state_due_mono = now_mono + self.s_cfg.state_interval_s
            self.state_tx_since_health += 1
        elif item.tx_class == "P2":
            self.first_health_sent = True
            self.state_tx_since_health = 0
            self.last_health_err_flags = self.err_flags
