"""Wanted 服务：JAVLibrary Most Wanted 的状态 + 后台刷新任务管理。

设计：
- 单实例运行：同一时刻只允许一个刷新任务（再触发返回 already_running）
- ``movie_list`` 在内存缓存 + 磁盘持久化（``output/javlibrary_movies.json``）
  启动时从磁盘加载，运行中由 ``refresh_wanted`` 改写
- 按月分桶：``_bucket`` 字段（YYYY-MM）由 ``release_date`` 推导
  没有 release_date 的归入 ``unknown``，前端在 UI 单独显示

P2 优化：
- ``_movies`` 在 ``reload`` / ``save`` 后立即按 ``release_date`` 倒序、一次性
  生成 ``_sorted_movies``（immutable until next save）。后续 list 只需过滤
  + 切片，不必每次都 sort。
- ``months`` 摘要（含 / 不含 missing 两份） + ``missing_in_remote_count``
  同样在 reload/save 时预算好，list() 直接读，O(1) 拿到。
- 整个 list() 路径从「3 次全量遍历 + 排序」降到「1 次过滤 + 切片」。
"""

from __future__ import annotations

import copy
import json
import logging
import shutil
import threading
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from .sample_cache import SampleCountCache

from .wanted_refresh import (
    WantedRefreshJob,
    _bucket_for_release_date,
    commit_wanted_changes,
    new_job,
    refresh_wanted,
)

logger = logging.getLogger("gallery.wanted")

__all__ = ["WantedService", "WantedRefreshJob", "_bucket_for_release_date", "STATUS_VALUES"]


def _matches_query(movie: Dict[str, Any], q_lower: str) -> bool:
    """wanted 单部是否匹配搜索关键字（已 lower + strip）。

    匹配字段：车牌 / 标题 / 演员（任一命中即 True）。
    大小写不敏感、unicode 子串匹配（演员里可能有日文片假名/汉字混排，
    单纯 .lower() 对中日字符是 no-op，但留着不影响行为）。
    """
    code = (movie.get("code") or "").lower()
    if q_lower in code:
        return True
    title = (movie.get("title") or "").lower()
    if q_lower in title:
        return True
    actors = (movie.get("actors") or "").lower()
    if q_lower in actors:
        return True
    return False


# Wanted 状态枚举（与前端 statusPicker 的 data-status 对齐）。
# "none" 表示「没有任何 NAS / 本地库标记」的影片。
# "deleted" 表示「用户手动删除本地文件夹后」的影片（最高优先级，
# 即便 NAS 正在下载 / 本地库已存在也显示"已删除"）。
STATUS_VALUES = ("none", "downloading", "downloaded", "organized", "deleted")
_STATUS_SET = frozenset(STATUS_VALUES)


def _status_of(
    movie: Dict[str, Any],
    nas_downloading: set,
    nas_completed: set,
    local_exists_by_code: set,
    is_local: Optional[Callable[[str], bool]] = None,
) -> str:
    """判定 wanted 单部的状态（优先级：deleted > downloading > organized > downloaded > none）。

    ``_status="deleted"`` 是用户在 UI 显式删除本地文件夹后的标记——
    最高优先级，避免"已删除"的车片同时显示"已下载" / "已整理"误导用户。

    ``nas_downloading`` / ``nas_completed`` 是从 zspace 服务来的 car id 集合
    （大写）；``local_exists_by_code`` 是 gallery.library_index 命中的 car id 集合
    （大写）。wanted 服务本身不直接读这些，由 route 层负责查询后传进来。

    ``is_local``：可选的判定函数（``code -> 本地库是否有正片``）。传入时优先于
    ``local_exists_by_code``，这样列表筛选 / 计数和卡片徽章可以用**同一个**
    匹配规则（含版本后缀、且要求有正片），不会出现"筛选说没有、徽章说已整理"。
    """
    code = (movie.get("code") or "").upper()
    if not code:
        return "none"
    # 终端状态优先：用户显式删除的车片不再被 NAS / 本地库状态覆盖
    if (movie.get("_status") or "").lower() == "deleted":
        return "deleted"
    if code in nas_downloading:
        return "downloading"
    local = is_local(code) if is_local is not None else (code in local_exists_by_code)
    if local:
        return "organized"
    if code in nas_completed:
        return "downloaded"
    return "none"


def _folder_contains_video(folder: Path) -> bool:
    """目录（递归）里是否有视频 / 未完成的视频文件——有的话绝不物理删除。"""
    from javlibraryscrapy.utils.nfo import VIDEO_EXTENSIONS  # noqa: PLC0415

    protected = set(VIDEO_EXTENSIONS) | {".part", ".xltd", ".td"}
    try:
        return any(
            p.is_file() and p.suffix.lower() in protected for p in folder.rglob("*")
        )
    except OSError:
        return True  # 读不了 → 当作有视频，宁可不删


def _count_files(folder: Path) -> Optional[int]:
    """目录里（递归）有多少个文件；读不了返回 None。只用于给用户展示。"""
    try:
        return sum(1 for p in folder.rglob("*") if p.is_file())
    except OSError:
        return None


