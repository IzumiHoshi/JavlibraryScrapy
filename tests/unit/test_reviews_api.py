"""评论 API / 缓存服务测试（不访问网络）。"""

from __future__ import annotations

import sys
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


class _FakeWanted:
    def __init__(self, entry):
        self.entry = entry

    def get(self, code):
        return self.entry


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


def _client(service, entry=None):
    app = FastAPI()
    app.state.wanted = _FakeWanted(entry)
    app.state.reviews_service = service
    register(app)
    return TestClient(app)


def test_reviews_route_passes_movie_id_and_force_flag():
    service = _FakeService()
    client = _client(
        service,
        entry={"id": "javme3yq4u", "title": "JUR-890 title"},
    )

    res = client.get("/api/reviews/jur-890?refresh=true")

    assert res.status_code == 200
    data = res.json()
    assert data["code"] == "JUR-890"
    assert data["cached"] is False
    assert service.calls == [
        (
            "JUR-890",
            {
                "movie_id": "javme3yq4u",
                "movie_title": "JUR-890 title",
                "force": True,
            },
        )
    ]


def test_reviews_route_works_without_wanted_entry():
    service = _FakeService()
    client = _client(service)

    res = client.get("/api/reviews/SSIS-308")

    assert res.status_code == 200
    assert service.calls[0][0] == "SSIS-308"
    assert service.calls[0][1]["movie_id"] is None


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

    def fake_fetch(code, *, base_url, movie_id=None, movie_title="", proxy=None, max_pages=10):
        calls.append({"code": code, "movie_id": movie_id, "base_url": base_url})
        payload = _payload(code)
        payload["movie_id"] = movie_id or "javme3yq4u"
        return payload

    monkeypatch.setattr(reviews_module, "fetch_movie_reviews", fake_fetch)
    service = ReviewsService(base_url="https://www.c99i.com/cn/vl_mostwanted.php")

    first = service.get("jur-890", movie_id="javme3yq4u")
    second = service.get("JUR-890", movie_id="javme3yq4u")
    refreshed = service.get("JUR-890", movie_id="javme3yq4u", force=True)

    assert first["cached"] is False
    assert second["cached"] is True
    assert refreshed["cached"] is False
    assert len(calls) == 2
    assert calls[0] == {
        "code": "JUR-890",
        "movie_id": "javme3yq4u",
        "base_url": "https://www.c99i.com/cn/vl_mostwanted.php",
    }


def test_reviews_service_refetches_when_movie_id_changes(monkeypatch):
    calls = []

    def fake_fetch(code, *, base_url, movie_id=None, movie_title="", proxy=None, max_pages=10):
        calls.append(movie_id)
        payload = _payload(code)
        payload["movie_id"] = movie_id
        return payload

    monkeypatch.setattr(reviews_module, "fetch_movie_reviews", fake_fetch)
    service = ReviewsService(base_url="https://www.c99i.com/cn/vl_mostwanted.php")

    service.get("JUR-890", movie_id="javme3yq4u")
    service.get("JUR-890", movie_id="javother01")

    assert calls == ["javme3yq4u", "javother01"]
