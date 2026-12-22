"""
工作流：下载目录 → 最终目录（按 release_date 推月份桶，<YYYY-MM>/<CARID> <title>/）

流程：
1. 从下载目录（含所有子目录）移动视频到最终目录的临时 ``_staging/`` 子目录
   （按大小过滤），移走后清理已空的原父目录。返回移走的文件路径列表。
2. 对刚移来的视频去 @ 前缀（精准处理，不扫整个 staging 目录）
3. 抓 JAVBus 元数据 → 视频按 ``<YYYY-MM>/<CARID> <title>/`` 整理到最终目录
   顶层（bucket_by_month=True）→ 写 NFO + 下 cover/samples
4. 清理 ``_staging/`` 残留（应该已经空了，作为兜底）

步骤 1/2/3 之间用内部变量传递"刚移来的文件路径列表"；最终输出按 release_date
月份桶布局，跟 ``LIBRARY_ROOT/<YYYY-MM>/...`` 一致。

安全约束（见 docs/architecture-ux-review.md P0-1）：
  - ``--dry-run`` 全程只读：不建目录、不搬恢复目录、不抓取、不清理。
  - ``_cleanup_staging`` 只删"本批次车牌的临时文件"（不按文件名形状猜）和
    "确认已空的目录"，绝不递归
    删除非空目录；目标冲突 / 移动失败的影片目录一律保留并汇报。
"""

import argparse
import asyncio
import logging
import os
import re
import shutil
from pathlib import Path
import sys
from typing import Collection, Optional

from dotenv import load_dotenv
from javlibraryscrapy._paths import REPO_ROOT as _project_root
from javlibraryscrapy.scraping.exporter import MovieExporter
from javlibraryscrapy.utils.car import find_car_bus

load_dotenv(_project_root / ".env")

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v", ".ts", ".mpg", ".mpeg", ".3gp"}
DEFAULT_MIN_SIZE_MB = 500

# 传给 ``find_car_bus`` 的厂牌白名单：JAVBus 上没这些厂牌的页面，跳过。
# 跟 ``javbuscar`` 默认值一致；放模块级避免每次调用重建列表。
_LIST_SUREN_CAR = ["LUXU", "MIUM"]

# step1 / step2 用的临时子目录：藏到点号开头，避免被 find_video_files /
# 用户脚本误处理；MovieExporter 跑完会清空它。
_STAGING_DIR = "_staging"


def find_video_files(source_path: Path, min_size_mb: int) -> list[Path]:
    """递归查找下载目录（含所有子目录）中 ≥min_size_mb 的视频文件。

    用 ``os.walk`` 而不是 ``Path.rglob``：
      - 单个目录 stat 失败（权限 / 符号链接）只影响该目录，不中断整体扫描
      - 显式跳过 ``.`` 开头的隐藏目录（``.git`` / ``.cache`` / 客户端缓存）
      - 日志明确报扫到多少子目录，便于确认递归生效
    """
    min_bytes = min_size_mb * 1024 * 1024
    files: list[Path] = []
    scanned_dirs = 0

    if not source_path.is_dir():
        logger.warning(f"下载目录不存在或不是目录：{source_path}")
        return files

    for root, dirs, filenames in os.walk(source_path):
        scanned_dirs += 1
        # 原地修改 dirs 以阻止 os.walk 进入隐藏目录
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in filenames:
            file_path = Path(root) / name
            ext = file_path.suffix.lower()
            if ext not in VIDEO_EXTENSIONS:
                continue
            try:
                size = file_path.stat().st_size
            except OSError as e:
                logger.warning(f"无法 stat {file_path}：{e}")
                continue
            if size >= min_bytes:
                files.append(file_path)

    files.sort()
    logger.info(
        f"递归扫描完成：扫了 {scanned_dirs} 个目录，"
        f"找到 {len(files)} 个 ≥{min_size_mb}MB 的视频"
    )
    return files


def _collect_staging_videos(staging: Path) -> list[Path]:
    """收集 staging 顶层已有的视频文件（用于恢复路径：跳过 step1+step2）。

    返回按文件名排序的视频 Path 列表。如果 staging 不存在或为空，返回空列表。
    月份桶子目录（``YYYY-MM/``）里的内容不收集 —— 那部分由 step3 通过
    MovieExporter 正常处理。
    """
    if not staging.is_dir():
        return []
    videos: list[Path] = []
    for p in staging.iterdir():
        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(p)
    videos.sort(key=lambda p: p.name)
    return videos


