"""清理历史 NFO 里被误当成条目写入的 "/" 分隔符。

旧版 ``split_text`` 只按空格切分 JAVBus 用 ``" / "`` 拼接的类别/演员，会把
``"美少女 / 中出"`` 拆出独立的 ``"/"``，写出这样的 NFO::

    <genre>美少女</genre>
    <genre>/</genre>
    <genre>中出</genre>

极空间（以及 Kodi 等）会把多个 genre 用 ``" / "`` 拼起来显示，于是页面上出现
``美少女 /// 中出``。根因已在 ``utils.filesave.split_text`` 修复，本命令负责
把已经落盘的 NFO 里的这些 ``"/"`` 条目删掉（同时清理 ``<tag>`` 和名字为
``"/"`` 的 ``<actor>``）。

默认 **dry-run**，只统计/打印计划；加 ``--apply`` 才真正改写文件。在原文件
上就地改写（保留权限、ACL、符号链接和硬链接别名），写入前会校验源文件在读取
之后没有被其它程序刷新；除被删掉的那些行外内容保持不变。

用法：
    uv run python -m javlibraryscrapy.cli.fix_nfo_separators --library-root "Z:\\Private\\JAV"
    uv run python -m javlibraryscrapy.cli.fix_nfo_separators --library-root "Z:\\Private\\JAV" --apply
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger("fix_nfo_separators")

# 只匹配内容全是 "/"（允许空白）的 genre/tag 条目。保留整行缩进以外的相邻内容。
_GENRE_SEP_RE = re.compile(
    r"[ \t]*<(genre|tag)>[ \t]*/+[ \t]*</\1>[ \t]*(?:\r?\n|$)"
)
# 演员条目里名字只有 "/" 的，整块删除（multiline：<actor> 内是换行的）。
_ACTOR_SEP_RE = re.compile(
    r"[ \t]*<actor>[ \t]*\r?\n?[ \t]*<name>[ \t]*/+[ \t]*</name>[ \t]*"
    r"\r?\n?[ \t]*<type>[ \t]*Actor[ \t]*</type>[ \t]*"
    r"\r?\n?[ \t]*</actor>[ \t]*(?:\r?\n|$)",
)


@dataclass
class Stats:
    files: int = 0
    changed: int = 0
    entries_removed: int = 0
    errors: List[str] = field(default_factory=list)


_CONTROL_CHARS = frozenset([*range(0x20), *range(0x7F, 0xA0)])


def _safe(text: str) -> str:
    """把控制字符转义成可见的 \\xNN，防止文件名里的转义序列操作终端。"""
    return "".join(
        f"\\x{ord(ch):02x}" if ord(ch) in _CONTROL_CHARS else ch for ch in text
    )


def _signature(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def clean_nfo_text(text: str) -> tuple[str, int]:
    """删掉 NFO 文本里的 "/" genre/tag/actor 条目，返回 (新文本, 删除条目数)。"""
    new_text, actor_removed = _ACTOR_SEP_RE.subn("", text)
    new_text, genre_removed = _GENRE_SEP_RE.subn("", new_text)
    return new_text, actor_removed + genre_removed


def iter_nfo_files(root: Path, errors: Optional[List[str]] = None):
    """递归产出 root 下所有 *.nfo 文件。"""
    def _onerror(e: OSError) -> None:
        msg = _safe(f"遍历失败：{getattr(e, 'filename', '?')}：{e}")
        logger.warning(msg)
        if errors is not None:
            errors.append(msg)

    for dirpath, dirnames, filenames in os.walk(root, onerror=_onerror):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for name in filenames:
            if name.lower().endswith(".nfo"):
                yield Path(dirpath) / name


def fix_file(path: Path, *, apply: bool, stats: Stats) -> bool:
    """处理单个 NFO；返回它是否有需要清理的 "/" 条目。"""
    display = _safe(str(path))
    try:
        with path.open("r", encoding="utf-8", newline="") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        msg = _safe(f"{path}：读取失败：{e}")
        stats.errors.append(msg)
        logger.warning(msg)
        return False
    new_text, removed = clean_nfo_text(text)
    if removed == 0:
        return False
    if not apply:
        stats.changed += 1
        stats.entries_removed += removed
        print(f"[计划] 清理 {removed} 个 '/' 条目：{display}")
        return True

    try:
        # apply 时用 r+ 打开同一个句柄就地读写：保留原 inode，符号链接/
        # 硬链接别名继续指向清理后的内容，权限和 ACL 也保持不变。
        with path.open("r+", encoding="utf-8", newline="") as f:
            st_handle = os.fstat(f.fileno())
            current_text = f.read()
            if current_text != text:
                raise OSError("读取后源文件已被其它程序修改，跳过")
            if (
                _signature(os.fstat(f.fileno())) != _signature(st_handle)
                or _signature(path.stat()) != _signature(st_handle)
            ):
                raise OSError("读取后源文件已被其它程序修改，跳过")
            try:
                f.seek(0)
                f.write(new_text)
                f.truncate()
                f.flush()
                os.fsync(f.fileno())
            except OSError:
                # 尽量把已读到的原文写回去，避免半个 NFO。
                try:
                    f.seek(0)
                    f.write(text)
                    f.truncate()
                    f.flush()
                    os.fsync(f.fileno())
                except OSError:
                    pass
                raise
    except (OSError, UnicodeDecodeError) as e:
        msg = _safe(f"{path}：处理失败：{e}")
        stats.errors.append(msg)
        logger.warning(msg)
        return False
    stats.changed += 1
    stats.entries_removed += removed
    logger.info(f"清理 {removed} 个 '/' 条目：{display}")
    print(f"[清理] 删除 {removed} 个 '/' 条目：{display}")
    return True


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="删除 NFO 里被误写成独立条目的 '/'（genre/tag/actor）"
    )
    parser.add_argument(
        "--library-root",
        type=Path,
        default=None,
        help="要扫描的根目录（默认读 .env 的 LIBRARY_ROOT）",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="真正改写文件（默认 dry-run：只打印计划）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="最多检查多少个 NFO（调试用）",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="打印 DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )
    # Windows 控制台默认可能是 GBK，日文片假名/中点会让 print 直接抛
    # UnicodeEncodeError 中断整次扫描；改成转义输出，保证扫描能跑完。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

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
        logger.error(f"library-root 不是目录：{_safe(str(root))}")
        return 1

    logger.info(f"扫描：{_safe(str(root))}")
    stats = Stats()
    checked = 0
    for path in iter_nfo_files(root, errors=stats.errors):
        if args.limit is not None and checked >= args.limit:
            logger.info(f"--limit={args.limit} 已达到，停止")
            break
        checked += 1
        stats.files += 1
        fix_file(path, apply=args.apply, stats=stats)

    logger.info(
        f"完成：扫描 NFO {stats.files}，"
        f"{'已清理' if args.apply else '待清理'} {stats.changed}，"
        f"删除 '/' 条目 {stats.entries_removed}，失败 {len(stats.errors)}"
    )
    if not args.apply:
        logger.info("DRY-RUN：加 --apply 才会真正改写文件")
    return 1 if stats.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
