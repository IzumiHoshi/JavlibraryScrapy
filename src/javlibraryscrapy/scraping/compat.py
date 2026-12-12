"""Scrapling 会话类的兼容层。

scrapling 0.5.3 把 ``AsyncDynamicSession`` 改名为 ``AsyncStealthySession``，
于是升级依赖后所有 ``from scrapling.fetchers import AsyncDynamicSession``
都会 ImportError —— 而且是在模块导入期就炸，导致整个 app 起不来。

这里统一提供 ``AsyncBrowserSession`` 这个名字，内部按当前安装版本挑选
可用的类，调用方不再直接 import 具体类名。这样以后 scrapling 再改名，
只需要改这一个文件。

另外这里统一注入 ``locale="zh-CN"``：JavBus（javbus.com 及其 .casa 镜像站）
会按请求语言/地区弹年龄确认页 —— ``en-US`` 等会被 302 到
``/doc/driver-verify``，``zh-CN`` 直接放行。所有浏览器会话默认带中文 locale，
调用点就不必各自处理。

注意：``AsyncBrowserSession`` 现在是工厂函数（不是类），调用方式
``async with AsyncBrowserSession(...) as session`` 不变。
"""

from __future__ import annotations

from typing import Any

try:  # scrapling >= 0.5.3
    from scrapling.fetchers import AsyncStealthySession as _BrowserSessionClass
except ImportError:  # 旧版本
    from scrapling.fetchers import AsyncDynamicSession as _BrowserSessionClass  # type: ignore[no-redef]

_DEFAULT_LOCALE = "zh-CN"

__all__ = ["AsyncBrowserSession", "session_class_name"]


def AsyncBrowserSession(**kwargs: Any) -> Any:
    """构造浏览器会话；默认 ``locale="zh-CN"``（JavBus 年龄门需要中文）。"""
    kwargs.setdefault("locale", _DEFAULT_LOCALE)
    return _BrowserSessionClass(**kwargs)


def session_class_name() -> str:
    """当前生效的类名，用于日志与错误信息（便于排查版本问题）。"""
    return getattr(_BrowserSessionClass, "__name__", "AsyncBrowserSession")
