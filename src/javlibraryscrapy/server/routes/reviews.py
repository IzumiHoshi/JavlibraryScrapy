"""JAVLibrary 影片评论 API。

``GET /api/reviews/{carid}[?refresh=true]``

* 车牌规范化由路由层负责：标准车牌及其多段格式（如 ``ABF-340-C``、
  ``FC2-PPV-1234567``）都接受，然后交给评论服务解析影片 id / 标题。
* 同时抓「使用者评论」和「使用者文章」，过滤明显广告 / 纯链接评论，并按
  点赞数从高到低排序（排序和过滤都在 scraping.javlibrary_reviews 完成）。
* 服务进程内缓存 30 分钟；``refresh=true`` 强制重新抓。
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Dict

from fastapi import FastAPI, HTTPException, Query, Request

from ..services.library import CARID_RE, normalize_carid
from ...scraping.javlibrary_reviews import MovieNotFoundError, ReviewFetchError

logger = logging.getLogger("gallery.reviews_routes")

# 标准车牌 normalize_carid 会处理；带子版本 / 多段的车牌（ABF-340-C、
# FC2-PPV-1234567）走这个兜底规则，避免被 400 拒绝。
_REVIEW_CODE_RE = re.compile(r"^[A-Z0-9]+(?:-[A-Z0-9]+)+$")


def _normalize_review_code(carid: str) -> str:
    carid_norm = carid.strip().upper()
    if not CARID_RE.fullmatch(carid_norm):
        raise HTTPException(status_code=400, detail="非法的车牌")
    code = normalize_carid(carid_norm)
    if code:
        return code
    candidate = carid_norm.replace("_", "-")
    if _REVIEW_CODE_RE.fullmatch(candidate):
        return candidate
    raise HTTPException(
        status_code=400,
        detail=f"非法的车牌：{carid!r}（应为 字母-数字 格式，如 IPZZ-907）",
    )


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
        code = _normalize_review_code(carid)

        service = getattr(request.app.state, "reviews_service", None)
        if service is None:
            raise HTTPException(status_code=503, detail="评论服务未初始化")

        try:
            # 同步网络请求 + 分页抓取放到线程池，避免阻塞 uvicorn 事件循环。
            data = await asyncio.to_thread(service.get, code, force=refresh)
        except MovieNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ReviewFetchError as exc:
            logger.warning(f"抓取评论失败 {code}: {exc}")
            raise HTTPException(
                status_code=502, detail=f"抓取 JAVLibrary 评论失败：{exc}"
            ) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception(f"抓取评论异常 {code}")
            raise HTTPException(
                status_code=502, detail=f"抓取 JAVLibrary 评论失败：{exc}"
            ) from exc

        data["code"] = code
        logger.info(
            f"评论 {code}: {data.get('total')}/{data.get('raw_total')} 条"
            f"（过滤 {data.get('filtered')}，cached={data.get('cached')}）"
        )
        return data
