"""TKN-Link v1.2 TOML yapilandirmasi ve atomik dosya yazimi."""
import os
import tomllib
from dataclasses import dataclass, field


def atomic_write_bytes(path: str, data: bytes, mode: int | None = None) -> None:
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode if mode is not None else 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def atomic_write_text(path: str, text: str, mode: int | None = None) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


@dataclass(frozen=True)
class RadioConfig:
    freq_mhz: float = 868.125
    air_rate_bps: int = 2400
    tx_power_dbm: int = 10
    lbt_enabled: bool = True
    uart_dev: str = "/tmp/tkn_tx"
    rx_dev: str = "/tmp/tkn_rx"
    uart_baud: int = 115200
    fixed_mode_prefix: bool = False
    target_addr: int = 0x0002
    target_ch: int = 18
    rssi_trailer: bool = False


@dataclass(frozen=True)
class LinkConfig:
    protocol_ver: int = 1
    psk_file: str = "./sim_state/psk"
    session_file: str = "./sim_state/session"
    tag_len: int = 16


@dataclass(frozen=True)
class SchedulerConfig:
    tx_profile: str = "test"
    state_interval_s: float = 60.0
    min_gap_s: float = 5.0
    duty_cap: float = 0.01
    ledger_window_s: float = 3600.0
    ledger_file: str = "./sim_state/ledger"
    airtime_fixed_s: float = 0.15
    airtime_k: float = 1.25
    p0_reserve_frac: float = 0.25
    health_every_n: int = 20
    det_repeat: int = 3
    det_repeat_offsets_s: tuple[float, ...] = (10.0, 25.0)
    det_queue_max: int = 8
    det_ttl_s: float = 240.0


@dataclass(frozen=True)
class ReceiverConfig:
    replay_state_file: str = "./sim_state/replay.json"
    replay_time_guard_s: float = 120.0


@dataclass(frozen=True)
class GuardConfig:
    stale_after_s: float = 10.0
    max_alt_warn_m: float = 120.0
    max_alt_invalid_m: float = 150.0
    test_injection: bool = False


@dataclass(frozen=True)
class LimitsConfig:
    queue_max: int = 100
    bus_xsub: str = "ipc:///tmp/tkn/xsub"
    bus_xpub: str = "ipc:///tmp/tkn/xpub"
    ctl_endpoint: str = "ipc:///tmp/tkn/ctl"
    log_dir: str = "./sim_state/logs"
    log_max_bytes: int = 2_097_152
    log_backup_count: int = 3


@dataclass(frozen=True)
class TknConfig:
    radio: RadioConfig = field(default_factory=RadioConfig)
    link: LinkConfig = field(default_factory=LinkConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    receiver: ReceiverConfig = field(default_factory=ReceiverConfig)
    guard: GuardConfig = field(default_factory=GuardConfig)
    limits: LimitsConfig = field(default_factory=LimitsConfig)


def load_config(path: str = "config.toml") -> TknConfig:
    if not os.path.exists(path):
        return TknConfig()
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    sched_raw = dict(raw.get("scheduler", {}))
    if "det_repeat_offsets_s" in sched_raw:
        sched_raw["det_repeat_offsets_s"] = tuple(float(x) for x in sched_raw["det_repeat_offsets_s"])
    return TknConfig(
        radio=RadioConfig(**raw.get("radio", {})),
        link=LinkConfig(**raw.get("link", {})),
        scheduler=SchedulerConfig(**sched_raw),
        receiver=ReceiverConfig(**raw.get("receiver", {})),
        guard=GuardConfig(**raw.get("guard", {})),
        limits=LimitsConfig(**raw.get("limits", {})),
    )
