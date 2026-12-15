"""JAVLibrary 影片评论服务：内存缓存 + 调用爬虫。

评论页需要多次请求（评论页 + 文章页，可能还有分页，例如 1 部影片 6 页
文章 ≈ 6 秒），用户点开同一部影片的评论时不应该每次重新抓。缓存按车牌
保存完整过滤结果，默认 30 分钟内复用；前端「重新抓取」传 ``force=True``
绕过缓存。缓存只存在内存里——服务重启后重新抓取，避免把会过期的网页内容
长期落盘。

并发与一致性：
* 同一车牌用独立锁串行化，避免多个请求为同一部影片重复抓取；
* 全局信号量限制同时进行的网络抓取数，避免拖垮默认线程池；
* 强制刷新如果在等待期间已经被别的请求刷新过，直接复用新缓存；
* 带 ``errors`` 的部分结果不写缓存，避免把缺失数据缓存 30 分钟。
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any, Callable, Dict, Optional

from javlibraryscrapy.scraping.javlibrary_reviews import fetch_movie_reviews

logger = logging.getLogger("gallery.reviews")

CACHE_TTL_SECONDS = 30 * 60
MAX_CACHE_ENTRIES = 128
MAX_CONCURRENT_FETCHES = 3


class ReviewsService:
    """按车牌缓存 JAVLibrary 评论抓取结果。"""

    def __init__(
        self,
        *,
        base_url: str,
        proxy: Optional[str] = None,
        ttl_seconds: int = CACHE_TTL_SECONDS,
        movie_lookup: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None,
    ):
        self.base_url = base_url
        self.proxy = proxy
        self.ttl_seconds = max(0, int(ttl_seconds))
        self._movie_lookup = movie_lookup
        self._lock = threading.Lock()
        self._locks_guard = threading.Lock()
        self._code_locks: Dict[str, threading.Lock] = {}
        self._inflight: Dict[str, bool] = {}
        self._fetch_semaphore = threading.BoundedSemaphore(MAX_CONCURRENT_FETCHES)
        # key = 车牌（大写） → {"expires", "movie_id", "payload"}
        self._cache: Dict[str, Dict[str, Any]] = {}
        logger.info(
            "评论服务初始化：base=%s，JAVLibrary 代理=%s",
            self.base_url,
            "开启" if self.proxy else "关闭",
        )

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._code_locks.setdefault(key, threading.Lock())

    def _lookup_movie(self, code: str) -> Optional[Dict[str, Any]]:
        if self._movie_lookup is None:
            return None
        try:
            return self._movie_lookup(code)
        except Exception:  # noqa: BLE001 - lookup 失败不应阻止按车牌搜索
            logger.exception(f"wanted lookup 失败 {code}")
            return None

    @staticmethod
    def _cached_payload(cached: Dict[str, Any]) -> Dict[str, Any]:
        payload = copy.deepcopy(cached["payload"])
        payload["cached"] = True
        return payload

    def get(self, code: str, *, force: bool = False) -> Dict[str, Any]:
        """取一部影片的评论；命中未过期缓存直接返回（``cached=True``）。"""
        key = (code or "").strip().upper()
        with self._locks_guard:
            arrived_during_fetch = self._inflight.get(key, False)
        entry = self._lookup_movie(key)
        wanted_id = (entry.get("id") or "").strip().lower() if entry else ""
        movie_title = (entry.get("title") or "").strip() if entry else ""

        # 同一车牌串行化：后到的请求等前一个抓完再判断缓存，避免重复抓取
        # 和「旧结果覆盖新结果」的竞态。
        with self._lock_for(key):
            now = time.monotonic()
            with self._lock:
                cached = self._cache.get(key)
            if cached is not None:
                cached_id = cached.get("movie_id") or ""
                id_matches = not wanted_id or not cached_id or cached_id == wanted_id
                if not force and id_matches and cached["expires"] > now:
                    return self._cached_payload(cached)
                # 强制刷新在等锁期间，如果另一个请求刚刷新完，直接复用新结果，
                # 避免连续点击「重新抓取」制造重复抓取。只在请求「到达时确实有
                # 抓取在跑」时这样合并；不能靠时间戳比较（Windows 上
                # time.monotonic 分辨率较粗，刚抓完立刻强制刷新会被误判）。
                if force and id_matches and arrived_during_fetch:
                    return self._cached_payload(cached)

            logger.info(f"抓取 JAVLibrary 评论：{key}（id={wanted_id or '搜索'}）")
            with self._locks_guard:
                self._inflight[key] = True
            try:
                with self._fetch_semaphore:
                    payload = fetch_movie_reviews(
                        key,
                        base_url=self.base_url,
                        movie_id=wanted_id or None,
                        movie_title=movie_title,
                        proxy=self.proxy,
                    )
            finally:
                with self._locks_guard:
                    self._inflight.pop(key, None)
            payload["cached"] = False

            # 局部失败（分页/某一类页面）不缓存，否则缺失数据会在 TTL 内
            # 一直被当成完整结果返回；调用方下次请求会重新尝试。
            if payload.get("errors"):
                return payload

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
