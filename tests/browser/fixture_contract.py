"""Fast offline checks of fixture data and route policy; no browser executable."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from tests.browser.fixtures import (
    CARD_COUNT, NEW_CODES, ORIGIN, STATIC, GalleryMock, list_payload, months, scrape_job, seed_fixture,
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

    def test_wanted_task_and_organize_routes(self):
        """/api/wanted.nas_status、/api/scrape、/api/job/*、organize 的 fixture 契约。"""
        self.assertEqual(self.mock.nas_status, "not_configured")
        route = self.request("/api/wanted")
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["nas_status"], "not_configured")
        self.mock.nas_status = "unavailable"
        route = self.request("/api/wanted")
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["nas_status"], "unavailable")
        # 未显式配置的任务 / 整理端点一律拒绝（fail-closed）
        rejects = 0
        for path, method in (("/api/scrape", "POST"), ("/api/job/x/save", "POST"),
                             ("/api/wanted/DEMO-001/organize", "POST")):
            self.request(path, method, {"codes": ["DEMO-001"]}).abort.assert_called_once_with("blockedbyclient")
            rejects += 1
        # no_work 响应没有 job_id
        self.mock.scrape_response = {"outcome": "no_work", "error": "全部本地已存在", "skipped": ["DEMO-001"]}
        route = self.request("/api/scrape", "POST", {"codes": ["DEMO-001"]})
        self.assertNotIn("job_id", route.fulfill.call_args.kwargs["json"])
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["outcome"], "no_work")
        # 任务快照按顺序弹出，最后一个重复
        self.mock.job_snapshots = [
            scrape_job("f1", "running", items=[{"code": "DEMO-001", "status": "pending"}]),
            scrape_job("f1", "saving", items=[{"code": "DEMO-001", "status": "ok"}]),
        ]
        statuses = [self.request("/api/job/f1").fulfill.call_args.kwargs["json"]["status"] for _ in range(3)]
        self.assertEqual(statuses, ["running", "saving", "saving"])
        self.assertEqual(self.mock.count("GET", "/api/job/f1"), 3)
        self.mock.save_response = {"ok": True, "job": scrape_job("f1", "done", items=[])}
        route = self.request("/api/job/f1/save", "POST")
        self.assertTrue(route.fulfill.call_args.kwargs["json"]["ok"])
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["job"]["save_failed"], False)
        # organize：?dry_run=true 走 dry，否则 apply
        self.mock.organize = {"dry": {"ok": True, "plan": ["a"], "dry_run": True},
                              "apply": {"ok": True, "videos_moved": 1}}
        route = self.request("/api/wanted/DEMO-001/organize?dry_run=true", "POST")
        self.assertTrue(route.fulfill.call_args.kwargs["json"]["dry_run"])
        route = self.request("/api/wanted/DEMO-001/organize", "POST")
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["videos_moved"], 1)
        self.assertEqual(self.mock.organize_calls, ["dry", "real"])
        # 整理的 dry_run 应答队列：复核场景用。先弹出队列，用完回退到 organize["dry"]
        self.mock.organize = {"dry": {"dry_run": True, "n": 0}, "apply": {"ok": True}}
        self.mock.organize_dry_queue = [{"dry_run": True, "n": 1}, {"dry_run": True, "n": 2}]
        nums = [
            self.request("/api/wanted/DEMO-001/organize?dry_run=true", "POST")
            .fulfill.call_args.kwargs["json"]["n"]
            for _ in range(3)
        ]
        self.assertEqual(nums, [1, 2, 0])
        self.assertEqual(self.mock.organize_dry_queue, [])
        # 删除端点：未显式配置即拒绝（fail-closed）；计入上面同一个 rejects
        for path in ("/api/wanted/DEMO-001/delete-preview", "/api/wanted/DEMO-001/delete"):
            self.request(path, "POST").abort.assert_called_once_with("blockedbyclient")
            rejects += 1
        self.mock.delete_preview = {"code": "DEMO-001", "can_remove_assets": True, "file_count": 7}
        self.mock.delete_result = {"record_marked": True, "assets_removed": False}
        route = self.request("/api/wanted/DEMO-001/delete-preview")
        self.assertTrue(route.fulfill.call_args.kwargs["json"]["can_remove_assets"])
        self.assertEqual(self.request("/api/wanted/DEMO-001/delete", "POST", {}).fulfill.call_args.kwargs["status"], 403,
                         "不带 confirm=true → 403")
        self.request("/api/wanted/DEMO-001/delete?confirm=true", "POST", {})
        self.request("/api/wanted/DEMO-001/delete?confirm=true&remove_assets=true", "POST", {})
        self.assertEqual(self.mock.delete_calls, ["mark", "remove"], "默认只标记；带了 remove_assets=true 才算清素材")
        self.assertEqual(len(self.mock.unexpected), rejects)
        # 刷新状态连续失败：500 + detail（消耗次数），用完恢复 200
        self.mock.refresh_failures = 1
        route = self.request("/api/wanted/refresh-status")
        self.assertEqual(route.fulfill.call_args.kwargs["status"], 500)
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["detail"], "fixture: 刷新状态服务不可用")
        route = self.request("/api/wanted/refresh-status")
        self.assertNotIn("status", route.fulfill.call_args.kwargs)
        self.assertEqual(route.fulfill.call_args.kwargs["json"]["status"], "idle")
        self.assertEqual(len(self.mock.unexpected), rejects)


if __name__ == "__main__":
    unittest.main(verbosity=2)
