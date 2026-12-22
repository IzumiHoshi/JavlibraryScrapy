"""Wanted 后台刷新 pipeline。

流程（一次 ``refresh_wanted`` 调用）：
    1. 拉取 JAVLibrary Most Wanted 所有页（默认 ``max_pages=None``，整站抓）
    2. 与本地 ``output/javlibrary_movies.json`` 做增量合并：
         - 新增车牌 → 追加，标记 ``_status=pending`` 等 JavBus 抓详情
         - 已有车牌 → 更新 ``title`` / ``cover_url``（如果变了），保留 ``release_date``
         - 远端已不见 → 标记 ``missing_in_remote=true``（**不删**，保留历史）
    3. 对所有 ``_status=pending`` 的车牌逐个调 ``JavbusSpider.parse``，
       把 ``release_date``、``actors`` 等填回 JSON；失败的标 ``_status=failed``
    4. 落盘 ``output/javlibrary_movies.json``（原子写：``.tmp`` → rename）

并发：
    - 单实例运行（同一时刻只允许一个后台任务；旧任务运行中再触发返回 409）
    - 后台线程跑，``asyncio.run`` 在线程内的事件循环里跑二期 IO
    - 进度写到 ``WantedService.job``（线程安全）

进度指标（``job.snapshot()``）：
    - ``phase``：one of "fetch_wanted" / "merge" / "fetch_javbus" / "save" / "done" / "error"
    - ``wanted_total``：拉到的远端条目数
    - ``wanted_added`` / ``wanted_updated``：merge 新增 / 更新条目数
    - ``javbus_total`` / ``javbus_done`` / ``javbus_failed``：二期抓取进度
    - ``current_code``：正在抓的车牌（前端轮询展示）
"""

from __future__ import annotations

import asyncio
import copy
import concurrent.futures
import json
import logging
import os
import re
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    # 仅类型提示；运行时仍是鸭子类型，避免循环导入。
    # sample_cache 位于 services/sample_cache.py，与本文件同层。
    from .sample_cache import SampleCountCache

logger = logging.getLogger("gallery.wanted_refresh")


# 月份桶键格式：YYYY-MM。``release_date`` 通常是 ``"2023-07-22"`` 这种，
# 取前 7 位即可。如果 release_date 无法解析（空串、非标准格式），
# 该影片归入 ``_bucket="unknown"`` —— 前端可在 UI 中显示"日期未知"。
_BUCKET_RE = re.compile(r"^(\d{4})-(\d{2})")

# 从 ``download_samples`` 落地的临时文件名 ``<CARID>_sample_NNN.jpg`` 反推 idx。
# 调用方不能用 ``enumerate(downloaded, start=1)``：download_samples 内部单张
# 失败时 list 不连续（缺 idx 的位置没有 path），列表索引会跟原 URL idx 错位
# → 文件名错位 + 部分 idx 真的没文件。
_SAMPLE_IDX_RE = re.compile(r"_sample_(\d+)\.jpg$")


def _bucket_for_release_date(release_date: Optional[str]) -> str:
    """把 ``"2023-07-22"`` 变成 ``"2023-07"``；无法解析返回 ``"unknown"``。"""
    if not release_date:
        return "unknown"
    m = _BUCKET_RE.match(release_date.strip())
    return f"{m.group(1)}-{m.group(2)}" if m else "unknown"


# --------------------------------------------------------------------------- #
# Job（线程安全）
# --------------------------------------------------------------------------- #
@dataclass
class WantedRefreshJob:
    """一次刷新任务的状态容器。"""

    id: str
    started_at: str
    status: str = "running"  # running | done
    phase: str = "fetch_wanted"
    error: Optional[str] = None
    finished_at: Optional[str] = None
    # fetch_wanted
    wanted_total: int = 0
    wanted_pages_done: int = 0
    # merge
    wanted_added: int = 0
    wanted_updated: int = 0
    wanted_marked_missing: int = 0
    # fetch_javbus
    javbus_total: int = 0
    javbus_done: int = 0
    javbus_failed: int = 0
    current_code: Optional[str] = None
    # 本地库落地（仅在 MOSTWANTED_LIBRARY_ROOT 设了时递增）
    local_saved: int = 0
    local_skipped: int = 0
    logs: List[str] = field(default_factory=list)

    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def snapshot(self) -> Dict[str, Any]:
        with self._lock:
            remaining = max(0, self.javbus_total - self.javbus_done)
            return {
                "id": self.id,
                "status": self.status,
                "phase": self.phase,
                "error": self.error,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "wanted_total": self.wanted_total,
                "wanted_pages_done": self.wanted_pages_done,
                "wanted_added": self.wanted_added,
                "wanted_updated": self.wanted_updated,
                "wanted_marked_missing": self.wanted_marked_missing,
                "javbus_total": self.javbus_total,
                "javbus_done": self.javbus_done,
                "javbus_failed": self.javbus_failed,
                "queue_length": remaining,    # 待抓 JavBus 的车牌数（含当前正在处理的）
                "current_code": self.current_code,
                "local_saved": self.local_saved,
                "local_skipped": self.local_skipped,
                "logs": list(self.logs),
            }

    def add_log(self, line: str) -> None:
        with self._lock:
            self.logs.append(line)
            if len(self.logs) > 200:
                self.logs = self.logs[-200:]

    def _set(self, **fields: Any) -> None:
        with self._lock:
            for k, v in fields.items():
                setattr(self, k, v)


# --------------------------------------------------------------------------- #
# 增量合并
# --------------------------------------------------------------------------- #
@dataclass
class MergeResult:
    added: int = 0
    updated: int = 0
    marked_missing: int = 0
    needs_javbus: List[Dict[str, Any]] = field(default_factory=list)


