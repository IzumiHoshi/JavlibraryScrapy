"""``scraping/compat.py`` 的会话工厂行为。

重点：默认注入 ``locale="zh-CN"`` —— JavBus（javbus.com 及其 .casa 镜像）
按请求语言触发年龄门（en-US 会被 302 到 /doc/driver-verify，zh-CN 直接放行）。
这里不启动真实浏览器，只验证参数注入。
"""

from javlibraryscrapy.scraping import compat


def test_async_browser_session_injects_chinese_locale(monkeypatch):
    captured = {}

    def fake_ctor(**kwargs):
        captured.update(kwargs)
        return "session-stub"

    monkeypatch.setattr(compat, "_BrowserSessionClass", fake_ctor)

    session = compat.AsyncBrowserSession(load_dom=True, network_idle=True)

    assert session == "session-stub"
    assert captured["locale"] == "zh-CN"
    assert captured["load_dom"] is True
    assert captured["network_idle"] is True


def test_async_browser_session_keeps_explicit_locale(monkeypatch):
    captured = {}

    def fake_ctor(**kwargs):
        captured.update(kwargs)
        return "session-stub"

    monkeypatch.setattr(compat, "_BrowserSessionClass", fake_ctor)

    compat.AsyncBrowserSession(locale="en-US", headless=True)

    assert captured["locale"] == "en-US"
    assert captured["headless"] is True


def test_session_class_name_reports_real_class():
    assert compat.session_class_name() in {"AsyncStealthySession", "AsyncDynamicSession"}
