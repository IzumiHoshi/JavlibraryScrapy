"""Wanted API：手动刷新 + 按月分页 + 进度轮询 + 本地图片查询。

端点：
    POST /api/wanted/refresh                 —— 启动后台刷新（max_pages 可选）
    GET  /api/wanted/refresh-status          —— 当前任务进度（前端 1.5s 轮询）
    GET  /api/wanted/months                  —— 月份桶摘要（导航条用）
    GET  /api/wanted?month=YYYY-MM&page=N&size=K —— 按月分页列表
    GET  /api/wanted/{carid}/gallery-images  —— 该车在 MOSTWANTED_LIBRARY_ROOT 下
                                                的 cover.jpg + sample_*.jpg URL
    GET  /api/wanted/{carid}/image?type=cover|sample&idx=N —— 单张图片字节流
    POST /api/wanted/reload                  —— 从磁盘重读 wanted JSON（外部脚本改文件后用）

封面代理：
    ``/api/movies`` 在 ``image_proxy=on`` 时把 cover 改写成 ``/api/cover?url=...``
    让前端走服务端代理（DMM 等直连拿不到时用）。wanted 也做同样改写，保证
    海报一定可加载；不想走代理时设置 ``--image-proxy off`` 或
    GalleryState.image_proxy=False（wanted 默认跟随这个标志）。
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from ..services.library import CARID_RE, normalize_carid
from ..services.proxy import proxied_url
from ..services.sample_cache import get_sample_cache
from ..services.wanted import WantedService

logger = logging.getLogger("gallery.wanted_routes")


_SAMPLE_IDX_RE = re.compile(r"sample_(\d+)\.jpg")


# 硬限制：Most Wanted 刷新最多覆盖前 2 页（约 40 部）。
# 原因：
#   1. 全站 ≈ 500 部一轮刷新耗时 30 分钟以上，性价比低；
#   2. 头部以外的车牌在 JavBus 上大量 404，没有 release_date 进不了任何月份桶；
#   3. 用户明确要求"只跑前两页"。
# 任何来源（前端表单 / API 直接调用 / CLI 脚本）都会被截断到这个上限。
DEFAULT_MAX_PAGES = 2
MAX_PAGES_HARD_CAP = 2


def local_cover_fallback(mw_root: Optional[Path], code: str, remote_cover: str) -> str:
    """封面 fallback：``cover_url`` 为空时尝试用本地库的 ``poster.jpg``。

    场景：手动添加车牌（/api/wanted/{code}/javbus）跳过 JAVLibrary 抓取，
    JSON 里 ``cover_url`` 是空，但本地库 ``<CARID> <title>/poster.jpg`` 已经在
    ``_save_per_movie_folder`` / ``MovieExporter`` 阶段落地。

    返回 ``/api/local-cover?folder=...&name=poster`` 路径，让前端
    ``<img src=...>`` 直接走服务端读盘 + 越界检查。``remote_cover`` 非空
    / ``mw_root`` 没配 / 找不到本地 folder / 没有 poster.jpg 都直接返回
    原 ``remote_cover``（空串），让前端继续走原「空封面」逻辑。

    提到模块层方便单测。
    """
    if remote_cover or not mw_root or not code:
        return remote_cover
    folder = _find_movie_folder(Path(mw_root), code)
    if not folder or not (folder / "poster.jpg").exists():
        return remote_cover
    return (
        f"/api/local-cover?folder={urllib.parse.quote(str(folder))}"
        "&name=poster.jpg"
    )


class RefreshBody(BaseModel):
    """POST /api/wanted/refresh 的请求体。body 可空 / 字段可缺。

    - 空 body / 非 dict：所有字段走默认（max_pages=2，只抓前 2 页）
    - ``max_pages <= 0`` 在 handler 里视同未传（保留旧行为「正数才生效」）
    - 多余字段静默忽略
    """

    model_config = ConfigDict(extra="ignore")

    max_pages: Optional[int] = Field(
        default=2,
        description="限制抓取的 Most Wanted 页数；不传/<=0 = 默认只抓前 2 页。Most Wanted 头部热度最高，2 页 ≈ 40 部足以覆盖日常需要。",
    )


def _find_movie_folder(mw_root: Path, carid: str) -> Optional[Path]:
    """在 ``mw_root`` 下找到第一个 ``<CARID> <title>/`` 文件夹（大小写不敏感）。

    不依赖 wanted service 内存状态，避免启动期 / 重新加载间隙读到旧 title。

    性能：
        - 内存缓存 ``{carid: (path, expires_at)}``，TTL = 60 秒
        - 命中即返回（避免每次灯箱打开都 iterdir NFS / SMB 几百毫秒）
        - 缓存"未找到"也记，避免失败的车牌被反复扫
    """
    if not mw_root.exists() or not mw_root.is_dir():
        return None

    carid_u = carid.upper()
    now = time.monotonic()
    cached = _FOLDER_CACHE.get((mw_root, carid_u))
    if cached is not None and cached[1] > now:
        return cached[0]  # 可能为 None（负缓存），由调用方处理

    prefix = carid_u + " "
    found: Optional[Path] = None
    try:
        for entry in mw_root.iterdir():
            if entry.is_dir() and entry.name.upper().startswith(prefix):
                found = entry
                break  # 第一个匹配即可，无需全部扫
    except OSError as e:
        logger.warning(f"无法枚举 {mw_root}: {e}")

    _FOLDER_CACHE[(mw_root, carid_u)] = (found, now + _FOLDER_CACHE_TTL)
    # 防内存膨胀：超过上限时清掉一半最早的条目
    if len(_FOLDER_CACHE) > _FOLDER_CACHE_MAX:
        try:
            items = sorted(_FOLDER_CACHE.items(), key=lambda kv: kv[1][1])
            for k, _ in items[: len(items) // 2]:
                _FOLDER_CACHE.pop(k, None)
        except Exception:
            _FOLDER_CACHE.clear()
    return found


# (mw_root, carid) → (folder_path or None, expires_at_monotonic)
_FOLDER_CACHE: Dict[Any, Tuple[Optional[Path], float]] = {}
_FOLDER_CACHE_TTL = 60.0
_FOLDER_CACHE_MAX = 2048


def register(app: FastAPI) -> None:
    # 注册顺序：精确路径（/refresh, /refresh-status, /months, /）必须在
    # {carid} path-param 路由之前注册，否则会被 path-param 吞掉。

    @app.post("/api/wanted/refresh")
    async def refresh(request: Request) -> Dict[str, Any]:
        wanted: WantedService = request.app.state.wanted
        # body 是可选的：空 body / 非 JSON / 非 dict 都按 max_pages=DEFAULT 处理
        body_dict: Dict[str, Any] = {}
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                body_dict = raw
        except Exception:
            pass
        payload = RefreshBody.model_validate(body_dict)
        # 硬限制：max_pages 最多 MAX_PAGES_HARD_CAP 页。
        # <=0 / 缺省 → DEFAULT_MAX_PAGES；>CAP → 截断到 CAP；<=CAP → 保留原值。
        if not payload.max_pages or payload.max_pages <= 0:
            requested = DEFAULT_MAX_PAGES
        else:
            requested = payload.max_pages
        max_pages = min(requested, MAX_PAGES_HARD_CAP)
        # 把 cache 透传给后台线程，落盘后回填（避免下次 /api/wanted 扫 NFS）
        cache = getattr(request.app.state, "sample_cache", None) or get_sample_cache()
        return wanted.start_refresh(max_pages=max_pages, sample_cache=cache)

    @app.get("/api/wanted/refresh-status")
    def refresh_status(request: Request) -> Dict[str, Any]:
        wanted: WantedService = request.app.state.wanted
        snap = wanted.get_refresh_status()
        if snap is None:
            return {"status": "idle"}
        return snap

    @app.post("/api/wanted/reload")
    def reload(request: Request) -> Dict[str, Any]:
        """从磁盘重读 wanted JSON。

        用途：外部脚本（如 ``scripts/backfill_magnets.py``）改完
        ``javlibrary_movies.json`` 后调用，让 gallery 服务立即看到新数据，
        不用重启进程。refresh_wanted 任务跑完也会自动 reload。

        Returns:
            ``{"ok": True, "loaded_at": ISO 时间, "total": N,
            "with_magnet": M}``
        """
        wanted: WantedService = request.app.state.wanted
        try:
            wanted.reload()
        except Exception as e:  # noqa: BLE001
            logger.error(f"wanted reload 失败：{e}")
            raise HTTPException(status_code=500, detail=f"reload 失败：{e}")
        # reload() 后 _loaded_at / _movies 已更新
        total = len(wanted._movies)
        with_magnet = sum(1 for m in wanted._movies if m.get("magnet"))
        return {
            "ok": True,
            "loaded_at": wanted._loaded_at,
            "total": total,
            "with_magnet": with_magnet,
        }

    @app.post("/api/wanted/{carid}/javbus")
    async def fetch_one_javbus(carid: str, request: Request) -> Dict[str, Any]:
        """手动单车 JavBus 重抓。

        用途：之前 JavBus 404 / 失败的某个车牌，用户手动触发重抓；
        也会自动写回 JSON（成功 → ready + 月份桶；失败 → failed + unknown）。

        body 可选 ``{"title"?: str, "cover_url"?: str}``：
        - 如果车牌不在 JSON 中，会先用 body 里的 title/cover_url 建一条最小记录
          再抓 JavBus（成功时 JavBus 的 title/cover 会覆盖传入值）；
        - 如果车牌已在 JSON，body 字段被忽略（已存在的 title/cover 不被覆盖）。

        返回 ``WantedService.fetch_one_javbus`` 的 dict：
        ``{"code", "ok", "status_code", "error", "bucket", "release_date",
        "title", "created", "saved"}``。失败时 HTTP 200（语义层面失败），
        让前端能拿到 error 字段；非法车牌 → 400。
        """
        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")

        # 兼容用户输入 "ipzz907" 这种漏写 "-" 的写法：自动插入分隔符。
        # 不做这一步的话 JavBus 会返回 404，表现为"抓取失败 http=404"，
        # 但实际上车牌是合法的（JAVLibrary JSON 里也是 IPZZ-907）。
        normalized = normalize_carid(carid_norm)
        if not normalized:
            raise HTTPException(
                status_code=400,
                detail=f"非法的车牌：{carid!r}（应为 字母-数字 格式，如 IPZZ-907）",
            )
        if normalized != carid_norm:
            logger.info(f"车牌 {carid_norm} 自动规范化 → {normalized}")
            carid_norm = normalized

        body_dict: Dict[str, Any] = {}
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                body_dict = raw
        except Exception:
            pass

        wanted: WantedService = request.app.state.wanted
        settings = request.app.state.settings
        mw_root = getattr(settings, "mostwanted_library_root", None)
        cache = getattr(request.app.state, "sample_cache", None) or get_sample_cache()

        # 单点抓取在 asyncio 线程池里跑，避免阻塞 uvicorn 事件循环。
        # 否则用户点 A 车刷新后立刻点 B 车封面，B 的 lightbox 请求会被卡住（直到 A 抓完）。
        # 原 fetch_one_javbus 内部用 ThreadPoolExecutor 跑 asyncio.run（避开 event-loop 冲突），
        # 但那个 ThreadPoolExecutor 是子线程池，调用方（事件循环线程）依然被 future.result 阻塞。
        # 这里用 asyncio.to_thread 把整个同步调用搬到 asyncio 默认线程池，
        # 事件循环本身只 await 不阻塞，其它请求（lightbox、图片代理）可以并行处理。
        # fetch_one_javbus 是 keyword-only 参数，所以必须用 functools.partial 包装。
        result = await asyncio.to_thread(
            functools.partial(
                wanted.fetch_one_javbus,
                carid_norm,
                title=(body_dict.get("title") or "").strip() or None,
                cover_url=(body_dict.get("cover_url") or "").strip() or None,
                mw_root=Path(mw_root) if mw_root else None,
                sample_cache=cache,
            )
        )
        logger.info(
            f"单车 JavBus 重抓 {carid_norm}: ok={result.get('ok')} "
            f"status={result.get('status_code')} error={result.get('error')} "
            f"bucket={result.get('bucket')}"
        )
        return result

    @app.post("/api/wanted/batch-add")
    async def fetch_batch_javbus(request: Request) -> Dict[str, Any]:
        """批量手动 JavBus 抓取 + 加入 wanted 列表。

        与单车端点 ``POST /api/wanted/{carid}/javbus`` 的差异：
          - 单 ``AsyncDynamicSession`` 复用到所有车牌（避免 N 次 Chromium 启动，
            每部省 3-5s；批量 5 部省 12-20s）
          - 一次原子落盘（不是每部一次写）
          - 输入支持任意分隔的多个车牌（前端 extractCarids 已经规范化；
            后端再次去重 + 大写化作为保险）

        请求体::

            {
                "codes": ["IPZZ-907", "SSIS-308", "TEK-071"],
                "titles": {                  # 可选；不在 JSON 的车才会用
                    "IPZZ-907": "Title"
                },
                "cover_urls": {              # 可选；JAVLibrary 缩略图 URL
                    "IPZZ-907": "https://..."
                }
            }

        返回：``WantedService.fetch_batch_javbus`` 的 dict：

        - ``results``: per-code 结果（schema 与单车对齐；``movie`` 是完整 entry，
          失败新建被回滚 → ``None``，便于前端 in-place 更新 / 决定是否 reload）
        - ``summary``: ``{total, ok, failed, created, rolled_back}``

        错误码：
          - 200：总是返回（语义层面的失败在 ``results[i].ok``）
          - 400：``codes`` 缺失 / 非 list / 空 list / 单 batch > 数量上限
          - 503：MOSTWANTED_LIBRARY_ROOT 等必需配置缺失

        数量上限：单 batch 最多 20 部。超过 → 400 拒绝，避免一次请求把
        session 拖垮（Chromium 内存 / JAVBus 反爬阈值）。
        """
        MAX_BATCH = 20
        body_dict: Dict[str, Any] = {}
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                body_dict = raw
        except Exception:
            pass

        codes_raw = body_dict.get("codes")
        if not isinstance(codes_raw, list) or not codes_raw:
            raise HTTPException(
                status_code=400,
                detail="缺少 codes 字段（应为非空 list，如 ['IPZZ-907', 'SSIS-308']）",
            )
        if len(codes_raw) > MAX_BATCH:
            raise HTTPException(
                status_code=400,
                detail=f"单次最多 {MAX_BATCH} 部；当前 {len(codes_raw)}（请分批提交）",
            )
        # 过滤空字符串 + 去重 + 大写化（保留首次顺序），然后逐个 normalize_carid
        # 校验。校验失败的 400 拒绝整个 batch（避免半成功半失败）。
        seen: set[str] = set()
        normalized: List[str] = []
        for raw_c in codes_raw:
            cu = (raw_c or "").strip().upper()
            if not cu or cu in seen:
                continue
            seen.add(cu)
            norm = normalize_carid(cu)
            if not norm:
                raise HTTPException(
                    status_code=400,
                    detail=f"非法的车牌：{raw_c!r}（应为 字母-数字 格式，如 IPZZ-907）",
                )
            normalized.append(norm)

        titles_raw = body_dict.get("titles") or {}
        cover_urls_raw = body_dict.get("cover_urls") or {}
        titles: Dict[str, str] = (
            {k: str(v) for k, v in titles_raw.items() if k and v}
            if isinstance(titles_raw, dict)
            else {}
        )
        cover_urls: Dict[str, str] = (
            {k: str(v) for k, v in cover_urls_raw.items() if k and v}
            if isinstance(cover_urls_raw, dict)
            else {}
        )

        wanted: WantedService = request.app.state.wanted
        settings = request.app.state.settings
        mw_root = getattr(settings, "mostwanted_library_root", None)
        cache = getattr(request.app.state, "sample_cache", None) or get_sample_cache()

        # 同步调用搬到 asyncio 线程池（与单车端点一致）
        result = await asyncio.to_thread(
            functools.partial(
                wanted.fetch_batch_javbus,
                normalized,
                titles=titles,
                cover_urls=cover_urls,
                mw_root=Path(mw_root) if mw_root else None,
                sample_cache=cache,
            )
        )
        summary = result.get("summary", {})
        logger.info(
            f"批量 JavBus 重抓 {summary.get('total', 0)} 部："
            f"ok={summary.get('ok', 0)} failed={summary.get('failed', 0)} "
            f"created={summary.get('created', 0)} "
            f"rolled_back={summary.get('rolled_back', 0)}"
        )
        return result

    def _carid_for_delete(carid: str) -> str:
        """删除与删除预演共用的车牌规范化；非法 → 400。"""
        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")
        normalized = normalize_carid(carid_norm)
        if not normalized:
            raise HTTPException(
                status_code=400,
                detail=f"非法的车牌：{carid!r}（应为 字母-数字 格式，如 IPZZ-907）",
            )
        if normalized != carid_norm:
            logger.info(f"车牌 {carid_norm} 自动规范化 → {normalized}")
            carid_norm = normalized
        return carid_norm

    @app.get("/api/wanted/{carid}/delete-preview")
    def delete_one_preview(carid: str, request: Request) -> Dict[str, Any]:
        """删除前的只读预演：会标记哪条记录、素材目录在哪、能不能删（含文件数）。

        前端删除确认框用它展示目标；``can_remove_assets=false`` 时 ``reason`` 说明
        为什么不会删素材目录。不写任何文件。用 ``def`` 路由：素材根可能在
        NFS / SMB 上，交给线程池，不阻塞事件循环。
        """
        carid_norm = _carid_for_delete(carid)
        wanted: WantedService = request.app.state.wanted
        settings = request.app.state.settings
        mw_root = getattr(settings, "mostwanted_library_root", None)
        return wanted.preview_delete_one(
            carid_norm, mw_root=Path(mw_root) if mw_root else None
        )

    @app.post("/api/wanted/{carid}/delete")
    async def delete_one_movie(
        carid: str,
        request: Request,
        confirm: bool = Query(
            default=False,
            description=(
                "删除确认开关。前端 UI 通过确认框已向用户确认一次；"
                "若用户没确认就误调此 API（query 漏了 confirm=true），服务端"
                "会拒绝执行（403）"
            ),
        ),
        remove_assets: bool = Query(
            default=False,
            description=(
                "是否同时删除 MOSTWANTED_LIBRARY_ROOT 下的素材目录。默认 false：只标记删除；"
                "true 时服务端仍会再判一次（唯一匹配且不含视频才删）"
            ),
        ),
    ) -> Dict[str, Any]:
        """删除 wanted 单部：在 wanted JSON 中标 ``_status="deleted"``；可选地删除素材目录。

        行为：
          - 必须传 ``?confirm=true``，否则 403 拒绝（防爬虫 / 误触）
          - **默认只标记**，不碰磁盘；``?remove_assets=true`` 才清理
            ``<MOSTWANTED_LIBRARY_ROOT>/<CARID> <title>/``
          - **先落盘删除标记，再清理目录**（标记成功与否见 ``record_marked``）
          - 只清理 ``MOSTWANTED_LIBRARY_ROOT`` 下**唯一**匹配且**不含视频**的目录；
            匹配多个 / 含视频 / 未配置根目录 → 只标记，``error`` 说明原因
            （判定与 ``GET …/delete-preview`` 共用，提交时按此刻的磁盘状态再判一次）
          - 找不到 folder → 不报错，仍标 ``_status="deleted"``（用户的意图明确）
          - folder 删除失败（NAS 离线 / 权限）→ JSON 仍标 deleted，但
            ``assets_removed``（即 ``folder_deleted``）为 false，响应带 error 字段

        返回 :meth:`WantedService.delete_one` 的 dict，可直接 jsonify。
        """
        carid_norm = _carid_for_delete(carid)

        if not confirm:
            raise HTTPException(
                status_code=403,
                detail="删除操作必须显式确认（前端通过删除确认框，"
                       "API 调用需加 ?confirm=true）",
            )

        wanted: WantedService = request.app.state.wanted
        settings = request.app.state.settings
        mw_root = getattr(settings, "mostwanted_library_root", None)

        # 同步删除走 asyncio 线程池（避免阻塞事件循环；
        # NFS / SMB / NAS 大文件夹递归删除可能 10s+）
        result = await asyncio.to_thread(
            functools.partial(
                wanted.delete_one,
                carid_norm,
                mw_root=Path(mw_root) if mw_root else None,
                remove_assets=remove_assets,
            )
        )
        logger.info(
            f"删除 wanted {carid_norm}: folder_deleted={result.get('folder_deleted')} "
            f"folder={result.get('folder')} error={result.get('error')}"
        )
        return result

    @app.post("/api/wanted/{carid}/organize")
    async def organize_one(
        carid: str,
        request: Request,
        dry_run: bool = Query(
            default=False,
            description="只预览不执行：列出所有计划动作但不实际写盘 / 移动 / 删除",
        ),
    ) -> Dict[str, Any]:
        """把单部已下载的 wanted 影片从 wanted 目录整理到本地库。

        前置条件：
        - 已配置 ``LIBRARY_ROOT``（本地库根目录）
        - 已配置 ``MOSTWANTED_LIBRARY_ROOT``（wanted 库根目录）
        - 已配置 ``LOCAL_DOWNLOAD_PATH``（本地可访问的 NAS 下载目录，
          例如 Windows 映射盘符或 UNC 路径；留空则回退 ``ZSPACE_DOWNLOAD_PATH``）

        整理动作：
        1. 在 ``<MOSTWANTED_LIBRARY_ROOT>/<CARID> <title>/`` 找源文件夹
        2. 读 NFO 拿 title / release_date，算月份桶
        3. 把整个源文件夹（nfo / poster / fanart / samples）复制到
           ``<LIBRARY_ROOT>/<YYYY-MM>/<CARID> <title>/``
        4. 在 ``<ZSPACE_DOWNLOAD_PATH>`` 下找含车牌的下载（取最大文件）
        5. 移动 + 重命名为 ``<CARID> <title>.<ext>``
        6. 如果下载是文件夹，删源文件夹
        7. 触发 library scanner 更新索引

        ``?dry_run=true`` 时只列计划动作，不实际写盘/移动/删除，
        返回 dict 额外带 ``plan: [str, ...]`` 列出每一步要做什么。

        目标目录已存在 → ``ok=False`` + ``skipped="already_organized"``，
        不覆盖用户数据。

        返回 :func:`organize_movie` 的 dict，可直接 toast 展示。
        """
        from javlibraryscrapy.library.organizer import organize_movie

        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")
        normalized = normalize_carid(carid_norm)
        if not normalized:
            raise HTTPException(
                status_code=400,
                detail=f"非法的车牌：{carid!r}（应为 字母-数字 格式，如 IPZZ-907）",
            )
        if normalized != carid_norm:
            logger.info(f"车牌 {carid_norm} 自动规范化 → {normalized}")
            carid_norm = normalized

        settings = request.app.state.settings
        mw_root = getattr(settings, "mostwanted_library_root", None)
        lib_root = getattr(settings, "library_root", None)
        # NAS 下载目录：优先用 local_download_path（Windows/局域网视角），
        # 回退到 zspace_download_path（NAS 视角，如果本机也能访问的话）。
        local_download_path = getattr(settings, "local_download_path", None)
        zspace_download_path = getattr(settings, "zspace_download_path", None)
        nas_download_path = local_download_path or zspace_download_path
        # JavBus 抓取（NFO 兜底用）—— 跟单部刷新 /api/wanted/{code}/javbus 用同一份配置
        javbus_url = getattr(settings, "javbus_url", None) or "https://www.javbus.com"
        # proxy_javbus_enabled 开着才传 proxy（与 javbus 端点 / 单部 refresh 保持一致）
        javbus_proxy = (
            getattr(settings, "proxy", None)
            if getattr(settings, "proxy_javbus_enabled", False)
            else None
        )
        # 下载器卡在 9x% 但正片其实已下完（文件名仍带 .part）时是否按正片整理
        accept_partials = bool(
            getattr(settings, "organize_accept_complete_partials", False)
        )

        missing = []
        if not mw_root:
            missing.append("MOSTWANTED_LIBRARY_ROOT")
        if not lib_root:
            missing.append("LIBRARY_ROOT")
        if not nas_download_path:
            missing.append("LOCAL_DOWNLOAD_PATH 或 ZSPACE_DOWNLOAD_PATH")
        if missing:
            raise HTTPException(
                status_code=503,
                detail=(
                    f"整理功能未配置（缺失：{', '.join(missing)}，"
                    "在 .env 里设置并重启服务）"
                ),
            )

        # library scanner 回调：整理成功后增量刷新索引，
        # 让前端的「本地已有」徽章立刻亮起。
        # dry_run=True 时不调（不能给用户假预览预览），给个 no-op 即可。
        gallery = getattr(request.app.state, "gallery", None)

        def _rescan():
            if not dry_run and gallery is not None and hasattr(gallery, "start_rescan"):
                gallery.start_rescan()

        # 与 javbus 端点一致：放到 asyncio 线程池跑，避免阻塞事件循环
        # （复制 / 移动可能涉及 NFS / SMB / NAS 大文件 IO，单次几秒到十几秒）
        result = await asyncio.to_thread(
            functools.partial(
                organize_movie,
                carid_norm,
                Path(mw_root),
                Path(lib_root),
                Path(nas_download_path),
                on_library_change=_rescan,
                dry_run=dry_run,
                javbus_url=javbus_url,
                javbus_proxy=javbus_proxy,
                accept_complete_partials=accept_partials,
            )
        )

        # 整理成功后立即失效 NAS 下载代码集缓存
        # （源文件夹被删 / 任务标记 completed，下次 /api/zspace/codes 不该再返回该车牌）
        # 否则前端会卡 30s 缓存内继续显示「✅ 已下载」按钮 / 「下载中」徽章
        if not dry_run and result.get("ok"):
            try:
                from .zspace import _get_or_create_client as _get_zspace
                zspace = _get_zspace(request)
                zspace.invalidate_download_codes_cache()
                logger.info(f"整理 {carid_norm}: 已失效 NAS 下载代码集缓存")
            except Exception as e:  # noqa: BLE001
                logger.warning(f"失效 NAS 缓存失败 {carid_norm}: {e}")

            # 立即把刚整理的目录 upsert 到 in-memory library_index，
            # 不等 scanner 跑完（scanner 全库 5 分钟），让前端「本地已有」立刻亮起。
            # scanner 仍然会跑，做最终一致性兜底。
            dest_folder_str = result.get("dest_folder")
            if dest_folder_str and gallery is not None and hasattr(
                gallery, "update_library_index_for_folder"
            ):
                try:
                    gallery.update_library_index_for_folder(Path(dest_folder_str))
                except Exception as e:  # noqa: BLE001
                    logger.warning(f"立即更新索引失败 {carid_norm}: {e}")
        logger.info(
            f"整理 {carid_norm}: ok={result.get('ok')} "
            f"videos_moved={result.get('videos_moved')} "
            f"nas_source_removed={result.get('nas_source_removed')} "
            f"skipped={result.get('skipped')} error={result.get('error')}"
        )
        return result

    @app.get("/api/wanted/months")
    async def months(request: Request) -> Dict[str, Any]:
        wanted: WantedService = request.app.state.wanted
        return wanted.list_months(include_missing=True)

    @app.get("/api/wanted")
    async def list_wanted(
        request: Request,
        month: str = Query(default="", description="YYYY-MM 或 'unknown'"),
        page: int = Query(default=1, ge=1),
        size: int = Query(default=60, ge=1, le=200),
        include_missing: bool = Query(default=True),
        q: str = Query(default="", description="搜索关键字（车牌/标题/演员，大小写不敏感）"),
        status: str = Query(
            default="",
            alias="status",
            description=(
                "按 NAS / 本地库状态筛选。可选：downloading / downloaded / "
                "organized / none（无标记）；空字符串 = 不过滤"
            ),
        ),
    ) -> Dict[str, Any]:
        from ..services.wanted import STATUS_VALUES as _STATUS_VALUES
        # 校验 status：非法值视同未传（前端误传容错）
        if status and status not in _STATUS_VALUES:
            raise HTTPException(
                status_code=400,
                detail=f"非法的 status={status!r}（可选：{', '.join(_STATUS_VALUES)}）",
            )
        wanted: WantedService = request.app.state.wanted
        gallery = request.app.state.gallery
        # 启动期 create_app 已经按 settings 配好 cache；这里直接用。
        cache = getattr(request.app.state, "sample_cache", None) or get_sample_cache()

        # 拉 NAS 下载代码集（30s 服务端缓存）。失败时降级为空集——
        # 这种情况下所有 wanted 都会归入 "none"，status_filter 失效，
        # 但页面其它功能（月份/搜索）照常工作。
        # nas_status 让前端区分「未配置」「拿到数据」「NAS 离线」：离线时提示
        # 标记可能不准，而不是把"查不到"伪装成"没有任务"。
        nas_downloading: set = set()
        nas_completed: set = set()
        nas_downloading_progress: dict = {}
        nas_status = "ok"
        # 跟 /api/zspace/* 路由共用同一个懒加载单例。直接 getattr 会
        # 错过首次访问的初始化（app.state.zspace 在首个 /api/zspace/*
        # 请求时才被创建），导致 wanted 列表上的 status_filter 永远是空集。
        # 客户端创建放在 try 外：配置存储缺失属于编程错误，应直接暴露 500；
        # 只有「拉取 NAS 数据失败」才降级为空集。否则 except 会引用未绑定的
        # zspace_client，把 500 变成 UnboundLocalError。
        from .zspace import _DummyZSpaceClient, _get_or_create_client
        zspace_client = _get_or_create_client(request)
        if isinstance(zspace_client, _DummyZSpaceClient):
            nas_status = "not_configured"
        try:
            # get_download_codes() 返回 DownloadCodes（NamedTuple），按字段名取，
            # 不再依赖位置/元数。历史 bug：它从 3 元扩到 5 元时，这里仍按 3 元
            # 解包，抛 ValueError 被下面的 except 吞掉，导致 NAS 状态恒为空集、
            # 「下载中/已下载」计数恒为 0。
            codes = await zspace_client.get_download_codes()
            nas_downloading = codes.downloading
            nas_completed = codes.completed
            nas_downloading_progress = codes.progress
        except Exception as e:  # noqa: BLE001
            if nas_status == "ok":
                nas_status = "unavailable"
            # NAS 长时间离线时 wanted 页每次 load() 都会失败，告警按请求量
            # 刷屏会盖掉真正有用的告警 —— 同一故障窗口只记一次（去重在客户端）。
            zspace_client.warn_failure_once(
                logger,
                f"list_wanted: NAS codes 不可用 ({type(e).__name__}: {e})，"
                f"状态筛选降级为空集（下载中/已下载 计数将为 0）",
            )

        # 「本地已有」统一走 LibraryIndex.find_video_match：忽略分隔符 / 版本后缀
        # 算同一部，且**必须有正片**。筛选、计数、卡片徽章、抓取跳过都用它，
        # 不会出现"筛选说没有、徽章说已整理、提交时又被跳过"。
        def _is_local(code: str) -> bool:
            idx = getattr(gallery, "library_index", None)
            return bool(idx and idx.find_video_match(code))

        def _meta_only(code: str) -> bool:
            """本地库只有该车牌的元数据（海报 / NFO），没有正片。"""
            idx = getattr(gallery, "library_index", None)
            m = idx.find_match(code) if idx else None
            return m is not None and not m.has_video

        result = wanted.list(
            month=month,
            page=page,
            size=size,
            include_missing=include_missing,
            q=q,
            status_filter=status,
            nas_downloading=nas_downloading,
            nas_completed=nas_completed,
            is_local=_is_local,
        )
        result["nas_status"] = nas_status

        # 把 NAS 下载进度附加到每张卡（仅 downloading 的车有；其它车缺省 None）
        # 前端 nasBadgeHtml 据此决定是否画进度条
        if nas_downloading_progress:
            result["items"] = [
                {
                    **item,
                    "nas_progress": nas_downloading_progress.get(
                        (item.get("code") or "").upper()
                    ),
                }
                for item in result.get("items", [])
            ]
        else:
            # 没进度数据时也要把字段加上（前端 type-safe）
            result["items"] = [
                {**item, "nas_progress": None}
                for item in result.get("items", [])
            ]

        # local_samples：NFS glob 单次几百毫秒～几秒，60 条串行扫 = 几十秒。
        # 走 SampleCountCache：命中即返，未命中并发 glob（thread pool）。
        codes = [item.get("code") or "" for item in result.get("items", [])]
        counts = cache.counts_for(codes)

        # 封面 fallback：见模块级 ``local_cover_fallback``。
        mw_root = getattr(request.app.state.settings, "mostwanted_library_root", None)

        # 封面代理：跟随 GalleryState 的 image_proxy 标志（与 /api/movies 共用同一 helper）
        # local_exists：查 gallery.library_index（in-memory）。整理完的车 →
        # local_exists=true → 前端徽章变「📁 已整理」（紫色），点击按钮消失。
        # 匹配规则见上方 _is_local（LibraryIndex.find_video_match：同片且含正片）。
        # 「本地已有」每项只判一次，结果同时用于 local_exists 和 local_meta_only
        enriched = []
        for item in result.get("items", []):
            code = item.get("code") or ""
            local = _is_local(code)
            enriched.append({
                **item,
                "cover": local_cover_fallback(
                    mw_root,
                    code,
                    proxied_url(item.get("cover_url") or item.get("cover"), gallery),
                ),
                "local_samples": counts.get(code.upper(), 0),
                "local_exists": local,
                "local_meta_only": (not local) and _meta_only(code),
            })
        result["items"] = enriched
        return result

    @app.get("/api/wanted/{carid}/gallery-images")
    def gallery_images(carid: str, request: Request) -> Dict[str, Any]:
        """列出该车在本地的 cover + samples URL。文件夹不存在返回空集。

        用 ``def`` 而非 ``async def``：路由内做 NFS sync I/O（folder glob / exists），
        FastAPI 会自动放到 thread pool 跑，避免在 scrape 进行时阻塞 event loop。
        """
        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")
        settings = request.app.state.settings
        mw_root: Optional[Path] = settings.mostwanted_library_root
        if not mw_root:
            return {"cover": None, "samples": [], "folder_exists": False}

        folder = _find_movie_folder(Path(mw_root), carid_norm)
        if not folder:
            return {"cover": None, "samples": [], "folder_exists": False}

        cover_path = folder / "cover.jpg"
        cover_url: Optional[str] = (
            f"/api/wanted/{carid_norm}/image?type=cover" if cover_path.exists() else None
        )

        sample_paths = sorted(
            folder.glob("sample_*.jpg"),
            # 按数字 idx 排序而非文件名（sample_10.jpg 不能排在 sample_2.jpg 前面）
            key=lambda p: int(_SAMPLE_IDX_RE.match(p.name).group(1))
            if _SAMPLE_IDX_RE.match(p.name)
            else 0,
        )
        samples: List[str] = []
        for p in sample_paths:
            # 直接从文件名取 idx，保证 URL idx 与磁盘文件名一致
            # （不依赖连续编号——用户手动删了某张也不会 404）
            m = _SAMPLE_IDX_RE.match(p.name)
            if not m:
                continue
            idx = int(m.group(1))
            samples.append(
                f"/api/wanted/{carid_norm}/image?type=sample&idx={idx}"
            )

        return {
            "cover": cover_url,
            "samples": samples,
            "folder_exists": True,
            "folder_name": folder.name,
        }

    @app.get("/api/wanted/{carid}/image")
    def serve_image(
        carid: str,
        request: Request,
        type: str = Query(..., pattern="^(cover|sample)$"),
        idx: int = Query(1, ge=1, le=999),
    ):
        """返回 cover.jpg 或 sample_NNN.jpg 的字节流。

        用 ``def`` 而非 ``async def``：FileResponse 是 sync I/O，scrape 进行时
        在 thread pool 里跑可以避免阻塞 event loop。
        """
        carid_norm = carid.strip().upper()
        if not CARID_RE.fullmatch(carid_norm):
            raise HTTPException(status_code=400, detail="非法的车牌")
        settings = request.app.state.settings
        mw_root: Optional[Path] = settings.mostwanted_library_root
        if not mw_root:
            raise HTTPException(status_code=503, detail="未配置 MOSTWANTED_LIBRARY_ROOT")

        folder = _find_movie_folder(Path(mw_root), carid_norm)
        if not folder:
            raise HTTPException(status_code=404, detail=f"未找到 {carid_norm} 的本地文件夹")

        if type == "cover":
            target = folder / "cover.jpg"
        else:  # sample
            target = folder / f"sample_{idx:03d}.jpg"

        if not target.exists():
            raise HTTPException(status_code=404, detail=f"文件不存在：{target.name}")

        # cover.jpg / sample_NNN.jpg 文件名稳定 + 内容不变 → 浏览器可永久缓存
        # （无 ETag/Last-Modified 也行，文件名已经隐含版本信息）
        return FileResponse(
            target,
            media_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=31536000, immutable"},
        )
