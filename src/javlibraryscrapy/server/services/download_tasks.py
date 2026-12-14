"""极空间下载任务的「体检 / 僵尸判定」纯逻辑（不碰网络与 NAS API，方便单测）。

背景
----
极空间的下载器经常出现「任务进度卡在 9x%，但它的文件早就被整理/清理掉了」或
「任务文件好几天没有被写过」的状态。这类任务既下不完、也没有数据可续传，
留着只占列表；但判断必须基于**磁盘上的事实**，不能只看进度百分比
（实测有任务显示 99.87%，磁盘上的目录却已经空了）。

这里只做两件事：

1. :func:`inspect_task` —— 把 ``/downloader/list`` 的一个任务 dict 和磁盘上的
   目录对应起来，算出体积、最后写入时间、空闲小时数；
2. :func:`zombie_reason` —— 给出「为什么判定它是僵尸」的原因（或 None 表示
   仍然活着）；默认阈值：文件夹不存在，或超过 ``idle_hours`` 小时没写入。

真正的删除动作在 :meth:`ZSpaceClient.delete_task`，CLI 在
``javlibraryscrapy.cli.zspace_tasks``。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

DEFAULT_IDLE_HOURS = 24.0


@dataclass
class TaskView:
    """一个下载任务 + 它在磁盘上的实际状态。"""

    id: str
    name: str
    task: Dict[str, Any]
    folder: Path
    folder_exists: bool
    disk_bytes: int
    idle_hours: Optional[float]
    progress: float

    @property
    def size_gb(self) -> float:
        return round(self.disk_bytes / 1024**3, 2)

    @property
    def is_finished(self) -> bool:
        return bool(self.task.get("isFinished"))


def folder_usage(folder: Path) -> Tuple[int, Optional[float]]:
    """返回 ``(总字节数, 最后写入的 epoch 秒)``；目录不存在或读不了返回 ``(0, None)``。"""
    total = 0
    newest: Optional[float] = None
    try:
        for f in folder.rglob("*"):
            try:
                if not f.is_file():
                    continue
                st = f.stat()
            except OSError:
                continue
            total += st.st_size
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
    except OSError:
        pass
    return total, newest


def inspect_task(
    task: Dict[str, Any],
    download_root: Path,
    *,
    now: Optional[float] = None,
) -> TaskView:
    """把任务 dict 和 ``download_root/<task.name>`` 对应起来。"""
    now = time.time() if now is None else now
    name = str(task.get("name") or "")
    folder = Path(download_root) / name
    exists = folder.exists()
    disk_bytes, newest = folder_usage(folder) if exists else (0, None)
    idle = round((now - newest) / 3600.0, 1) if newest is not None else None
    total = task.get("totalSize") or 0
    done = task.get("completeSize") or 0
    progress = round(done / total * 100.0, 2) if total else 0.0
    return TaskView(
        id=str(task.get("id") or ""),
        name=name,
        task=task,
        folder=folder,
        folder_exists=exists,
        disk_bytes=disk_bytes,
        idle_hours=idle,
        progress=progress,
    )


def zombie_reason(
    view: TaskView, *, idle_hours: float = DEFAULT_IDLE_HOURS
) -> Optional[str]:
    """判定僵尸任务：返回原因字符串，活着返回 None。

    规则（任一即判定，已完成的任务永远不算僵尸）：
    - 任务还没完成，但它在下载目录里的文件夹已经不存在（数据没了，续不了）；
    - 任务还没完成，且目录里最新的文件写入已经超过 ``idle_hours`` 小时。
    """
    if view.is_finished:
        return None
    if not view.folder_exists:
        return "下载目录已不存在（数据已被整理/清理，无法续传）"
    if view.idle_hours is not None and view.idle_hours >= idle_hours:
        return f"已 {view.idle_hours:.1f} 小时没有任何写入（阈值 {idle_hours:.0f}h）"
    return None


def format_task_line(view: TaskView, reason: Optional[str] = None) -> str:
    """一行任务摘要（CLI 输出用）。"""
    idle = "-" if view.idle_hours is None else f"{view.idle_hours:.1f}h"
    line = (
        f"{view.id:>5}  {view.name[:44]:44s} {view.progress:6.2f}%  "
        f"{view.size_gb:6.2f}G  空闲 {idle:>7s}"
    )
    if reason:
        line += f"  ⚠ {reason}"
    return line
