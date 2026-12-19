"""Playwright tests for PR #43. Run with python -m unittest, not a live NAS."""

from __future__ import annotations

import os
import re
import tempfile
import unittest
from contextlib import contextmanager, suppress
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import Locator, Page, expect, sync_playwright

from tests.browser.fixtures import CARD_COUNT, NEW_CODES, ORIGIN, ROOT, GalleryMock, seed_fixture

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

    def assert_menus(self, page: Page, name: str):
        menu = page.locator(f"#toolbar-{name} .toolbar-menu")
        self.assertEqual(menu.count(), 2 if name == "wanted" else 1)
        expected = (
            [["全选", "清空", "反选", "导出本页选中编号"], ["手动刷新", "添加车牌"]]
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
            for width, height in ((390, 844), (840, 900), (1100, 900), (1440, 1000), (390, 844)):
                page.set_viewport_size({"width": width, "height": height})
                self.assertTrue(page.evaluate("matchMedia('(hover: none) and (pointer: coarse)').matches"))
                self.assert_layout(page, name, width)
                self.assert_menus(page, name)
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