def merge_wanted(
    remote: List[Dict[str, Any]],
    local: List[Dict[str, Any]],
) -> MergeResult:
    """合并远端 Most Wanted 与本地列表，返回需要 JavBus 详情抓取的车牌。

    关键不变量：
        - ``local`` 会被就地修改（更新 / 标记 missing + **追加新增**）
        - 远端不存在但本地存在的车牌 → 不删，标记 ``missing_in_remote=true``
        - 已存在的 ``release_date`` 永远不会被覆盖（即便远端 title 变了）
    """
    by_code: Dict[str, Dict[str, Any]] = {}
    for entry in local:
        code = (entry.get("code") or "").strip().upper()
        if code:
            by_code[code] = entry

    result = MergeResult()
    seen_codes: set[str] = set()

    for r in remote:
        code = (r.get("code") or "").strip().upper()
        if not code:
            continue
        seen_codes.add(code)
        existing = by_code.get(code)
        if existing is None:
            new_entry = {
                "id": (r.get("id") or "").strip(),
                "code": code,
                "title": (r.get("title") or "").strip(),
                "cover_url": (r.get("cover_url") or "").strip(),
                "release_date": "",           # 等待 JavBus 抓
                "magnet": "",                 # 等待 JavBus 抓（与 release_date 同一调用；后续 scrape 不必再跑 JavBus）
                "_status": "pending",         # pending → ready / failed
                "_bucket": "unknown",
                "_seen_at": datetime.now().isoformat(timespec="seconds"),
                "_updated_at": datetime.now().isoformat(timespec="seconds"),
                "missing_in_remote": False,
            }
            by_code[code] = new_entry
            result.added += 1
            result.needs_javbus.append(new_entry)
            # 必须 append 到 local，否则 save_wanted_json(local) 永远不会把新车牌落盘
            local.append(new_entry)
        else:
            changed = False
            for field in ("id", "title", "cover_url"):
                new_val = (r.get(field) or "").strip()
                if new_val and existing.get(field) != new_val:
                    existing[field] = new_val
                    changed = True
            if existing.get("missing_in_remote"):
                existing["missing_in_remote"] = False
                changed = True
            if changed:
                existing["_updated_at"] = datetime.now().isoformat(timespec="seconds")
                result.updated += 1
            # 如果本地 release_date 还是空的，标记需要重抓
            # 保护 _status="deleted"（commit 1d3aab6 引入的状态）：
            # 自动 Most Wanted refresh 不应覆盖用户的删除标记，否则每次刷
            # 全站都会"复活"已删除的车牌。手动 refetch（fetch_one_javbus）
            # 是显式 undelete 路径，可以覆盖。
            if not existing.get("release_date"):
                if (existing.get("_status") or "").lower() == "deleted":
                    logger.debug(
                        f"merge_wanted: 跳过 deleted {existing.get('code')}"
                        "（自动刷新不复活已删除的车牌）"
                    )
                else:
                    existing["_status"] = "pending"
                    result.needs_javbus.append(existing)

    for code, entry in by_code.items():
        if code not in seen_codes and not entry.get("missing_in_remote"):
            entry["missing_in_remote"] = True
            entry["_updated_at"] = datetime.now().isoformat(timespec="seconds")
            result.marked_missing += 1

    return result


# --------------------------------------------------------------------------- #
# 本地库落地（Phase 3 之后）
# --------------------------------------------------------------------------- #
def _save_per_movie_folder(
    spider: "JavbusSpider",
    info: Dict[str, Any],
    code: str,
    root_dir: Path,
    sample_cache: Optional["SampleCountCache"] = None,
) -> Dict[str, int]:
    """把单部影片的 cover + samples 落地到 ``<root>/<CARID> <title>/``。

    返回 ``{"cover": 0/1, "samples": N}`` 用于上层统计。

    行为约定：
      - 文件夹不存在 → 创建
      - cover.jpg 已存在 → 跳过写入（幂等），但仍清理临时 ``<CARID>.png``
      - sample_NNN.jpg 已存在 → 跳过写入，清理临时 ``<CARID>_sample_NNN.jpg``
      - 任何一步失败不抛异常（让 Phase 3 主流程不受影响）
      - 落盘完成后，若 sample_cache 不为空且 folder 存在 → 写一条
        ``code -> (existing_count + new_samples, mtime)``，
        避免下次 /api/wanted 列表扫 NFS
    """
    result = {"cover": 0, "samples": 0}
    title = (info.get("title") or "").strip()
    if not title:
        return result

    folder = root_dir / f"{code} {title}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning(f"建文件夹失败 {folder}: {e}")
        return result

    # cover
    cover_raw = info.get("cover")
    if cover_raw:
        cover_path = Path(cover_raw) if not isinstance(cover_raw, Path) else cover_raw
        dest = folder / "cover.jpg"
        if dest.exists():
            logger.debug(f"cover.jpg 已存在，跳过：{dest}")
            try:
                cover_path.unlink()
            except OSError:
                pass
        else:
            try:
                if cover_path.exists():
                    cover_path.rename(dest)
                    logger.info(f"已保存 cover.jpg：{code}")
                    result["cover"] = 1
                else:
                    logger.debug(f"cover 临时文件不存在：{cover_path}")
            except OSError as e:
                logger.warning(f"移动 cover 失败 {code}: {e}")

    # samples
    sample_urls = info.get("samples") or []
    if sample_urls:
        try:
            downloaded = spider.download_samples(sample_urls, code)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"调用 download_samples 失败 {code}: {e}")
            downloaded = []

        for src in downloaded:
            # ⚠️ 从 src.name 反推 idx（不用 enumerate(downloaded, start=1)）：
            # download_samples 内部失败时 list 不连续，列表索引会跟原 URL idx 错位
            # → sample 文件错位 + 部分 idx 缺失。
            m = _SAMPLE_IDX_RE.search(src.name)
            if not m:
                continue
            idx = int(m.group(1))
            dest = folder / f"sample_{idx:03d}.jpg"
            if dest.exists():
                try:
                    src.unlink()
                except OSError:
                    pass
                continue
            try:
                if src.exists():
                    src.rename(dest)
                    result["samples"] += 1
            except OSError as e:
                logger.warning(f"移动樣品 {idx} 失败 {code}: {e}")

        # 清理可能残留的 <CARID>_sample_NNN.jpg（download_samples 跳过/失败的）
        for leftover in spider.root_dir.glob(f"{code}_sample_*.jpg"):
            try:
                leftover.unlink()
            except OSError:
                pass

    # 落盘完成 → 回填 cache。这里直接 glob 一次拿到「本地已有」总数（含之前手动下载的）
    # 把 folder 传进去：cache 内部就不用再做 iterdir 查找（P0 优化）。
    if sample_cache is not None and folder.exists():
        try:
            existing = sum(1 for _ in folder.glob("sample_*.jpg"))
            sample_cache.put(code, existing, folder=folder)
        except OSError as e:
            logger.warning(f"回填 cache 失败 {code}: {e}")

    return result


