"""评论 API / 缓存服务测试（不访问网络）。"""

from __future__ import annotations

import sys
import threading
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from javlibraryscrapy.scraping.javlibrary_reviews import (  # noqa: E402
    MovieNotFoundError,
    ReviewFetchError,
)
from javlibraryscrapy.server.routes.reviews import register  # noqa: E402
from javlibraryscrapy.server.services import reviews as reviews_module  # noqa: E402
from javlibraryscrapy.server.services.reviews import ReviewsService  # noqa: E402


def _payload(code: str = "JUR-890") -> dict:
    return {
        "ok": True,
        "code": code,
        "movie_id": "javme3yq4u",
        "movie_title": "JUR-890 title",
        "movie_code": code,
        "items": [],
        "total": 0,
        "raw_total": 0,
        "filtered": {"ads": 0, "link_only": 0, "empty": 0},
        "counts": {"review": 0, "comment": 0},
        "pages": {},
        "source_urls": {},
        "errors": [],
        "fetched_at": "2026-01-01T00:00:00",
    }


def _movielookup(entry):
    return lambda code: entry


class _FakeService:
    def __init__(self, *, error=None):
        self.calls = []
        self.error = error

    def get(self, code, **kwargs):
        self.calls.append((code, kwargs))
        if self.error:
            raise self.error
        payload = _payload(code)
        payload["cached"] = not kwargs.get("force", False)
        return payload


def _client(service):
    app = FastAPI()
    app.state.reviews_service = service
    register(app)
    return TestClient(app)


def _fake_fetch_factory(calls, *, errors=None, gate=None):
    def fake_fetch(code, *, base_url, movie_id=None, movie_title="", proxy=None,
                   max_pages=10, max_total_seconds=90):
        calls.append({
            "code": code,
            "movie_id": movie_id,
            "base_url": base_url,
            "movie_title": movie_title,
        })
        if gate is not None:
            gate()
        payload = _payload(code)
        payload["movie_id"] = movie_id or "javme3yq4u"
        if errors:
            payload["errors"] = list(errors)
        return payload

    return fake_fetch


def test_reviews_route_passes_force_flag():
    service = _FakeService()
    client = _client(service)

    res = client.get("/api/reviews/jur-890?refresh=true")

    assert res.status_code == 200
    data = res.json()
    assert data["code"] == "JUR-890"
    assert data["cached"] is False
    assert service.calls == [("JUR-890", {"force": True})]


def test_reviews_route_defaults_to_no_force():
    service = _FakeService()
    client = _client(service)

    res = client.get("/api/reviews/SSIS-308")

    assert res.status_code == 200
    assert service.calls == [("SSIS-308", {"force": False})]


def test_reviews_route_accepts_multipart_codes():
    service = _FakeService()
    client = _client(service)

    for code in ("ABF-340-C", "FC2-PPV-1234567"):
        res = client.get(f"/api/reviews/{code}")
        assert res.status_code == 200, res.text
    assert [call[0] for call in service.calls] == ["ABF-340-C", "FC2-PPV-1234567"]


def test_reviews_route_normalizes_underscore_multipart_code():
    service = _FakeService()
    client = _client(service)

    res = client.get("/api/reviews/abf_340_c")

    assert res.status_code == 200
    assert service.calls == [("ABF-340-C", {"force": False})]


def test_reviews_route_rejects_invalid_code():
    service = _FakeService()
    client = _client(service)

    res = client.get("/api/reviews/bad%21")

    assert res.status_code == 400
    assert service.calls == []


def test_reviews_route_maps_not_found_and_fetch_error():
    client = _client(_FakeService(error=MovieNotFoundError("not found")))
    assert client.get("/api/reviews/JUR-890").status_code == 404

    client = _client(_FakeService(error=ReviewFetchError("blocked")))
    res = client.get("/api/reviews/JUR-890")
    assert res.status_code == 502
    assert "blocked" in res.json()["detail"]


