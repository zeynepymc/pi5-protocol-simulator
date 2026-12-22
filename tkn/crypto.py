from __future__ import annotations

import struct
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from tkn.codec import (
    HDR_FMT, HDR_SIZE, LEN_MAX, LEN_MIN, MAX_ENVELOPE_SIZE,
    SYNC_BYTE, TAG_SIZE, VER_TYPE_HEALTH, VER_TYPE_STATE,
    WIRE_VERSION, RxResult,
)

HKDF_INFO = b"TKN-Link v1 key"
DIR_UAV_TO_YKI = 0x01


def derive_session_key(psk: bytes, session: int) -> bytes:
    if len(psk) != 32:
        raise ValueError("PSK 32 bayt olmalidir")
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=session.to_bytes(2, "big"),
        info=HKDF_INFO,
    ).derive(psk)


def build_nonce(session: int, ctr: int, direction: int = DIR_UAV_TO_YKI) -> bytes:
    return bytes([direction]) + session.to_bytes(2, "big") + ctr.to_bytes(4, "big") + b"\x00" * 5


def seal_envelope(
    psk: bytes,
    session: int,
    ctr: int,
    ver_type: int,
    plaintext: bytes,
    session_key: bytes | None = None,
) -> bytes:
    if ver_type not in (VER_TYPE_STATE, VER_TYPE_HEALTH):
        raise ValueError(f"Gecersiz VER_TYPE: 0x{ver_type:02x}")
    if not (LEN_MIN <= len(plaintext) <= LEN_MAX):
        raise ValueError(f"Ic yuk uzunlugu aralik disi: {len(plaintext)}")
    header = struct.pack(HDR_FMT, SYNC_BYTE, len(plaintext), ver_type, session, ctr)
    ks = session_key or derive_session_key(psk, session)
    ct_and_tag = ChaCha20Poly1305(ks).encrypt(build_nonce(session, ctr), plaintext, header)
    env = header + ct_and_tag
    if len(env) > MAX_ENVELOPE_SIZE:
        raise ValueError(f"Zarf 128 B sinirini asti: {len(env)}")
    return env


def wire_bytes(envelope: bytes, fixed_mode_prefix: bool, target_prefix: bytes = b"\x00\x02\x12") -> bytes:
    if not fixed_mode_prefix:
        return envelope
    if len(target_prefix) != 3:
        raise ValueError("Sabit mod on eki 3 bayt olmalidir")
    return target_prefix + envelope


def check_header(header: bytes) -> tuple[RxResult, tuple[int, int, int, int, int] | None]:
    if len(header) != HDR_SIZE:
        return RxResult.LEN_INVALID, None
    sync, length, ver_type, session, ctr = struct.unpack(HDR_FMT, header)
    if sync != SYNC_BYTE:
        return RxResult.SYNC_DISCARD, None
    if (ver_type >> 4) != WIRE_VERSION:
        return RxResult.VER_UNSUPPORTED, None
    if ver_type not in (VER_TYPE_STATE, VER_TYPE_HEALTH):
        return RxResult.TYPE_UNKNOWN, None
    if not (LEN_MIN <= length <= LEN_MAX):
        return RxResult.LEN_INVALID, None
    return RxResult.OK, (sync, length, ver_type, session, ctr)


def unseal_envelope(
    psk: bytes,
    envelope: bytes,
    session_key: bytes | None = None,
) -> tuple[RxResult, tuple[int, int, int] | None, bytes | None]:
    res, parsed = check_header(envelope[:HDR_SIZE])
    if res != RxResult.OK or parsed is None:
        return res, None, None
    _, length, ver_type, session, ctr = parsed
    if len(envelope) != HDR_SIZE + length + TAG_SIZE:
        return RxResult.LEN_INVALID, None, None
    header = envelope[:HDR_SIZE]
    ct_and_tag = envelope[HDR_SIZE:]
    ks = session_key or derive_session_key(psk, session)
    try:
        pt = ChaCha20Poly1305(ks).decrypt(build_nonce(session, ctr), ct_and_tag, header)
    except InvalidTag:
        return RxResult.TAG_FAIL, (ver_type, session, ctr), None
    return RxResult.OK, (ver_type, session, ctr), pt