"""Scrapling 会话类的兼容层。

scrapling 0.5.3 把 ``AsyncDynamicSession`` 改名为 ``AsyncStealthySession``，
于是升级依赖后所有 ``from scrapling.fetchers import AsyncDynamicSession``
都会 ImportError —— 而且是在模块导入期就炸，导致整个 app 起不来。

这里统一提供 ``AsyncBrowserSession`` 这个名字，内部按当前安装版本挑选
可用的类，调用方不再直接 import 具体类名。这样以后 scrapling 再改名，
只需要改这一个文件。
"""

from __future__ import annotations

from typing import Any

try:  # scrapling >= 0.5.3
    from scrapling.fetchers import AsyncStealthySession as AsyncBrowserSession
except ImportError:  # 旧版本
    from scrapling.fetchers import AsyncDynamicSession as AsyncBrowserSession  # type: ignore[no-redef]

__all__ = ["AsyncBrowserSession", "session_class_name"]


def session_class_name() -> str:
    """当前生效的类名，用于日志与错误信息（便于排查版本问题）。"""
    return getattr(AsyncBrowserSession, "__name__", "AsyncBrowserSession")
