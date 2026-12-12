"""``scraping/compat.py`` 的会话类行为。

重点：默认注入 ``locale="zh-CN"`` —— JavBus（javbus.com 及其 .casa 镜像）
按请求语言触发年龄门（en-US 会被 302 到 /doc/driver-verify，zh-CN 直接放行）。
这里不启动真实浏览器（只构造会话对象），验证默认值与显式覆盖。
"""

from javlibraryscrapy.scraping import compat


def test_async_browser_session_is_a_class():
    base = compat._BrowserSessionClass
    assert isinstance(compat.AsyncBrowserSession, type)
    assert issubclass(compat.AsyncBrowserSession, base)


def test_default_locale_is_chinese():
    session = compat.AsyncBrowserSession(load_dom=True, headless=True)
    assert session._config.locale == "zh-CN"


def test_explicit_locale_is_kept():
    session = compat.AsyncBrowserSession(load_dom=True, locale="en-US")
    assert session._config.locale == "en-US"


def test_session_class_name_reports_real_class():
    assert compat.session_class_name() == compat._BrowserSessionClass.__name__
