"""把本地库里的历史 NFO 改名成「与视频同名」。

新规则（见 :mod:`javlibraryscrapy.utils.nfo`）：NFO 必须和视频同名，如
``ABF-340 标题.mkv`` ↔ ``ABF-340 标题.nfo``。极空间「极影视」只把同名 NFO
当作本地元数据，Kodi/Plex 同样认同名；旧的 ``movie.nfo`` 会被云端匹配结果压住。

本命令扫描 ``--library-root`` 下每个「含视频文件」的目录：

- 已经是同名 NFO → 跳过
- 只有 ``movie.nfo`` / ``<CARID>.nfo`` / 其它单个 ``*.nfo`` → 改名成同名
- 同名 NFO 与旧 NFO 同时存在 → 不覆盖，报冲突让人工处理

默认 **dry-run**，只打印计划；加 ``--apply`` 才真正改名。

用法：
    uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV"
    uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV" --apply
    uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV" --apply --prune-legacy
    uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV" --apply --limit 10

``--prune-legacy`` 会在同名 NFO 就位后删掉**内容完全相同**的 ``movie.nfo`` /
``<CARID>.nfo``（内容不同的一律保留并报 warning，退出码 1）。默认只改名、不删
任何文件；冲突目录（目标名已存在）也一律不清理。
"""

from __future__ import annotations

import argparse
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Iterator, List, Optional

from javlibraryscrapy.utils.nfo import (
    VIDEO_EXTENSIONS,
    find_nfo,
    install_no_clobber,
    nfo_path_for_folder,
    pick_video,
)

logger = logging.getLogger("normalize_nfo")


def iter_video_folders(root: Path, errors: Optional[List[str]] = None) -> Iterator[Path]:
    """递归产出「含视频文件」的目录（不深入影片目录以下的层级）。

    ``errors`` 非 None 时，遍历失败的目录会记进去（``os.walk`` 默认静默吞掉
    这些错误，会让迁移「看起来成功、实际漏扫」）。
    """
    def _onerror(e: OSError) -> None:
        msg = f"遍历失败：{getattr(e, 'filename', '?')}：{e}"
        logger.warning(msg)
        if errors is not None:
            errors.append(msg)

    for dirpath, dirnames, filenames in os.walk(root, onerror=_onerror):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        if any(f.lower().endswith(tuple(VIDEO_EXTENSIONS)) for f in filenames):
            yield Path(dirpath)
            dirnames[:] = []


@dataclass
class Stats:
    folders: int = 0            # 含视频的影片目录数
    no_nfo: int = 0             # 没有 NFO
    already_ok: int = 0         # 已是同名
    renamed: int = 0            # 已改名（或 dry-run 下计划改名）
    pruned: int = 0             # 删掉的重复 NFO（--prune-legacy）
    kept: List[str] = field(default_factory=list)       # 内容不同 / 读不了的 NFO（保留）
    conflicts: List[str] = field(default_factory=list)  # 同名已存在，未动
    errors: List[str] = field(default_factory=list)


def _prune_legacy(
    folder: Path,
    target: Path,
    *,
    apply: bool,
    stats: Stats,
    keep: Iterable[Path] = (),
) -> List[str]:
    """删掉与 ``target`` **内容完全相同**的其它 ``*.nfo``。

    只清理确认重复的文件：内容不一致（或读不了）的一律保留并记 warning ——
    那些可能带着别处没有的元数据，删掉不可恢复。``keep`` 里的文件跳过
    （dry-run 时用来排除「即将被改名」的源文件）。
    """
    lines: List[str] = []
    keep_names = {p.name for p in keep}
    try:
        extras = [
            p for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() == ".nfo"
            and p.name != target.name and p.name not in keep_names
        ]
    except OSError as e:
        stats.errors.append(f"{folder}：列目录失败：{e}")
        return lines
    try:
        target_size = target.stat().st_size
    except OSError as e:
        stats.errors.append(f"{folder}：读 {target.name} 失败：{e}")
        return lines

    for p in extras:
        try:
            identical = p.stat().st_size == target_size and p.read_bytes() == target.read_bytes()
        except OSError as e:
            stats.kept.append(f"{folder}：{p.name}（读取失败：{e}）")
            logger.warning(f"无法确认是否重复，保留 {p}：{e}")
            continue
        if not identical:
            stats.kept.append(f"{folder}：{p.name}")
            logger.warning(f"内容与 {target.name} 不同，保留 {p}")
            continue
        if not apply:
            stats.pruned += 1
            lines.append(f"[计划] 删除重复 NFO {p.name}  ({folder})")
            continue
        try:
            p.unlink()
        except OSError as e:
            msg = f"{folder}：删除 {p.name} 失败：{e}"
            stats.errors.append(msg)
            logger.warning(msg)
            continue
        stats.pruned += 1
        logger.info(f"删除重复 NFO：{folder.name}/{p.name}")
        lines.append(f"[删除] {p.name}  ({folder})")
    return lines