def _collect_completed_movie_dirs(staging: Path) -> list[Path]:
    """收集 staging 下已完整的 ``<bucket>/<CARID> <title>/`` 子目录。

    "完整" = 月份桶子目录下含一个含 .mp4 的子目录（之前 workflow 跑到
    MovieExporter.process_movie 落地的状态）。返回这些子目录的 Path 列表。

    恢复路径：把整个目录从 staging 移到 output_path 顶层对应位置，**省去
    重新抓 JAVBus + 下 cover/samples**（文件已经完整）。
    """
    import re as _re
    if not staging.is_dir():
        return []
    completed: list[Path] = []
    for bucket_dir in staging.iterdir():
        if not bucket_dir.is_dir() or not _re.match(r"^\d{4}-\d{2}$", bucket_dir.name):
            continue
        for movie_dir in bucket_dir.iterdir():
            if not movie_dir.is_dir():
                continue
            # 找 .mp4 或 .mkv 等视频文件 → 算"完整"
            has_video = any(
                p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
                for p in movie_dir.iterdir()
            )
            if has_video:
                completed.append(movie_dir)
    return completed


def _move_completed_movie_dirs(
    completed: list[Path],
    output_path: Path,
) -> list[Path]:
    """把 staging 里已完整的子目录直接移到 output_path 顶层月份桶。

    返回成功移动的目录列表（用于日志）。如果目标位置已存在，**不覆盖**跳过。
    """
    moved: list[Path] = []
    for movie_dir in completed:
        bucket = movie_dir.parent.name  # YYYY-MM
        target = output_path / bucket / movie_dir.name
        if target.exists():
            logger.warning(
                f"跳过：{target} 已存在，不覆盖（staging 残留：{movie_dir}）"
            )
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(movie_dir), str(target))
            logger.info(f"恢复已完整影片：{movie_dir.parent.name}/{movie_dir.name}")
            moved.append(target)
        except OSError as e:
            logger.error(f"移动 {movie_dir} 失败：{e}")
    return moved


def _cleanup_empty_parents(original_parent: Path, *, stop_at: Path) -> int:
    """视频移走后，若其原父目录（含祖先）已空则删；向上递归直到 stop_at。

    用于处理 qBittorrent / 115 浏览器等下载器"一个种子一个文件夹"的布局：
    视频被移走后那个 ``<torrent_name>/`` 目录只剩元数据或直接空了，整目录删掉。

    安全约束：
      - ``stop_at`` 自身永不删除（避免把下载根整个干掉）
      - 非 ``stop_at`` 子目录拒绝操作（防止跨下载根误删）
      - 只删空目录（``rmdir`` 在非空时抛 OSError 自动停止向上）

    Returns:
        实际删除的空目录数。
    """
    try:
        stop_resolved = stop_at.resolve()
    except OSError:
        stop_resolved = stop_at

    try:
        parent_resolved = original_parent.resolve()
    except OSError:
        return 0

    # 视频本身就在 stop_at 根下：没父目录可清
    if parent_resolved == stop_resolved:
        return 0
    try:
        parent_resolved.relative_to(stop_resolved)
    except ValueError:
        logger.warning(f"跳过清理：{parent_resolved} 不在 {stop_resolved} 下")
        return 0

    removed = 0
    current = parent_resolved
    while current != stop_resolved:
        try:
            current.rmdir()  # 仅删空目录；非空抛 OSError 自动跳出
        except OSError:
            break
        logger.info(f"已删除空目录：{current}")
        removed += 1
        current = current.parent
    return removed


