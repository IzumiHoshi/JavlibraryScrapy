"""极空间下载任务的「体检 / 僵尸判定」纯逻辑（不碰网络与 NAS API，方便单测）。

背景
----
极空间的下载器经常出现「任务进度卡在 9x%，但它的文件早就被整理/清理掉了」或
「任务文件好几天没有被写过」的状态。这类任务既下不完、也没有数据可续传，
留着只占列表；但判断必须基于**磁盘上的事实**，不能只看进度百分比
（实测有任务显示 99.87%，磁盘上的目录却已经空了）。

保守原则（宁可漏删，不可误删）：

- 已完成的任务永远不算僵尸（``isFinished`` 或 ``completeSize >= totalSize``）；
- 任务名带路径分隔符 / 绝对路径 / ``..`` → 无法安全定位目录，**不判僵尸**；
- 扫描目录时任何 ``OSError``（权限、SMB 抖动）→ **不判僵尸**；
- 空闲时间是原始浮点数，不做四舍五入再比较（避免 23.96h 被舍成 24.0h）；
- 目录存在但一个文件都没有 → 用目录自身的 mtime 兜底，仍会随时间变老。

真正的删除动作在 :meth:`ZSpaceClient.delete_task`，CLI 在
``javlibraryscrapy.cli.zspace_tasks``。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_IDLE_HOURS = 24.0

_TRUTHY = {"1", "true", "yes", "on", "y", "t"}


def as_bool(value: Any) -> bool:
    """把 ``True`` / ``"true"`` / ``1`` 都当 True；``"false"`` 当 False。

    NAS 的 JSON 偶尔把布尔值序列化成字符串，``bool("false")`` 是 True —— 直接用
    ``bool()`` 会把未完成任务当成已完成而漏检。
    """
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return bool(value)


def safe_task_folder(download_root: Path, name: str) -> Tuple[Optional[Path], Optional[str]]:
    """安全地把任务名拼到下载根目录下。

    返回 ``(folder, invalid_reason)``。任务名是远端数据，可能是绝对路径或带
    ``..``（恶意或异常数据），拼出来会跑到下载目录之外 —— 这种情况返回
    ``(None, 原因)``，调用方据此**不判定僵尸**（而不是当成目录不存在）。
    """
    if not name or name in (".", ".."):
        return None, f"任务名不可用：{name!r}"
    if "\x00" in name:
        return None, "任务名含非法字符"
    pure = Path(name)
    if pure.is_absolute() or pure.drive or pure.root:
        return None, "任务名是绝对路径，无法安全定位"
    if ".." in pure.parts:
        return None, "任务名包含 '..'，无法安全定位"
    return Path(download_root) / name, None


@dataclass
class TaskView:
    """一个下载任务 + 它在磁盘上的实际状态。"""

    id: str
    name: str
    task: Dict[str, Any]
    folder: Optional[Path]
    folder_exists: bool
    disk_bytes: int
    idle_hours: Optional[float]
    progress: float
    finished: bool = False
    scan_errors: int = 0
    invalid_reason: Optional[str] = None

    @property
    def size_gb(self) -> float:
        return round(self.disk_bytes / 1024**3, 2)

    @property
    def idle_display(self) -> str:
        return "-" if self.idle_hours is None else f"{self.idle_hours:.1f}h"


@dataclass
class FolderScan:
    """一次目录扫描的结果（体积 / 最新写入 / 错误数）。"""

    total_bytes: int = 0
    newest_mtime: Optional[float] = None
    errors: int = 0
    files: int = 0


def scan_folder(folder: Path) -> FolderScan:
    """递归统计目录：总字节数、最新写入时间、错误数。

    任何 ``OSError`` 都记进 ``errors``；调用方见 ``errors > 0`` 就不判定僵尸
    （读不全 = 无法确认它是否还活着）。
    """
    scan = FolderScan()
    try:
        entries = list(folder.rglob("*"))
    except OSError:
        scan.errors += 1
        return scan
    for f in entries:
        try:
            if not f.is_file():
                continue
            st = f.stat()
        except OSError:
            scan.errors += 1
            continue
        scan.files += 1
        scan.total_bytes += st.st_size
        scan.newest_mtime = st.st_mtime if scan.newest_mtime is None else max(scan.newest_mtime, st.st_mtime)
    if scan.newest_mtime is None:
        # 空目录（或只有子目录）：用目录自身的 mtime 兜底，否则它永远不会「变老」
        try:
            scan.newest_mtime = folder.stat().st_mtime
        except OSError:
            scan.errors += 1
    return scan


def is_task_finished(task: Dict[str, Any]) -> bool:
    """任务是否已完成：``isFinished`` 为真，或 ``completeSize >= totalSize``。"""
    if as_bool(task.get("isFinished")):
        return True
    total = task.get("totalSize") or 0
    done = task.get("completeSize") or 0
    try:
        return float(total) > 0 and float(done) >= float(total)
    except (TypeError, ValueError):
        return False


def inspect_task(
    task: Dict[str, Any],
    download_root: Path,
    *,
    now: Optional[float] = None,
) -> TaskView:
    """把任务 dict 和 ``download_root/<task.name>`` 对应起来。"""
    now = time.time() if now is None else now
    name = str(task.get("name") or "")
    folder, invalid = safe_task_folder(Path(download_root), name)
    exists = bool(folder and folder.exists()) if folder is not None else False
    scan = scan_folder(folder) if exists and folder is not None else FolderScan()
    idle = (
        (now - scan.newest_mtime) / 3600.0
        if scan.newest_mtime is not None
        else None
    )
    total = task.get("totalSize") or 0
    done = task.get("completeSize") or 0
    try:
        progress = round(float(done) / float(total) * 100.0, 2) if float(total) else 0.0
    except (TypeError, ValueError):
        progress = 0.0
    return TaskView(
        id=str(task.get("id") or ""),
        name=name,
        task=task,
        folder=folder,
        folder_exists=exists,
        disk_bytes=scan.total_bytes,
        idle_hours=idle,
        progress=progress,
        finished=is_task_finished(task),
        scan_errors=scan.errors,
        invalid_reason=invalid,
    )


def zombie_reason(
    view: TaskView, *, idle_hours: float = DEFAULT_IDLE_HOURS
) -> Optional[str]:
    """判定僵尸任务：返回原因字符串，活着/无法判定返回 None。

    规则（任一即判定）：未完成 +（目录不存在 或 空闲 >= ``idle_hours``）。
    已完成、任务名不可定位、扫描出错 → 一律返回 None（不判僵尸）。
    """
    if view.finished:
        return None
    if view.invalid_reason:
        return None
    if view.scan_errors:
        return None
    if not view.folder_exists:
        return "下载目录已不存在（数据已被整理/清理，无法续传）"
    if view.idle_hours is not None and view.idle_hours >= idle_hours:
        return (
            f"已 {view.idle_hours:.1f} 小时没有任何写入（阈值 {idle_hours:g}h）"
        )
    return None


def task_changed(before: Dict[str, Any], after: Dict[str, Any]) -> bool:
    """两次采样之间任务是否「有进展 / 已完成」——删除前复查用。

    只要完成量或完成状态变了，就不该按僵尸删掉。
    """
    if is_task_finished(after) and not is_task_finished(before):
        return True
    try:
        return float(after.get("completeSize") or 0) != float(
            before.get("completeSize") or 0
        )
    except (TypeError, ValueError):
        return True


def format_task_line(view: TaskView, reason: Optional[str] = None) -> str:
    """一行任务摘要（CLI 输出用）。"""
    line = (
        f"{view.id:>5}  {view.name[:44]:44s} {view.progress:6.2f}%  "
        f"{view.size_gb:6.2f}G  空闲 {view.idle_display:>7s}"
    )
    if reason:
        line += f"  ⚠ {reason}"
    return line
