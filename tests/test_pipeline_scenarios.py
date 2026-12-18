import sys
from types import SimpleNamespace

from gemsim.errors import GeminiUnavailable
from gemsim.pipeline import run_pipeline
from gemsim.real_gemini import RealGemini


def _assert_pi_limits(summary: dict):
    guar = summary["pi_limits_guarantee"]
    assert guar["all_processes_limited"] is True
    assert guar["within_mem_limit"] is True
    assert guar["total_peak_rss_mb"] < 1024
    assert summary["radio_budget"]["within_budget"] is True
    assert summary["radio_budget"]["max_seen_bytes"] <= 60


def test_pipeline_normal_flight():
    s = run_pipeline(scenario="normal", count=4, speed=400.0, plain=True)
    _assert_pi_limits(s)
    assert s["receiver"]["rx_ok"] == 4
    assert s["receiver"]["rx_api"] == 4


def test_pipeline_target_detection():
    s = run_pipeline(scenario="target", count=12, speed=400.0, plain=True)
    _assert_pi_limits(s)
    assert s["receiver"]["rx_ok"] == 12
    assert s["receiver"]["rx_target"] == 3
    assert s["producer"].get("dropped:future_ts", 0) == 0


def test_pipeline_offline_fallback():
    s = run_pipeline(fail="offline", count=4, speed=400.0, plain=True)
    _assert_pi_limits(s)
    assert s["receiver"]["rx_ok"] == 4
    assert s["receiver"]["rx_backup"] == 4
    assert s["producer"]["fallback_batches"] >= 1


def test_pipeline_inject_out_of_range():
    s = run_pipeline(scenario="out_of_range", mode="inject", count=6, speed=400.0, plain=True)
    _assert_pi_limits(s)
    assert s["receiver"]["rx_out_of_range"] >= 1
    assert s["receiver"]["rx_fault_injected"] >= 1


def test_pipeline_line_fault_all():
    s = run_pipeline(line_fault="all", count=8, speed=400.0, plain=True)
    _assert_pi_limits(s)
    rx = s["receiver"]
    assert rx["rx_lost"] >= 2
    assert rx["rx_duplicate"] >= 1
    assert rx["rx_out_of_order"] >= 1
    assert rx["rx_crc_errors"] >= 1


def test_real_gemini_redacts_key_and_formats_scenario(monkeypatch, capsys):
    fake_secret = "SECRET_TEST_KEY_999"
    monkeypatch.setenv("GEMINI_API_KEY", fake_secret)
    monkeypatch.setenv("GEMINI_MODEL", "gemini-test-model")

    captured = {}

    class FakeModels:
        def generate_content(self, model, contents, config):
            captured["model"] = model
            captured["contents"] = contents
            raise RuntimeError(f"HTTP 429 error with key={fake_secret}")

    class FakeClient:
        def __init__(self, api_key):
            self.models = FakeModels()

    monkeypatch.setitem(sys.modules, "google", SimpleNamespace(genai=SimpleNamespace(Client=FakeClient)))

    rg = RealGemini()
    try:
        rg.generate_batch(10, "target", 1_800_000_000.0, 22.0)
        assert False, "GeminiUnavailable bekleniyordu"
    except GeminiUnavailable as e:
        assert e.kind == "rate_limit_429"

    err = capsys.readouterr().err
    assert fake_secret not in err
    assert "***" in err
    assert "ARDISIK" in captured["contents"]
