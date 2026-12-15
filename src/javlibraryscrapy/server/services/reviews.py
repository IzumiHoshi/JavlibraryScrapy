"""JAVLibrary 影片评论服务：内存缓存 + 调用爬虫。

评论页需要多次请求（评论页 + 文章页，可能还有分页，例如 1 部影片 6 页
文章 ≈ 6 秒），用户点开同一部影片的评论时不应该每次重新抓。缓存按车牌
保存完整过滤结果，默认 30 分钟内复用；前端「重新抓取」传 ``force=True``
绕过缓存。缓存只存在内存里——服务重启后重新抓取，避免把会过期的网页内容
长期落盘。
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, Dict, Optional

from javlibraryscrapy.scraping.javlibrary_reviews import fetch_movie_reviews

logger = logging.getLogger("gallery.reviews")

CACHE_TTL_SECONDS = 30 * 60
MAX_CACHE_ENTRIES = 128


class ReviewsService:
    """按车牌缓存 JAVLibrary 评论抓取结果。"""

    def __init__(
        self,
        *,
        base_url: str,
        proxy: Optional[str] = None,
        ttl_seconds: int = CACHE_TTL_SECONDS,
    ):
        self.base_url = base_url
        self.proxy = proxy
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._lock = threading.Lock()
        # key = 车牌（大写） → {"expires": monotonic, "movie_id": str, "payload": dict}
        self._cache: Dict[str, Dict[str, Any]] = {}
        logger.info(
            "评论服务初始化：base=%s，JAVLibrary 代理=%s",
            self.base_url,
            "开启" if self.proxy else "关闭",
        )

    def get(
        self,
        code: str,
        *,
        movie_id: Optional[str] = None,
        movie_title: str = "",
        force: bool = False,
    ) -> Dict[str, Any]:
        """取一部影片的评论；命中未过期缓存直接返回（``cached=True``）。"""
        key = (code or "").strip().upper()
        wanted_id = (movie_id or "").strip().lower()
        now = time.monotonic()
        with self._lock:
            cached = self._cache.get(key)
            if cached is not None and not force and cached["expires"] > now:
                cached_id = cached.get("movie_id") or ""
                # wanted 里有 id、缓存里也有 id 且不一致时，说明车牌映射变了
                # （比如同名不同版本），重新抓。没有 id 的一方不阻拦复用。
                if not wanted_id or not cached_id or cached_id == wanted_id:
                    payload = copy.deepcopy(cached["payload"])
                    payload["cached"] = True
                    return payload

        logger.info(f"抓取 JAVLibrary 评论：{key}（id={wanted_id or '搜索'}）")
        payload = fetch_movie_reviews(
            key,
            base_url=self.base_url,
            movie_id=wanted_id or None,
            movie_title=(movie_title or "").strip(),
            proxy=self.proxy,
        )
        payload["cached"] = False

        with self._lock:
            self._cache[key] = {
                "expires": time.monotonic() + self.ttl_seconds,
                "movie_id": payload.get("movie_id") or wanted_id,
                "payload": copy.deepcopy(payload),
            }
            self._evict_unlocked()
        return payload

    def _evict_unlocked(self) -> None:
        """超过上限时按插入顺序淘汰最老的条目（调用方持有锁）。"""
        while len(self._cache) > MAX_CACHE_ENTRIES:
            oldest = next(iter(self._cache))
            self._cache.pop(oldest, None)

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