def step1_move_videos(
    download_path: Path,
    output_path: Path,
    min_size_mb: int,
    *,
    dry_run: bool = False,
) -> list[Path]:
    """步骤1：移动视频文件到 ``<output_path>/_staging/`` 顶层（保留原文件名）。

    staging 子目录是为了避免视频临时落到 ``output_path``（= 用户本地库）顶层
    污染月份桶布局；MovieExporter 在 step3 会从 staging 取视频，再按月份桶
    写到 ``output_path/<YYYY-MM>/<CARID> <title>/``，跑完兜底清空 staging。

    - 递归扫描下载根 + 所有子目录里的视频
    - 移动后若视频原父目录（及上层空目录）变空，自动删到下载根为止
    - 返回 ``[Path, ...]``：实际（或 dry-run 计划）移走的文件路径列表，传给
      step2 / step3 做精准处理（不扫整个 staging 目录）

    ``dry_run=True`` 时只打印计划，不实际 ``shutil.move``，也不清理原父目录
    （清理逻辑依赖实际移动后父目录变空的前提）。返回的列表是计划路径。
    """
    logger.info("=" * 50)
    logger.info("步骤1：移动视频文件" + ("（DRY-RUN）" if dry_run else ""))
    logger.info(f"  下载目录: {download_path}")
    logger.info(f"  最终目录: {output_path}")
    logger.info(f"  临时子目录: {_STAGING_DIR}/")
    logger.info(f"  最小文件大小: {min_size_mb} MB")
    logger.info("=" * 50)

    if not dry_run:
        output_path.mkdir(parents=True, exist_ok=True)
    staging = output_path / _STAGING_DIR
    files = find_video_files(download_path, min_size_mb)

    if not files:
        # 没视频 → 不创建 _staging（避免污染 output 顶层）
        logger.warning("未找到符合条件的视频文件")
        return []

    # 有视频才创建 staging
    if not dry_run:
        staging.mkdir(parents=True, exist_ok=True)

    logger.info(f"找到 {len(files)} 个视频文件")
    moved_paths: list[Path] = []
    moved, skipped, failed, cleaned_dirs = 0, 0, 0, 0

    for src in files:
        dst = staging / src.name
        file_size_mb = src.stat().st_size / (1024 * 1024)
        # 在 move 之前记录原父目录：move 后 src 仍指向同一 Path 对象，
        # 但显式保留原 parent 更直观、避免对失效路径的歧义。
        original_parent = src.parent

        if dst.exists():
            logger.warning(f"跳过（已存在）: {src.name}")
            skipped += 1
            continue

        if dry_run:
            logger.info(
                f"[DRY-RUN] 计划移动: {src} → {dst} ({file_size_mb:.1f} MB)"
            )
            moved += 1
            moved_paths.append(dst)
            # 不实际移动 → 不清原父目录（清理依赖 move 副作用）
            continue

        try:
            shutil.move(str(src), str(dst))
            logger.info(f"已移动: {src.name} ({file_size_mb:.1f} MB)")
            moved += 1
            moved_paths.append(dst)
            # 移动成功 → 清理变空的原父目录（及上层空目录）
            cleaned_dirs += _cleanup_empty_parents(original_parent, stop_at=download_path)
        except Exception as e:
            logger.error(f"移动失败: {src.name} - {e}")
            failed += 1

    logger.info(
        f"{'计划' if dry_run else '移动'}完成: "
        f"{'会' if dry_run else ''}成功 {moved}, 跳过 {skipped}, 失败 {failed}, "
        f"清理空目录 {cleaned_dirs} 个"
    )
    return moved_paths


def step2_clean_at_prefix_for_paths(
    files: list[Path],
    *,
    renamed: Optional[dict[Path, Path]] = None,
) -> int:
    """步骤2：对指定文件列表去 ``@`` 前缀。

    只处理传入的 ``files``（step1 刚移来的视频），不扫整个 output 目录——
    避免误伤 output 下之前已整理好的 ``<CARID> <title>/`` 里的旧文件。

    文件名不含 ``@`` 时跳过；目标已存在时自动追加 ``_N`` 后缀。
    返回实际清理（重命名）成功的文件数。

    ``renamed``：可选的输出字典，记录 ``旧路径 → 新路径``，调用方必须用它
    更新自己的路径列表（否则后续步骤仍拿着已经不存在的旧路径）。
    """
    logger.info("=" * 50)
    logger.info("步骤2：清理文件名 (@ 前缀)")
    logger.info(f"  待处理文件: {len(files)} 个")
    logger.info("=" * 50)

    cleaned, failed = 0, 0
    for src in files:
        # 移动后文件路径可能不再存在（被用户手动删了）；同时防御非文件
        if not src.is_file() or "@" not in src.name:
            continue
        new_name = src.name.split("@", 1)[1]
        dst = src.parent / new_name

        if dst.exists() and dst != src:
            base, ext = dst.stem, dst.suffix
            counter = 1
            while dst.exists():
                dst = dst.parent / f"{base}_{counter}{ext}"
                counter += 1

        try:
            src.rename(dst)
            logger.info(f"已重命名: {src.name} → {dst.name}")
            cleaned += 1
            if renamed is not None:
                renamed[src] = dst
        except Exception as e:
            logger.error(f"重命名失败: {src.name} - {e}")
            failed += 1

    logger.info(f"清理完成: 成功 {cleaned}, 失败 {failed}")
    return cleaned