# --------------------------------------------------------------------------- #
# 落盘（每次抓完一部后增量写；崩了只丢当前这一部）
# --------------------------------------------------------------------------- #
def save_wanted_json(
    local: List[Dict[str, Any]],
    data_path: Path,
    log: Optional[Callable[[str], None]] = None,
    *,
    baseline: Optional[List[Dict[str, Any]]] = None,
) -> None:
    """原子写：``<data_path>.tmp`` → rename ``data_path``。

    - 每部 JavBus 抓完 + 落 folder 后调用一次（崩了 JSON 也有最近状态）
    - ``local`` 中所有 ``release_date`` 已填但缺 ``_bucket`` 的，自动补
    - 失败抛异常让上层捕获（不要静默吞）

    并发保护：``baseline`` 是本次任务**开始时**读到的快照。写盘前会把磁盘上
    "相对于 baseline 被别人改过"的条目合并回来（用户刚删除 / 刚手动添加的），
    避免后台刷新用旧快照整表覆盖用户操作（冲突时磁盘优先——刷新结果可以重跑，
    用户的操作不能）；详见 :func:`merge_disk_changes`。
    """
    with wanted_file_lock(data_path):
        if baseline is not None:
            merge_disk_changes(local, baseline, data_path)
        _write_wanted_json_unlocked(local, data_path, log)


