"""Bolum 9: Pi ici denetim katmani (tkn-guard, D-01..D-11 + AGL 120 m uyarisi)."""
import math
from collections import Counter

from .bus import VALID_SOURCES
from .config import GuardConfig


def _is_num(val) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


class TelemetryGuard:
    """ZeroMQ olaylarini D-01..D-11 kurallarina gore denetler."""

    def __init__(self, cfg: GuardConfig, tx_profile: str = "field"):
        self.cfg = cfg
        self.tx_profile = tx_profile
        self.stats: Counter = Counter()
        self._last_t: float | None = None

    def validate_state(
        self,
        env: dict,
        now_unix: float,
        *,
        mono_sample_age_s: float = 0.0,
    ) -> tuple[bool, list[str], list[str]]:
        """(gecerli_mi, bloklayan_hatalar, operasyonel_uyarilar) dondurur."""
        blocks: list[str] = []
        warns: list[str] = []

        # D-02: surum
        if env.get("v") != 1:
            blocks.append("D-02:bad_version")

        # D-10: kaynak
        src = env.get("src")
        if src not in VALID_SOURCES:
            blocks.append("D-10:invalid_src")

        # D-01 / D-03 / D-06: zaman
        t = env.get("t")
        if not _is_num(t):
            blocks.append("D-01:bad_t")
        else:
            tf = float(t)
            if self._last_t is not None and tf < self._last_t:
                blocks.append("D-06:time_backwards")
            if tf - now_unix > 2.0:
                blocks.append("D-06:time_future")

        # D-07: bayatlik (monotonik)
        if mono_sample_age_s > self.cfg.stale_after_s or (
            _is_num(t) and now_unix - float(t) > self.cfg.stale_after_s
        ):
            blocks.append("D-07:stale")

        data = env.get("data")
        if not isinstance(data, dict):
            blocks.append("D-01:missing_data")
            return self._finalize(env, blocks, warns)

        req_num = ("lat", "lon", "alt_rel_m", "roll_deg", "pitch_deg", "yaw_deg", "gs_ms")
        for k in req_num:
            if k not in data or not _is_num(data[k]):
                blocks.append(f"D-01_D-03:bad_{k}")

        if not blocks:
            lat = float(data["lat"])
            lon = float(data["lon"])
            alt = float(data["alt_rel_m"])
            roll = float(data["roll_deg"])
            pitch = float(data["pitch_deg"])
            yaw = float(data["yaw_deg"])
            gs = float(data["gs_ms"])

            # D-04: fiziksel araliklar
            if not (-90.0 <= lat <= 90.0):
                blocks.append("D-04:lat")
            if not (-180.0 <= lon <= 180.0):
                blocks.append("D-04:lon")
            if not (-50.0 <= alt <= self.cfg.max_alt_invalid_m):
                blocks.append("D-04:alt_rel_m")
            if not (-180.0 <= roll <= 180.0):
                blocks.append("D-04:roll_deg")
            if not (-90.0 <= pitch <= 90.0):
                blocks.append("D-04:pitch_deg")
            if not (0.0 <= yaw <= 360.0):
                blocks.append("D-04:yaw_deg")
            if not (0.0 <= gs <= 120.0):
                blocks.append("D-04:gs_ms")

            # Operasyonel uyarilar (R-14 AGL 120 m dahil)
            if alt > self.cfg.max_alt_warn_m:
                warns.append("WARN:AGL_120M")
            if abs(roll) > 75.0:
                warns.append("WARN:ROLL_75")
            if abs(pitch) > 45.0:
                warns.append("WARN:PITCH_45")
            if gs > 40.0:
                warns.append("WARN:GS_40")

        return self._finalize(env, blocks, warns)

    def validate_detection(self, env: dict, now_unix: float) -> tuple[bool, list[str], list[str]]:
        blocks: list[str] = []
        warns: list[str] = []
        if env.get("v") != 1:
            blocks.append("D-02:bad_version")
        if env.get("src") not in VALID_SOURCES:
            blocks.append("D-10:invalid_src")
        data = env.get("data")
        if not isinstance(data, dict):
            blocks.append("D-01:missing_data")
            return self._finalize(env, blocks, warns)
        for k in ("det_lat", "det_lon", "det_conf", "det_id", "t_detect"):
            if k not in data or not _is_num(data[k]):
                blocks.append(f"D-01_D-03:bad_{k}")
        if not blocks:
            if not (-90.0 <= float(data["det_lat"]) <= 90.0):
                blocks.append("D-04:det_lat")
            if not (-180.0 <= float(data["det_lon"]) <= 180.0):
                blocks.append("D-04:det_lon")
            if not (1 <= int(data["det_id"]) <= 255):
                blocks.append("D-04:det_id")
            if not (0 <= int(data["det_conf"]) <= 100):
                blocks.append("D-04:det_conf")
            if float(data["t_detect"]) - now_unix > 2.0:
                blocks.append("D-06:det_future")
        return self._finalize(env, blocks, warns)

    def _finalize(self, env: dict, blocks: list[str], warns: list[str]) -> tuple[bool, list[str], list[str]]:
        # D-11: test enjeksiyonu yalnizca test profili ve test_mode=True iken acilabilir
        test_allowed = (
            self.cfg.test_injection
            and self.tx_profile == "test"
            and bool(env.get("data", {}).get("test_mode", False) if isinstance(env.get("data"), dict) else False)
        )
        for b in blocks:
            self.stats[f"block:{b}"] += 1
        for w in warns:
            self.stats[w] += 1

        if blocks and not test_allowed:
            self.stats["rejected"] += 1
            return False, blocks, warns

        t = env.get("t")
        if _is_num(t) and not blocks:
            self._last_t = float(t)
        self.stats["accepted"] += 1
        return True, blocks, warns
