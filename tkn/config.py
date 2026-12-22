"""TKN-Link v1.4 (MAVLink + ZeroMQ hibrit) TOML yapilandirmasi, atomik dosya yazimi ve oturum sayaci."""
from __future__ import annotations

import os
import tempfile
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


def atomic_write_bytes(path: str | Path, data: bytes, mode: int = 0o600) -> None:
    p = Path(path).resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=f".{p.name}_")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, p)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def atomic_write_text(path: str | Path, text: str, mode: int = 0o600) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def next_session(session_file: str | Path) -> int:
    """Oturum sayacini 1 artirir ve atomik (fsync + os.replace) kaydeder."""
    p = Path(session_file).resolve()
    cur = 0
    if p.exists():
        try:
            cur = int(p.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            cur = 0
    nxt = min(65535, max(1, cur + 1))
    atomic_write_text(p, f"{nxt}\n", mode=0o600)
    return nxt


def ensure_psk(psk_file: str | Path) -> bytes:
    """32 baytlik PSK dosyasini okur; yoksa 0600 izniyle uretir (loga yazmaz)."""
    p = Path(psk_file).resolve()
    if p.exists():
        key = p.read_bytes()
        if len(key) == 32:
            return key
    key = os.urandom(32)
    atomic_write_bytes(p, key, mode=0o600)
    return key


@dataclass(frozen=True)
class ProtocolConfig:
    wire_version: int = 2


@dataclass(frozen=True)
class RadioConfig:
    uart_dev: str = "/tmp/tkn_tx"
    baudrate: int = 115200
    air_rate_bps: int = 2400
    tx_power_dbm: int = 10          # Yasal 25 mW e.r.p.: <=13 dBm (>3 dBi antende 10 dBm)
    fixed_mode_prefix: bool = False
    target_prefix_hex: str = "000212"

    @property
    def target_prefix_bytes(self) -> bytes:
        return bytes.fromhex(self.target_prefix_hex)


@dataclass(frozen=True)
class BusConfig:
    socket_dir: str = "/home/zeynep/tkn_sim_state/run"

    @property
    def xsub_endpoint(self) -> str:
        return f"ipc://{self.socket_dir}/xsub"

    @property
    def xpub_endpoint(self) -> str:
        return f"ipc://{self.socket_dir}/xpub"

    @property
    def ctl_endpoint(self) -> str:
        return f"ipc://{self.socket_dir}/ctl"


@dataclass(frozen=True)
class LinkConfig:
    psk_file: str = "/home/zeynep/tkn_sim_state/psk"
    session_file: str = "/home/zeynep/tkn_sim_state/session"


@dataclass(frozen=True)
class SchedulerConfig:
    tx_profile: str = "field"
    state_interval_s: float = 60.0
    health_every_n: int = 20
    min_gap_s: float = 5.0
    p0_reserve_frac: float = 0.25
    det_repeat_offsets_s: tuple[float, float] = (10.0, 25.0)
    ledger_file: str = "/home/zeynep/tkn_sim_state/ledger.json"
    tx_log_file: str = "/home/zeynep/tkn_sim_state/logs/tx_events.jsonl"


@dataclass(frozen=True)
class ReceiverConfig:
    uart_dev: str = "/tmp/tkn_rx"
    rssi_trailer: bool = False
    replay_state_file: str = "/home/zeynep/tkn_sim_state/replay.json"
    replay_time_guard_s: float = 120.0
    stale_limit_s: float = 10.0
    log_file: str = "/home/zeynep/tkn_sim_state/logs/yki_events.jsonl"


@dataclass(frozen=True)
class MavlinkConfig:
    air_framing: str = "mavlink"   # "mavlink" (TKN_SECURE, v1.4) | "raw" (v1.3 ciplak zarf)
    sysid: int = 1
    compid: int = 191
    yki_expected_sysid: int = 1


@dataclass(frozen=True)
class PixhawkConfig:
    state_source: str = "pixhawk"  # "pixhawk" (MAVLink) | "gemini" (sentetik)
    url: str = "sim"              # "sim" | mavutil baglanti dizesi ("/dev/ttyAMA1", "udpin:0.0.0.0:14550")
    baud: int = 921600


@dataclass(frozen=True)
class TknConfig:
    protocol: ProtocolConfig = field(default_factory=ProtocolConfig)
    radio: RadioConfig = field(default_factory=RadioConfig)
    bus: BusConfig = field(default_factory=BusConfig)
    link: LinkConfig = field(default_factory=LinkConfig)
    scheduler: SchedulerConfig = field(default_factory=SchedulerConfig)
    receiver: ReceiverConfig = field(default_factory=ReceiverConfig)
    mavlink: MavlinkConfig = field(default_factory=MavlinkConfig)
    pixhawk: PixhawkConfig = field(default_factory=PixhawkConfig)


def _exp(p: str) -> str:
    return str(Path(p).expanduser())


def load_config(path: str | Path = "config.toml") -> TknConfig:
    p = Path(path).expanduser()
    if not p.exists():
        return TknConfig()
    with p.open("rb") as f:
        raw = tomllib.load(f)

    bus_raw = dict(raw.get("bus", {}))
    if "socket_dir" in bus_raw:
        bus_raw["socket_dir"] = _exp(bus_raw["socket_dir"])

    link_raw = dict(raw.get("link", {}))
    for k in ("psk_file", "session_file"):
        if k in link_raw:
            link_raw[k] = _exp(link_raw[k])

    sched_raw = dict(raw.get("scheduler", {}))
    if "det_repeat_offsets_s" in sched_raw:
        offsets = tuple(float(x) for x in sched_raw["det_repeat_offsets_s"])
        sched_raw["det_repeat_offsets_s"] = (offsets[0], offsets[1]) if len(offsets) >= 2 else (10.0, 25.0)
    for k in ("ledger_file", "tx_log_file"):
        if k in sched_raw:
            sched_raw[k] = _exp(sched_raw[k])

    rx_raw = dict(raw.get("receiver", {}))
    for k in ("replay_state_file", "log_file"):
        if k in rx_raw:
            rx_raw[k] = _exp(rx_raw[k])

    return TknConfig(
        protocol=ProtocolConfig(**raw.get("protocol", {})),
        radio=RadioConfig(**raw.get("radio", {})),
        bus=BusConfig(**bus_raw),
        link=LinkConfig(**link_raw),
        scheduler=SchedulerConfig(**sched_raw),
        receiver=ReceiverConfig(**rx_raw),
        mavlink=MavlinkConfig(**raw.get("mavlink", {})),
        pixhawk=PixhawkConfig(**raw.get("pixhawk", {})),
    )
