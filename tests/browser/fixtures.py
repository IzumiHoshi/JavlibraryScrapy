"""In-browser HTTP fixtures: serve production static files, never a real backend."""

from __future__ import annotations

import base64
import json
from collections import Counter
from copy import deepcopy
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import BrowserContext, Route

# Reuse the existing integration test builders and real filesystem scanner.
# The integration module adds src/ to sys.path; no application install needed.
from tests.integration.test_gallery_server_library import (
    build_jav_fixture,
    write_movies_json,
)
from javlibraryscrapy.library.scanner import save_index, scan_library

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src" / "javlibraryscrapy" / "static"
ORIGIN = "http://gallery.test"  # synthetic origin, all requests fulfilled by routes
CARD_COUNT = 20
NEW_CODES = ["FIXTURE-901", "FIXTURE-902"]
# Neutral single-pixel PNG; never load a remote cover.
PIXEL = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNoaGgAAAMEAYFL09IQAAAAAElFTkSuQmCC"
)
MIME = {".css": "text/css", ".js": "text/javascript", ".html": "text/html"}


def release_date(i: int) -> str:
    return "2025-01-15" if i < 7 else "2024-12-15" if i < 14 else ""


def seed_fixture(tmp: Path) -> tuple[list[dict], list[dict], str]:
    """Build a fake local library, add deterministic dates and select 20 entries."""
    # Long but entirely synthetic local path catches toolbar/folder wrapping regressions.
    root = tmp / ("fake_jav_" + "long_local_path_" * 5)
    build_jav_fixture(root)
    folders = [root / f"BULK-{i:04d} filler" for i in range(CARD_COUNT)]
    for i, folder in enumerate(folders):
        (folder / "movie.nfo").write_text(
            f"<movie><title>Fixture {i:02d} 标题</title>"
            f"<releasedate>{release_date(i)}</releasedate>"
            f"<actor><name>Fixture Actor {i:02d}</name></actor></movie>",
            encoding="utf-8",
        )
    movies, stats = scan_library(root)
    index_path = tmp / "output" / "library_index.json"
    save_index(movies, stats, index_path, root, scanned_at="2025-01-16T10:00:00")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    by_folder = {entry["folder"]: entry for entry in index["movies"].values()}
    library = []
    for folder in folders:
        entry = dict(by_folder[str(folder)])
        entry.pop("videos", None)  # /api/library intentionally omits videos
        entry["image_count"] = 1
        library.append(entry)

    wanted_path = tmp / "output" / "javlibrary_movies.json"
    codes = [f"DEMO-{i+1:03d}" for i in range(CARD_COUNT)]
    write_movies_json(wanted_path, codes)
    wanted = json.loads(wanted_path.read_text(encoding="utf-8"))
    for i, entry in enumerate(wanted):
        entry.update(
            title=f"{entry['code']} Fixture {i:02d} 标题",
            release_date=release_date(i),
            actors=f"Fixture Actor {i:02d}",
            cover_url="/fixture/cover.png",
            local_exists=False,
            local_samples=0,
        )
    return wanted, library, str(root)


def month_key(row: dict) -> str:
    return row["release_date"][:7] or "unknown"


def months(rows: list[dict]) -> list[dict]:
    counts = Counter(map(month_key, rows))
    return [{"month": month, "count": count} for month, count in sorted(counts.items())]


def list_payload(rows: list[dict], query: dict, *, wanted: bool) -> dict:
    """Subset of the real GET list contracts used by the frontend."""
    def param(key: str, default: str = "") -> str:
        return query.get(key, [default])[0]

    month, q = param("month"), param("q").lower()
    selected = [
        row for row in rows
        if (not month or month_key(row) == month)
        and (not q or q in " ".join((row.get("code", row.get("carid", "")),
                                    row.get("title", ""), str(row.get("actors", "")))).lower())
    ]
    page = int(param("page", "1"))
    size = int(param("size", "60" if wanted else "100"))
    payload = {
        "total": len(selected),
        "page": page,
        "size": size,
        "months": months(rows),
        "items" if wanted else "movies": selected[(page - 1) * size: page * size],
    }
    if wanted:
        payload.update(missing_in_remote_count=0, status_counts={
            "none": len(rows), "downloading": 0, "downloaded": 0,
            "organized": 0, "deleted": 0,
        })
    return payload


