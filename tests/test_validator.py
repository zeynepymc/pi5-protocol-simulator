from gemsim.validator import parse_batch, validate_record

NOW = 1_800_000_000.0


def good(**kw):
    d = {"ts": NOW, "lat": 39.9, "lon": 32.8, "alt_m": 300.0, "speed_ms": 25.0, "target": False}
    d.update(kw)
    return d


def check(raw):
    return validate_record(raw, NOW, 120, 300)


def test_ok():
    rec, issues = check(good())
    assert rec is not None and issues == []


def test_out_of_range():
    rec, issues = check(good(alt_m=99999))
    assert rec is None and issues == ["out_of_range:alt_m"]


def test_missing_field():
    raw = good()
    raw.pop("lat")
    rec, issues = check(raw)
    assert rec is None and issues == ["missing_field:lat"]


def test_stale_and_future():
    assert check(good(ts=NOW - 600))[1] == ["stale"]
    assert check(good(ts=NOW + 1000))[1] == ["future_ts"]


def test_extra_field_rejected():
    assert check(good(foo=1))[1] == ["extra_field:foo"]


def test_not_object():
    assert check(5)[1] == ["not_an_object"]


def test_parse_batch():
    assert parse_batch('{"records": [1, 2]}') == [1, 2]
    assert parse_batch('```json\n[1]\n```') == [1]
    assert parse_batch('{"records": [1, 2') is None
    assert parse_batch("merhaba") is None