async def step3_scrape_from_paths(
    output_path: Path,
    source_paths: list[Path],
) -> bool:
    """步骤3：从 step1/2 处理后的视频文件列表构建 car_list，调用 MovieExporter 削刮。

    视频在 ``<output_path>/_staging/`` 顶层（被 step1 移来的）。MovieExporter 拿到
    ``car_list=[(car_id, video_path), ...]`` 后会用 ``bucket_by_month=True`` 把每
    部视频按 ``release_date`` 推到月份桶：

        <output_path>/<YYYY-MM>/<CARID> <title>/<CARID> <title>.<ext>
        <output_path>/<YYYY-MM>/<CARID> <title>/<CARID> <title>.nfo
        <output_path>/<YYYY-MM>/<CARID> <title>/poster.jpg / fanart.jpg / sample_NNN.jpg

    跟 ``LIBRARY_ROOT/<YYYY-MM>/`` 布局一致。

    与旧实现的差别：旧 ``step3_scrape`` 用 ``javbuscar(intermediate_path)`` 扫整个
    目录，会把 staging 下之前已整理好的 ``<CARID> <title>/`` 也一起扫一遍（重复
    抓取）。新实现用 ``find_car_bus`` 单文件提取车牌，只处理 step1/2 移来的视频。
    """
    logger.info("=" * 50)
    logger.info("步骤3：削刮 JAVBus")
    logger.info(f"  最终目录: {output_path}")
    logger.info(f"  临时子目录: {_STAGING_DIR}/（MovieExporter 取走后清空）")
    logger.info(f"  待处理视频: {len(source_paths)} 个")
    logger.info("=" * 50)

    cars: list[tuple[str, str]] = []
    skipped = 0
    for path in source_paths:
        if not path.is_file():
            # step1 已移走，但被外部脚本删了 / 上一步改名后路径未更新；不影响其他视频
            logger.warning(f"跳过（文件已不存在）: {path}")
            skipped += 1
            continue
        car_id = find_car_bus(path.name.upper(), _LIST_SUREN_CAR)
        if car_id:
            cars.append((car_id, str(path)))
        else:
            logger.warning(f"跳过（无法从文件名提取车牌）: {path.name}")
            skipped += 1

    if not cars:
        logger.warning("未找到任何车牌")
        # 即使没识别到任何车号，也要执行 staging 兜底清理（保留用户视频）
        _cleanup_staging(output_path / _STAGING_DIR)
        return False

    logger.info(f"找到 {len(cars)} 个车牌（跳过 {skipped} 个）")
    for car_id, path in cars:
        logger.info(f"  {car_id}: {path}")

    # MovieExporter 的 output_root = 用户本地库（不是 staging）：
    # bucket_by_month=True 让 save_dir 推到 <YYYY-MM>/<CARID> <title>/，最终落在
    # output_path 顶层。video 源路径（info["path"]）仍在 staging 里，MovieExporter
    # 从 staging 取视频移到月份桶。cover/sample 临时文件落到用户本地库顶层
    # （MovieExporter.root_dir = output_root），由 export_movies 末尾 _cleanup_temp_pngs
    # 清掉。
    #
    # 重要：不要把 staging 当 output_root —— 那样 save_dir 变成
    # ``staging/<bucket>/<CARID> <title>/``，会被下面的兜底清理 rmtree 掉 → 视频丢失！
    staging = output_path / _STAGING_DIR
    exporter = MovieExporter(
        output_root=output_path,
        move_video=True,
        download_samples=True,
        collect_magnets=True,
        magnets_index=output_path / "magnets.json",
        bucket_by_month=True,
    )
    try:
        stats = await exporter.export_movies(cars)
    finally:
        # 无论成功 / 异常 / 部分失败，**都执行** staging 兜底清理
        # （用户恢复的顶层视频文件会被保留；只删本批次车牌的临时产物）
        _cleanup_staging(staging, registered_codes={car_id for car_id, _ in cars})

    logger.info(
        f"削刮完成：written={stats['written']}，failed={stats['failed']}，"
        f"magnets_ok={stats['magnets_collected']}"
    )
    if skipped:
        logger.warning(
            f"有 {skipped} 个文件未能导出（见上方「跳过」原因），已原样保留在 {_STAGING_DIR}/"
        )
    return stats["written"] > 0