def normalize_folder(
    folder: Path,
    *,
    apply: bool,
    stats: Stats,
    prune_legacy: bool = False,
) -> List[str]:
    """处理单个目录；返回计划/结果的描述列表（无需处理时为空）。

    ``prune_legacy=True`` 时，在同名 NFO 就位后删掉**内容完全相同**的
    ``movie.nfo`` / ``<CARID>.nfo`` 等重复 NFO（内容不同的保留；
    ``apply=False`` 时只列计划）。冲突目录（同名 NFO 已存在且来源不同）
    一律不清理，留给人工判断。
    """
    lines: List[str] = []
    video = pick_video(folder)
    if video is None:  # 理论上不会发生（iter_video_folders 已过滤）
        return lines

    target = nfo_path_for_folder(folder)
    src = find_nfo(folder)
    if src is None:
        stats.no_nfo += 1
        return lines
    if src == target:
        stats.already_ok += 1
        if prune_legacy:
            lines.extend(_prune_legacy(folder, target, apply=apply, stats=stats))
        return lines
    if target.exists():
        msg = f"{folder}：{src.name} 与 {target.name} 同时存在，跳过（未覆盖）"
        stats.conflicts.append(msg)
        logger.warning(msg)
        return lines

    if not apply:
        stats.renamed += 1
        lines.append(f"[计划] {src.name} → {target.name}  ({folder})")
        if prune_legacy:
            # 源文件会被改名成 target，dry-run 时别把它算成「待删除」
            lines.extend(
                _prune_legacy(folder, target, apply=False, stats=stats, keep=(src,))
            )
        return lines
    try:
        install_no_clobber(src, target)
    except FileExistsError:
        msg = f"{folder}：{target.name} 在迁移过程中被并发写入，跳过（未覆盖）"
        stats.conflicts.append(msg)
        logger.warning(msg)
        return lines
    except OSError as e:
        msg = f"{folder}：改名失败 {src.name} → {target.name}：{e}"
        stats.errors.append(msg)
        logger.warning(msg)
        return lines
    stats.renamed += 1
    logger.info(f"NFO 改名：{folder.name}：{src.name} → {target.name}")
    lines.append(f"[改名] {src.name} → {target.name}  ({folder})")
    if prune_legacy:
        lines.extend(_prune_legacy(folder, target, apply=True, stats=stats))
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="把本地库里的 movie.nfo / <CARID>.nfo 改名成与视频同名的 NFO"
    )
    parser.add_argument(
        "--library-root",
        type=Path,
        default=None,
        help="本地影片库根目录（默认读 .env 的 LIBRARY_ROOT）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正执行改名（默认 dry-run：只打印计划）",
    )
    parser.add_argument(
        "--prune-legacy",
        action="store_true",
        help="同名 NFO 就位后，删掉**内容完全相同**的 movie.nfo / <CARID>.nfo 重复文件"
        "（内容不同的一律保留；默认完全不删）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="最多处理多少个目录（调试用）",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="打印 DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    root = args.library_root
    if root is None:
        try:
            from dotenv import load_dotenv

            from javlibraryscrapy._paths import REPO_ROOT

            load_dotenv(REPO_ROOT / ".env", override=False)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"读 .env 失败：{e}")
        root_env = os.getenv("LIBRARY_ROOT", "").strip()
        if root_env:
            root = Path(root_env)
    if root is None:
        logger.error("未指定 --library-root，且 .env 的 LIBRARY_ROOT 也未配置")
        return 1
    if not root.is_dir():
        logger.error(f"library-root 不是目录：{root}")
        return 1

    logger.info(f"扫描：{root}")
    stats = Stats()
    processed = 0
    for folder in iter_video_folders(root, errors=stats.errors):
        if args.limit is not None and processed >= args.limit:
            logger.info(f"--limit={args.limit} 已达到，停止")
            break
        processed += 1
        stats.folders += 1
        lines = normalize_folder(
            folder,
            apply=args.apply,
            stats=stats,
            prune_legacy=args.prune_legacy,
        )
        for line in lines:
            print(line)

    logger.info(
        f"完成：目录 {stats.folders}，已同名 {stats.already_ok}，"
        f"{'改名' if args.apply else '待改名'} {stats.renamed}，"
        f"重复 NFO {'已删' if args.apply else '待删'} {stats.pruned}，"
        f"内容不同保留 {len(stats.kept)}，"
        f"无 NFO {stats.no_nfo}，冲突 {len(stats.conflicts)}，失败 {len(stats.errors)}"
    )
    if stats.kept:
        logger.warning(
            f"{len(stats.kept)} 个 NFO 与目标内容不同，已保留（未删除），建议人工确认"
        )
    if not args.apply:
        logger.info("DRY-RUN：加 --apply 才会真正改名")
    return 1 if (stats.errors or stats.kept) else 0


if __name__ == "__main__":
    raise SystemExit(main())
