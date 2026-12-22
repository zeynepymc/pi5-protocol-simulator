"""TKN-Link v1.4 iletim katmani: seri UART (/dev/tty*) veya ayni ag uzerinden UDP (udp://ip:port).

E22 LoRa donanimi takilmadan once Raspberry Pi 5 -> PC YKI arasinda ayni Wi-Fi/Ethernet
agi uzerinden birebir ayni MAVLink v2 TKN_SECURE + ChaCha20-Poly1305 cercevelerini tasir.
"""
from __future__ import annotations

import socket
from typing import Any
from urllib.parse import urlparse

import serial


class UdpTxLink:
    """SerialPort protokolu ile uyumlu tek yonlu UDP verici."""

    def __init__(self, host: str, port: int) -> None:
        self._addr = (host, port)
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    def write(self, data: bytes) -> int:
        return self._sock.sendto(data, self._addr)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self._sock.close()


class UdpRxLink:
    """serial.Serial.read() ile uyumlu tek yonlu UDP alici (context manager destekli)."""

    def __init__(self, host: str, port: int, timeout: float = 0.1) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind((host, port))
        self._sock.settimeout(timeout)

    def __enter__(self) -> UdpRxLink:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def read(self, size: int = 256) -> bytes:
        try:
            data, _ = self._sock.recvfrom(max(512, size))
            return data
        except TimeoutError:
            return b""

    def close(self) -> None:
        self._sock.close()


def _parse_udp(uri: str) -> tuple[str, int]:
    u = urlparse(uri)
    if not u.hostname or not u.port:
        raise ValueError(f"Gecersiz UDP adresi (beklenen udp://ip:port): {uri}")
    return u.hostname, int(u.port)


def open_tx_link(dev: str, baudrate: int = 115200) -> Any:
    if dev.startswith("udp://"):
        host, port = _parse_udp(dev)
        return UdpTxLink(host, port)
    return serial.Serial(dev, baudrate, timeout=0.1, write_timeout=1.0)


def open_rx_link(dev: str, baudrate: int = 115200, timeout: float = 0.1) -> Any:
    if dev.startswith("udp://"):
        host, port = _parse_udp(dev)
        return UdpRxLink(host, port, timeout=timeout)
    return serial.Serial(dev, baudrate, timeout=timeout)
