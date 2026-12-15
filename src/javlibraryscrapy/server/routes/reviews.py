"""JAVLibrary 影片评论 API。

``GET /api/reviews/{carid}[?refresh=true]``

* 从 wanted JSON 拿 JAVLibrary 的影片 ``id``（有就直接用，没有就通过
  ``vl_searchbyid.php`` 搜索车牌，所以本地库里的影片也能查）。
* 同时抓「使用者评论」和「使用者文章」，过滤明显广告 / 纯链接评论，并按
  点赞数从高到低排序（排序和过滤都在 scraping.javlibrary_reviews 完成）。
* 服务进程内缓存 30 分钟；``refresh=true`` 强制重新抓。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Query, Request

from ..services.library import CARID_RE, normalize_carid
from ...scraping.javlibrary_reviews import MovieNotFoundError, ReviewFetchError

logger = logging.getLogger("gallery.reviews_routes")


def register(app: FastAPI) -> None:
    @app.get("/api/reviews/{carid}")
    async def get_movie_reviews(
        carid: str,
        request: Request,
        refresh: bool = Query(
            default=False,
            description="true 时绕过 30 分钟缓存，重新抓取 JAVLibrary",
        ),
    ) -> Dict[str, Any]:
        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")
        code = normalize_carid(carid_norm)
        if not code:
            raise HTTPException(
                status_code=400,
                detail=f"非法的车牌：{carid!r}（应为 字母-数字 格式，如 IPZZ-907）",
            )

        wanted = getattr(request.app.state, "wanted", None)
        entry = wanted.get(code) if wanted is not None and hasattr(wanted, "get") else None
        movie_id = (entry.get("id") or "").strip() if entry else ""
        movie_title = (entry.get("title") or "").strip() if entry else ""

        service = getattr(request.app.state, "reviews_service", None)
        if service is None:
            raise HTTPException(status_code=503, detail="评论服务未初始化")

        try:
            # 同步网络请求 + 分页抓取放到线程池，避免阻塞 uvicorn 事件循环。
            data = await asyncio.to_thread(
                service.get,
                code,
                movie_id=movie_id or None,
                movie_title=movie_title,
                force=refresh,
            )
        except MovieNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReviewFetchError as exc:
            logger.warning(f"抓取评论失败 {code}: {exc}")
            raise HTTPException(status_code=502, detail=f"抓取 JAVLibrary 评论失败：{exc}") from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"抓取评论异常 {code}")
            raise HTTPException(status_code=502, detail=f"抓取 JAVLibrary 评论失败：{exc}") from exc

        if not data.get("movie_title") and movie_title:
            data["movie_title"] = movie_title
        data["code"] = code
        logger.info(
            f"评论 {code}: {data.get('total')}/{data.get('raw_total')} 条"
            f"（过滤 {data.get('filtered')}，cached={data.get('cached')}）"
        )
        return data
