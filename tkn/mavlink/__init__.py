"""TKN-Link v1.4 MAVLink katmani.

Hava hatti: muhurlu TKN zarfi -> MAVLink v2 TKN_SECURE (msgid 50010) cercevesi.
MAVLink cerceve butunlugu (CRC-16/MCRF4XX + CRC_EXTRA), SYSID/COMPID ve paket SEQ saglar;
gizlilik, kimlik dogrulama ve replay korumasi icteki ChaCha20-Poly1305 zarfinda kalir.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from tkn.codec import MAX_ENVELOPE_SIZE
from tkn.mavlink.dialect import (
    MAVLINK_MSG_ID_TKN_SECURE,
    MAVLink,
    MAVLink_tkn_secure_message,
)

TKN_SYSID_UAV = 1
TKN_COMPID_TKN = 191        # MAV_COMP_ID_ONBOARD_COMPUTER
MAVLINK_V2_OVERHEAD = 12    # 10 B baslik + 2 B CRC (imzasiz)


class _NullFile:
    def write(self, _data: bytes) -> None:
        pass


class MavlinkFramer:
    """TKN zarfini MAVLink v2 TKN_SECURE cercevesine sarar (seq otomatik artar)."""

    def __init__(self, sysid: int = TKN_SYSID_UAV, compid: int = TKN_COMPID_TKN) -> None:
        self._mav = MAVLink(_NullFile(), srcSystem=sysid, srcComponent=compid)

    @property
    def seq(self) -> int:
        return self._mav.seq

    @staticmethod
    def frame_len(envelope: bytes) -> int:
        """Cerceve uzunlugu (seq tuketmeden). MAVLink v2 sondaki sifirlari kirpar."""
        payload = (bytes([len(envelope)]) + envelope).rstrip(b"\x00")
        return MAVLINK_V2_OVERHEAD + max(1, len(payload))

    def frame(self, envelope: bytes) -> bytes:
        if not (1 <= len(envelope) <= MAX_ENVELOPE_SIZE):
            raise ValueError(f"Zarf uzunlugu gecersiz: {len(envelope)}")
        padded = envelope + b"\x00" * (MAX_ENVELOPE_SIZE - len(envelope))
        msg = MAVLink_tkn_secure_message(env_len=len(envelope), envelope=padded)
        buf = bytes(msg.pack(self._mav))
        self._mav.seq = (self._mav.seq + 1) % 256  # pack() seq'i artirmaz (send() artirir)
        return buf


@dataclass
class MavlinkDeframer:
    """Akistan MAVLink v2 cercevelerini ayiklar; TKN_SECURE icindeki zarflari dondurur.

    rssi_trailer=True iken (Faz 2 E22-900T22S YKI) her gecerli MAVLink cercevesinin
    hemen arkasindaki 1 bayt E22 RSSI degeri (-(256 - b) dBm) olarak tuketilir.
    """

    expected_sysid: int | None = TKN_SYSID_UAV
    rssi_trailer: bool = False
    stats: dict[str, int] = field(default_factory=lambda: {
        "mav_ok": 0, "mav_bad_crc": 0, "mav_foreign": 0, "mav_other_msg": 0,
        "mav_bad_len": 0, "mav_seq_lost": 0,
    })
    _mav: Any = field(init=False)
    _last_seq: int | None = field(init=False, default=None)
    _pending_rssi: dict[str, Any] | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self._mav = MAVLink(_NullFile())
        self._mav.robust_parsing = True

    def _handle_msg(self, m: Any) -> dict[str, Any] | None:
        if m.get_type() == "BAD_DATA":
            self.stats["mav_bad_crc"] += 1
            return None
        if m.get_msgId() != MAVLINK_MSG_ID_TKN_SECURE:
            self.stats["mav_other_msg"] += 1
            return None
        sysid, compid, seq = m.get_srcSystem(), m.get_srcComponent(), m.get_seq()
        if self.expected_sysid is not None and sysid != self.expected_sysid:
            self.stats["mav_foreign"] += 1
            return None
        n = int(m.env_len)
        if not (1 <= n <= MAX_ENVELOPE_SIZE):
            self.stats["mav_bad_len"] += 1
            return None
        if self._last_seq is not None:
            gap = (seq - self._last_seq - 1) % 256
            if gap < 128:  # 128+ -> tekrar/yeniden baslatma, kayip sayilmaz
                self.stats["mav_seq_lost"] += gap
        self._last_seq = seq
        self.stats["mav_ok"] += 1
        return {
            "envelope": bytes(m.envelope[:n]),
            "sysid": sysid,
            "compid": compid,
            "mav_seq": seq,
        }

    def feed(self, chunk: bytes) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if not self.rssi_trailer:
            for m in self._mav.parse_buffer(chunk) or []:
                item = self._handle_msg(m)
                if item is not None:
                    out.append(item)
            return out

        # E22 RSSI trailer modu: gecerli MAVLink cercevesinden sonraki ilk bayt RSSI'dir
        for b in chunk:
            if self._pending_rssi is not None:
                self._pending_rssi["rssi"] = -(256 - b)
                out.append(self._pending_rssi)
                self._pending_rssi = None
                continue
            m = self._mav.parse_char(bytes([b]))
            if m is not None:
                item = self._handle_msg(m)
                if item is not None:
                    self._pending_rssi = item
        return out


__all__ = [
    "MAVLINK_MSG_ID_TKN_SECURE", "MAVLINK_V2_OVERHEAD", "MavlinkDeframer",
    "MavlinkFramer", "TKN_COMPID_TKN", "TKN_SYSID_UAV",
]
