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

实现上用「继承 + 默认参数」的子类，而不是工厂函数：``AsyncBrowserSession``
仍然是类，``isinstance`` / 类型注解 / 静态检查都能正常识别。
"""

from __future__ import annotations

from typing import Any

try:  # scrapling >= 0.5.3
    from scrapling.fetchers import AsyncStealthySession as _BrowserSessionClass
except ImportError:  # 旧版本
    from scrapling.fetchers import AsyncDynamicSession as _BrowserSessionClass  # type: ignore[no-redef]

_DEFAULT_LOCALE = "zh-CN"

__all__ = ["AsyncBrowserSession", "session_class_name"]


class AsyncBrowserSession(_BrowserSessionClass):  # type: ignore[misc,valid-type]
    """浏览器会话；默认 ``locale="zh-CN"``（JavBus 年龄门需要中文）。

    显式传入 ``locale`` 时以调用方为准。
    """

    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("locale", _DEFAULT_LOCALE)
        super().__init__(**kwargs)


def session_class_name() -> str:
    """当前生效的类名，用于日志与错误信息（便于排查版本问题）。"""
    return getattr(_BrowserSessionClass, "__name__", "AsyncBrowserSession")