class WantedService:
    """Wanted 状态 + 后台任务管理。

    ``javlibrary_url``：JAVLibrary「最想要」列表入口 URL（默认 c99i.com 镜像；
    切镜像/换原站时改 .env 的 ``JAVLIBRARY_URL``）。
    ``javlibrary_proxy``：JAVLibrary 镜像抓取时使用的代理，受 ``.env`` 的
    ``PROXY_JAVLIBRARY_ENABLED`` 控制；c99i.com 默认不需要。
    ``javbus_proxy``：JavBus 详情抓取时使用的代理，受 ``.env`` 的
    ``PROXY_JAVBUS_ENABLED`` 控制（JavBus 需代理绕过 Cloudflare）。
    """

    def __init__(
        self,
        data_path: Path,
        javlibrary_url: str = "https://www.c99i.com/cn/vl_mostwanted.php",
        javlibrary_proxy: Optional[str] = None,
        javbus_proxy: Optional[str] = None,
    ):
        self.data_path = Path(data_path)
        self.javlibrary_url = javlibrary_url
        self.javlibrary_proxy = javlibrary_proxy
        self.javbus_proxy = javbus_proxy
        self._lock = threading.Lock()
        self._movies: List[Dict[str, Any]] = []
        # ---- 派生数据（reload/save 时一次性算好）----
        self._sorted_movies: List[Dict[str, Any]] = []      # 按 release_date desc 预排
        self._months_with_missing: List[Dict[str, Any]] = []  # 月份桶计数（包含 missing_in_remote）
        self._months_without_missing: List[Dict[str, Any]] = []  # 月份桶计数（不含 missing）
        self._missing_count: int = 0  # 整个集合 missing_in_remote 总数
        self.job: Optional[WantedRefreshJob] = None
        self._thread: Optional[threading.Thread] = None
        self._loaded_at: Optional[str] = None
        # 最近一次"从磁盘读到 / 成功落盘"的深拷贝快照：三方合并的基线。
        # 不能拿 self._movies 当基线——调用方会先就地改它的条目再 commit。
        self._baseline: List[Dict[str, Any]] = []
        self.reload()

    # ---- 加载 / 持久化 ----
    def reload(self) -> None:
        """从磁盘重新加载（覆盖内存列表）。同时重算派生数据。"""
        with self._lock:
            if not self.data_path.exists():
                self._movies = []
                self._baseline = []
                self._sorted_movies = []
                self._months_with_missing = []
                self._months_without_missing = []
                self._missing_count = 0
                self._loaded_at = None
                return
            try:
                with open(self.data_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(f"wanted JSON 加载失败：{e}")
                self._movies = []
                self._baseline = []
                self._sorted_movies = []
                self._months_with_missing = []
                self._months_without_missing = []
                self._missing_count = 0
                self._loaded_at = None
                return
            # 兜底：补 _bucket
            for entry in raw:
                if "_bucket" not in entry and "release_date" in entry:
                    rd = entry.get("release_date") or ""
                    entry["_bucket"] = rd[:7] if (len(rd) >= 7 and rd[4] == "-") else "unknown"
            self._movies = raw
            self._baseline = copy.deepcopy(raw)
            self._recompute_derived_unlocked()
            self._loaded_at = datetime.now().isoformat(timespec="seconds")
            logger.info(f"wanted 已加载 {len(self._movies)} 部（{self.data_path}）")

    def save(self, movies: List[Dict[str, Any]]) -> None:
        """原子写。``refresh_wanted`` 内部用，外部不直接调用。同时重算派生数据。"""
        with self._lock:
            self._commit_unlocked(movies)

    def _commit_unlocked(self, movies: List[Dict[str, Any]]) -> None:
        """落盘 + 发布内存快照。调用方需持有 ``_lock``。

        写盘前先按"内存基线 → 磁盘现状"做三方合并（后台刷新可能已经往文件里
        追加了新条目）；本次操作改过的条目以磁盘最新版本为底、只叠加本次改过的
        字段，用户的删除 / 重抓不会被刷新结果冲掉（``commit_wanted_changes``
        的 ``writer_wins``，见 :func:`merge_disk_changes`）。
        合并后在同一把文件锁内原子写，最后才替换内存并重算派生数据。
        任何 OSError 原样抛出：内存**不会**被更新成一份没落盘的数据。
        磁盘文件存在却读不出（损坏）时同样抛错——宁可让这次操作失败，
        也不用"内存里的残缺列表"把可能还能手工修复的文件覆盖掉。
        """
        commit_wanted_changes(self.data_path, self._baseline, movies)
        self._movies = movies
        self._baseline = copy.deepcopy(movies)
        self._recompute_derived_unlocked()
        self._loaded_at = datetime.now().isoformat(timespec="seconds")

    # ---- 派生数据（在锁内调用）----
    def _recompute_derived_unlocked(self) -> None:
        """调用方需持有 ``_lock``。

        - 预排序：``release_date`` 倒序，空日期落到最后（与原行为一致）
        - 月份桶计数：含/不含 missing 各算一份
        - missing_in_remote 总数
        """
        movies = self._movies
        # 排序：空 release_date 落到最后（reverse=True 把 "" 排到末尾）
        self._sorted_movies = sorted(
            movies,
            key=lambda m: (m.get("release_date") or ""),
            reverse=True,
        )
        # missing 总数（独立于 include_missing 参数）
        self._missing_count = sum(1 for m in movies if m.get("missing_in_remote"))
        # 两份月份桶摘要
        self._months_with_missing = self._compute_months_summary(movies, include_missing=True)
        self._months_without_missing = self._compute_months_summary(movies, include_missing=False)

    # ---- 列表查询 ----
    def list_months(
        self,
        include_missing: bool = True,
    ) -> Dict[str, Any]:
        """只返回月份桶摘要 + 整个集合的 missing_in_remote 计数。

        P2：直接读预计算的派生数据，O(1)。
        """
        with self._lock:
            months = (
                self._months_with_missing if include_missing
                else self._months_without_missing
            )
            missing_count = self._missing_count
            return {
                "months": list(months),  # 防御性 copy，调用方不要修改
                "missing_in_remote_count": missing_count,
            }

    @staticmethod
    def _compute_months_summary(
        movies: List[Dict[str, Any]],
        include_missing: bool,
    ) -> List[Dict[str, Any]]:
        """月份桶计数 + 排序（``unknown`` 排最后，按月份倒序）。"""
        bucket_counter: Counter = Counter()
        for m in movies:
            if m.get("missing_in_remote") and not include_missing:
                continue
            bkt = m.get("_bucket") or "unknown"
            if bkt == "":
                bkt = "unknown"
            bucket_counter[bkt] += 1
        return [
            {"month": b, "count": c}
            for b, c in sorted(
                bucket_counter.items(),
                key=lambda x: (x[0] == "unknown", x[0]),
                reverse=True,
            )
        ]

    def get(self, code: str) -> Optional[Dict[str, Any]]:
        """按车牌查 wanted 记录（大小写不敏感），未找到返回 None。

        镜像 :meth:`LibraryIndex.get` 接口；调用方在锁外只读快照，
        所以无需拿 ``_lock``（``_movies`` 字典本身在 reload/save 时被整体替换，
        读端可能短暂看到旧值，但语义安全）。
        """
        if not code:
            return None
        target = code.strip().upper()
        for m in self._movies:
            if (m.get("code") or "").upper() == target:
                return m
        return None

    def list(
        self,
        month: str = "",
        page: int = 1,
        size: int = 60,
        include_missing: bool = True,
        q: str = "",
        status_filter: str = "",
        nas_downloading: Optional[set] = None,
        nas_completed: Optional[set] = None,
        local_exists_by_code: Optional[set] = None,
        is_local: Optional[Callable[[str], bool]] = None,
    ) -> Dict[str, Any]:
        """按月份筛选 + 关键字搜索 + 状态筛选 + 分页。

        同时返回 ``months`` 列表（月份桶摘要）+ ``status_counts``（**5 状态**
        全局计数：none / downloading / downloaded / organized / deleted，
        与当前 month/q/filter 无关）。status_counts 用于前端
        ``statusPicker`` 控件显示「下载中 12 / 已下载 8 / 已整理 34 / 已删除 5」。

        状态判定优先级（_status_of）：
            ``deleted`` > ``downloading`` > ``organized`` > ``downloaded`` > ``none``。
        ``deleted`` 最高优先级：用户显式删除本地文件夹后，NAS / 本地库的标记
        不再覆盖它，确保 UI 一致显示「已删除」。

        P2：派生数据（months 摘要、missing 总数）已预计算，``_sorted_movies``
        已按 release_date 倒序。本方法只需一次过滤 + 切片。

        ``q`` 是大小写不敏感的子串搜索，匹配车牌 / 标题 / 演员（任一命中即返回）。
        之前的版本把搜索留在前端做（``applyLocalFilter``），导致只能搜当前页 60 部。
        现在下沉到服务端，搜全部 129 部；前端用 debounce 输入框触发重拉。

        ``status_filter`` 是 ``STATUS_VALUES`` 之一：空字符串表示不过滤。
        状态判定需要 NAS codes + local_exists，由 route 层查询后传进来
        （wanted 服务不直接依赖 gallery / zspace）。
        """
        nas_downloading = nas_downloading or set()
        nas_completed = nas_completed or set()
        local_exists_by_code = local_exists_by_code or set()
        is_local = is_local or (lambda c: c in local_exists_by_code)

        with self._lock:
            all_sorted = self._sorted_movies
            months = (
                self._months_with_missing if include_missing
                else self._months_without_missing
            )
            missing_count = self._missing_count

        # 全局状态计数（不受 month/q/filter 影响）—— 一次性算好，O(N)
        status_counts: Dict[str, int] = {s: 0 for s in STATUS_VALUES}
        for m in all_sorted:
            s = _status_of(m, nas_downloading, nas_completed, local_exists_by_code, is_local)
            status_counts[s] += 1

        # 单次过滤：月份 + include_missing + 关键字搜索 + 状态
        items = all_sorted
        if month:
            items = [m for m in items if (m.get("_bucket") or "unknown") == month]
        if not include_missing:
            items = [m for m in items if not m.get("missing_in_remote")]
        q_norm = q.strip().lower()
        if q_norm:
            items = [m for m in items if _matches_query(m, q_norm)]
        if status_filter and status_filter in _STATUS_SET:
            items = [
                m for m in items
                if _status_of(
                    m, nas_downloading, nas_completed, local_exists_by_code, is_local
                ) == status_filter
            ]
        # 已是倒序，直接切片
        total = len(items)
        page = max(1, page)
        size = min(200, max(1, size))
        start = (page - 1) * size
        page_items = items[start:start + size]

        return {
            "months": list(months),  # 防御性 copy
            "status_counts": status_counts,
            "items": page_items,
            "total": total,
            "page": page,
            "size": size,
            "month": month,
            "q": q,
            "status_filter": status_filter,
            "missing_in_remote_count": missing_count,
        }

    # ---- 任务管理 ----
    def start_refresh(
        self,
        max_pages: Optional[int] = 2,
        sample_cache: Optional["SampleCountCache"] = None,
    ) -> Dict[str, Any]:
        """启动后台刷新任务。

        返回：``{"job_id": str, "is_already_running": bool}``
        ``sample_cache`` 透传给后台线程，落盘后回填（避免下次扫描 NFS）。
        ``max_pages`` 默认 2（Most Wanted 头部热度最高，2 页 ≈ 40 部够日常用）；
        传 None 显式抓全站。
        """
        with self._lock:
            if self.job is not None and self.job.status == "running":
                return {
                    "job_id": self.job.id,
                    "is_already_running": True,
                }
            job = new_job()
            self.job = job
            t = threading.Thread(
                target=refresh_wanted,
                args=(
                    self.data_path,
                    self.javlibrary_url,
                    self.javlibrary_proxy,
                    self.javbus_proxy,
                    job,
                ),
                kwargs={
                    "max_pages": max_pages,
                    "on_complete": self.reload,
                    "sample_cache": sample_cache,
                },
                daemon=True,
            )
            self._thread = t
            t.start()
            return {
                "job_id": job.id,
                "is_already_running": False,
            }

    def get_refresh_status(self) -> Optional[Dict[str, Any]]:
        """当前任务快照；没有时返回 None。"""
        with self._lock:
            if self.job is None:
                return None
            return self.job.snapshot()

    def get_data_path(self) -> Path:
        return self.data_path

    # ---- 单车 JavBus 重抓（手动） ----
    def fetch_one_javbus(
        self,
        code: str,
        *,
        title: Optional[str] = None,
        cover_url: Optional[str] = None,
        mw_root: Optional[Path] = None,
        sample_cache: Optional["SampleCountCache"] = None,
    ) -> Dict[str, Any]:
        """对单个车牌手动重抓 JavBus，更新内存 + 落盘 + reload 派生数据。

        - 如果 code 不在 JSON：新建一条最小记录（仅 ``code/title/cover_url``，
          ``_status=pending``，``_bucket=unknown``），再抓 JavBus；这样可以
          手工给"曾经失败后被 cleanup 删除"的车牌重新尝试（无需先走全站刷新）。
        - 抓取成功：写入 ``release_date/actors/producer/publisher/category``，
          ``_status=ready``，``_bucket=YYYY-MM``，清 ``missing_in_remote``。
        - 抓取失败：``_status=failed``，``_bucket=unknown``，``release_date=""``。

        **undelete 语义**：如果条目当前 ``_status="deleted"``（用户先前删除
        过本地文件夹），手动调本方法 = 显式 undelete：成功 → ``_status="ready"``，
        失败 → ``_status="failed"``。前端 ↻ 按钮在已删除车片上是隐藏的
        （避免误触），但 API 仍允许——便于脚本 / 用户从「已删除」chip 里手动
        恢复某条记录。自动 Most Wanted 刷新（``merge_wanted``）会跳过 deleted
        条目，不复活。

        ``mw_root``：本地库根目录；非空时把 cover/samples 落到
        ``<root>/<CARID> <title>/``。不传则不落本地库（仍写 JSON 元数据）。

        返回：``{"code", "ok", "status_code", "error", "bucket", "release_date",
        "created", "saved"}`` 供 route 直接 jsonify。
        """
        from .wanted_refresh import scrape_one_javbus

        code_norm = (code or "").strip().upper()
        if not code_norm:
            return {"code": code_norm, "ok": False, "error": "空车牌"}

        # 取 cover_url 用于 poster.jpg 下载：caller 显式传入优先（CLI 等场景），
        # 否则从内部 JSON 状态里读已有值（前端点 ↻ 时 body 是空的，cover_url 必须
        # 从内存恢复，否则 poster.jpg 永远不下）
        if not cover_url:
            with self._lock:
                existing_for_cover = next(
                    (m for m in self._movies
                     if (m.get("code") or "").upper() == code_norm),
                    None,
                )
            if existing_for_cover:
                cover_url = (existing_for_cover.get("cover_url") or "").strip() or None

        result = scrape_one_javbus(
            code_norm,
            self.javbus_proxy,
            mw_root=mw_root,
            sample_cache=sample_cache,
            cover_url=cover_url,
        )

        ok = bool(result.get("ok"))
        info = result.get("info") or {}
        status_code = result.get("status_code")
        saved = result.get("saved")

        with self._lock:
            movies = list(self._movies)  # 防御性 copy，避免外部迭代时被改
            existing = next(
                (m for m in movies if (m.get("code") or "").upper() == code_norm),
                None,
            )
            created = False
            if existing is None:
                existing = {
                    "id": "",
                    "code": code_norm,
                    "title": (title or "").strip(),
                    "cover_url": (cover_url or "").strip(),
                    "release_date": "",
                    "magnet": "",
                    "_status": "pending",
                    "_bucket": "unknown",
                    "_seen_at": datetime.now().isoformat(timespec="seconds"),
                    "_updated_at": datetime.now().isoformat(timespec="seconds"),
                    "missing_in_remote": False,
                }
                movies.append(existing)
                created = True

            if ok:
                existing["release_date"] = (info.get("release_date") or "").strip()
                existing["actors"] = (info.get("actors") or "").strip()
                existing["producer"] = (info.get("producer") or "").strip()
                existing["publisher"] = (info.get("publisher") or "").strip()
                existing["category"] = (info.get("category") or "").strip()
                existing["magnet"] = (info.get("magnet") or "").strip()
                # title 优先用 JavBus 返回的（通常更准），回退到 caller 传值
                info_title = (info.get("title") or "").strip()
                if info_title:
                    existing["title"] = info_title
                # cover_url 不从 JavBus 写回：
                #   - JavbusSpider.parse 把 ``cover`` 存成本地 Path（不是远程 URL），
                #     写入 JSON 会让前端 ``<img src=...>`` 拿到 ``Z:\\Private\\...`` 失败
                #   - cover_url 应该由 JAVLibrary 抓取阶段提供；保持原值不变
                # 已存在条目：保留 JAVLibrary URL；新建条目若 caller 没传：保持空串
                # （下次 JAVLibrary refresh 会补上）
                existing["_bucket"] = _bucket_for_release_date(existing["release_date"])
                existing["_status"] = "ready"
                existing["missing_in_remote"] = False
                existing["_updated_at"] = datetime.now().isoformat(timespec="seconds")
            else:
                # 失败时：若是本次新建的条目 → 直接回滚不入盘，避免 JSON 被
                # "对不存在车牌试一次就多一条 failed/unknown" 污染；若是已存在的
                # 条目 → 保留为 failed（让用户看到"我之前确实试过"），便于下次重试
                if created:
                    movies.remove(existing)
                    created = False
                    logger.info(
                        f"单车 JavBus 重抓 {code_norm} 失败且条目是新建的，回滚不入盘"
                    )
                else:
                    existing["release_date"] = ""
                    existing["_bucket"] = "unknown"
                    existing["_status"] = "failed"
                    existing["_updated_at"] = datetime.now().isoformat(timespec="seconds")

            # 落盘 + 重算派生数据（save 内部已上锁；这里已持锁，拆开做）
            self._commit_unlocked(movies)

        return {
            "code": code_norm,
            "ok": ok,
            "status_code": status_code,
            "error": result.get("error"),
            # rollback 路径（失败且是新建条目）：existing 已从 movies 移除，
            # 不要暴露它的初始字段给前端；直接给"未持久化"的占位值
            "bucket": "unknown" if not ok else existing.get("_bucket"),
            "release_date": "" if not ok else (existing.get("release_date") or ""),
            "title": "" if not ok else (existing.get("title") or ""),
            "created": created,
            "saved": saved if ok else None,
            # 完整的更新后条目（供前端 in-place 更新卡片，不需要重新 load 全表）：
            # - 成功：返回带最新 release_date/bucket/_status 的完整 entry
            # - 失败 + 已存在：返回带 failed 状态的完整 entry（让前端只刷一张卡）
            # - 失败 + 新建被回滚：返回 None（前端需要走全表 load，新条目未持久化）
            "movie": dict(existing) if ok or not created else None,
        }

    # ---- 批量 JavBus 重抓（手动输入多车牌）----
    def fetch_batch_javbus(
        self,
        codes: List[str],
        *,
        titles: Optional[Dict[str, str]] = None,
        cover_urls: Optional[Dict[str, str]] = None,
        mw_root: Optional[Path] = None,
        sample_cache: Optional["SampleCountCache"] = None,
    ) -> Dict[str, Any]:
        """批量手动重抓 JavBus，更新内存 + 落盘 + reload 派生数据。

        与 :meth:`fetch_one_javbus` 的区别：
            - 单 ``AsyncDynamicSession`` 复用到所有车牌，避免每部重建
              Chromium 上下文（每部 3-5s 启动开销；批量 5 部省 12-20s）
            - 输入 ``codes: List[str]`` + 输出 ``{results: [...], summary: {...}}``
            - 内部去重 + 大写化（保留首次顺序）
            - 单次原子落盘（不是每部一次写）

        每部处理逻辑与单部一致：
            - 不在 JSON → 新建最小记录 + 抓 JAVBus；成功 → 写完整字段；
              失败 → 直接回滚不入盘
            - 在 JSON → 抓成功 → 更新字段；失败 → 标 failed 但保留条目

        **undelete 语义**：与 :meth:`fetch_one_javbus` 一致——批量输入里若某
        条车片当前 ``_status="deleted"``，抓取成功会"复活"为 ``ready``。
        自动 Most Wanted 刷新路径不会带 deleted 车片到这里（``merge_wanted``
        已过滤），所以这条路径只在前端 ➕ 添加车牌（含显式删过但想恢复的）
        触发。

        Returns::

            ``{
                "results": [
                    {"code", "ok", "status_code", "error",
                     "bucket", "release_date", "title",
                     "created", "saved", "movie"},
                    ...
                ],
                "summary": {"total": int, "ok": int, "failed": int,
                            "created": int, "rolled_back": int},
            }``

        ``results[i]`` 的 schema 与 :meth:`fetch_one_javbus` 返回对齐，
        便于前端共用一个结果渲染函数。
        """
        from .wanted_refresh import scrape_batch_javbus

        # 输入预处理：去空 + 大写 + 去重（保序）
        seen: set[str] = set()
        normalized: List[str] = []
        for raw in codes or []:
            cu = (raw or "").strip().upper()
            if cu and cu not in seen:
                seen.add(cu)
                normalized.append(cu)
        if not normalized:
            return {
                "results": [],
                "summary": {"total": 0, "ok": 0, "failed": 0,
                            "created": 0, "rolled_back": 0},
            }

        # 调批量抓取（单 session，复用 MovieExporter）
        scraped = scrape_batch_javbus(
            normalized,
            self.javbus_proxy,
            mw_root=mw_root,
            sample_cache=sample_cache,
            cover_urls=cover_urls,
        )
        # 索引：code → scrape result
        scraped_by_code = {r["code"]: r for r in scraped}

        titles = titles or {}
        cover_urls = cover_urls or {}

        with self._lock:
            movies = list(self._movies)  # 防御性 copy
            results: List[Dict[str, Any]] = []
            created_count = 0
            ok_count = 0
            failed_count = 0
            rolled_back_count = 0

            for code in normalized:
                result = scraped_by_code.get(code)
                # 整体异常（导入失败 / 超时）时所有车共享同一个 error
                if result is None:
                    results.append({
                        "code": code,
                        "ok": False,
                        "status_code": None,
                        "error": "抓取无结果（service 异常）",
                        "bucket": "unknown",
                        "release_date": "",
                        "title": "",
                        "created": False,
                        "saved": None,
                        "movie": None,
                    })
                    failed_count += 1
                    continue

                ok = bool(result.get("ok"))
                info = result.get("info") or {}
                status_code = result.get("status_code")
                saved = result.get("saved")

                existing = next(
                    (m for m in movies
                     if (m.get("code") or "").upper() == code),
                    None,
                )
                created = False
                if existing is None:
                    existing = {
                        "id": "",
                        "code": code,
                        "title": (titles.get(code) or "").strip(),
                        "cover_url": (cover_urls.get(code) or "").strip(),
                        "release_date": "",
                        "magnet": "",
                        "_status": "pending",
                        "_bucket": "unknown",
                        "_seen_at": datetime.now().isoformat(timespec="seconds"),
                        "_updated_at": datetime.now().isoformat(timespec="seconds"),
                        "missing_in_remote": False,
                    }
                    movies.append(existing)
                    created = True

                if ok:
                    existing["release_date"] = (info.get("release_date") or "").strip()
                    existing["actors"] = (info.get("actors") or "").strip()
                    existing["producer"] = (info.get("producer") or "").strip()
                    existing["publisher"] = (info.get("publisher") or "").strip()
                    existing["category"] = (info.get("category") or "").strip()
                    existing["magnet"] = (info.get("magnet") or "").strip()
                    info_title = (info.get("title") or "").strip()
                    if info_title:
                        existing["title"] = info_title
                    # cover_url 不从 JavBus 写回（与 fetch_one_javbus 行为一致）
                    existing["_bucket"] = _bucket_for_release_date(existing["release_date"])
                    existing["_status"] = "ready"
                    existing["missing_in_remote"] = False
                    existing["_updated_at"] = datetime.now().isoformat(timespec="seconds")
                    if created:
                        created_count += 1
                    ok_count += 1
                else:
                    if created:
                        # 失败 + 新建：回滚不入盘（避免 failed/unknown 死条目污染）
                        movies.remove(existing)
                        created = False
                        rolled_back_count += 1
                        logger.info(
                            f"批量 JavBus 重抓 {code} 失败且条目是新建的，回滚不入盘"
                        )
                    else:
                        existing["release_date"] = ""
                        existing["_bucket"] = "unknown"
                        existing["_status"] = "failed"
                        existing["_updated_at"] = datetime.now().isoformat(timespec="seconds")
                    failed_count += 1

                results.append({
                    "code": code,
                    "ok": ok,
                    "status_code": status_code,
                    "error": result.get("error"),
                    "bucket": "unknown" if not ok else existing.get("_bucket"),
                    "release_date": "" if not ok else (existing.get("release_date") or ""),
                    "title": "" if not ok else (existing.get("title") or ""),
                    "created": created,
                    "saved": saved if ok else None,
                    "movie": dict(existing) if ok or not created else None,
                })

            # 一次原子落盘（所有结果合并后再写；崩了丢所有 = 比逐部写更安全）
            self._commit_unlocked(movies)

        return {
            "results": results,
            "summary": {
                "total": len(normalized),
                "ok": ok_count,
                "failed": failed_count,
                "created": created_count,
                "rolled_back": rolled_back_count,
            },
        }

    def _asset_target(
        self, code_norm: str, mw_root: Optional[Path]
    ) -> Dict[str, Any]:
        """只读地判定「这个车牌的素材目录能不能安全清理」；预演和提交共用。

        返回 ``{"folder", "file_count", "can_remove", "reason", "matches"}``：
        ``folder`` 是唯一匹配到的目录（没有或匹配到多个则为 None），``can_remove``
        为 True 时才允许删，否则 ``reason`` 说明为什么不能删。**不改任何文件。**

        - 只在显式传入的 ``mw_root`` 下找 ``<CARID> <title>/``（大小写不敏感前缀
          匹配）；不回退到索引所在目录——那里可能混放索引、日志甚至正片
        - 匹配到多个目录、或目录里含视频（含 ``.part`` 等未完成文件）→ 拒绝
        """
        out: Dict[str, Any] = {
            "folder": None, "file_count": None, "can_remove": False,
            "reason": None, "matches": [],
        }
        if mw_root is None:
            out["reason"] = "未配置 MOSTWANTED_LIBRARY_ROOT：只标记删除，未清理磁盘文件"
            return out
        if not mw_root.is_dir():
            out["reason"] = f"素材根目录不存在 {mw_root}：只标记删除，未清理磁盘文件"
            return out
        prefix = code_norm + " "
        try:
            matches = sorted(
                entry for entry in mw_root.iterdir()
                if entry.is_dir() and entry.name.upper().startswith(prefix)
            )
        except OSError as e:
            out["reason"] = f"枚举 {mw_root} 失败：{e}（只标记删除，未清理磁盘文件）"
            logger.warning(out["reason"])
            return out
        out["matches"] = matches
        if not matches:
            out["reason"] = f"本地没有找到 {code_norm} 的素材目录：只标记删除"
            return out
        if len(matches) > 1:
            out["reason"] = (
                f"匹配到 {len(matches)} 个目录"
                f"（{'、'.join(c.name for c in matches)}），无法确定删除哪一个"
                "：只标记删除，未清理磁盘文件"
            )
            return out
        folder = matches[0]
        out["folder"] = folder
        if _folder_contains_video(folder):
            out["reason"] = (
                f"目录 {folder.name} 内含视频文件，不会删除"
                "；如需删除正片请手动处理"
            )
            return out
        out["can_remove"] = True
        out["file_count"] = _count_files(folder)
        return out

    def preview_delete_one(
        self, code: str, *, mw_root: Optional[Path] = None
    ) -> Dict[str, Any]:
        """删除前的只读预演：告诉用户会标记什么、会不会动磁盘、动哪个目录。

        「删除候选」默认只写标记；清素材必须由用户在确认框里显式勾选，所以要先
        让用户看到目标目录和文件数（检视报告 P0-2 改法「展示目标及文件数」）。
        不改任何文件。返回::

            ``{"code", "title", "record_exists", "already_deleted",
               "folder", "file_count", "can_remove_assets", "reason"}``
        """
        code_norm = (code or "").strip().upper()
        if not code_norm:
            return {"code": code_norm, "error": "空车牌", "can_remove_assets": False}
        with self._lock:
            record = next(
                (dict(m) for m in self._movies
                 if (m.get("code") or "").upper() == code_norm),
                None,
            )
        # 磁盘 I/O 放在锁外（素材根可能在 NFS / SMB 上）
        target = self._asset_target(code_norm, mw_root)
        return {
            "code": code_norm,
            "title": (record or {}).get("title") or "",
            "record_exists": record is not None,
            "already_deleted": (record or {}).get("_status", "") == "deleted",
            "folder": str(target["folder"]) if target["folder"] else None,
            "file_count": target["file_count"],
            "can_remove_assets": target["can_remove"],
            "reason": target["reason"],
        }

    # ---- 删除 wanted 单部（标记状态；清素材需显式要求）----
    def delete_one(
        self,
        code: str,
        *,
        mw_root: Optional[Path] = None,
        remove_assets: bool = False,
    ) -> Dict[str, Any]:
        """删除 wanted 单部：在 JSON 中标记 ``_status="deleted"``；可选地删除本地素材目录。

        行为：
          - 先把删除标记落盘，再清理目录：即使清理失败 / 进程崩溃，自动刷新
            也不会把这条记录"复活"
          - **默认只标记**（``remove_assets=False``），完全不碰磁盘；清素材必须由
            调用方显式要求（前端确认框里的勾选，默认不勾）
          - ``remove_assets=True`` 时也只在显式传入的 ``mw_root`` 下找
            ``<CARID> <title>/``（大小写不敏感前缀匹配）；**不再回退到索引所在
            目录**（那里可能混放正片）
          - 匹配到多个目录、或目录里含视频文件 → 拒绝物理删除，只做标记，
            ``error`` 里说明原因（判定与 :meth:`preview_delete_one` 共用，提交时
            会按此刻的磁盘状态再判一次）
          - ``remove_assets=False`` → 只标记，完全不碰磁盘
          - 在 wanted JSON 里给该车号标 ``_status="deleted"``、记录删除时间
            和原 folder 名（保留历史，便于 UI 显示 / 未来恢复）
          - JSON 中没该车号 → 新建一条 ``_status="deleted"`` 最小记录（让 UI
            能渲染，方便用户看到"已删除"列表）
          - 删文件夹失败（如 NAS 离线）但 JSON 标记仍会保留 → 用户能看到
            "已删除"标记，但 ``folder_deleted=false`` 提示磁盘上还在

        ``_status="deleted"`` 是**终端状态**：`_status_of` 里优先于
        downloading / organized / downloaded，避免"已删除"的车同时显示
        "已下载" / "已整理"误导用户。

        ``mw_root`` 不传 → 不清理磁盘，只标记。调用方（route handler）应从
        ``settings.mostwanted_library_root`` 取。

        返回::

            ``{
                "code", "ok",                   # ok=True 表示 folder 删除成功
                "record_marked",                # 删除标记是否已落盘
                "deleted_at",                   # ISO 时间戳（标记写入时间）
                "folder",                       # 被删除的 folder 名（如 "START-048 ..."）
                "folder_deleted",               # bool; 物理删除是否成功
                "error",                        # 失败原因（folder_deleted=False 时）
                "movie",                        # 完整 updated entry（供前端 in-place）
            }``
        """
        code_norm = (code or "").strip().upper()
        if not code_norm:
            return {"code": code_norm, "ok": False, "error": "空车牌"}

        now = datetime.now().isoformat(timespec="seconds")

        # ---- 1) 先只读地判定"能不能安全清理磁盘" ----
        # 不再回退到 data_path.parent：那里可能混放索引、日志甚至正片。
        # 匹配到多个目录 / 目录里有视频 → 拒绝物理删除，只做标记。
        candidates: List[Path] = []
        folder_error: Optional[str] = None
        if remove_assets:
            # 判定与 preview_delete_one 共用：按此刻的磁盘状态再判一次，
            # 唯一匹配且不含视频才真删；否则只标记，folder_error 说明原因
            target = self._asset_target(code_norm, mw_root)
            candidates = [target["folder"]] if target["can_remove"] else []
            folder_error = target["reason"]

        # ---- 2) 先落盘"删除标记"（用户意图），再去动目录 ----
        # 顺序反过来时，若 rmtree 之后写 JSON 失败，记录仍是 ready，
        # 下次自动刷新会把素材重新抓回来。
        with self._lock:
            movies = list(self._movies)  # 防御性 copy
            existing = next(
                (m for m in movies
                 if (m.get("code") or "").upper() == code_norm),
                None,
            )
            if existing is None:
                # JSON 没记录 → 新建最小 deleted entry（让 UI 能渲染）
                existing = {
                    "id": "",
                    "code": code_norm,
                    "title": "",
                    "cover_url": "",
                    "release_date": "",
                    "magnet": "",
                    "_status": "deleted",
                    "_deleted_at": now,
                    "_deleted_folder": "",
                    "_bucket": "unknown",
                    "_seen_at": now,
                    "_updated_at": now,
                    "missing_in_remote": False,
                }
                movies.append(existing)
            else:
                existing["_status"] = "deleted"
                existing["_deleted_at"] = now
                existing["_updated_at"] = now

            try:
                self._commit_unlocked(movies)
            except OSError as e:
                logger.error(f"删除标记落盘失败 {code_norm}: {e}")
                return {
                    "code": code_norm,
                    "ok": False,
                    "record_marked": False,
                    "folder": None,
                    "folder_deleted": False,
                    "assets_removed": False,
                    "remove_assets_requested": remove_assets,
                    "deleted_at": None,
                    "error": f"删除标记写入失败，未删除任何文件：{e}",
                    "movie": dict(existing) if existing in self._movies else None,
                }

        # ---- 3) 物理清理（只有在上面判定安全时才做）----
        deleted_folder_name: Optional[str] = None
        folder_deleted = False
        if candidates:
            target = candidates[0]
            try:
                shutil.rmtree(target)
                deleted_folder_name = target.name
                folder_deleted = True
                logger.info(f"已删除 wanted 文件夹：{target}")
            except OSError as e:
                folder_error = f"删除文件夹失败（记录已标记删除）：{e}"
                logger.warning(f"删除 wanted 文件夹失败 {target}: {e}")
        if folder_deleted:
            # 记录实际删掉的目录名；这一步失败不影响"已删除"的事实
            with self._lock:
                for m in self._movies:
                    if (m.get("code") or "").upper() == code_norm:
                        m["_deleted_folder"] = deleted_folder_name or ""
                try:
                    self._commit_unlocked(list(self._movies))
                except OSError as e:
                    logger.warning(f"记录 _deleted_folder 失败 {code_norm}: {e}")

        if folder_error:
            logger.warning(f"delete_one {code_norm}: {folder_error}")

        movie_now = next(
            (m for m in self._movies if (m.get("code") or "").upper() == code_norm),
            None,
        )

        return {
            "code": code_norm,
            "ok": folder_deleted,  # True = folder 物理删除成功
            "record_marked": movie_now is not None,
            "folder": deleted_folder_name,
            "folder_deleted": folder_deleted,
            "assets_removed": folder_deleted,  # 与 folder_deleted 同义
            "remove_assets_requested": remove_assets,
            "deleted_at": now,
            "error": folder_error if not folder_deleted else None,
            "movie": dict(movie_now) if movie_now is not None else None,
        }

    # ---- 预热辅助（P1）----
    def iter_codes(self) -> List[str]:
        """返回当前 wanted 列表里所有 code 的快照（用于 sample cache 预热）。

        按 release_date 倒序排好，前 N 个就是用户最常看的。

        历史：曾因提交丢失过 ``def`` 行（PR #25 review 时发现）—— body 被
        并入 :meth:`fetch_batch_javbus` 末尾成为 dead code（之前一个 return
        已经 return 走了），导致 :func:`app.create_app` 启动时调本方法
        直接抛 AttributeError，被 except 吞掉默默 warn。Sample cache
        预热事实上从未生效，每次开服首屏都吃 NFS cold start。
        """
        with self._lock:
            return [m.get("code") or "" for m in self._sorted_movies]