def _write_wanted_json_unlocked(
    local: List[Dict[str, Any]],
    data_path: Path,
    log: Optional[Callable[[str], None]] = None,
) -> None:
    data_path.parent.mkdir(parents=True, exist_ok=True)
    for entry in local:
        if "release_date" in entry and "_bucket" not in entry:
            entry["_bucket"] = _bucket_for_release_date(entry.get("release_date"))
    tmp = data_path.with_suffix(data_path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(local, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    tmp.replace(data_path)
    if log:
        log(f"已写入 {data_path.name}（{len(local)} 部）")


# --------------------------------------------------------------------------- #
# 多写入方协调（同一进程内：后台刷新 ↔ 手动添加 / 重抓 / 删除）
# --------------------------------------------------------------------------- #
_FILE_LOCKS: Dict[str, threading.RLock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


def wanted_file_lock(data_path: Path) -> threading.RLock:
    """每个 JSON 路径一把可重入锁；刷新线程与 WantedService 的写操作共用。"""
    key = os.path.normcase(os.path.abspath(str(data_path)))
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _FILE_LOCKS[key] = lock
        return lock


def load_wanted_json(data_path: Path) -> Optional[List[Dict[str, Any]]]:
    """读 JSON；文件不存在返回 ``[]``，**读不了 / 解析失败返回 None**（调用方必须
    停止写入，不能把"读错"当成"空表"再去覆盖）。"""
    data_path = Path(data_path)
    if not data_path.exists():
        return []
    try:
        with open(data_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(raw, list):
        return None
    return raw


def _by_code(entries: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {
        (e.get("code") or "").strip().upper(): e
        for e in entries
        if (e.get("code") or "").strip()
    }


def merge_disk_changes(
    target: List[Dict[str, Any]],
    baseline: List[Dict[str, Any]],
    data_path: Path,
    *,
    writer_wins: bool = False,
) -> int:
    """三方合并：把磁盘上**别人**写的变化合并进 ``target``（就地修改）。
    - ``baseline``：写入方开始工作时读到的版本
    - ``target``：写入方打算落盘的版本
    - ``current``：磁盘上此刻的版本
    规则（按车牌）：
     1. 只在磁盘上出现、且（不在 baseline 或 相对 baseline 有改动）→ 追加。
        其余情况（在 baseline、未被改动、但 target 里没有）视为写入方有意清理，不恢复。
     2. 磁盘相对 baseline 没变 → 用 target。
     3. target 相对 baseline 没变 → 用磁盘。
     4. 双方都改 → 由 ``writer_wins`` 决定听谁的：
        - ``False``（默认；后台刷新经 :func:`save_wanted_json` 提交）→ 磁盘优先。
          刷新是可重跑的批量任务，磁盘上的变化是用户的显式操作（删除 / 手动
          添加 / 单车重抓），不能被整表覆盖；``deleted`` 标记永远优先。
        - ``True``（用户操作经 :func:`commit_wanted_changes` 提交）→ 以磁盘版本
          为底，叠加写入方改过的字段（:func:`_overlay_writer_changes`）。

    ``writer_wins`` 必须按写入方区分。两类写入方共用这一个合并函数：如果用户
    操作也「磁盘优先」，后台刷新刚改写过的条目就会在用户删除时把删除标记冲掉
    ——接口回报 ``record_marked=True``，磁盘和内存里却仍是 ready。同理，磁盘
    条目缺 ``_bucket``（:meth:`WantedService.reload` 只在内存里补）时，内存基线
    与磁盘不逐字相等，用户的第一次写入也会被当成"磁盘被别人改过"而丢弃。
    返回合并进来的条目数。
    """
    current = load_wanted_json(data_path)
    if current is None:
        raise OSError(f"{data_path} 读取 / 解析失败，拒绝用内存数据覆盖")
    if not current:
        return 0
    base_by = _by_code(baseline)
    cur_by = _by_code(current)
    merged = 0
    target_codes = {(e.get("code") or "").strip().upper() for e in target}
    for code, cur in cur_by.items():
        if code in target_codes:
            continue
        base = base_by.get(code)
        if base is None or cur != base:
            target.append(copy.deepcopy(cur))
            merged += 1
    for entry in target:
        code = (entry.get("code") or "").strip().upper()
        cur = cur_by.get(code)
        if cur is None:
            continue
        base = base_by.get(code)
        if cur == base:
            continue
        if writer_wins and entry != base:
            # 写入方也改了这条 → 以磁盘版本为底，只叠加写入方改过的字段
            _overlay_writer_changes(entry, base, cur)
            merged += 1
            continue
        # 写入方没动 → 用磁盘；双方都动且 writer_wins=False（后台刷新）→ 磁盘
        # （用户的显式操作）优先。deleted 标记是磁盘侧写的，自然随磁盘版本合并进来。
        entry.clear()
        entry.update(copy.deepcopy(cur))
        merged += 1
    return merged


def _overlay_writer_changes(
    entry: Dict[str, Any],
    base: Optional[Dict[str, Any]],
    disk: Dict[str, Any],
) -> None:
    """把写入方相对 ``base`` 的字段变更叠加到磁盘版本 ``disk`` 上，就地写回 ``entry``。

    写入方改过 / 新增的字段用写入方的值；写入方删掉的字段保持删除；其余字段
    （写入方没碰的）用磁盘上的最新值。``base`` 为 None 表示这条对写入方也是
    新增的，此时写入方的全部字段都算"改过"。
    """
    base = base or {}
    merged = copy.deepcopy(disk)
    for key in set(entry) | set(base):
        if key not in entry:
            merged.pop(key, None)
        elif key not in base or entry[key] != base[key]:
            merged[key] = copy.deepcopy(entry[key])
    entry.clear()
    entry.update(merged)


def commit_wanted_changes(
    data_path: Path,
    baseline: List[Dict[str, Any]],
    target: List[Dict[str, Any]],
) -> int:
    """WantedService 写入口（用户操作）：持文件锁合并磁盘变化后原子写。返回合并条数。

    与后台刷新的 :func:`save_wanted_json` 相反，这里冲突时**写入方优先**：用户的
    删除 / 重抓不会被刷新结果冲掉，详见 :func:`merge_disk_changes`。
    """
    with wanted_file_lock(data_path):
        merged = merge_disk_changes(target, baseline, data_path, writer_wins=True)
        _write_wanted_json_unlocked(target, data_path, None)
        return merged

# --------------------------------------------------------------------------- #
# 主编排
# --------------------------------------------------------------------------- #
def refresh_wanted(
    data_path: Path,
    javlibrary_url: str,
    javlibrary_proxy: Optional[str],
    javbus_proxy: Optional[str],
    job: WantedRefreshJob,
    *,
    max_pages: Optional[int] = 2,
    on_complete: Optional[Callable[[], None]] = None,
    sample_cache: Optional["SampleCountCache"] = None,
) -> None:
    """在线程中运行：抓 Most Wanted → merge → 抓 JavBus → 落盘。

    - ``javlibrary_url``: JAVLibrary「最想要」入口 URL（默认 c99i.com 镜像）
    - ``javlibrary_proxy``: 传给 JAVLibrary 镜像抓取（受 .env 的
      ``PROXY_JAVLIBRARY_ENABLED`` 控制）
    - ``javbus_proxy``: 传给 JavBus 详情抓取（受 .env 的
      ``PROXY_JAVBUS_ENABLED`` 控制）
    - ``sample_cache``: 外部注入的样本计数缓存；_save_per_movie_folder
      落盘成功后回写 (count)，避免下次扫描 NFS
    - ``max_pages``: 默认 2（Most Wanted 头部热度最高，2 页 ≈ 40 部够日常用）；
      传 None 显式抓全站
    """
    try:
        from javlibraryscrapy.scraping.javbus import JavbusSpider
        from javlibraryscrapy.scraping.javlibrary import JAVLibrarySpider
        from javlibraryscrapy.scraping.compat import AsyncBrowserSession
    except ImportError as e:
        job._set(status="done", phase="error", error=f"导入爬虫失败：{e}", finished_at=_now())
        return

    data_path = Path(data_path)
    # JAVLibrarySpider 自己的 ``proxy_enabled`` 字段仅控制 scrape 时是否走代理
    jl_proxy_enabled = javlibrary_proxy is not None

    def log(line: str) -> None:
        logger.info(line)
        job.add_log(line)

    try:
        # ---- Phase 1: 抓 Most Wanted ----
        job._set(phase="fetch_wanted", wanted_pages_done=0)
        log(f"开始抓 JAVLibrary Most Wanted（max_pages={max_pages}）…")

        wl_spider = JAVLibrarySpider(
            output_dir=data_path.parent,
            base_url=javlibrary_url,
            proxy=javlibrary_proxy,
        )
        wl_spider.proxy_enabled = jl_proxy_enabled

        # JAVLibrarySpider 实例本身没有 Scrapling config 属性（load_dom/headless 等）
        # —— 这些参数在它原 ``crawl()`` 里是硬编码的。我们也按相同硬编码走，
        # 这样行为和原 ``uv run javlibrary_scrapling.py`` 一致。
        async def _fetch_wanted() -> List[Dict[str, Any]]:
            remote: List[Dict[str, Any]] = []
            async with AsyncBrowserSession(
                load_dom=True,
                network_idle=True,
                disable_resources=False,
                proxy=wl_spider.proxy,
                headless=True,
                timeout=90000,
                stealth_mode=True,
            ) as session:
                total_pages = await wl_spider.get_page_count(session)
                if max_pages:
                    total_pages = min(max_pages, total_pages)
                job._set(wanted_total=total_pages)
                log(f"Most Wanted 总页数 {total_pages}")
                for page in range(1, total_pages + 1):
                    html = await wl_spider.fetch_page(session, page)
                    if html:
                        page_movies = wl_spider.parse_movies_from_html(html)
                        remote.extend(page_movies)
                    job._set(wanted_pages_done=page)
                    log(f"  第 {page}/{total_pages} 页，本页 {len(page_movies)} 部，累计 {len(remote)} 部")
                    await asyncio.sleep(3)
            return remote

        try:
            remote = asyncio.run(_fetch_wanted())
        except Exception as e:  # noqa: BLE001
            job._set(status="done", phase="error", error=f"抓 Most Wanted 失败：{e}", finished_at=_now())
            return

        # ---- Phase 2: merge ----
        job._set(phase="merge")
        log(f"开始增量合并（远端 {len(remote)} 部 vs 本地）")
        local = load_wanted_json(data_path)
        if local is None:
            # 读错 ≠ 空表：继续往下会把整份历史用远端两页覆盖掉。停在这里，
            # 原文件原样保留，让用户先修文件（或用备份恢复）。
            msg = f"本地 wanted JSON 读取 / 解析失败（{data_path}），已停止刷新，原文件未改动"
            logger.error(msg)
            log(f"✗ {msg}")
            job._set(status="done", phase="error", error=msg, finished_at=_now())
            return
        # 基线快照：之后每次落盘都用它做三方合并，保证用户在刷新期间的
        # 删除 / 手动添加不会被整表覆盖（见 merge_disk_changes）。
        baseline: List[Dict[str, Any]] = copy.deepcopy(local)

        result = merge_wanted(remote, local)
        job._set(
            wanted_added=result.added,
            wanted_updated=result.updated,
            wanted_marked_missing=result.marked_missing,
            javbus_total=len(result.needs_javbus),
        )
        log(
            f"合并：新增 {result.added}，更新 {result.updated}，"
            f"missing {result.marked_missing}，待抓 JavBus {len(result.needs_javbus)}"
        )

        # merge 完立刻落盘：新增/更新/missing 标记先写一次，Phase 3 崩了也比
        # 之前「全跑完再写」更接近当前状态
        try:
            save_wanted_json(local, data_path, log=log, baseline=baseline)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"merge 阶段落盘失败：{e}")
            log(f"⚠ merge 阶段落盘失败：{e}")

        # ---- Phase 3: 抓 JavBus ----
        if result.needs_javbus:
            job._set(phase="fetch_javbus")
            log("开始抓 JavBus 详情…")

            # 本地库落地：若 .env 配置了 MOSTWANTED_LIBRARY_ROOT，把 cover/樣品
            # 落到 <root>/<CARID> <title>/ 下；为空则跳过（保持原行为）。
            mw_root_str = os.getenv("MOSTWANTED_LIBRARY_ROOT", "").strip()
            mw_root: Optional[Path] = Path(mw_root_str) if mw_root_str else None
            if mw_root:
                log(
                    f"本地库落地：{mw_root}（每部 → <CARID> <title>/cover.jpg + sample_NNN.jpg）"
                )
                # 让 JavbusSpider 把 cover 临时 <CARID>.png 直接落到 mw_root，
                # 方便 _save_per_movie_folder 直接 rename（避免覆盖 output/）
                spider_root = mw_root
            else:
                spider_root = data_path.parent

            bus_spider = JavbusSpider(root_dir=spider_root)
            bus_spider.proxy_enabled = javbus_proxy is not None
            bus_spider.proxy = javbus_proxy

            async def _fetch_all() -> None:
                async with AsyncBrowserSession(
                    load_dom=bus_spider.load_dom,
                    network_idle=bus_spider.network_idle,
                    disable_resources=bus_spider.disable_resources,
                    proxy=bus_spider.proxy,
                    headless=bus_spider.headless,
                    timeout=bus_spider.timeout,
                ) as session:
                    for entry in result.needs_javbus:
                        code = entry["code"]
                        job._set(current_code=code)
                        log(f"  → {code}")
                        try:
                            url = f"{bus_spider.javbus_url}{code}"
                            page = await session.fetch(url)
                            # JavBus 对不存在的车牌返回 404，但 scrapling 仍返回
                            # Response 对象；parse() 拿到一个空的 div.info，
                            # 返回的 dict 里 release_date 是空串。原代码只看
                            # `if info and isinstance(info, dict)` 就标
                            # `_status="ready"`，导致 404 页被错误标记。
                            # 先看 HTTP 状态码 + release_date 是否真拿到了。
                            status_code = getattr(page, "status", None) or getattr(page, "status_code", None)
                            info = await bus_spider.parse(page)
                            if (
                                info
                                and isinstance(info, dict)
                                and (info.get("release_date") or "").strip()
                                and (status_code is None or status_code == 200)
                            ):
                                entry["release_date"] = (info.get("release_date") or "").strip()
                                entry["actors"] = (info.get("actors") or "").strip()
                                entry["producer"] = (info.get("producer") or "").strip()
                                entry["publisher"] = (info.get("publisher") or "").strip()
                                entry["category"] = (info.get("category") or "").strip()
                                entry["magnet"] = (info.get("magnet") or "").strip()
                                entry["_bucket"] = _bucket_for_release_date(entry["release_date"])
                                entry["_status"] = "ready"
                                entry.pop("_fail_kind", None)
                                log(f"    ✓ {code} → {entry['_bucket']}（{entry['release_date'][:10]}，magnet={'✓' if entry['magnet'] else '无'}）")
                                # 本地库落地
                                if mw_root:
                                    try:
                                        saved = _save_per_movie_folder(
                                            bus_spider, info, code, mw_root,
                                            sample_cache=sample_cache,
                                        )
                                        if saved["cover"] or saved["samples"]:
                                            job._set(local_saved=job.local_saved + 1)
                                            log(
                                                f"    💾 {code} → cover={saved['cover']}, "
                                                f"samples={saved['samples']}"
                                            )
                                        else:
                                            job._set(local_skipped=job.local_skipped + 1)
                                    except Exception as e:  # noqa: BLE001
                                        logger.warning(
                                            f"本地库落地异常 {code}: {e}"
                                        )
                                        job._set(local_skipped=job.local_skipped + 1)
                            else:
                                entry["release_date"] = ""
                                entry["_bucket"] = "unknown"
                                entry["_status"] = "failed"
                                # 只有 JavBus 明确 404 才视为"永久不存在"，刷新结束时
                                # 允许自动清理；其它（无日期的 200 页 / 5xx / 超时）都当
                                # 暂时性失败，保留条目等下次重试。
                                entry["_fail_kind"] = "not_found" if status_code == 404 else "transient"
                                job._set(javbus_failed=job.javbus_failed + 1)
                                reason = (
                                    f"http={status_code}" if status_code and status_code != 200
                                    else "无 release_date"
                                )
                                log(f"    ✗ {code} JavBus 抓取失败（{reason}）")
                        except Exception as e:  # noqa: BLE001
                            entry["_status"] = "failed"
                            entry["_fail_kind"] = "transient"
                            job._set(javbus_failed=job.javbus_failed + 1)
                            log(f"    ✗ {code} 异常：{e}")
                        finally:
                            job._set(javbus_done=job.javbus_done + 1)
                            # 每部完成（无论成功/失败）就增量落盘：
                            # 服务崩 / 网络断 → JSON 反映「最近一次成功」状态，
                            # 不会停留在几十部前的 release_date
                            try:
                                save_wanted_json(local, data_path, log=None, baseline=baseline)
                            except Exception as save_err:  # noqa: BLE001
                                logger.warning(f"增量落盘失败 {code}: {save_err}")
                            await asyncio.sleep(1.5)

            try:
                asyncio.run(_fetch_all())
            except Exception as e:  # noqa: BLE001
                log(f"批量抓 JavBus 出错（已抓到的会保留）：{e}")

        job._set(current_code=None)

        # ---- Phase 3.5: 清理 failed/unknown 死条目 ----
        # JavBus 永久 404 的车牌（JUR-XXX/MIAB-XXX 等冷门厂牌）会留下
        # _status=failed + _bucket=unknown 的死条目——永远抓不到磁力，
        # 只会污染 unknown 月份桶计数。批量刷新完成后自动修剪。
        # 保留 pending / missing_in_remote / ready 三类条目（详见函数 docstring）。
        job._set(phase="cleanup")
        removed_count = cleanup_failed_unknown(local)
        if removed_count:
            log(f"🧹 自动清理 {removed_count} 部 failed/unknown 条目")

        # ---- Phase 4: 最终落盘 ----
        # 每部循环内已经增量写过一次；这里再写一次兜底（万一循环里 save 全失败）
        job._set(phase="save")
        try:
            save_wanted_json(local, data_path, log=log, baseline=baseline)
        except Exception as e:  # noqa: BLE001
            # 写盘失败不能报"完成"：否则内存 reload 后看到的是旧数据，
            # 而用户以为刷新成功。保留 error 让前端红色提示，并给出重试建议。
            msg = f"最终落盘失败：{e}（本次刷新结果可能未完全保存，请检查磁盘后重新刷新）"
            logger.error(msg)
            log(f"✗ {msg}")
            job._set(status="done", phase="error", error=msg, finished_at=_now())
            if on_complete:
                try:
                    on_complete()
                except Exception:  # noqa: BLE001
                    logger.exception("on_complete 回调失败")
            return

        job._set(status="done", phase="done", finished_at=_now())
        log("✅ wanted refresh 完成")
        if on_complete:
            try:
                on_complete()
            except Exception:  # noqa: BLE001
                logger.exception("on_complete 回调失败")

    except Exception as e:  # noqa: BLE001
        logger.exception("wanted refresh 失败")
        job._set(status="done", phase="error", error=str(e), finished_at=_now())


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------- #
# 清理 failed/unknown 死条目
# --------------------------------------------------------------------------- #
def cleanup_failed_unknown(local: List[Dict[str, Any]]) -> int:
    """清理 ``_status=failed`` 且 ``_bucket=unknown`` 的死条目（in-place）。

    死条目的来源：JavBus 永久 404 / 无 release_date 的车牌（如 JUR-XXX、MIAB-XXX、
    部分冷门厂牌），批量刷新时会留下这种条目。它们永远不会成功抓取磁力，
    只会污染 unknown 月份桶计数；用户手动清空时也要点几十下。

    保留规则（**不会被清理**）：
    - ``_status=pending`` 的（刚加载还没抓完，留着等下次重抓 / 手动重试）
    - ``missing_in_remote=true`` 的（远端已下架但本地保留的历史条目）
    - ``_status=ready`` 的（成功抓取过，肯定有数据）
    - ``_fail_kind != "not_found"`` 的（无日期的 200 页 / 5xx / 超时都是暂时性失败，
      下次刷新还会重试；只有 JavBus 明确 404 才算"永久不存在"）

    调用时机：批量刷新完成后（JavBus 循环跑完，落盘前 in-place 修剪）。

    返回：移除的条目数（用于 log / CLI 输出）。
    """
    before = len(local)
    kept: List[Dict[str, Any]] = []
    removed_codes: List[str] = []
    for m in local:
        if (
            m.get("_status") == "failed"
            and (m.get("_bucket") or "unknown") == "unknown"
            and not m.get("missing_in_remote")
            and m.get("_fail_kind") == "not_found"
        ):
            removed_codes.append((m.get("code") or "?").strip() or "?")
        else:
            kept.append(m)
    local[:] = kept
    if removed_codes:
        preview = ", ".join(removed_codes[:20])
        suffix = (
            f" ... (+{len(removed_codes) - 20} more)"
            if len(removed_codes) > 20
            else ""
        )
        logger.info(
            f"清理 failed/unknown {len(removed_codes)} 条目: {preview}{suffix}"
        )
    return before - len(local)


def new_job() -> WantedRefreshJob:
    """工厂：生成一个带 UUID 和时间戳的新 job。"""
    return WantedRefreshJob(
        id=uuid.uuid4().hex[:12],
        started_at=_now(),
    )


# --------------------------------------------------------------------------- #
# 单车 JavBus 抓取（用于手动重试 / 增量添加）
# --------------------------------------------------------------------------- #
def scrape_one_javbus(
    code: str,
    javbus_proxy: Optional[str],
    *,
    mw_root: Optional[Path] = None,
    sample_cache: Optional["SampleCountCache"] = None,
    cover_url: Optional[str] = None,
) -> Dict[str, Any]:
    """同步入口：抓一个车牌的 JavBus 详情。

    在 **独立线程** 里跑 asyncio.run，避免与 uvicorn 的事件循环冲突
    （``asyncio.run() cannot be called from a running event loop``）。

    内部走统一的 :class:`MovieExporter`（``scraping.exporter``）。download_samples 关闭
    （保留旧行为：单部刷新不下 samples；只在 export_mostwanted 那种批量场景下）。collect_magnets
    关闭（gallery 的 magnet 由 ``/api/scrape`` 单独管，不在单部刷新里写）。

    返回 dict（便于调用方直接 jsonify）：
        ``{
            "code": str,
            "ok": bool,                       # 是否拿到 release_date
            "info": dict | None,             # 原始 JavBus info（成功时）
            "status_code": int | None,       # HTTP 状态码（无法读取时 None）
            "error": str | None,             # 失败原因描述
            "saved": {cover, samples} | None # 本地库落地结果
        }``

    ``mw_root`` 非空时把 NFO（与视频同名 ``<CARID> <title>.nfo``）/ fanart.jpg /
    poster.jpg（来自 cover_url）落到 ``<root>/<CARID> <title>/`` 下，并回填
    ``sample_cache`` 计数。

    ``cover_url`` 是 JAVLibrary 缩略图 URL；传入后会从 JAVLibrary 下载 poster.jpg
    （之前的实现漏掉了这个参数，导致单部刷新永远不下 poster.jpg —— 已修复）。
    """
    code = (code or "").strip().upper()
    if not code:
        return {"code": code, "ok": False, "error": "空车牌"}

    try:
        from javlibraryscrapy.scraping.exporter import MovieExporter
    except ImportError as e:
        return {"code": code, "ok": False, "error": f"导入爬虫失败：{e}"}

    # 没指定本地库 → 输出到 tempdir（不让 MovieExporter 落到 cwd 乱）
    output_root = mw_root if mw_root is not None else (
        Path(tempfile.gettempdir()) / "javlibraryscrapy_scratch"
    )
    output_root.mkdir(parents=True, exist_ok=True)

    exporter = MovieExporter(
        output_root=output_root,
        move_video=False,
        # 单部刷新下 samples：跟 export_mostwanted 对齐。wanted refresh 全站流程
        # 也是开的，单部重抓不开反而奇怪 —— 用户点 ↻ 通常就是为了补齐本地的缺图。
        download_samples=True,
        collect_magnets=False,  # gallery 的 magnet 由 /api/scrape 单独管，不在单部刷新里写
        javlibrary_proxy=javbus_proxy,  # 单部刷新：JAVLibrary 也用同一份 proxy
    )

    cover_urls_dict: Optional[Dict[str, str]] = {code: cover_url} if cover_url else None

    def _run() -> Dict[str, Any]:
        return asyncio.run(exporter.export_movies(
            [(code, "")],
            cover_urls=cover_urls_dict,
        ))

    # 用独立线程跑 asyncio.run —— uvicorn 进程已有事件循环，
    # 直接 asyncio.run 会报 "cannot be called from a running event loop"。
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(_run)
            stats = future.result(timeout=180)  # 单次最多 3 分钟
    except concurrent.futures.TimeoutError:
        return {"code": code, "ok": False, "error": "抓取超时（>180s）"}
    except RuntimeError as e:
        return {"code": code, "ok": False, "error": f"线程执行失败：{e}"}
    except Exception as e:  # noqa: BLE001
        return {"code": code, "ok": False, "error": f"抓取异常：{e}"}

    # 解析 MovieExporter 的结果，对齐旧的返回 schema
    info = exporter.movie_info_list[0] if exporter.movie_info_list else {}
    release_date = (info.get("release_date") or "").strip() if isinstance(info, dict) else ""
    ok = stats["written"] == 1 and bool(release_date)

    # saved：写到本地的 fanart.jpg / poster.jpg / sample_*.jpg 计数
    # 之前 ``samples: 0`` 硬编码 + ``cache.put(0)`` 是错的：MovieExporter 现在
    # 是 download_samples=True，文件可能真的下了；但 cached 为 0 会让前端
    # 灯箱永远打不开。这里写真实计数。
    saved: Optional[Dict[str, int]] = None
    if info.get("title") and output_root.exists():
        folder = output_root / f"{code} {info['title'].strip()}"
        if folder.exists():
            samples_count = 0
            try:
                samples_count = sum(1 for _ in folder.glob("sample_*.jpg"))
            except OSError as e:  # noqa: BLE001
                logger.warning(f"枚举 sample_*.jpg 失败 {folder}: {e}")
            saved = {
                "cover": 1 if (folder / "fanart.jpg").exists() else 0,
                "samples": samples_count,
            }
            # 回填 sample_cache（写真实计数；下次 list_wanted 不必冷扫 NFS）
            if sample_cache is not None:
                try:
                    sample_cache.put(code, samples_count, folder=folder)
                except OSError as e:  # noqa: BLE001
                    logger.warning(f"回填 cache 失败 {code}: {e}")

    error: Optional[str] = None
    if not ok:
        error = "无 release_date"

    return {
        "code": code,
        "ok": ok,
        "info": info if ok else None,
        "status_code": None,  # MovieExporter 不暴露 status_code
        "saved": saved,
        "error": error,
    }


# --------------------------------------------------------------------------- #
# 批量 JavBus 抓取（单 session 复用，避免 N 次启动开销）
# --------------------------------------------------------------------------- #
def scrape_batch_javbus(
    codes: List[str],
    javbus_proxy: Optional[str],
    *,
    mw_root: Optional[Path] = None,
    sample_cache: Optional["SampleCountCache"] = None,
    cover_urls: Optional[Dict[str, str]] = None,
    timeout_per_code: int = 90,
) -> List[Dict[str, Any]]:
    """批量抓取：单 ``AsyncDynamicSession`` 复用到所有车牌。

    性能对比：
        - 串行 ``scrape_one_javbus`` × N：每部各自启动一个 session
          （Chromium 初始化 + Cloudflare 挑战 ≈ 3-5s）；N=5 时启动开销 = 15-25s
        - 本函数：1 次 session 启动，所有车复用同一 session（保持 cookie /
          TLS 会话，减少 reCAPTCHA 触发）。N=5 时启动开销 = 3-5s

    与单部版差异：
        - 输入：``codes``（List[str]）替代单 ``code``（str）
        - 输出：``List[Dict]``（按输入顺序），每个 dict schema 与
          ``scrape_one_javbus`` 返回一致（``{code, ok, info, status_code,
          saved, error}``）
        - 入口是 List，但内部去重 + 大写化；空 List → 空 List

    Args:
        codes: 待抓车牌列表（任意大小写；内部统一大写）
        javbus_proxy: 代理 URL（与单部一致）
        mw_root: 本地库根目录；None → tempdir
        sample_cache: 样本计数缓存；成功时回填
        cover_urls: ``{code: javlibrary_cover_url}``；缺 key 的车跳过 poster 下载
        timeout_per_code: 单部超时（秒），整体上限 = ``timeout_per_code * len(codes)``

    Returns:
        按 ``codes`` 输入顺序的 per-code 结果列表。整体失败（导入错误 / 抓取
        异常 / 超时）也会按 codes 长度返回对应数量的失败 dict，不会半截截断。
    """
    # 输入校验 + 去重 + 大写化（保留首次顺序）
    seen: set[str] = set()
    normalized: List[str] = []
    for raw in codes or []:
        cu = (raw or "").strip().upper()
        if cu and cu not in seen:
            seen.add(cu)
            normalized.append(cu)

    if not normalized:
        return []

    try:
        from javlibraryscrapy.scraping.exporter import MovieExporter
        from javlibraryscrapy.scraping.compat import AsyncBrowserSession
    except ImportError as e:
        return [
            {"code": c, "ok": False, "error": f"导入爬虫失败：{e}"}
            for c in normalized
        ]

    # 没指定本地库 → 输出到 tempdir（不让 MovieExporter 落到 cwd 乱）
    output_root = mw_root if mw_root is not None else (
        Path(tempfile.gettempdir()) / "javlibraryscrapy_scratch"
    )
    output_root.mkdir(parents=True, exist_ok=True)

    exporter = MovieExporter(
        output_root=output_root,
        move_video=False,
        # 单部刷新下 samples：与 scrape_one_javbus 行为对齐
        download_samples=True,
        collect_magnets=False,
        javlibrary_proxy=javbus_proxy,
    )

    # cover_urls 只保留在 normalized 里的 keys（避免脏数据被传进去）
    cover_urls_filtered: Optional[Dict[str, str]] = None
    if cover_urls:
        cover_urls_filtered = {
            c: cover_urls[c] for c in normalized if cover_urls.get(c)
        }
        if not cover_urls_filtered:
            cover_urls_filtered = None

    car_list = [(code, "") for code in normalized]

    async def _run() -> None:
        # 单 session 复用：caller（这里）管生命周期，MovieExporter.export_movies
        # 收到 session= 后不会自己再 async with 一个新的。
        async with AsyncBrowserSession(
            load_dom=exporter.load_dom,
            network_idle=exporter.network_idle,
            disable_resources=exporter.disable_resources,
            proxy=exporter.proxy,
            headless=exporter.headless,
            timeout=exporter.timeout,
        ) as session:
            await exporter.export_movies(
                car_list,
                cover_urls=cover_urls_filtered,
                session=session,
            )

    # 用独立线程跑 asyncio.run —— uvicorn 进程已有事件循环，
    # 直接 asyncio.run 会报 "cannot be called from a running event loop"。
    total_timeout = timeout_per_code * len(normalized)
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(lambda: asyncio.run(_run()))
            future.result(timeout=total_timeout)
    except concurrent.futures.TimeoutError:
        return [
            {"code": c, "ok": False, "error": f"批量抓取超时（>{total_timeout}s）"}
            for c in normalized
        ]
    except Exception as e:  # noqa: BLE001
        return [
            {"code": c, "ok": False, "error": f"批量抓取异常：{e}"}
            for c in normalized
        ]

    # MovieExporter 把每部结果（成功 + 失败）放进 movie_info_list（顺序：与
    # car_list 一致，因为 _crawl_car_list 是按 car_list 顺序串行调 parse）。
    # 按 code 索引出对应的 info dict，构造与 scrape_one_javbus 对齐的 schema。
    info_by_code: Dict[str, Dict[str, Any]] = {}
    for mi in exporter.movie_info_list:
        if isinstance(mi, dict):
            cu = (mi.get("carid") or "").upper()
            if cu:
                info_by_code[cu] = mi

    results: List[Dict[str, Any]] = []
    for code in normalized:
        info = info_by_code.get(code, {})
        release_date = (info.get("release_date") or "").strip()
        ok = bool(release_date) and bool((info.get("title") or "").strip())

        saved: Optional[Dict[str, int]] = None
        if info.get("title") and output_root.exists():
            folder = output_root / f"{code} {info['title'].strip()}"
            if folder.exists():
                try:
                    samples_count = sum(1 for _ in folder.glob("sample_*.jpg"))
                except OSError as e:  # noqa: BLE001
                    logger.warning(f"枚举 sample_*.jpg 失败 {folder}: {e}")
                    samples_count = 0
                saved = {
                    "cover": 1 if (folder / "fanart.jpg").exists() else 0,
                    "samples": samples_count,
                }
                if sample_cache is not None:
                    try:
                        sample_cache.put(code, samples_count, folder=folder)
                    except OSError as e:  # noqa: BLE001
                        logger.warning(f"回填 cache 失败 {code}: {e}")

        error: Optional[str] = None
        if not ok:
            error = "无 release_date"

        results.append({
            "code": code,
            "ok": ok,
            "info": info if ok else None,
            "status_code": None,
            "saved": saved,
            "error": error,
        })

    return results
