"""Model fallback when OpenRouter retires a model, and the outage breaker."""
from datetime import date

import httpx
import pytest

from pipeline import config, llm
from pipeline.cli import _extraction_order, _report_model_health
from pipeline.models import Leaflet
from pipeline.sources.biedronka import _is_food


class FakePost:
    def __init__(self, answers):
        self.answers = answers  # model -> (status, json|text)
        self.calls = []

    def __call__(self, url, headers=None, json=None, timeout=None):
        m = json["model"]
        self.calls.append(m)
        status, payload = self.answers[m]
        req = httpx.Request("POST", url)
        if isinstance(payload, dict):
            return httpx.Response(status, json=payload, request=req)
        return httpx.Response(status, text=payload, request=req)


OK = {"choices": [{"message": {"content": '{"offers": []}'}}]}


@pytest.fixture(autouse=True)
def _setup(monkeypatch):
    llm.reset()
    monkeypatch.setattr(config, "VISION_API_KEY", "k")
    monkeypatch.setattr(config, "VISION_MODEL", "old/retired")
    monkeypatch.setattr(config, "VISION_FALLBACK_MODELS", "new/a,new/b")
    yield
    llm.reset()


def test_retired_model_falls_back_and_is_skipped_afterwards(monkeypatch):
    fake = FakePost({"old/retired": (404, '{"error":{"message":"No endpoints found for old/retired."}}'),
                     "new/a": (200, OK)})
    monkeypatch.setattr(llm.httpx, "post", fake)
    assert llm.chat([{"role": "user", "content": "x"}]) == '{"offers": []}'
    assert llm.chat([{"role": "user", "content": "x"}]) == '{"offers": []}'
    assert fake.calls == ["old/retired", "new/a", "new/a"]
    assert llm.STATUS["dead_models"] == ["old/retired"]
    assert llm.current_model() == "new/a"
    assert _report_model_health(True) == 0


def test_all_models_gone_stops_the_run(monkeypatch):
    gone = (404, "No endpoints found")
    fake = FakePost({"old/retired": gone, "new/a": gone, "new/b": gone})
    monkeypatch.setattr(llm.httpx, "post", fake)
    with pytest.raises(llm.LLMUnavailable):
        llm.chat([{"role": "user", "content": "x"}])
    n = len(fake.calls)
    with pytest.raises(llm.LLMUnavailable):
        llm.chat([{"role": "user", "content": "x"}])
    assert len(fake.calls) == n  # no more requests once nothing is left
    assert _report_model_health(True) == 2


def test_no_credit_stops_immediately(monkeypatch):
    fake = FakePost({"old/retired": (402, "Insufficient credits")})
    monkeypatch.setattr(llm.httpx, "post", fake)
    with pytest.raises(llm.LLMUnavailable):
        llm.chat([{"role": "user", "content": "x"}])
    assert fake.calls == ["old/retired"]


def test_failure_streak_trips_breaker(monkeypatch):
    fake = FakePost({"old/retired": (500, "boom")})
    monkeypatch.setattr(llm.httpx, "post", fake)
    for _ in range(llm.MAX_FAILURE_STREAK):
        with pytest.raises(httpx.HTTPStatusError):
            llm.chat([{"role": "user", "content": "x"}])
    with pytest.raises(llm.LLMUnavailable):
        llm.chat([{"role": "user", "content": "x"}])


def _lf(i, vf, vt):
    return Leaflet(id=f"biedronka:{i}", store="biedronka", title=i, valid_from=vf, valid_to=vt,
                   source_url="", page_image_urls=[], pages=0)


def test_current_leaflets_are_read_first():
    today = date(2026, 12, 16)
    lfs = [_lf("expired", date(2026, 12, 3), date(2026, 12, 9)),
           _lf("next_week", date(2026, 12, 21), date(2026, 12, 27)),
           _lf("monday", date(2026, 12, 14), date(2026, 12, 19)),
           _lf("today", date(2026, 12, 16), date(2026, 12, 22)),
           _lf("saturday", date(2026, 12, 19), date(2026, 12, 24))]
    assert [lf.id.split(":")[1] for lf in _extraction_order(lfs, today)] == \
        ["today", "monday", "saturday", "next_week", "expired"]


def test_festiwal_leaflets_are_food():
    assert _is_food("festiwal-wdlin-od-15-12")
    assert _is_food("festiwal-nabiau-oferta-od-15-12")
    assert not _is_food("magiczna-kraina-zabawek")