class GalleryMock:
    """Per-context HTTP state. Unknown URLs/methods fail closed, including NAS."""

    def __init__(self, context: BrowserContext, seed: tuple):
        self.wanted, self.library, self.root = deepcopy(seed)
        self.calls: Counter[tuple[str, str]] = Counter()
        self.unexpected: list[str] = []
        self.pending_batch: Route | None = None
        self.batch_codes: list[str] = []
        self.refresh = {"status": "idle"}
        self.backfill = {"status": "idle"}
        self.cancel_requested = False
        self.scanning = False
        # No fetch(), continue_(), or fallback(): even static assets are fulfilled here.
        self.static = {
            f"/static/{p.relative_to(STATIC).as_posix()}": p
            for p in STATIC.rglob("*") if p.is_file() and p.suffix in MIME
        }
        context.route("**/*", self.handle)
        # Also prevent a new WebSocket endpoint from reaching the network.
        context.route_web_socket("**/*", self.block_websocket)

    def block_websocket(self, ws):
        self.unexpected.append(f"WebSocket {ws.url}")
        ws.close()

    def count(self, method: str, path: str) -> int:
        return self.calls[method, path]

    def running_refresh(self, done: int = 1) -> dict:
        return {
            "status": "running", "phase": "fetch_javbus", "javbus_done": done,
            "javbus_total": 4, "current_code": "DEMO-001",
            "wanted_added": 0, "wanted_updated": 0, "javbus_failed": 0,
        }

    def backfill_job(self, *, status: str = "running", done: int = 1) -> dict:
        return {
            "status": status,
            "job": {"status": status, "backfilled": done, "needs_backfill": 4,
                    "failed": 0, "current_code": "DEMO-002",
                    "cancelled": self.cancel_requested},
        }

    def finish_batch(self, success: bool = True) -> None:
        if self.pending_batch is None:
            raise AssertionError("No batch-add request is pending")
        results = []
        for code in self.batch_codes:
            if success:
                self.wanted.append({
                    "code": code, "id": code, "title": f"{code} Fixture",
                    "release_date": "", "cover_url": "/fixture/cover.png",
                    "local_exists": False, "local_samples": 0,
                })
            results.append({"code": code, "ok": success,
                            "error": None if success else "fixture failure"})
        route, self.pending_batch = self.pending_batch, None
        route.fulfill(json={"results": results, "summary": {
            "total": len(results), "ok": len(results) if success else 0,
            "failed": 0 if success else len(results),
        }})

    def handle(self, route: Route) -> None:
        request = route.request
        url = urlsplit(request.url)
        path, method = url.path, request.method
        self.calls[method, path] += 1
        if f"{url.scheme}://{url.netloc}" != ORIGIN:
            self.reject(route)
            return
        if method == "GET":
            if path in ("/", "/wanted", "/library"):
                route.fulfill(path=STATIC / "index.html", content_type="text/html; charset=utf-8")
                return
            if path in self.static:
                file = self.static[path]
                route.fulfill(path=file, content_type=MIME[file.suffix] + "; charset=utf-8")
                return
            if path in ("/fixture/cover.png", "/api/local-cover", "/favicon.ico"):
                route.fulfill(body=PIXEL, content_type="image/png")
                return
            query = parse_qs(url.query)
            payload = {
                "/api/wanted/months": lambda: {"months": months(self.wanted)},
                "/api/wanted": lambda: list_payload(self.wanted, query, wanted=True),
                "/api/library": lambda: list_payload(self.library, query, wanted=False),
                "/api/zspace/codes": lambda: {"configured": False, "downloading": [], "completed": []},
                "/api/zspace/status": lambda: {"configured": False},
                "/api/wanted/refresh-status": lambda: self.refresh,
                "/api/library/backfill-status": lambda: self.backfill,
                "/api/library/status": lambda: {
                    "configured": True, "root": self.root,
                    "movies_count": len(self.library), "scanned_at": "2025-01-16T10:00:00",
                    "is_running": self.scanning, "error": None,
                    "scanned": 3 if self.scanning else len(self.library),
                    "total_estimate": len(self.library),
                    "current_folder": str(Path(self.root) / "synthetic_current_folder"),
                },
                "/api/library/warnings": lambda: {"duplicate_carids": [], "folders_without_nfo": []},
            }.get(path)
            if payload is not None:
                route.fulfill(json=payload())
                return
        elif method == "POST":
            if path == "/api/wanted/batch-add" and self.pending_batch is None:
                self.batch_codes = request.post_data_json["codes"]
                self.pending_batch = route
                # Deliberately keep the POST pending until test assertions finish.
                return
            if path == "/api/wanted/refresh":
                self.refresh = self.running_refresh()
                route.fulfill(json={"is_already_running": False})
                return
            if path == "/api/library/rescan":
                self.scanning = True
                route.fulfill(json={"ok": True})
                return
            if path == "/api/library/backfill":
                self.backfill = self.backfill_job()
                route.fulfill(json={"started": True, "job": self.backfill["job"]})
                return
            if path == "/api/library/backfill-cancel":
                self.cancel_requested = True
                # Cancel is a signal, NOT immediate completion — the test controls polling.
                route.fulfill(json={"cancelled": True})
                return
        self.reject(route)

    def reject(self, route: Route) -> None:
        self.unexpected.append(f"{route.request.method} {route.request.url}")
        route.abort("blockedbyclient")