_TEMP_SAMPLE_RE = re.compile(r"^(.+)_sample_\d+$")


def _temp_artifact_carid(name: str) -> Optional[str]:
    """``name`` 形如 ``<CARID>.png`` / ``<CARID>_sample_NNN.jpg`` 时返回其中的车牌（大写），
    否则返回 None。"""
    stem, dot, ext = name.rpartition(".")
    if not dot:
        return None
    ext = f".{ext.lower()}"
    if ext == ".png":
        return stem.upper()
    m = _TEMP_SAMPLE_RE.fullmatch(stem)
    return m.group(1).upper() if (ext == ".jpg" and m) else None


def _is_registered_temp_artifact(name: str, registered_codes: Collection[str]) -> bool:
    """``name`` 是否是**本批次车牌**对应的临时封面 / 样图。

    只认 ``<CARID>.png`` / ``<CARID>_sample_NNN.jpg``，且 ``CARID`` 必须在
    ``registered_codes``（本批次交给 MovieExporter 的车牌）里；不按文件名形状猜。
    旧实现用 ``^[A-Z0-9_-]+\\.png$`` 配 IGNORECASE，会把用户放在 staging 顶层的
    ``poster.png`` / ``cover.png`` 也当成临时封面删掉——P0-1 改法要求「只删除本批
    登记的临时文件」。

    正常情况下这里不会命中：MovieExporter 的临时图落在 ``output_path`` 顶层、由它自己
    清理（见 :func:`step3_scrape_from_paths`）。留着这一分支只为兜底早先版本遗留在
    staging 的临时图。
    """
    carid = _temp_artifact_carid(name)
    return carid is not None and carid in registered_codes


def _count_videos(folder: Path) -> int:
    try:
        return sum(
            1 for p in folder.rglob("*")
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
        )
    except OSError:
        return 0


def _cleanup_staging(staging: Path, registered_codes: Collection[str] = ()) -> None:
    """step3 末尾兜底清理 staging（**只删本批次车牌的临时文件 + 空目录**）：

    - 顶层文件（用户从回收站恢复的 / 之前漏移的视频本体）→ **保留**
    - 顶层**本批次车牌的临时产物**（``<CARID>.png`` / ``<CARID>_sample_NNN.jpg``，
      ``CARID`` 在 ``registered_codes`` 里）→ 删
    - 其它顶层文件 → 保留（不认识的文件不猜，让用户自查）
    - 任何子目录（月份桶 / 影片目录 / 恢复冲突残留）→ **绝不 rmtree**；
      自底向上只对"确认已空"的目录 ``rmdir``，非空一律保留并汇报
    - staging 自身只有空了才删

    历史事故：旧版按目录名 ``^\\d{4}-\\d{2}$`` 直接 rmtree 月份桶，而恢复路径
    遇到目标冲突时影片目录（含正片）会留在 staging 的月份桶里，被一并删掉。
    """
    if not staging.exists():
        return

    # 1) 顶层：删临时产物，其余保留
    for leftover in staging.iterdir():
        try:
            if not leftover.is_file():
                continue
            if leftover.suffix.lower() in VIDEO_EXTENSIONS:
                logger.info(f"保留 staging 顶层视频: {leftover.name}")
                continue
            if _is_registered_temp_artifact(leftover.name, registered_codes):
                leftover.unlink()
                logger.info(f"已清理 staging 临时文件: {leftover.name}")
                continue
            logger.info(f"保留 staging 未识别文件: {leftover.name}")
        except OSError as e:
            logger.warning(f"清理 staging 残留失败 {leftover}: {e}")

    # 2) 子目录：自底向上只删空目录（rmdir 非空会抛 OSError → 保留）
    dirs: list[Path] = []
    for dirpath, dirnames, _filenames in os.walk(staging):
        dirs.append(Path(dirpath))
    for d in sorted(dirs, key=lambda p: len(p.parts), reverse=True):
        if d == staging:
            continue
        try:
            d.rmdir()
            logger.info(f"已删除空目录: {d}")
        except OSError:
            pass

    # 3) 汇报仍然保留的内容（含视频数的目录最值得用户关注）
    try:
        leftovers = list(staging.iterdir())
    except OSError:
        return
    if not leftovers:
        try:
            staging.rmdir()
            logger.info("staging 已空，已删 staging/")
        except OSError:
            pass
        return
    kept_videos = 0
    for item in leftovers:
        if item.is_dir():
            n = _count_videos(item)
            kept_videos += n
            logger.warning(
                f"保留 staging 子目录 {item.name}/"
                + (f"（内含 {n} 个视频，请人工处理）" if n else "（非空，请人工处理）")
            )
        elif item.suffix.lower() in VIDEO_EXTENSIONS:
            kept_videos += 1
    logger.info(
        f"staging 仍有 {len(leftovers)} 项未清理"
        + (f"，其中 {kept_videos} 个视频未导出，已原样保留" if kept_videos else "")
    )


