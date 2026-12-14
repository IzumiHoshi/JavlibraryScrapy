"""NFO 文件命名与查找。

本项目统一生成 **与视频同名的 NFO**（``<视频名>.nfo``），而不是 Kodi 的
``movie.nfo``：极空间「极影视」的官方规则是「NFO 与视频放在同一目录、文件名
与视频文件名一致」，用 ``movie.nfo`` 时它会把云端匹配结果压在本片元数据之上
（匹配到别的片就显示错的信息）。Kodi/Plex 同样认同名 NFO，所以同名方案是两边
都能用的超集。

读取时保持向后兼容，优先级：

1. 视频同名 ``<视频名>.nfo``
2. 目录同名 ``<目录名>.nfo``（wanted 阶段还没视频时我们写的就是这个名字，
   整理时视频会按目录名落地，所以两者通常一致）
3. ``movie.nfo``（历史库）
4. ``<CARID>.nfo``（更早的历史库）
5. 目录里唯一的 ``*.nfo``
"""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import Optional

from javlibraryscrapy.utils.car import find_car_bus

logger = logging.getLogger("javlibraryscrapy.nfo")

# 视频文件白名单（与 ``library.scanner.VIDEO_EXTENSIONS`` 同源，后者从这里 re-export）
VIDEO_EXTENSIONS = frozenset({
    ".mp4", ".mkv", ".avi", ".wmv", ".ts", ".iso", ".m2ts", ".flv",
})

LEGACY_NFO_NAMES = ("movie.nfo",)


def pick_video(folder: Path) -> Optional[Path]:
    """返回目录里的主视频文件（按体积取最大）。

    无视频 / 读不了目录时返回 ``None``。
    """
    best: Optional[Path] = None
    best_size = -1
    try:
        entries = list(folder.iterdir())
    except OSError as e:
        logger.debug(f"无法列目录 {folder}：{e}")
        return None
    for p in entries:
        try:
            if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            size = p.stat().st_size
        except OSError:
            continue
        if size > best_size:
            best, best_size = p, size
    return best


def nfo_path_for_video(video: Path) -> Path:
    """``<视频名>.<ext>`` → ``<视频名>.nfo``（同目录）。"""
    return video.with_suffix(".nfo")


def nfo_path_for_stem(folder: Path, stem: str) -> Path:
    """按给定文件名前缀（不带扩展名）拼出 NFO 路径。"""
    return folder / f"{stem}.nfo"


def nfo_path_for_folder(folder: Path) -> Path:
    """算出该目录「应该」写的 NFO 路径。

    有视频 → 跟视频同名；没有视频（wanted 阶段、纯元数据目录）→ 用目录名
    （整理时视频会按 ``<CARID> <title>.<ext>`` 落地，与目录名一致）。
    """
    video = pick_video(folder)
    if video is not None:
        return nfo_path_for_video(video)
    return nfo_path_for_stem(folder, folder.name)


def find_nfo(folder: Path, carid: Optional[str] = None) -> Optional[Path]:
    """找出该目录里应被读取的 NFO，找不到返回 ``None``。

    见模块 docstring 的优先级说明；``carid`` 用于兼容 ``<CARID>.nfo``。
    不传 ``carid`` 时会尝试从目录名推（``ABF-340 标题`` → ``ABF-340``），
    这样历史库里「只有 ``<CARID>.nfo`` + 另一个 NFO」的目录也能选中正确文件。
    """
    if carid is None:
        try:
            carid = find_car_bus(folder.name, []) or None
        except Exception:  # noqa: BLE001 - 车牌推导失败不影响主流程
            carid = None
    candidates = []
    video = pick_video(folder)
    if video is not None:
        candidates.append(nfo_path_for_video(video))
    candidates.append(nfo_path_for_stem(folder, folder.name))
    for legacy in LEGACY_NFO_NAMES:
        candidates.append(folder / legacy)
    if carid:
        candidates.append(nfo_path_for_stem(folder, carid))

    for path in candidates:
        try:
            if path.is_file():
                return path
        except OSError:
            continue

    # 兜底：目录里唯一的 *.nfo
    try:
        nfos = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".nfo"]
    except OSError:
        return None
    if len(nfos) == 1:
        return nfos[0]
    return None


def install_no_clobber(src: Path, target: Path) -> None:
    """把 ``src`` 的内容写到 ``target``（**不覆盖**已存在目标），然后删掉 ``src``。

    用 ``O_CREAT|O_EXCL`` 独占创建目标，避免「先查存在再 rename」的 TOCTOU：
    即使另一个进程（exporter / refresh）同时写了同名 NFO，这次迁移也不会把它
    盖掉。``FileExistsError`` 由调用方当作「目标已存在」处理。
    """
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as inp:
            shutil.copyfileobj(inp, out)
    except BaseException:
        # 写失败 → 清掉半截目标，保留源文件
        try:
            os.unlink(target)
        except OSError:
            pass
        raise
    try:
        src.unlink()
    except OSError as e:
        # 目标已就位、源删不掉：内容不丢，只留一份重复文件，交由人工清理
        logger.warning(f"NFO 已写入 {target.name}，但删除旧文件 {src.name} 失败：{e}")


def normalize_nfo_name(folder: Path) -> Optional[Path]:
    """把目录里的 NFO 统一成「与视频同名」（无视频则与目录同名）。

    找到的第一个 NFO（按 :func:`find_nfo` 优先级）若不是目标名，就迁移过去；
    目标已存在则不动（避免覆盖），返回目标路径。

    迁移用 :func:`install_no_clobber`（独占创建），所以与正在写 NFO 的
    exporter/refresh 并发时不会互相覆盖。

    返回最终的目标路径（目录里压根没有 NFO 时返回 ``None``）。
    """
    src = find_nfo(folder)
    if src is None:
        return None
    target = nfo_path_for_folder(folder)
    if src == target:
        return target
    try:
        if target.exists():
            # 两个都留着：不动源文件，交给人工判断（日志提示）
            logger.warning(
                f"NFO 同名目标已存在，跳过重命名：{src.name}（目标 {target.name}）"
            )
            return target
        install_no_clobber(src, target)
        logger.info(f"NFO 改名：{src.name} → {target.name}")
        return target
    except FileExistsError:
        logger.warning(
            f"NFO 同名目标已存在（并发写入），跳过重命名：{src.name}（目标 {target.name}）"
        )
        return target
    except OSError as e:
        logger.warning(f"NFO 改名失败 {src} → {target}：{e}")
        return src


__all__ = [
    "LEGACY_NFO_NAMES",
    "VIDEO_EXTENSIONS",
    "find_nfo",
    "install_no_clobber",
    "nfo_path_for_folder",
    "nfo_path_for_stem",
    "nfo_path_for_video",
    "normalize_nfo_name",
    "pick_video",
]
