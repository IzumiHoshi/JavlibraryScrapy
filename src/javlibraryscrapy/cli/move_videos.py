"""
将视频文件移动到目标路径，支持按大小过滤

大文件 (>=100MB) 使用 robocopy 移动以支持进度显示
"""

import argparse
import logging
import os
import shutil
import subprocess
import sys
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".webm", ".m4v", ".ts", ".mpg", ".mpeg", ".3gp"}
DEFAULT_MIN_SIZE_MB = 500
MIN_ROBOCOPY_SIZE_MB = 100


def find_video_files(source_path: Path, min_size_mb: int) -> list[Path]:
    """递归查找所有符合条件的视频文件"""
    min_bytes = min_size_mb * 1024 * 1024
    files = []
    for ext in VIDEO_EXTENSIONS:
        for file in source_path.rglob(f"*{ext}"):
            if file.is_file() and file.stat().st_size >= min_bytes:
                files.append(file)
    return files


def ensure_dir(path: Path) -> bool:
    """确保目录存在，不存在则创建"""
    try:
        path.mkdir(parents=True, exist_ok=True)
        return True
    except Exception as e:
        logger.error(f"无法创建目录 {path}: {e}")
        return False


def move_large_file(
    src: Path,
    dst_dir: Path,
    file_index: int,
    total: int,
    *,
    dst: Path | None = None,
) -> bool:
    """使用 robocopy 移动大文件，Move-Item 移动小文件。

    ``dst`` 是**完整目标路径**（含文件名）。用户在冲突提示里选了"重命名后移动"
    时必须传入，否则会按源文件名落到 ``dst_dir``、覆盖原目标（历史 bug）。
    robocopy 不支持改名，所以大文件先按原名搬到独立的临时子目录，再无覆盖地
    改成 ``dst``。
    """
    file_size_mb = src.stat().st_size / (1024 * 1024)
    percent = int((file_index / total) * 100)
    logger.info(f"[{file_index}/{total}] 移动: {src.name} ({file_size_mb:.2f} MB) - {percent}%")
    target = dst if dst is not None else dst_dir / src.name
    created_target = False  # 本次调用是否已创建目标（失败时只清理自己写的半截文件）

    try:
        if target.exists():
            logger.error(f"目标已存在，拒绝覆盖: {target}")
            return False
        if file_size_mb >= MIN_ROBOCOPY_SIZE_MB:
            # robocopy 只能"搬进目录"不能改名：需要改名时先搬到同级临时目录，
            # 成功后再 rename 到目标；临时目录名带唯一后缀，避免与用户目录撞名。
            needs_rename = target.name != src.name
            robocopy_dst = dst_dir / f".movetmp_{os.getpid()}_{file_index}" if needs_rename else dst_dir
            robocopy_cmd = [
                "robocopy",
                str(src.parent),
                str(robocopy_dst),
                str(src.name),
                "/MOV", "/Y", "/NP", "/NFL", "/NDL", "/NJH", "/NJS",
            ]
            result = subprocess.run(robocopy_cmd, capture_output=True, text=True)
            if result.returncode > 7:
                logger.error(f"robocopy 返回码: {result.returncode}")
                _remove_dir_if_empty(robocopy_dst)
                return False
            if needs_rename:
                try:
                    if target.exists():
                        raise FileExistsError(f"目标已被占用: {target}")
                    (robocopy_dst / src.name).rename(target)
                except OSError as e:
                    logger.error(f"改名失败，文件已保留在临时目录 {robocopy_dst}: {e}")
                    return False
                finally:
                    _remove_dir_if_empty(robocopy_dst)
            return True
        else:
            # shutil.move 在目标已存在时会覆盖；改用独占创建（xb）+ 复制流，
            # 复制完成后再删源，中途失败源文件完好。
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "xb") as out:
                created_target = True
                with open(src, "rb") as inp:
                    shutil.copyfileobj(inp, out)
            shutil.copystat(src, target)
            src.unlink()
            return True
    except Exception as e:
        logger.error(f"移动失败 {src.name}: {e}（源文件保留）")
        if created_target:
            # 清掉自己写的半截目标，避免下次被当成"已存在"而跳过
            try:
                target.unlink()  # 清掉半截目标，避免下次被当成"已存在"
            except OSError:
                pass
        return False


def _remove_dir_if_empty(path: Path) -> None:
    try:
        path.rmdir()
    except OSError:
        pass


def resolve_conflict(filename: str, dst_dir: Path, src_path: Path) -> Path | None:
    """处理文件名冲突，返回 None 表示跳过"""
    logger.warning(f"文件名冲突: {filename}")

    while True:
        print("[1] 覆盖文件")
        print("[2] 取消移动（默认）")
        print("[3] 重命名后移动")
        choice = input("请选择 (1/2/3): ").strip()

        if choice == "1":
            return dst_dir / filename
        elif choice == "3":
            new_name = input("请输入新的文件名（不含扩展名）: ").strip()
            if not new_name:
                continue
            dst = dst_dir / (new_name + Path(filename).suffix)
            counter = 1
            while dst.exists():
                dst = dst_dir / f"{new_name}_{counter}{Path(filename).suffix}"
                counter += 1
            return dst
        else:
            return None


def main():
    parser = argparse.ArgumentParser(description="移动视频文件到目标路径")
    parser.add_argument("source_path", type=Path, help="源文件夹路径")
    parser.add_argument("destination_path", type=Path, help="目标文件夹路径")
    parser.add_argument("--min-size", type=int, default=DEFAULT_MIN_SIZE_MB, help=f"最小文件大小 (MB)，默认 {DEFAULT_MIN_SIZE_MB}")
    args = parser.parse_args()

    if not args.source_path.exists():
        logger.error(f"源路径不存在: {args.source_path}")
        return

    if not ensure_dir(args.destination_path):
        sys.exit(1)

    logger.info(f"源路径: {args.source_path}")
    logger.info(f"目标路径: {args.destination_path}")
    logger.info(f"最小文件大小: {args.min_size} MB")

    files = find_video_files(args.source_path, args.min_size)
    if not files:
        logger.warning("未找到符合条件的视频文件")
        return

    logger.info(f"找到 {len(files)} 个符合条件的视频文件")

    success, skip, error = 0, 0, 0
    for i, src in enumerate(files, 1):
        dst = args.destination_path / src.name

        if dst.exists():
            resolved = resolve_conflict(src.name, args.destination_path, src)
            if resolved is None:
                logger.info(f"⊘ 已取消: {src.name}")
                skip += 1
                continue
            dst = resolved

        if move_large_file(src, args.destination_path, i, len(files), dst=dst):
            success += 1
        else:
            error += 1

    logger.info("=" * 50)
    logger.info("操作完成！")
    logger.info(f"成功移动: {success} 个文件")
    if skip:
        logger.warning(f"取消移动: {skip} 个文件")
    if error:
        logger.error(f"失败: {error} 个文件")


if __name__ == "__main__":
    main()
