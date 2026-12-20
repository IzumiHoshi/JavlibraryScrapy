"""Fast offline checks of fixture data and route policy; no browser executable."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tests.browser.fixtures import (
    CARD_COUNT, NEW_CODES, ORIGIN, STATIC, GalleryMock, list_payload, months, seed_fixture,
)


class FixtureContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="gallery-browser-contract-")
        cls.addClassCleanup(tmp.cleanup)
        cls.tmp = Path(tmp.name)
        cls.seed = seed_fixture(cls.tmp)

    def setUp(self):
        self.context = Mock()
        self.mock = GalleryMock(self.context, self.seed)

    def request(self, path, method="GET", body=None, *, origin=ORIGIN):
        route = Mock()
        route.request = SimpleNamespace(url=origin + path, method=method, post_data_json=body)
        self.mock.handle(route)
        # Every allowed route is fulfilled or deliberately held; nothing passes through.
        route.continue_.assert_not_called()
        route.fallback.assert_not_called()
        route.fetch.assert_not_called()
        return route

    def test_existing_fixture_builders_and_months(self):
        wanted, library, root = self.seed
        self.assertEqual(len(wanted), CARD_COUNT)
        self.assertEqual(len(library), CARD_COUNT)
        self.assertTrue(Path(root).is_relative_to(self.tmp))
        self.assertTrue((self.tmp / "output" / "javlibrary_movies.json").is_file())
        self.assertTrue((self.tmp / "output" / "library_index.json").is_file())
        self.assertTrue(all(Path(row["folder"]).is_relative_to(self.tmp) for row in library))
        expected = [
            {"month": "2024-12", "count": 7}, {"month": "2025-01", "count": 7},
            {"month": "unknown", "count": 6},
        ]
        self.assertEqual(months(wanted), expected)
        self.assertEqual(months(library), expected)

    def test_list_filters_pagination_and_month_counts(self):
        for wanted, rows, key in (
            (True, self.mock.wanted, "items"), (False, self.mock.library, "movies"),
        ):
            with self.subTest(wanted=wanted):
                data = list_payload(rows, {"month": ["2024-12"], "size": ["2"], "page": ["2"]},
                                    wanted=wanted)
                self.assertEqual(data["total"], 7)
                self.assertEqual(len(data[key]), 2)
                self.assertTrue(all(r["release_date"] == "2024-12-15" for r in data[key]))
                self.assertEqual(data["months"], months(rows))
        data = list_payload(self.mock.wanted, {"q": ["DEMO-001"]}, wanted=True)
        self.assertEqual(data["total"], 1)

    def test_static_files_are_actual_checkout(self):
        for url, expected in (("/wanted", "index.html"), ("/library", "index.html"),
                              ("/static/css/responsive.css", "css/responsive.css"),
                              ("/static/js/main.js", "js/main.js")):
            route = self.request(url)
            self.assertEqual(route.fulfill.call_args.kwargs["path"], STATIC / expected)
            self.assertTrue((STATIC / expected).is_file())
        self.context.route.assert_called_once()
        self.context.route_web_socket.assert_called_once()

    def test_nas_disabled_and_unexpected_urls_fail_closed(self):
        for path in ("/api/zspace/status", "/api/zspace/codes"):
            route = self.request(path)
            self.assertFalse(route.fulfill.call_args.kwargs["json"]["configured"])
        for path, method, origin in (
            ("/api/zspace/submit", "POST", ORIGIN),
            ("/api/unknown", "GET", ORIGIN),
            ("/api/wanted", "POST", ORIGIN),
            ("/static/js/main.js", "GET", "https://example.invalid"),
        ):
            route = self.request(path, method, origin=origin)
            route.abort.assert_called_once_with("blockedbyclient")
            route.fulfill.assert_not_called()
        self.assertEqual(len(self.mock.unexpected), 4)

    def test_batch_is_held_until_explicit_release(self):
        route = self.request("/api/wanted/batch-add", "POST", {"codes": NEW_CODES})
        route.fulfill.assert_not_called()
        self.assertEqual(self.mock.batch_codes, NEW_CODES)
        self.assertEqual(len(self.mock.wanted), CARD_COUNT)
        self.mock.finish_batch()
        self.assertEqual(len(self.mock.wanted), CARD_COUNT + 2)
        self.assertEqual(self.mock.count("POST", "/api/wanted/batch-add"), 1)
        self.assertEqual([r["code"] for r in route.fulfill.call_args.kwargs["json"]["results"]],
                         NEW_CODES)

    def test_backfill_cancel_is_a_signal_then_polling_completes(self):
        start = self.request("/api/library/backfill", "POST")
        self.assertEqual(start.fulfill.call_args.kwargs["json"]["job"]["status"], "running")
        cancel = self.request("/api/library/backfill-cancel", "POST")
        self.assertTrue(cancel.fulfill.call_args.kwargs["json"]["cancelled"])
        poll = self.request("/api/library/backfill-status")
        self.assertEqual(poll.fulfill.call_args.kwargs["json"]["status"], "running")
        self.mock.backfill = self.mock.backfill_job(status="done", done=2)
        poll = self.request("/api/library/backfill-status")
        self.assertEqual(poll.fulfill.call_args.kwargs["json"]["status"], "done")
        self.assertTrue(poll.fulfill.call_args.kwargs["json"]["job"]["cancelled"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
