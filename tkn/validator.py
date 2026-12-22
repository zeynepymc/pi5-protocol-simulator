import json

from pydantic import ValidationError

from .schema import Record

_TYPE_MAP = {
    "missing": "missing_field",
    "extra_forbidden": "extra_field",
    "greater_than_equal": "out_of_range",
    "less_than_equal": "out_of_range",
}


def parse_batch(text: str) -> list | None:
    """Model ciktisini listeye cevirir. Cozulemezse None (sessizce gecmez)."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    try:
        data = json.loads(t)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(data, dict):
        data = data.get("records")
    return data if isinstance(data, list) else None


def validate_record(raw, now: float, max_age_s: float, horizon_s: float):
    """(Record | None, sorun_listesi) dondurur."""
    if not isinstance(raw, dict):
        return None, ["not_an_object"]
    try:
        rec = Record.model_validate(raw)
    except ValidationError as e:
        issues = sorted({
            f"{_TYPE_MAP.get(err['type'], 'bad_type')}:{'.'.join(map(str, err['loc']))}"
            for err in e.errors()
        })
        return None, issues
    issues = []
    if now - rec.ts > max_age_s:
        issues.append("stale")
    if rec.ts - now > horizon_s:
        issues.append("future_ts")
    return rec, issues
