"""TKN-Link v1.2 Katman 1: Guvenli Zarf (ChaCha20-Poly1305 + HKDF-SHA256) ve sabit mod on eki."""
import struct

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SYNC_BYTE = 0xA5
PROTO_VER = 1
PKT_TYPE_DATA = 1
VER_TYPE_V1_DATA = (PROTO_VER << 4) | PKT_TYPE_DATA  # 0x11
HEADER_LEN = 9
TAG_LEN = 16
MIN_INNER_LEN = 13
MAX_INNER_LEN = 103
MAX_ENVELOPE_BYTES = 128
DIR_UAV_TO_YKİ = 0x01
DIR_YKI_TO_UAV = 0x02

_HKDF_INFO = b"TKN-Link v1 key"


class EnvelopeError(ValueError):
    """Zarf bicim veya sinir hatasi."""


class EnvelopeLengthError(EnvelopeError):
    """Gecersiz LEN alani (13..103 disinda)."""


class EnvelopeVersionError(EnvelopeError):
    """Desteklenmeyen VER_TYPE."""


def derive_session_key(psk: bytes, session: int) -> bytes:
    if len(psk) != 32:
        raise ValueError("PSK tam 32 bayt olmalidir")
    if not (0 <= session <= 0xFFFF):
        raise ValueError("SESSION 0..65535 araliginda olmalidir")
    salt = struct.pack(">H", session)
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=_HKDF_INFO,
    ).derive(psk)


def make_nonce(direction: int, session: int, ctr: int) -> bytes:
    return struct.pack(">BHI5s", direction, session, ctr, b"\x00" * 5)


def build_header(inner_len: int, session: int, ctr: int, ver_type: int = VER_TYPE_V1_DATA) -> bytes:
    if not (MIN_INNER_LEN <= inner_len <= MAX_INNER_LEN):
        raise EnvelopeLengthError(f"LEN aralik disi: {inner_len} (beklenen {MIN_INNER_LEN}..{MAX_INNER_LEN})")
    return struct.pack(">BBBHI", SYNC_BYTE, inner_len, ver_type, session, ctr)


def seal_envelope(
    psk: bytes,
    session: int,
    ctr: int,
    inner_frame: bytes,
    *,
    direction: int = DIR_UAV_TO_YKİ,
    session_key: bytes | None = None,
) -> bytes:
    """MAVLink v2 cercevesini 9 B baslik + CIPHERTEXT + 16 B tag olarak zarflar."""
    hdr = build_header(len(inner_frame), session, ctr)
    ks = session_key if session_key is not None else derive_session_key(psk, session)
    nonce = make_nonce(direction, session, ctr)
    ct_and_tag = ChaCha20Poly1305(ks).encrypt(nonce, inner_frame, hdr)
    env = hdr + ct_and_tag
    if len(env) > MAX_ENVELOPE_BYTES:
        raise EnvelopeLengthError(f"Zarf {MAX_ENVELOPE_BYTES} bayti asti: {len(env)}")
    return env


def parse_header(hdr: bytes) -> tuple[int, int, int, int]:
    """9 baytlik zarf basligini dogrular ve (inner_len, ver_type, session, ctr) dondurur."""
    if len(hdr) != HEADER_LEN:
        raise EnvelopeError("Eksik baslik")
    sync, inner_len, ver_type, session, ctr = struct.unpack(">BBBHI", hdr)
    if sync != SYNC_BYTE:
        raise EnvelopeError(f"Gecersiz SYNC: {sync:#x}")
    if ver_type != VER_TYPE_V1_DATA:
        raise EnvelopeVersionError(f"Desteklenmeyen VER_TYPE: {ver_type:#x}")
    if not (MIN_INNER_LEN <= inner_len <= MAX_INNER_LEN):
        raise EnvelopeLengthError(f"Gecersiz LEN: {inner_len}")
    return inner_len, ver_type, session, ctr


def open_envelope(
    psk: bytes,
    envelope: bytes,
    *,
    direction: int = DIR_UAV_TO_YKİ,
    session_key: bytes | None = None,
) -> tuple[int, int, bytes]:
    """Zarf basligini ve 16 B Poly1305 tag'ini dogrular; (session, ctr, inner_frame) dondurur."""
    if len(envelope) < HEADER_LEN + MIN_INNER_LEN + TAG_LEN or len(envelope) > MAX_ENVELOPE_BYTES:
        raise EnvelopeLengthError(f"Gecersiz zarf uzunlugu: {len(envelope)}")
    hdr = envelope[:HEADER_LEN]
    inner_len, _ver_type, session, ctr = parse_header(hdr)
    expected_total = HEADER_LEN + inner_len + TAG_LEN
    if len(envelope) != expected_total:
        raise EnvelopeLengthError(f"Zarf boyutu LEN ile uyusmuyor: {len(envelope)} != {expected_total}")
    ks = session_key if session_key is not None else derive_session_key(psk, session)
    nonce = make_nonce(direction, session, ctr)
    ct_and_tag = envelope[HEADER_LEN:]
    plaintext = ChaCha20Poly1305(ks).decrypt(nonce, ct_and_tag, hdr)
    return session, ctr, plaintext


def wire_bytes(
    envelope: bytes,
    fixed_mode_prefix: bool = False,
    target_addr: int = 0x0002,
    target_ch: int = 18,
) -> bytes:
    """uart_writer cikisi: en fazla 128 B zarf (+ Faz 2'de opsiyonel 3 B sabit mod on eki)."""
    if len(envelope) > MAX_ENVELOPE_BYTES:
        raise EnvelopeLengthError(f"Zarf {MAX_ENVELOPE_BYTES} bayt sinirini asti: {len(envelope)}")
    if fixed_mode_prefix:
        prefix = target_addr.to_bytes(2, "big") + bytes([target_ch])
        return prefix + envelope
    return envelope


__all__ = [
    "DIR_UAV_TO_YKİ",
    "DIR_YKI_TO_UAV",
    "EnvelopeError",
    "EnvelopeLengthError",
    "EnvelopeVersionError",
    "HEADER_LEN",
    "InvalidTag",
    "MAX_ENVELOPE_BYTES",
    "MAX_INNER_LEN",
    "MIN_INNER_LEN",
    "SYNC_BYTE",
    "TAG_LEN",
    "VER_TYPE_V1_DATA",
    "build_header",
    "derive_session_key",
    "make_nonce",
    "open_envelope",
    "parse_header",
    "seal_envelope",
    "wire_bytes",
]