async def workflow(
    download_path: Path,
    output_path: Path,
    min_size_mb: int,
    dry_run: bool = False,
):
    """
    执行完整工作流

    Args:
        download_path: 下载目录（含所有子目录里的视频）
        output_path: 最终输出目录（每部影片 → <CARID> <title>/）
        min_size_mb: 最小文件大小 (MB)
        dry_run: **完全只读**模式：不建目录、不搬恢复目录、不改名、不抓取、
            不清理；只打印计划（含 staging 恢复情况与目标冲突）。

    Returns:
        ``{"status": str, ...}``，``status`` 取值：
          - ``"dry_run"``：预演完成（无副作用）
          - ``"no_videos"``：没有可处理的视频
          - ``"nothing_exported"``：有视频但没有任何一部导出成功
          - ``"error"``：下载目录不存在
          - ``"done"``：step3 跑完（含部分失败，详见 ``written/failed``）

    注意：CLI 不再有独立的 intermediate_path 步骤。视频临时落到 ``output_path``
    顶层（保留原名），step2/3 通过内部 ``moved_paths`` 列表精准处理这一批视频。

    **恢复路径**：如果 ``<output_path>/_staging/`` 已有视频文件（用户从
    NAS 回收站恢复 / 之前 workflow 跑过的残留 / 手动 cp 进去的），自动检测
    并跳过 step1+step2，直接用 staging 顶层的视频作为源跑 step3。step3 末尾
    兜底清理只会删除本批次车牌的临时文件和**已空**的目录，其余（含恢复冲突的
    影片目录）一律保留并汇报。
    """
    logger.info("\n" + "=" * 60)
    logger.info("JAVBus 工作流开始" + ("（DRY-RUN，全程只读）" if dry_run else ""))
    logger.info(f"下载目录:   {download_path}")
    logger.info(f"最终目录:   {output_path}")
    logger.info("=" * 60)

    if not download_path.exists():
        logger.error(f"下载目录不存在: {download_path}")
        return {"status": "error", "reason": "download_path_missing"}

    staging = output_path / _STAGING_DIR
    existing_videos = _collect_staging_videos(staging)
    completed_dirs = _collect_completed_movie_dirs(staging)
    conflicts = [d for d in completed_dirs if (output_path / d.parent.name / d.name).exists()]

    if dry_run:
        # ---- 预演：只读，任何副作用都不允许 ----
        if existing_videos or completed_dirs:
            logger.info(
                f"⚠ _staging 已有内容：{len(existing_videos)} 个顶层视频 + "
                f"{len(completed_dirs)} 个已完整影片目录"
            )
            for d in completed_dirs:
                if d in conflicts:
                    logger.info(f"[DRY-RUN] 影片目录目标已存在，正式运行时会保留在 staging：{d}")
                else:
                    logger.info(f"[DRY-RUN] 正式运行会恢复影片目录到：{output_path / d.parent.name / d.name}")
            if existing_videos:
                logger.info(f"[DRY-RUN] 正式运行会跳过步骤1/2，直接用上述顶层视频跑步骤3")
        else:
            step1_move_videos(download_path, output_path, min_size_mb, dry_run=True)
        logger.info("DRY-RUN 结束：未创建目录、未移动 / 改名 / 删除任何文件")
        return {
            "status": "dry_run",
            "staging_videos": len(existing_videos),
            "staging_completed_dirs": len(completed_dirs),
            "staging_conflicts": len(conflicts),
        }

    output_path.mkdir(parents=True, exist_ok=True)

    # 恢复路径：检测 _staging 已有内容 → 跳过 step1+step2，直接用 staging 顶层视频
    if existing_videos or completed_dirs:
        logger.info(
            f"⚠ 检测到 _staging 已有内容：{len(existing_videos)} 个顶层视频 + "
            f"{len(completed_dirs)} 个已完整影片目录"
        )
        # 先把已完整的子目录（之前 workflow 跑过的）从 staging 移到 output_path
        if completed_dirs:
            moved_completed = _move_completed_movie_dirs(completed_dirs, output_path)
            logger.info(f"→ 已恢复 {len(moved_completed)} 部完整影片到月份桶")
            leftover = [d for d in completed_dirs if d.exists()]
            for d in leftover:
                logger.warning(
                    f"恢复失败 / 目标已存在，已保留在 staging（不会删除，请人工处理）：{d}"
                )
        if existing_videos:
            logger.info(
                f"→ 跳过 step1+step2，直接用 {len(existing_videos)} 个 _staging 顶层视频跑 step3"
            )
            moved_paths = existing_videos
        else:
            # 没有顶层视频可处理（只有完整子目录）→ 恢复完即结束
            logger.info("→ 无顶层视频需要处理，workflow 结束")
            _cleanup_staging(staging)
            return {
                "status": "done",
                "recovered_dirs": len(moved_completed),
                "kept_dirs": len(leftover),
                "written": 0,
                "failed": 0,
            }
    else:
        # 步骤1：移动视频（返回移走的文件列表）
        moved_paths = step1_move_videos(
            download_path, output_path, min_size_mb,
        )
        if not moved_paths:
            logger.error("步骤1失败（无视频可处理），终止工作流")
            return {"status": "no_videos", "written": 0, "failed": 0}

        # 步骤2：只对刚移来的视频去 @ 前缀（精准处理，不扫整个 staging 目录）
        # 改名后必须沿**新路径**继续，否则 step3 会因旧路径不存在而整批跳过。
        renamed: dict[Path, Path] = {}
        step2_clean_at_prefix_for_paths(moved_paths, renamed=renamed)
        moved_paths = [renamed.get(p, p) for p in moved_paths]

    # 步骤3：抓元数据，把视频按 <CARID> <title>/ 整理
    exported = await step3_scrape_from_paths(output_path, moved_paths)

    logger.info("\n" + "=" * 60)
    logger.info("工作流完成" + ("" if exported else "（没有任何影片导出成功，源文件已保留）"))
    logger.info("=" * 60)
    return {
        "status": "done" if exported else "nothing_exported",
        "candidates": len(moved_paths),
    }


