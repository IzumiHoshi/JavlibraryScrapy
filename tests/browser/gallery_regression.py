"""Playwright tests for the gallery frontend (PR #43 layout + wanted page task flows).

Run with python -m unittest, not a live NAS.
"""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect, sync_playwright

from tests.browser.fixtures import (
    CARD_COUNT, NEW_CODES, ORIGIN, ROOT, GalleryMock, scrape_job, seed_fixture,
)
from tests.browser.organize_sample import organize_payloads

# Include the adjacent values at the 480 / 600 / 1280 breakpoints.
WIDTHS = (280, 320, 360, 390, 479, 480, 599, 600, 760, 980, 1280, 1281, 1440)
ARTIFACTS = Path(os.environ.get("PLAYWRIGHT_ARTIFACTS", ROOT / "temp" / "playwright-artifacts"))
TOLERANCE = 1.0  # subpixel rounding, not a license for horizontal overflow


class GalleryRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory(prefix="gallery-browser-")
        cls.addClassCleanup(tmp.cleanup)
        cls.seed = seed_fixture(Path(tmp.name))
        pw = sync_playwright().start()
        cls.addClassCleanup(pw.stop)
        options = {}
        # Opt-in to a preinstalled Chromium for offline machines; default uses
        # the matching Playwright browser revision installed by CI.
        if binary := os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"):
            options["executable_path"] = binary
        cls.browser = pw.chromium.launch(headless=True, **options)
        cls.addClassCleanup(cls.browser.close)

    @contextmanager
    def session(self, width: int, height: int = 900, *, touch: bool = False,
                color_scheme: str = "light"):
        context = self.browser.new_context(
            viewport={"width": width, "height": height},
            device_scale_factor=1,
            has_touch=touch,
            is_mobile=touch,
            locale="zh-CN",
            color_scheme=color_scheme,
            reduced_motion="reduce",
            service_workers="block",
        )
        page = None
        tracing = False
        try:
            mock = GalleryMock(context, self.seed)
            context.tracing.start(screenshots=True, snapshots=True, sources=True)
            tracing = True
            page = context.new_page()
            page.set_default_timeout(6000)
            errors: list[str] = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            yield page, mock
            self.assertEqual(mock.unexpected, [], "Unexpected request(s); blocked, never sent")
            self.assertEqual(errors, [], "Uncaught frontend exception(s)")
        except BaseException:
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            stem = self._testMethodName
            if page is not None:
                with suppress(Exception):
                    page.screenshot(path=ARTIFACTS / f"{stem}.png", timeout=3000)
            if tracing:
                with suppress(Exception):
                    context.tracing.stop(path=ARTIFACTS / f"{stem}.zip")
                    tracing = False
            raise
        finally:
            if tracing:
                with suppress(Exception):
                    context.tracing.stop()
            context.close()

    def open_page(self, page: Page, name: str, *, check_library_status: bool = True):
        page.goto(f"{ORIGIN}/{name}", wait_until="domcontentloaded")
        expect(page.locator(f"#toolbar-{name}")).to_be_visible()
        expect(page.locator(f"#nav-{name}")).to_have_attribute("aria-current", "page")
        expect(page.locator("#grid .card")).to_have_count(CARD_COUNT)
        if name == "library":
            if check_library_status:
                expect(page.locator("#lib-status")).to_contain_text("共 20 部")
        else:
            expect(page.locator('#w-status-filter [data-status=""] .count')).to_have_text("20")

    def in_viewport(self, page: Page, locator: Locator, *, vertical: bool = False):
        """Use DOM geometry, not screenshots alone; catches clipped off-screen menus."""
        expect(locator).to_be_visible()
        box = locator.bounding_box()
        self.assertIsNotNone(box)
        viewport = page.evaluate("({width: document.documentElement.clientWidth, height: innerHeight})")
        self.assertGreater(box["width"], 0, box)
        self.assertGreater(box["height"], 0, box)
        self.assertGreaterEqual(box["x"], -TOLERANCE, box)
        self.assertLessEqual(box["x"] + box["width"], viewport["width"] + TOLERANCE, box)
        if vertical:
            self.assertGreaterEqual(box["y"], -TOLERANCE, box)
            self.assertLessEqual(box["y"] + box["height"], viewport["height"] + TOLERANCE, box)

    def assert_layout(self, page: Page, name: str, width: int):
        self.assertEqual(page.evaluate("innerWidth"), width, "meta viewport / CSS width")
        metrics = page.evaluate("""() => ({
            document: document.documentElement.scrollWidth,
            body: document.body.scrollWidth,
            header: document.querySelector('header').scrollWidth,
            headerWidth: document.querySelector('header').clientWidth,
            grid: document.querySelector('#grid').scrollWidth,
            gridWidth: document.querySelector('#grid').clientWidth,
            viewport: document.documentElement.clientWidth
        })""")
        for key, available in (("document", "viewport"), ("body", "viewport"),
                               ("header", "headerWidth"), ("grid", "gridWidth")):
            self.assertLessEqual(metrics[key], metrics[available] + TOLERANCE, metrics)

        toolbar = page.locator(f"#toolbar-{name}")
        self.in_viewport(page, toolbar)
        top_controls = toolbar.locator(
            ".search-tools input, .nsfw-toggle, .month-trigger, #lib-sort, "
            ".toolbar-menu > summary, .status-filter .chip-btn"
        )
        for control in top_controls.all():
            self.in_viewport(page, control, vertical=True)
        for nav in page.locator(".nav-bar a").all():
            self.in_viewport(page, nav, vertical=True)

        cards = page.locator("#grid .card")
        expect(cards).to_have_count(CARD_COUNT)
        rects = cards.evaluate_all("""cards => cards.map(c => {
            const {left, right, top, width} = c.getBoundingClientRect();
            return {left, right, top, width};
        })""")
        for rect in rects:
            self.assertGreater(rect["width"], 0, rect)
            self.assertGreaterEqual(rect["left"], -TOLERANCE, rect)
            self.assertLessEqual(rect["right"], metrics["viewport"] + TOLERANCE, rect)
        first_row = sum(abs(r["top"] - rects[0]["top"]) <= TOLERANCE for r in rects)
        if width < 600:
            self.assertEqual(first_row, 1, "phone layout must have one card per row")
        else:
            self.assertGreaterEqual(first_row, 2, "expanded layout must use multiple columns")

    def assert_menus(self, page: Page, name: str, clear_all_count: int = 0):
        menu = page.locator(f"#toolbar-{name} .toolbar-menu")
        self.assertEqual(menu.count(), 2 if name == "wanted" else 1)
        expected = (
            [["全选", "清本页", f"清全部 ({clear_all_count})", "反选", "导出本页选中编号"],
             ["手动刷新", "添加车牌"]]
            if name == "wanted" else [["刷新库", "补齐缺失"]]
        )
        for i, details in enumerate(menu.all()):
            summary = details.locator("summary")
            summary.click()
            expect(details).to_have_js_property("open", True)
            content = details.locator(".toolbar-menu-content")
            expect(content.locator("button")).to_have_text(expected[i])
            self.in_viewport(page, content, vertical=True)
            for button in content.locator("button").all():
                self.in_viewport(page, button, vertical=True)
                # Check real hit-testing / actionability without triggering a job.
                if button.is_enabled():
                    button.click(trial=True)
            page.keyboard.press("Escape")
            expect(details).to_have_js_property("open", False)
            expect(summary).to_be_focused()
            # Reopen and verify outside click closes it as well.
            summary.click()
            page.locator(".masthead h1").click()
            expect(details).to_have_js_property("open", False)

    def layout_case(self, name: str, width: int):
        height = 640 if width <= 320 else 844 if width < 600 else 900
        with self.session(width, height=height, touch=width < 600) as (page, _):
            self.open_page(page, name)
            self.assert_layout(page, name, width)
            self.assert_menus(page, name)

    def foldable_case(self, name: str):
        # Device emulation, not a physical hinge/dual-segment simulator. Keep one
        # context/page so local state & responsive CSS really survive viewport changes.
        with self.session(390, height=844, touch=True) as (page, mock):
            self.open_page(page, name)
            self.assertTrue(page.evaluate("matchMedia('(hover: none) and (pointer: coarse)').matches"))
            if name == "wanted":
                page.locator("#grid .card input").first.check()
                expect(page.locator("#page-sel-count")).to_have_text("1")
                selected_count = 1
            else:
                selected_count = 0
            for width, height in ((390, 844), (840, 900), (1100, 900), (1440, 1000), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.assertTrue(page.evaluate("matchMedia('(hover: none) and (pointer: coarse)').matches"))
                self.assert_layout(page, name, width)
                self.assert_menus(page, name, clear_all_count=selected_count)
                toolbar = page.locator(f"#toolbar-{name}")
                for selector in (".search-tools input", ".nsfw-toggle", ".month-trigger",
                                 ".toolbar-menu > summary"):
                    for control in toolbar.locator(selector).all():
                        box = control.bounding_box()
                        self.assertGreaterEqual(box["height"], 44 - TOLERANCE, selector)
                # At >1280px touch, the coarse-pointer rule must still apply.
                self.assertEqual(
                    toolbar.locator(".month-trigger").evaluate("e => getComputedStyle(e).touchAction"),
                    "manipulation",
                )
                if name == "wanted":
                    expect(page.locator("#grid .card input").first).to_be_checked()
                    expect(page.locator("#btn-scrape")).to_be_enabled()
                    self.in_viewport(page, page.locator(".selection-actions"), vertical=True)
            if name == "wanted":
                self.assertEqual(mock.count("POST", "/api/scrape"), 0)

    def test_foldable_wanted(self):
        self.foldable_case("wanted")

    def test_foldable_library(self):
        self.foldable_case("library")

    def test_wanted_selection_and_search(self):
        with self.session(280, touch=True) as (page, mock):
            self.open_page(page, "wanted")
            scrape = page.locator("#btn-scrape")
            expect(scrape).to_be_disabled()
            expect(page.locator(".selection-actions")).to_be_hidden()
            search = page.locator("#search")
            search.fill("DEMO-001")
            expect(page.locator("#grid .card:visible")).to_have_count(1)
            # A list request must have actually completed (not just local CSS filtering).
            expect(page.locator("#grid .card")).to_have_count(1)
            batch_menu = page.locator("#toolbar-wanted .toolbar-menu").first
            batch_menu.locator("summary").click()
            page.locator("#btn-all").click()
            expect(batch_menu).to_have_js_property("open", False)
            expect(page.locator("#page-sel-count")).to_have_text("1")
            expect(scrape).to_be_enabled()
            self.in_viewport(page, page.locator(".selection-actions"), vertical=True)
            self.in_viewport(page, scrape, vertical=True)
            # Clearing the selection hides the fixed shelf and disables the scrape button.
            batch_menu.locator("summary").click()
            page.locator("#btn-none").click()
            expect(scrape).to_be_disabled()
            expect(page.locator(".selection-actions")).to_be_hidden()
            search.fill("")
            expect(page.locator("#grid .card")).to_have_count(CARD_COUNT)
            self.assertEqual(mock.count("POST", "/api/scrape"), 0)

    def test_wanted_batch_add_progress(self):
        with self.session(280, touch=True) as (page, mock):
            self.open_page(page, "wanted")
            menu = page.locator("#toolbar-wanted .toolbar-menu").last
            summary = menu.locator("summary")
            summary.click()
            page.locator("#btn-add-code").click()
            expect(menu).to_have_js_property("open", False)
            dialog = page.get_by_role("dialog", name="添加车牌")
            expect(dialog).to_be_visible()
            self.in_viewport(page, dialog, vertical=True)
            input_box = page.locator("#add-code-input")
            expect(input_box).to_be_focused()
            submit = dialog.get_by_role("button", name="开始抓取")
            submit.click()
            expect(page.locator("#add-code-error")).to_be_visible()
            expect(input_box).to_have_attribute("aria-invalid", "true")
            self.assertEqual(mock.count("POST", "/api/wanted/batch-add"), 0)
            input_box.fill("fixture-901\nFIXTURE902 fixture-901")
            with page.expect_request(f"{ORIGIN}/api/wanted/batch-add") as req:
                submit.click()
            self.assertEqual(req.value.method, "POST")
            self.assertEqual(req.value.post_data_json, {"codes": NEW_CODES})
            status = page.locator("#last-refresh")
            expect(dialog).to_be_hidden()
            expect(menu).to_have_js_property("open", False)
            expect(status).to_contain_text("抓取中… (2 部)")
            expect(status).to_have_class(re.compile(r"\bis-running\b"))
            self.in_viewport(page, status, vertical=True)
            summary.click()
            expect(page.locator("#btn-add-code")).to_be_disabled()
            page.keyboard.press("Escape")
            mock.finish_batch()
            expect(page.locator("#grid .card")).to_have_count(CARD_COUNT + 2)
            expect(status).to_be_hidden()
            summary.click()
            expect(page.locator("#btn-add-code")).to_be_enabled()
            expect(page.locator("#btn-add-code")).to_have_text("添加车牌")
            self.assertEqual(mock.count("POST", "/api/wanted/batch-add"), 1)

    def test_wanted_manual_refresh_progress(self):
        with self.session(390, touch=True) as (page, mock):
            self.open_page(page, "wanted")
            menu = page.locator("#toolbar-wanted .toolbar-menu").last
            menu.locator("summary").click()
            with page.expect_response(f"{ORIGIN}/api/wanted/refresh"):
                page.locator("#btn-refresh").click()
            expect(menu).to_have_js_property("open", False)
            status = page.locator("#last-refresh")
            expect(status).to_contain_text("1/4")
            expect(status).to_contain_text("DEMO-001")
            self.in_viewport(page, status, vertical=True)
            mock.refresh = mock.running_refresh(done=3)
            expect(status).to_contain_text("3/4")
            menu.locator("summary").click()
            expect(page.locator("#btn-refresh")).to_be_disabled()
            page.keyboard.press("Escape")
            mock.refresh = {**mock.running_refresh(done=4), "status": "done", "phase": "done"}
            expect(status).to_contain_text("上次刷新：完成")
            menu.locator("summary").click()
            expect(page.locator("#btn-refresh")).to_be_enabled()
            self.assertEqual(mock.count("POST", "/api/wanted/refresh"), 1)

    def check_first_card_and_scrape(self, page: Page):
        page.locator("#grid .card input").first.check()
        expect(page.locator("#btn-scrape")).to_be_enabled()
        with page.expect_response(f"{ORIGIN}/api/scrape") as submitted:
            page.locator("#btn-scrape").click()
        self.assertEqual(submitted.value.request.post_data_json, {"codes": ["DEMO-001"]})

    def test_wanted_scrape_no_work_resets_buttons(self):
        """outcome=no_work（全部本地已存在，没有 job_id）：不提示已提交、不轮询、按钮复位。"""
        with self.session(390, touch=True) as (page, mock):
            self.open_page(page, "wanted")
            mock.scrape_response = {"outcome": "no_work",
                                    "error": "全部 1 个车牌本地已存在，无需抓取",
                                    "skipped": ["DEMO-001"]}
            self.check_first_card_and_scrape(page)
            scrape = page.locator("#btn-scrape")
            expect(page.locator("#toast")).to_contain_text("全部 1 个车牌本地已存在")
            expect(page.locator("#toast")).not_to_contain_text("已提交")
            expect(scrape).to_be_enabled()
            expect(scrape).to_have_text("抓取本页选中项")
            expect(page.locator("#panel")).not_to_have_class(re.compile(r"\bopen\b"))
            page.wait_for_timeout(1300)  # 超过一个轮询间隔
            self.assertEqual(mock.count("GET", "/api/job/"), 0)
            self.assertFalse(any(p.startswith("/api/job/") for _, p in mock.calls))
            # 复位后可以立刻再提交另一批
            mock.scrape_response = {"job_id": "fixture-2", "total": 1, "scrape_total": 1,
                                    "cached_count": 0, "skipped": []}
            mock.job_snapshots = [scrape_job("fixture-2", "done", items=[
                {"code": "DEMO-001", "status": "ok", "magnet": "magnet:?xt=urn:btih:1"}])]
            with page.expect_response(f"{ORIGIN}/api/job/fixture-2"):
                scrape.click()
            expect(page.locator("#panel")).to_have_class(re.compile(r"\bopen\b"))
            expect(page.locator("#prog-label")).to_contain_text("完成：成功 1 / 1")

    def test_wanted_job_saving_then_save_failed_retry(self):
        """running → saving（仍进行中）→ done + save_failed：醒目提示、重试保存、汇总常驻。"""
        with self.session(390, touch=True) as (page, mock):
            # NAS 配置在页面初始化时读取（loadZspaceStatus），要在 open_page 之前设置，
            # 否则「发送到NAS」始终按"未配置"禁用
            mock.zspace_status = {"configured": True, "default_download_path": "/pool/dl"}
            self.open_page(page, "wanted")
            pending = [{"code": "DEMO-001", "status": "pending"}, {"code": "DEMO-002", "status": "pending"}]
            mock.scrape_response = {"job_id": "fixture-1", "total": 2, "scrape_total": 1,
                                    "cached_count": 1, "skipped": ["DEMO-003"]}
            mock.job_snapshots = [
                scrape_job("fixture-1", "running", items=pending, current="DEMO-001"),
                scrape_job("fixture-1", "saving", items=[
                    {"code": "DEMO-001", "status": "ok", "magnet": "magnet:?xt=urn:btih:1"},
                    {"code": "DEMO-002", "status": "no_magnet"}]),
                scrape_job("fixture-1", "done", error="磁盘已满", save_failed=True, items=[
                    {"code": "DEMO-001", "status": "ok", "magnet": "magnet:?xt=urn:btih:1"},
                    {"code": "DEMO-002", "status": "failed"}]),
            ]
            mock.save_response = {"ok": True, "job": scrape_job("fixture-1", "done", items=[
                {"code": "DEMO-001", "status": "ok", "magnet": "magnet:?xt=urn:btih:1"},
                {"code": "DEMO-002", "status": "failed"}])}
            self.check_first_card_and_scrape(page)
            scrape = page.locator("#btn-scrape")
            expect(page.locator("#panel")).to_have_class(re.compile(r"\bopen\b"))
            expect(scrape).to_be_disabled()
            expect(scrape).to_have_text("抓取中…")
            expect(page.locator("#prog-label")).to_contain_text("正在抓取 DEMO-001")
            expect(page.locator("#job-summary")).to_be_hidden()
            expect(page.locator("#btn-send-zspace")).to_be_disabled()
            # saving：不能当完成
            expect(page.locator("#prog-label")).to_have_text("正在保存结果…")
            expect(scrape).to_be_disabled()
            expect(scrape).to_have_text("抓取中…")
            expect(page.locator("#btn-retry")).to_be_disabled()
            # done + save_failed
            expect(page.locator("#job-alert")).to_be_visible()
            expect(page.locator("#job-alert-text")).to_have_text("结果保存失败：磁盘已满")
            expect(page.locator("#job-summary")).to_have_text(
                "选中 3 · 本地跳过 1 · 缓存 0 · 成功 1 · 无磁力 0 · 失败 1")
            expect(scrape).to_be_enabled()
            expect(scrape).to_have_text("抓取本页选中项")
            retry = page.locator("#btn-save-retry")
            expect(retry).to_be_enabled()
            self.in_viewport(page, retry, vertical=True)
            expect(page.locator("#btn-send-zspace")).to_be_disabled()
            expect(page.locator("#btn-retry")).to_have_text("重试失败项 (1)")  # 不含 local_skip
            # 复制磁力仍可用（items 已在内存）
            expect(page.locator("#btn-copy-all")).to_be_enabled()
            with page.expect_response(f"{ORIGIN}/api/job/fixture-1/save") as saved:
                retry.click()
            self.assertEqual(saved.value.request.method, "POST")
            expect(page.locator("#job-alert")).to_be_hidden()
            expect(page.locator("#toast")).to_contain_text("结果已重新保存")
            expect(page.locator("#btn-send-zspace")).to_be_enabled()
            self.assertEqual(mock.count("POST", "/api/job/fixture-1/save"), 1)

    def test_wanted_refresh_poll_recovers_then_stops(self):
        """刷新轮询失败不再静默：显示重连中、恢复后继续；连续 10 次后停止并复位按钮。"""
        with self.session(390, touch=True) as (page, mock):
            self.open_page(page, "wanted")
            menu = page.locator("#toolbar-wanted .toolbar-menu").last
            menu.locator("summary").click()
            mock.refresh_failures = 2
            with page.expect_response(f"{ORIGIN}/api/wanted/refresh"):
                page.locator("#btn-refresh").click()
            status = page.locator("#last-refresh")
            expect(status).to_have_text("状态未知，重连中…")
            expect(status).to_have_class(re.compile(r"\bis-stale\b"))
            expect(page.locator("#btn-refresh")).to_be_disabled()
            # 失败两次后恢复：继续正常显示进度（不需要重新点「手动刷新」）
            mock.refresh = mock.running_refresh(done=3)
            expect(status).to_contain_text("3/4")
            mock.refresh = {**mock.running_refresh(done=4), "status": "done", "phase": "done"}
            expect(status).to_contain_text("上次刷新：完成")
            expect(page.locator("#btn-refresh")).to_be_enabled()
            # 连续 10 次失败：停止重连并复位按钮（刷新任务在服务端可能仍在跑，用户可重新触发）
            mock.refresh = mock.running_refresh(done=1)
            mock.refresh_failures = 10
            menu.locator("summary").click()  # 上一次点击「手动刷新」后菜单已自动收起
            with page.expect_response(f"{ORIGIN}/api/wanted/refresh"):
                page.locator("#btn-refresh").click()
            expect(status).to_have_text("状态未知，重连中…")
            expect(status).to_have_text(re.compile("已停止重连"), timeout=15000)
            expect(page.locator("#btn-refresh")).to_be_enabled()
            expect(page.locator("#toast")).to_contain_text("获取刷新状态失败")
            self.assertEqual(mock.refresh_failures, 0)
            self.assertEqual(mock.count("POST", "/api/wanted/refresh"), 2)

    def test_wanted_organize_preview_confirm(self):
        """点徽章先预演 → 确认框（聚焦取消）→ Esc 取消不执行 → 确认后先复核（计划一致）→ 只发一次真实请求。"""
        with self.session(1280) as (page, mock):
            mock.nas_codes = {"configured": True, "downloading": [], "completed": ["DEMO-001"]}
            # 样例与后端契约共用：数字由 tests/unit 对照真实 organize_movie() 校验
            dest = r"Z:\lib\2025-01\DEMO-001 Fixture 00 标题"
            mock.organize = organize_payloads(dest)
            self.open_page(page, "wanted")
            badge = page.locator('.nas-badge.clickable[data-code="DEMO-001"]')
            expect(badge).to_have_attribute("aria-label", "预览整理 DEMO-001")
            expect(badge).to_have_attribute("type", "button")
            badge.focus()
            with page.expect_response(lambda r: urlsplit(r.url).path == "/api/wanted/DEMO-001/organize"
                                      and "dry_run=true" in r.url):
                badge.click()
            dialog = page.get_by_role("dialog", name="预览整理 · DEMO-001")
            expect(dialog).to_be_visible()
            self.in_viewport(page, dialog, vertical=True)
            expect(page.locator("#organize-cancel")).to_be_focused()
            expect(dialog).to_contain_text("预计移动 1 个正片到 2025-01/DEMO-001 Fixture 00 标题")
            expect(dialog).to_contain_text("复制 3 个资料文件")
            expect(dialog).to_contain_text("下载目录含 1 个未下完的 .part")
            expect(dialog).to_contain_text("其它车牌 DEMO-009")
            expect(page.locator("#organize-body ol li")).to_have_count(2)
            expect(badge).to_be_disabled()
            self.assertEqual(mock.organize_calls, ["dry"])
            # Esc = 取消：不执行真实整理，焦点回到徽章
            page.keyboard.press("Escape")
            expect(dialog).not_to_be_visible()
            expect(badge).to_be_enabled()
            expect(badge).to_be_focused()
            expect(badge).to_have_text("✅ 已下载 · 整理")
            self.assertEqual(mock.organize_calls, ["dry"])
            # 键盘也能触发（按钮可聚焦）；确认 → 一次真实请求 → 卡片变「已整理」
            page.keyboard.press("Enter")
            expect(dialog).to_be_visible()
            confirm = page.locator("#organize-ok")
            self.in_viewport(page, confirm, vertical=True)
            with page.expect_response(lambda r: urlsplit(r.url).path == "/api/wanted/DEMO-001/organize"
                                      and "dry_run" not in r.url) as applied:
                confirm.click()
            self.assertEqual(applied.value.request.method, "POST")
            expect(dialog).not_to_be_visible()
            # 预览 → Esc 取消 → 再预览 → 确认后复核（第 3 次 dry_run，计划一致）→ 真实请求
            self.assertEqual(mock.organize_calls, ["dry", "dry", "dry", "real"])
            expect(page.locator("#toast")).to_contain_text("DEMO-001 整理完成")
            expect(page.locator('.card[data-code="DEMO-001"] .nas-badge.organized')).to_have_text("📁 已整理")
            expect(page.locator('.card[data-code="DEMO-001"] .nas-badge.clickable')).to_have_count(0)
            expect(page.locator(".card[data-code='DEMO-001'] input")).to_be_focused()

    def test_wanted_organize_recheck_requires_new_confirm(self):
        """确认后先重新预演：计划和用户看到的不一致就不执行，展示最新计划并要求重新确认。"""
        with self.session(1280) as (page, mock):
            mock.nas_codes = {"configured": True, "downloading": [], "completed": ["DEMO-001"]}
            dest = r"Z:\lib\2025-01\DEMO-001 Fixture 00 标题"
            payloads = organize_payloads(dest)
            seen = payloads["dry"]
            # 复核时的最新计划：正片已被别的任务搬走
            latest = {**seen, "videos_moved": 0, "warning": "正片已被其它任务搬走",
                      "plan": ["[wait] 下载项里没有合格正片，不会搬任何视频"]}
            mock.organize = payloads
            mock.organize_dry_queue = [seen, latest, latest]
            self.open_page(page, "wanted")
            badge = page.locator('.nas-badge.clickable[data-code="DEMO-001"]')
            badge.click()
            dialog = page.get_by_role("dialog", name="预览整理 · DEMO-001")
            expect(dialog).to_be_visible()
            expect(dialog).to_contain_text("预计移动 1 个正片到 2025-01/DEMO-001 Fixture 00 标题")
            page.locator("#organize-ok").click()
            # 复核发现计划变了：不执行，展示最新计划与提示，等用户重新确认
            expect(dialog).to_contain_text("计划有变化，已按最新情况更新，请重新确认")
            expect(dialog).to_contain_text("预计移动 0 个正片到")
            expect(dialog).to_contain_text("正片已被其它任务搬走")
            expect(page.locator("#organize-ok")).to_be_enabled()
            self.assertEqual(mock.organize_calls, ["dry", "dry"], "计划有变化时不能执行")
            self.assertEqual(mock.count("POST", "/api/wanted/DEMO-001/organize"), 2)
            expect(badge).to_be_disabled()
            # 重新确认 → 再复核一次（与展示的一致）→ 才发真实请求
            page.locator("#organize-ok").click()
            expect(dialog).not_to_be_visible()
            self.assertEqual(mock.organize_calls, ["dry", "dry", "dry", "real"])
            self.assertEqual(mock.organize_dry_queue, [])

    def test_wanted_delete_confirm_default_marks_only(self):
        """删除候选改为确认框：默认只标记（请求不带 remove_assets），勾选后才清素材；
        取消 / Esc 不发请求；不能删素材时显示原因、没有勾选项。"""
        with self.session(1280) as (page, mock):
            folder = r"Z:\mw\DEMO-001 Fixture 00 标题"
            preview = {"code": "DEMO-001", "title": "Fixture 00 标题", "record_exists": True,
                       "already_deleted": False, "folder": folder, "file_count": 7,
                       "can_remove_assets": True, "reason": None}
            entry = next(m for m in mock.wanted if m["code"] == "DEMO-001")
            marked = {"code": "DEMO-001", "ok": False, "record_marked": True,
                      "folder_deleted": False, "assets_removed": False,
                      "remove_assets_requested": False, "error": None,
                      "deleted_at": "2025-01-16T10:00:00",
                      "movie": {**entry, "_status": "deleted", "_deleted_at": "2025-01-16T10:00:00"}}
            mock.delete_preview, mock.delete_result = preview, marked
            self.open_page(page, "wanted")
            btn = page.locator('.delete-btn[data-code="DEMO-001"]')
            with page.expect_response(lambda r: urlsplit(r.url).path == "/api/wanted/DEMO-001/delete-preview"):
                btn.click()
            dialog = page.get_by_role("dialog", name="删除候选 · DEMO-001")
            expect(dialog).to_be_visible()
            self.in_viewport(page, dialog, vertical=True)
            expect(dialog).to_contain_text("将把 DEMO-001 Fixture 00 标题 从候选中移出")
            expect(dialog).to_contain_text("同时删除素材目录")
            expect(dialog).to_contain_text("7 个文件")
            expect(page.locator("#delete-remove-assets")).not_to_be_checked()
            expect(page.locator("#delete-cancel")).to_be_focused()
            expect(btn).to_be_disabled()
            # Esc = 取消：不发删除请求，焦点回到删除按钮
            page.keyboard.press("Escape")
            expect(dialog).not_to_be_visible()
            expect(btn).to_be_enabled()
            expect(btn).to_be_focused()
            self.assertEqual(mock.delete_calls, [])
            # 不勾选 → 只标记：请求不带 remove_assets
            btn.click()
            expect(dialog).to_be_visible()
            page.locator("#delete-ok").click()
            expect(dialog).not_to_be_visible()
            self.assertEqual(mock.delete_calls, ["mark"], "默认只标记")
            self.assertEqual(mock.count("GET", "/api/wanted/DEMO-001/delete-preview"), 2)
            expect(page.locator("#toast")).to_contain_text("DEMO-001 已标记为已删除（文件未动）")
            card = page.locator(".card[data-code='DEMO-001']")
            expect(card.locator(".local-badge.warn", has_text="已删除")).to_have_count(1)
            expect(card.locator(".delete-btn")).to_have_count(0)
            expect(card.locator("input[type=checkbox]")).to_be_focused()
            # 勾选「同时删除素材目录」→ 请求带 remove_assets=true
            entry2 = next(m for m in mock.wanted if m["code"] == "DEMO-002")
            mock.delete_preview = {**preview, "code": "DEMO-002", "title": "Fixture 01 标题"}
            mock.delete_result = {**marked, "code": "DEMO-002", "assets_removed": True,
                                  "folder_deleted": True, "remove_assets_requested": True,
                                  "folder": "DEMO-002 Fixture 01 标题",
                                  "movie": {**entry2, "_status": "deleted"}}
            btn2 = page.locator('.delete-btn[data-code="DEMO-002"]')
            btn2.click()
            expect(page.get_by_role("dialog", name="删除候选 · DEMO-002")).to_be_visible()
            page.locator("#delete-remove-assets").check()
            page.locator("#delete-ok").click()
            expect(page.get_by_role("dialog", name="删除候选 · DEMO-002")).not_to_be_visible()
            self.assertEqual(mock.delete_calls, ["mark", "remove"])
            # 不能删素材（含视频）：显示原因，没有勾选项
            mock.delete_preview = {**preview, "code": "DEMO-003", "title": "Fixture 02 标题",
                                   "can_remove_assets": False,
                                   "reason": "目录 DEMO-003 内含视频文件，不会删除"}
            page.locator('.delete-btn[data-code="DEMO-003"]').click()
            blocked = page.get_by_role("dialog", name="删除候选 · DEMO-003")
            expect(blocked).to_be_visible()
            expect(blocked).to_contain_text("内含视频文件，不会删除")
            expect(page.locator("#delete-remove-assets")).to_have_count(0)
            page.locator("#delete-cancel").click()
            expect(blocked).not_to_be_visible()
            self.assertEqual(mock.delete_calls, ["mark", "remove"])

    def test_wanted_selection_scope_clear_page_vs_all(self):
        """「清本页」只清当前页；「清全部 (N)」清跨页集合；全部 > 本页时提示作用范围。"""
        with self.session(390, touch=True) as (page, mock):
            page.add_init_script(
                "localStorage.setItem('jav-gallery-selection', JSON.stringify(['HIDDEN-001']))")
            self.open_page(page, "wanted")
            expect(page.locator("#sel-count")).to_have_text("1")
            expect(page.locator("#page-sel-count")).to_have_text("0")
            hint = page.locator("#sel-scope-hint")
            expect(hint).to_be_visible()
            expect(hint).to_have_text("导出/抓取只作用于本页")
            expect(page.locator(".selection-actions .count")).to_contain_text("已选 本页 0 / 全部 1")
            expect(page.locator("#btn-scrape")).to_be_disabled()  # 本页没有选中
            menu = page.locator("#toolbar-wanted .toolbar-menu").first
            menu.locator("summary").click()
            clear_all = page.locator("#btn-none-all")
            expect(clear_all).to_have_text("清全部 (1)")
            expect(clear_all).to_be_enabled()
            page.locator("#btn-all").click()
            expect(page.locator("#page-sel-count")).to_have_text(str(CARD_COUNT))
            expect(page.locator("#sel-count")).to_have_text(str(CARD_COUNT + 1))
            menu.locator("summary").click()
            expect(clear_all).to_have_text(f"清全部 ({CARD_COUNT + 1})")
            page.locator("#btn-none").click()
            expect(page.locator("#page-sel-count")).to_have_text("0")
            expect(page.locator("#sel-count")).to_have_text("1")  # 跨页的保留
            expect(page.locator("#grid .card input:checked")).to_have_count(0)
            menu.locator("summary").click()
            page.locator("#btn-none-all").click()
            expect(page.locator("#sel-count")).to_have_text("0")
            expect(clear_all).to_have_text("清全部 (0)")
            expect(hint).to_be_hidden()
            expect(page.locator(".selection-actions")).to_be_hidden()
            self.assertEqual(page.evaluate("localStorage.getItem('jav-gallery-selection')"), "[]")
            self.assertEqual(mock.count("POST", "/api/scrape"), 0)

    def test_wanted_nas_unavailable_notice_and_meta_only_badge(self):
        """nas_status=unavailable 常驻提示（可关闭，下次 load 重判）；local_meta_only 徽章。"""
        with self.session(390, touch=True) as (page, mock):
            mock.nas_status = "unavailable"
            mock.wanted[1]["local_meta_only"] = True
            mock.wanted[2]["local_meta_only"] = True
            mock.wanted[2]["local_exists"] = True  # 有正片 → 不显示「仅资料」
            self.open_page(page, "wanted")
            notice = page.locator("#nas-notice")
            expect(notice).to_be_visible()
            expect(notice).to_contain_text("NAS 状态暂不可用")
            self.in_viewport(page, notice, vertical=True)
            close = page.locator("#nas-notice-close")
            self.assertGreaterEqual(close.bounding_box()["height"], 40 - TOLERANCE)
            meta = page.locator('.card[data-code="DEMO-002"] .local-badge.meta-only')
            expect(meta).to_have_text("📄 仅资料")
            expect(meta).to_have_attribute("title", "本地库只有元数据，未找到正片")
            expect(page.locator('.card[data-code="DEMO-002"] .nas-badge')).to_have_count(0)
            expect(page.locator('.card[data-code="DEMO-003"] .local-badge.meta-only')).to_have_count(0)
            expect(page.locator('.card[data-code="DEMO-003"] .nas-badge.organized')).to_have_count(1)
            close.click()
            expect(notice).to_be_hidden()
            page.locator('#w-status-filter [data-status="none"]').click()  # 触发 load()
            expect(notice).to_be_visible()
            mock.nas_status = "ok"
            page.locator('#w-status-filter [data-status=""]').click()
            expect(notice).to_be_hidden()

    def test_library_rescan_progress(self):
        with self.session(390, touch=True) as (page, mock):
            self.open_page(page, "library")
            menu = page.locator("#toolbar-library .toolbar-menu")
            summary = menu.locator("summary")
            status = page.locator("#lib-status")
            summary.click()
            with page.expect_response(f"{ORIGIN}/api/library/rescan"):
                page.locator("#btn-lib-rescan").click()
            expect(menu).to_have_js_property("open", False)
            expect(status).to_contain_text("正在扫描 3/20")
            self.in_viewport(page, status, vertical=True)
            summary.click()
            expect(page.locator("#btn-lib-rescan")).to_be_disabled()
            page.keyboard.press("Escape")
            mock.scanning = False
            expect(status).to_contain_text("共 20 部")
            summary.click()
            expect(page.locator("#btn-lib-rescan")).to_be_enabled()
            self.assertEqual(mock.count("POST", "/api/library/rescan"), 1)

    def test_library_backfill_stop_and_indicator(self):
        with self.session(280, touch=True) as (page, mock):
            self.open_page(page, "library")
            menu = page.locator("#toolbar-library .toolbar-menu")
            summary = menu.locator("summary")
            btn = page.locator("#btn-lib-backfill")
            status = page.locator("#lib-status")
            summary.click()
            with page.expect_response(f"{ORIGIN}/api/library/backfill"):
                btn.click()
            expect(menu).to_have_js_property("open", True)  # critical PR #43 regression
            expect(btn).to_have_text("停止")
            expect(btn).to_be_enabled()
            expect(status).to_contain_text("补齐中 1/4")
            expect(status).to_contain_text("DEMO-002")
            self.in_viewport(page, btn, vertical=True)
            self.in_viewport(page, status, vertical=True)
            page.keyboard.press("Escape")
            expect(menu).to_have_js_property("open", False)
            expect(menu).to_have_class(re.compile(r"\bhas-running\b"))
            dot = summary.evaluate("""e => {
                const s = getComputedStyle(e, '::before');
                return {content: s.content, w: parseFloat(s.width), h: parseFloat(s.height)};
            }""")
            self.assertNotIn(dot["content"], ("none", "normal"))
            self.assertGreater(dot["w"], 0)
            self.assertGreater(dot["h"], 0)
            mock.backfill = mock.backfill_job(done=2)
            expect(status).to_contain_text("补齐中 2/4")
            # Normal /status poll must not overwrite the running job progress.
            with page.expect_response(f"{ORIGIN}/api/library/status") as normal_status:
                pass
            normal_status.value.finished()
            # Give the fetch/JSON continuation and DOM rendering a chance to run.
            page.evaluate("new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
            expect(status).to_contain_text("补齐中 2/4")
            expect(menu).to_have_js_property("open", False)
            summary.click()
            expect(btn).to_have_text("停止")
            with page.expect_response(f"{ORIGIN}/api/library/backfill-cancel") as cancelled:
                btn.click()
            self.assertEqual(cancelled.value.request.method, "POST")
            self.assertTrue(mock.cancel_requested)
            expect(menu).to_have_js_property("open", True)
            expect(btn).to_have_text("停止")  # signal sent, job not yet ended
            mock.backfill = mock.backfill_job(status="done", done=2)
            expect(btn).to_have_text("补齐缺失")
            expect(btn).to_be_enabled()
            expect(menu).not_to_have_class(re.compile(r"\bhas-running\b"))
            self.assertIn(summary.evaluate("e => getComputedStyle(e, '::before').content"),
                          ("none", "normal"))
            expect(page.locator("#toast")).to_contain_text("全库补齐完成")
            self.assertEqual(mock.count("POST", "/api/library/backfill"), 1)
            self.assertEqual(mock.count("POST", "/api/library/backfill-cancel"), 1)

    def test_library_running_job_on_reload(self):
        with self.session(390, touch=True) as (page, mock):
            mock.backfill = mock.backfill_job(done=2)
            self.open_page(page, "library", check_library_status=False)
            menu = page.locator("#toolbar-library .toolbar-menu")
            expect(menu).to_have_class(re.compile(r"\bhas-running\b"))
            expect(page.locator("#lib-status")).to_contain_text("补齐中 2/4")
            page.reload(wait_until="domcontentloaded")
            expect(menu).to_have_class(re.compile(r"\bhas-running\b"))
            expect(menu).to_have_js_property("open", False)
            menu.locator("summary").click()
            expect(page.locator("#btn-lib-backfill")).to_have_text("停止")
            self.assertEqual(mock.count("POST", "/api/library/backfill"), 0)

    def month_case(self, name: str, width: int):
        with self.session(width, touch=width < 600) as (page, mock):
            self.open_page(page, name)
            prefix = "w-" if name == "wanted" else ""
            trigger = page.locator(f"#btn-{prefix}month")
            label = page.locator(f"#{prefix}month-trigger-label")
            popup = page.locator(f"#{prefix}month-popup")
            previous = page.locator(f"#{prefix}year-prev")
            following = page.locator(f"#{prefix}year-next")
            year = page.locator(f"#{prefix}year-display")
            month_cells = popup.locator(".month-cell")
            expect(trigger).to_have_attribute("aria-controls", f"{prefix}month-popup")
            expect(trigger).to_have_attribute("aria-expanded", "false")
            expect(popup).to_be_hidden()
            expect(label).to_have_text("全部月份")
            trigger.focus()
            page.keyboard.press("Enter")
            expect(trigger).to_have_attribute("aria-expanded", "true")
            expect(popup).to_be_visible()
            self.in_viewport(page, popup, vertical=True)
            expect(month_cells).to_have_count(12)
            expect(year).to_have_text("2025 年")
            expect(following).to_be_disabled()
            expect(month_cells.nth(0)).to_be_enabled()
            expect(month_cells.nth(0).locator(".month-count")).to_have_text("7")
            expect(month_cells.nth(1)).to_be_disabled()
            previous.click()
            expect(year).to_have_text("2024 年")
            expect(previous).to_be_disabled()
            following.click()
            expect(year).to_have_text("2025 年")
            page.keyboard.press("Escape")
            expect(popup).to_be_hidden()
            expect(trigger).to_have_attribute("aria-expanded", "false")
            expect(trigger).to_be_focused()

            trigger.click()
            previous.click()
            with page.expect_response(lambda r: (
                urlsplit(r.url).path == f"/api/{name}"
                and parse_qs(urlsplit(r.url).query).get("month") == ["2024-12"]
            )):
                month_cells.nth(11).click()
            expect(popup).to_be_hidden()
            expect(trigger).to_be_focused()
            expect(trigger).to_have_attribute("aria-expanded", "false")
            expect(label).to_have_text("2024 年 12 月")
            expect(page.locator("#grid .card")).to_have_count(7)
            self.assertEqual(parse_qs(urlsplit(page.url).query).get("month"), ["2024-12"])
            trigger.click()
            expect(month_cells.nth(11)).to_have_class(re.compile(r"\bactive\b"))
            page.locator(f"#{prefix}month-unknown").click()
            expect(label).to_have_text("未知月份")
            expect(page.locator("#grid .card")).to_have_count(6)
            self.assertEqual(parse_qs(urlsplit(page.url).query).get("month"), ["unknown"])
            trigger.click()
            page.locator(f"#{prefix}month-clear").click()
            expect(label).to_have_text("全部月份")
            expect(page.locator("#grid .card")).to_have_count(CARD_COUNT)
            self.assertNotIn("month", parse_qs(urlsplit(page.url).query))
            trigger.click()
            page.locator(".masthead h1").click()
            expect(popup).to_be_hidden()
            expect(trigger).to_have_attribute("aria-expanded", "false")
            self.assertEqual(mock.count("POST", "/api/wanted/refresh"), 0)

    def theme_case(self, name: str, width: int):
        with self.session(width, touch=width < 600) as (page, _):
            self.open_page(page, name)
            # Observe resolved computed styles, not just token declarations.
            def styles():
                return page.evaluate("""() => {
                    const style = s => getComputedStyle(document.querySelector(s));
                    return {
                        background: style('body').backgroundColor,
                        text: style('body').color,
                        card: style('#grid .card').backgroundColor,
                        cardText: style('#grid .card .name').color,
                        scheme: style(':root').colorScheme,
                    };
                }""")

            light = styles()
            page.emulate_media(color_scheme="dark")
            self.assertTrue(page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches"))
            dark = styles()
            for key in ("background", "text", "card", "cardText"):
                self.assertNotEqual(light[key], dark[key], f"{key} must respond to system theme")
            self.assertIn("dark", light["scheme"])
            self.assertGreater(luminance(light["background"]), luminance(dark["background"]))
            for theme in (light, dark):
                self.assertGreaterEqual(contrast(theme["background"], theme["text"]), 4.5)
                self.assertGreaterEqual(contrast(theme["card"], theme["cardText"]), 4.5)
            self.assert_layout(page, name, width)
            self.assert_menus(page, name)
            page.emulate_media(color_scheme="light")
            self.assertEqual(styles(), light)

    def test_poster_blur_persists_across_navigation(self):
        with self.session(390, touch=True) as (page, _):
            self.open_page(page, "wanted")
            toggle = page.locator("#btn-nsfw-w")
            cover = page.locator("#grid .cover").first
            expect(toggle).to_have_attribute("aria-pressed", "true")
            self.assertIn("blur(", cover.evaluate("e => getComputedStyle(e).filter"))
            toggle.click()
            expect(toggle).to_have_attribute("aria-pressed", "false")
            self.assertEqual(cover.evaluate("e => getComputedStyle(e).filter"), "none")
            page.locator("#nav-library").click()
            expect(page.locator("#grid .card")).to_have_count(CARD_COUNT)
            expect(page.locator("#btn-nsfw-l")).to_have_attribute("aria-pressed", "false")
            page.reload(wait_until="domcontentloaded")
            expect(page.locator("#btn-nsfw-l")).to_have_attribute("aria-pressed", "false")
            page.locator("#btn-nsfw-l").click()
            expect(page.locator("#btn-nsfw-l")).to_have_attribute("aria-pressed", "true")
            page.locator("#nav-wanted").click()
            expect(page.locator("#btn-nsfw-w")).to_have_attribute("aria-pressed", "true")


def luminance(rgb: str) -> float:
    components = [int(c) / 255 for c in re.findall(r"\d+", rgb)[:3]]
    if len(components) != 3:
        raise AssertionError(f"Expected computed RGB color: {rgb}")
    r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
               for c in components]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


# Generate independent unittest cases (not subTests) for clear CI names and
# unique failure traces. Default args bind each matrix value at creation time.
for _name in ("wanted", "library"):
    for _width in WIDTHS:
        def _layout(self, name=_name, width=_width):
            self.layout_case(name, width)
        setattr(GalleryRegression, f"test_layout_{_name}_{_width:04d}", _layout)

    for _width in (280, 1440):
        def _month(self, name=_name, width=_width):
            self.month_case(name, width)
        setattr(GalleryRegression, f"test_month_{_name}_{_width:04d}", _month)

        def _theme(self, name=_name, width=_width):
            self.theme_case(name, width)
        setattr(GalleryRegression, f"test_theme_{_name}_{_width:04d}", _theme)


if __name__ == "__main__":
    unittest.main(verbosity=2)
