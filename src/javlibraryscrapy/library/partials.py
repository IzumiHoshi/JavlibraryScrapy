"""识别「还挂着 .part / .xltd 后缀，但内容其实已经完整」的下载文件。

背景
----
极空间/迅雷/qBittorrent 这类下载器经常出现：正片其实已经 100% 下完（甚至
moov 都写完了），但整个种子卡在 90%+ 的某个小文件上，于是**视频文件一直保持
``.part`` / ``.xltd`` 后缀**，下载器不认它完成，``organizer`` 也会把它当成
「未下完」跳过。

光看后缀判断不了，光看「ffprobe 能读出时长」也不够 —— 实测有的文件 moov 在、
时长完整，但中间整段是零（并行下载的块没到位）。所以这里用三道闸确认内容：

1. **容器**：ffprobe 能解析出时长（moov 完整），且有时长合理的视频流；
2. **抽样解码**：头 / 中 / 尾三处各解 3~15 秒，``-v error`` 不能有任何报错；
3. **零块扫描**：等距抽 64 个 64KB 块，正常视频不该出现「整块几乎全零」
   （未下载的块在预分配文件里就是零）。

三道全过才判定为「内容完整、可以当正片搬走」。保守优先：任何一道不过都判
不完整，交给调用方保留源文件、下次重试。

作为独立脚本可以体检一个下载目录::

    uv run python -m javlibraryscrapy.library.partials --root "Z:\\Private\\UnScraper"

需要 ``ffprobe`` / ``ffmpeg`` 在 PATH 里（可用 ``FFPROBE_BIN`` / ``FFMPEG_BIN``
覆盖）。找不到工具时一律判定「不可校验」，绝不瞎猜。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from javlibraryscrapy.library.scanner import VIDEO_EXTENSIONS

# 下载器给「未完成文件」加的后缀（小写比较）。与 organizer._INPROGRESS_SUFFIXES 同源，
# 但这里关心的是「文件自己的名字就以它结尾」，而不是「同目录有同名标记」。
PARTIAL_MARKERS: Tuple[str, ...] = (
    ".part",
    ".!qb",
    ".!qB",
    ".xltd",
    ".td",
    ".downloading",
    ".crdownload",
    ".aria2",
    ".tmp",
)

# 判定「内容完整」的默认门槛
DEFAULT_MIN_DURATION = 300.0   # 秒；低于 5 分钟不当正片
DEFAULT_TAIL_SECONDS = 15      # 尾部抽解秒数
DEFAULT_CHUNKS = 64            # 零块扫描抽样点数
DEFAULT_CHUNK_SIZE = 64 * 1024
DEFAULT_ZERO_RATIO = 0.9       # 单块里 0 字节占比超过这个就算「空块」

_FFPROBE_TIMEOUT = 60
_FFMPEG_TIMEOUT = 90


# ---------------------------------------------------------------------------
# 文件名解析
# ---------------------------------------------------------------------------
def split_partial_name(name: str) -> Optional[Tuple[str, str]]:
    """``"ABC-123.mp4.part"`` → ``("ABC-123.mp4", ".mp4")``；不是视频分片返回 None。

    返回 ``(去掉标记后的文件名, 真实视频扩展名)``。``.mp4.!qB`` / ``.mkv.xltd``
    这类大小写混写的标记也认。
    """
    if not name:
        return None
    lower = name.lower()
    for marker in PARTIAL_MARKERS:
        m = marker.lower()
        if not lower.endswith(m) or len(name) <= len(m):
            continue
        base = name[: -len(m)]
        ext = Path(base).suffix.lower()
        if ext in VIDEO_EXTENSIONS:
            return base, ext
        return None
    return None


def is_partial_video_name(name: str) -> bool:
    """文件名是否是「视频 + 未完成标记」（``x.mp4.part``）。"""
    return split_partial_name(name) is not None


# ---------------------------------------------------------------------------
# 外部工具
# ---------------------------------------------------------------------------
_tools_cache: Optional[Tuple[str, str]] = None


def ffmpeg_tools() -> Optional[Tuple[str, str]]:
    """返回 ``(ffprobe, ffmpeg)`` 可执行文件路径；缺任何一个返回 None。"""
    global _tools_cache
    if _tools_cache is not None:
        return _tools_cache or None
    probe = os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe")
    codec = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg")
    if not probe or not codec:
        _tools_cache = ("", "")  # 负缓存：避免每次重新 which
        return None
    _tools_cache = (probe, codec)
    return _tools_cache


def reset_tool_cache() -> None:
    """测试用：清掉 ``ffmpeg_tools`` 的缓存。"""
    global _tools_cache
    _tools_cache = None


def _run(args: List[str], timeout: int) -> Tuple[int, str, str]:
    kwargs: Dict[str, Any] = {"capture_output": True, "timeout": timeout}
    if os.name == "nt":
        # 画廊可能用 pythonw 跑：别让每个 ffmpeg 调用闪黑窗
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        r = subprocess.run(args, **kwargs)
    except subprocess.TimeoutExpired:
        return -9, "", f"超时（>{timeout}s）"
    except OSError as e:
        return -1, "", str(e)
    out = (r.stdout or b"").decode("utf-8", "replace").strip()
    err = (r.stderr or b"").decode("utf-8", "replace").strip()
    return r.returncode, out, err


# ---------------------------------------------------------------------------
# 三道闸
# ---------------------------------------------------------------------------
@dataclass
class PartialVerdict:
    """``verify_partial`` 的结果。"""

    path: str
    ok: bool
    duration: float = 0.0
    reasons: List[str] = field(default_factory=list)
    checks: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path,
            "ok": self.ok,
            "duration": round(self.duration, 1),
            "reasons": list(self.reasons),
            "checks": dict(self.checks),
        }

    def short_reason(self) -> str:
        return self.reasons[0] if self.reasons else ""


def probe_container(path: Path, *, timeout: int = _FFPROBE_TIMEOUT) -> Tuple[Optional[Dict[str, Any]], str]:
    """ffprobe 读容器：返回 ``(info, error)``，``info`` 含 duration / has_video。"""
    tools = ffmpeg_tools()
    if not tools:
        return None, "找不到 ffprobe/ffmpeg（可设 FFMPEG_BIN / FFPROBE_BIN）"
    rc, out, err = _run(
        [
            tools[0], "-v", "error",
            "-show_entries", "format=duration:stream=codec_type,width,height",
            "-of", "default=noprint_wrappers=1",
            str(path),
        ],
        timeout,
    )
    if rc != 0:
        return None, (err.splitlines()[0] if err else f"ffprobe 退出码 {rc}")
    info: Dict[str, Any] = {"duration": 0.0, "has_video": False, "width": 0, "height": 0}
    for line in out.splitlines():
        key, _, value = line.partition("=")
        try:
            if key == "duration":
                info["duration"] = float(value or 0)
            elif key == "codec_type" and value == "video":
                info["has_video"] = True
            elif key == "width":
                info["width"] = int(value or 0)
            elif key == "height":
                info["height"] = int(value or 0)
        except ValueError:
            continue
    return info, ""


def decode_window_ok(
    path: Path,
    *,
    start: Optional[str] = None,
    tail_seconds: int = DEFAULT_TAIL_SECONDS,
    length: float = 3.0,
    timeout: int = _FFMPEG_TIMEOUT,
) -> Tuple[bool, str]:
    """解码一小段（``start`` 秒处 或 尾部 ``tail_seconds`` 秒），返回 ``(ok, err)``。"""
    tools = ffmpeg_tools()
    if not tools:
        return False, "找不到 ffmpeg"
    args = [tools[1], "-v", "error"]
    if start is None:
        args += ["-sseof", f"-{tail_seconds}"]
    else:
        args += ["-ss", str(start), "-t", str(length)]
    args += ["-i", str(path), "-f", "null", "-"]
    rc, _out, err = _run(args, timeout)
    if rc == 0 and not err:
        return True, ""
    first = err.splitlines()[0] if err else f"ffmpeg 退出码 {rc}"
    return False, first


def zero_blocks(
    path: Path,
    *,
    chunks: int = DEFAULT_CHUNKS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    zero_ratio: float = DEFAULT_ZERO_RATIO,
) -> List[int]:
    """等距抽样，返回「几乎全零」的块偏移列表（空列表 = 没发现空洞）。"""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    chunk_size = max(1, min(chunk_size, size))
    step = max(1, size // max(1, chunks))
    hits: List[int] = []
    with path.open("rb") as f:
        for i in range(chunks):
            offset = min(max(0, size - chunk_size), i * step)
            try:
                f.seek(offset)
                buf = f.read(chunk_size)
            except OSError:
                break
            if buf and buf.count(0) >= len(buf) * zero_ratio:
                hits.append(offset)
    return hits


def verify_partial(
    path: Path,
    *,
    min_duration: float = DEFAULT_MIN_DURATION,
    tail_seconds: int = DEFAULT_TAIL_SECONDS,
    chunks: int = DEFAULT_CHUNKS,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    zero_ratio: float = DEFAULT_ZERO_RATIO,
) -> PartialVerdict:
    """判定一个「带未完成后缀」的文件是否内容已经完整。"""
    path = Path(path)
    verdict = PartialVerdict(path=str(path), ok=False)

    info, err = probe_container(path)
    if info is None:
        verdict.reasons.append(f"容器解析失败：{err}")
        return verdict
    verdict.duration = info["duration"]
    verdict.checks["container"] = {
        "duration": round(info["duration"], 1),
        "has_video": info["has_video"],
        "resolution": f"{info['width']}x{info['height']}",
    }
    if not info["has_video"]:
        verdict.reasons.append("没有视频流")
        return verdict
    if info["duration"] < min_duration:
        verdict.reasons.append(
            f"时长过短（{info['duration']:.0f}s < {min_duration:.0f}s）"
        )
        return verdict

    duration = info["duration"]
    windows = [
        ("head", str(int(min(8, duration * 0.05)))),
        ("mid", str(int(duration * 0.5))),
    ]
    for label, start in windows:
        ok, derr = decode_window_ok(path, start=start)
        verdict.checks[label] = ok
        if not ok:
            if "超时" in derr:
                verdict.reasons.append(f"{label} 解码超时（共享读取过慢），未能确认完整")
            else:
                verdict.reasons.append(f"{label} 解码失败：{derr}")
            return verdict
    ok, derr = decode_window_ok(path, start=None, tail_seconds=tail_seconds)
    verdict.checks["tail"] = ok
    if not ok:
        if "超时" in derr:
            verdict.reasons.append("尾部解码超时（共享读取过慢），未能确认完整")
        else:
            verdict.reasons.append(f"尾部解码失败：{derr}")
        return verdict

    hits = zero_blocks(path, chunks=chunks, chunk_size=chunk_size, zero_ratio=zero_ratio)
    verdict.checks["zero_blocks"] = len(hits)
    if hits:
        verdict.reasons.append(
            f"发现 {len(hits)} 个全零块（首个偏移 {hits[0]}），内容不完整"
        )
        return verdict

    verdict.ok = True
    return verdict


# 同一文件在一次整理里可能被反复分类（顶层 / 子目录 / 合并重排），缓存结果。
_verdict_cache: Dict[Tuple[str, int, int], PartialVerdict] = {}


def verify_partial_cached(path: Path) -> PartialVerdict:
    """``verify_partial`` 的缓存版（键 = 路径 + 大小 + mtime）。"""
    path = Path(path)
    try:
        st = path.stat()
    except OSError:
        return PartialVerdict(path=str(path), ok=False, reasons=["文件不可读"])
    key = (str(path), st.st_size, st.st_mtime_ns)
    cached = _verdict_cache.get(key)
    if cached is None:
        cached = verify_partial(path)
        _verdict_cache[key] = cached
    return cached


def clear_cache() -> None:
    """测试用：清空判定缓存。"""
    _verdict_cache.clear()


# ---------------------------------------------------------------------------
# 体检脚本
# ---------------------------------------------------------------------------
def iter_partials(
    root: Path,
    *,
    min_size: int = 0,
    code: Optional[str] = None,
    recursive: bool = True,
) -> Iterable[Path]:
    """遍历 ``root`` 下所有「视频 + 未完成后缀」的文件。"""
    root = Path(root)
    if root.is_file():
        if is_partial_video_name(root.name):
            yield root
        return
    walker = root.rglob("*") if recursive else root.iterdir()
    for p in walker:
        try:
            if not p.is_file() or not is_partial_video_name(p.name):
                continue
            if code and code.upper() not in p.name.upper() and code.upper() not in str(p.parent).upper():
                continue
            if min_size and p.stat().st_size < min_size:
                continue
        except OSError:
            continue
        yield p


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="体检下载目录里「带 .part/.xltd 后缀」的文件，判断内容是否其实已经完整。",
    )
    parser.add_argument("--root", required=True, help="下载目录（或单个文件）")
    parser.add_argument("--code", default=None, help="只看含该车牌的文件/目录")
    parser.add_argument("--min-size", type=float, default=0, help="只看 >= N GB 的文件（默认 0）")
    parser.add_argument("--json", default=None, help="把结果写成 JSON")
    parser.add_argument("--quiet", action="store_true", help="只输出结论行")
    args = parser.parse_args(argv)

    min_bytes = int(args.min_size * 1024**3)
    rows: List[Dict[str, Any]] = []
    for p in iter_partials(Path(args.root), min_size=min_bytes, code=args.code):
        verdict = verify_partial(p)
        row = verdict.as_dict()
        row["size_gb"] = round(p.stat().st_size / 1024**3, 2)
        rows.append(row)
        if args.quiet and not verdict.ok:
            continue
        mark = "完整" if verdict.ok else "不完整"
        dur = f"{verdict.duration / 60:5.1f}min" if verdict.duration else "     -   "
        print(f"[{mark}] {dur} {row['size_gb']:5.2f}GB  {p.name[:70]}")
        if verdict.reasons and not verdict.ok:
            print(f"         原因：{verdict.reasons[0]}")

    if args.json:
        Path(args.json).write_text(
            json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n结果已写入 {args.json}")

    ok = sum(1 for r in rows if r["ok"])
    print(f"\n共 {len(rows)} 个未完成文件，其中 {ok} 个内容其实完整")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