def main():
    parser = argparse.ArgumentParser(
        description=(
            "JAVBus 工作流：从下载目录（含子目录）移动视频 → 去 @ 前缀 → 削刮 → "
            "按 release_date 月份桶写入最终目录 <output_path>/<YYYY-MM>/<CARID> <title>/"
        ),
    )
    parser.add_argument(
        "download_path", type=Path, help="下载目录（含子目录里的视频）",
    )
    parser.add_argument(
        "output_path", type=Path,
        help=(
            "最终输出目录（按月份桶：<YYYY-MM>/<CARID> <title>/；"
            "视频先临时落到 _staging/ 子目录，削刮完自动清空）"
        ),
    )
    parser.add_argument(
        "--min-size", type=int, default=DEFAULT_MIN_SIZE_MB,
        help=f"最小文件大小 (MB)，默认 {DEFAULT_MIN_SIZE_MB}",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="完全只读模式：只打印计划（含 staging 恢复 / 冲突情况），不建目录、不移动、不改名、不删除",
    )
    args = parser.parse_args()

    summary = asyncio.run(workflow(
        args.download_path,
        args.output_path,
        args.min_size,
        args.dry_run,
    ))
    # 非零退出码便于脚本判断：没处理到任何影片就是失败，日志里有原因
    return 0 if summary["status"] in ("done", "dry_run") else 1


if __name__ == "__main__":
    sys.exit(main())