def test_reviews_service_caches_and_force_bypasses(monkeypatch):
    calls = []
    monkeypatch.setattr(
        reviews_module, "fetch_movie_reviews", _fake_fetch_factory(calls)
    )
    service = ReviewsService(
        base_url="https://www.c99i.com/cn/vl_mostwanted.php",
        movie_lookup=_movielookup({"id": "javme3yq4u", "title": "JUR-890 title"}),
    )

    first = service.get("jur-890")
    second = service.get("JUR-890")
    refreshed = service.get("JUR-890", force=True)

    assert first["cached"] is False
    assert second["cached"] is True
    assert refreshed["cached"] is False
    assert len(calls) == 2
    assert calls[0] == {
        "code": "JUR-890",
        "movie_id": "javme3yq4u",
        "base_url": "https://www.c99i.com/cn/vl_mostwanted.php",
        "movie_title": "JUR-890 title",
    }


def test_reviews_service_refetches_when_movie_id_changes(monkeypatch):
    calls = []
    ids = iter(["javme3yq4u", "javother01"])
    monkeypatch.setattr(
        reviews_module, "fetch_movie_reviews", _fake_fetch_factory(calls)
    )
    service = ReviewsService(
        base_url="https://www.c99i.com/cn/vl_mostwanted.php",
        movie_lookup=lambda code: {"id": next(ids), "title": ""},
    )

    service.get("JUR-890")
    service.get("JUR-890")

    assert [call["movie_id"] for call in calls] == ["javme3yq4u", "javother01"]


def test_reviews_service_does_not_cache_partial_errors(monkeypatch):
    calls = []
    monkeypatch.setattr(
        reviews_module,
        "fetch_movie_reviews",
        _fake_fetch_factory(calls, errors=["第 2 页抓取失败"]),
    )
    service = ReviewsService(base_url="https://www.c99i.com/cn/vl_mostwanted.php")

    first = service.get("JUR-890")
    second = service.get("JUR-890")

    assert len(calls) == 2
    assert first["cached"] is False
    assert second["cached"] is False
    assert first["errors"] == ["第 2 页抓取失败"]


def test_reviews_service_serializes_same_code_fetches(monkeypatch):
    calls = []
    started = threading.Event()
    release = threading.Event()

    def gate():
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(
        reviews_module, "fetch_movie_reviews", _fake_fetch_factory(calls, gate=gate)
    )
    lookup_calls = []
    second_lookup = threading.Event()

    def lookup(code):
        lookup_calls.append(code)
        if len(lookup_calls) >= 2:
            second_lookup.set()
        return None

    service = ReviewsService(
        base_url="https://www.c99i.com/cn/vl_mostwanted.php", movie_lookup=lookup
    )
    results = []

    def worker():
        results.append(service.get("JUR-890"))

    first = threading.Thread(target=worker)
    second = threading.Thread(target=worker)
    first.start()
    assert started.wait(5)
    second.start()
    assert second_lookup.wait(5)
    release.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    assert len(calls) == 1
    assert len(results) == 2


def test_reviews_service_coalesces_forced_refresh_during_fetch(monkeypatch):
    calls = []
    started = threading.Event()
    release = threading.Event()

    def gate():
        started.set()
        assert release.wait(5)

    monkeypatch.setattr(
        reviews_module, "fetch_movie_reviews", _fake_fetch_factory(calls, gate=gate)
    )
    lookup_calls = []
    second_lookup = threading.Event()

    def lookup(code):
        lookup_calls.append(code)
        if len(lookup_calls) >= 2:
            second_lookup.set()
        return None

    service = ReviewsService(
        base_url="https://www.c99i.com/cn/vl_mostwanted.php", movie_lookup=lookup
    )
    results = []

    def normal_worker():
        results.append(service.get("JUR-890"))

    def force_worker():
        results.append(service.get("JUR-890", force=True))

    first = threading.Thread(target=normal_worker)
    second = threading.Thread(target=force_worker)
    first.start()
    assert started.wait(5)
    second.start()
    assert second_lookup.wait(5)
    release.set()
    first.join(5)
    second.join(5)

    assert not first.is_alive()
    assert not second.is_alive()
    # 强制刷新在等锁期间由前一个请求刷新完成，应复用新缓存而不是再抓一次。
    assert len(calls) == 1
    assert sum(1 for item in results if item["cached"]) == 1
