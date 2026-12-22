"""
整理单部已下载的 wanted 影片：从 wanted 目录复制到本地库，移动 NAS 下载的视频文件。

典型工作流：
1. 用户在 /wanted 看到某个车牌带「✅ 已下载」徽章（NAS 任务完成）
2. 点「整理」按钮 → POST /api/wanted/{code}/organize
3. 后端：
   a. 从 wanted 目录（``<MOSTWANTED_LIBRARY_ROOT>/<CARID> <title>/``）拿 title / release_date
   b. 把整个 wanted 文件夹复制到 ``<LIBRARY_ROOT>/<YYYY-MM>/<CARID> <title>/``
      （含 NFO（改名成与视频同名的 ``<CARID> <title>.nfo``）/ poster.jpg / fanart.jpg / sample_NNN.jpg）
   c. 在 ``<ZSPACE_DOWNLOAD_PATH>`` 下找含车牌的下载项（文件或文件夹）
      - 文件：直接 rename 移到目标目录
      - 文件夹：把里面的视频移到目标，然后删掉源文件夹
   d. 触发 library scanner 把新目录加入索引
4. 前端刷新单卡片 → 状态变 `📁 已整理`（紫色徽章），右上角"本地已有"亮起

设计要点：
- 同车牌多份下载：选**最大**的视频文件（避免下载到不完整的 partial 文件）
- 多车牌下载包：按文件名里的车牌只搬**本车**的视频；其它车的候选保留在下载目录。
  若整个下载项里只有别的车牌（没有本车视频），**宁可不搬**也不搬错片，返回
  retryable=True 并提示发现的其它车牌（``other_codes``）。
- 目标目录已存在：跳过（不覆盖用户数据），返回 ok=False + reason=already_organized
- 视频命名：``<CARID> <title>.<ext>``（与 MovieExporter / library_scanner 一致）
- 文件夹检测：候选是 dir 且含视频文件 → 当作"下载的是文件夹"处理
"""
from __future__ import annotations

import errno
import logging
import os
import re
import shutil
import stat
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from javlibraryscrapy.library.partials import (
    is_partial_video_name,
    split_partial_name,
    verify_partial_cached,
)
from javlibraryscrapy.library.scanner import (
    COVER_NAMES,
    FANART_NAMES,
    VIDEO_EXTENSIONS,
)
from javlibraryscrapy.utils.fanart import split_poster_from_fanart
from javlibraryscrapy.utils.filesave import write_xml
from javlibraryscrapy.utils.nfo import (
    find_nfo,
    nfo_path_for_folder,
    normalize_nfo_name,
)

logger = logging.getLogger("library_organizer")


_VIDEO_EXTS = VIDEO_EXTENSIONS

# 文件名里「像车牌」的片段（ABC-123 / T28-001 / 20ID-020 / ABP-12345；
# 兼容 . _ 分隔；也接受 normalize_carid 允许的单字母前缀 / 任意位后缀）。
# 不用空格作分隔符：站点名前缀（madoubt.com 239929.xyz）会被误判成 COM-239929。
_CARID_TOKEN_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{1,10}\d*|\d{2,4}[A-Z]{2,})[-_.]([0-9]{1,8})(?![0-9])",
    re.IGNORECASE,
)

# 无分隔符写法（IPZZ907 / SNOS458）：normalize_carid 也接受这种格式。
# 后缀要求 3 位以上：画质/游戏标签（PLUS18GAMES、x264）不会被误认。
_COMPACT_CARID_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{2,6})([0-9]{3,6})(?![0-9])",
    re.IGNORECASE,
)

# 范围写法：ABF-375~377 / ABF-375～377（一个下载项/文件覆盖多部片子）
_RANGE_RE = re.compile(
    r"(?<![A-Z0-9])([A-Z]{1,10}\d*|\d{2,4}[A-Z]{2,})[-_.]([0-9]{1,6})[~～]([0-9]{1,6})(?![0-9])",
    re.IGNORECASE,
)

# 画质 / 编码数字：紧跟在字母后面时不是车牌后缀（1080p、x264 之类）
_CARID_QUALITY_DIGITS = frozenset(
    {"1080", "720", "2160", "1440", "480", "576", "264", "265", "1280", "1920", "3840"}
)

# 站点名前缀特征：``hhd800.com@...`` / ``xxx.xyz@...`` —— 紧跟 .com. / .xyz@
_SITE_NAME_SUFFIX_RE = re.compile(r"[.][A-Z]{2,5}[.@]", re.IGNORECASE)

# 常见视频标签：长得像车牌，但其实是画质 / 编码 / 分卷标记（不算「其它车牌」）
_CARID_FALSE_PREFIXES = frozenset(
    {
        "HD", "SD", "FHD", "UHD", "HDR", "CD", "DISC", "PART", "VOL",
        # x264-1080p / x265-1080p 之类编码标签
        "X264", "X265", "H264", "H265", "AVC", "HEVC", "XVID", "DIVX",
    }
)


class OrganizeError(RuntimeError):
    """整理过程中可恢复的错误（前端 toast 提示，不堆栈）。"""


def find_wanted_folder(mw_root: Path, code: str) -> Optional[Path]:
    """在 mw_root 下找第一个 ``<CARID> <title>/`` 文件夹（大小写不敏感）。

    与 ``services.wanted._find_movie_folder`` 的策略一致 —— 仅取第一个匹配。
    """
    if not mw_root.exists() or not mw_root.is_dir():
        return None
    code_u = code.upper()
    prefix = code_u + " "
    try:
        for entry in mw_root.iterdir():
            if entry.is_dir() and entry.name.upper().startswith(prefix):
                return entry
    except OSError as e:
        logger.warning(f"无法枚举 {mw_root}: {e}")
    return None


def parse_nfo(nfo_path: Path) -> Tuple[str, str]:
    """读 NFO 拿 title + release_date。失败时返回 ("", "")。

    NFO 是 Kodi / Plex 标准的 XML，根节点是 ``<movie>``，title / premiered 在子节点。
    用简单的正则避免依赖 ElementTree（ElementTree 对未知字段太敏感）。

    参数可以是 NFO 文件（历史调用方式）也可以是**目录**：传目录 / 文件不存在时，
    统一走 :func:`javlibraryscrapy.utils.nfo.find_nfo` 的优先级（视频同名 →
    目录同名 → ``movie.nfo`` → ``<CARID>.nfo`` → 唯一 ``*.nfo``）。
    """
    path = nfo_path
    if path.is_dir() or not path.is_file():
        resolved = find_nfo(path if path.is_dir() else path.parent)
        if resolved is None:
            return "", ""
        path = resolved
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        logger.warning(f"读 NFO 失败 {path}: {e}")
        return "", ""
    title = ""
    m = re.search(r"<title>([^<]+)</title>", text)
    if m:
        title = m.group(1).strip()
    release_date = ""
    m = re.search(r"<premiered>([^<]+)</premiered>", text)
    if not m:
        m = re.search(r"<releasedate>([^<]+)</releasedate>", text)
    if m:
        release_date = m.group(1).strip()
    return title, release_date


def month_bucket(release_date: str, fallback_now: bool = True) -> str:
    """``2026-08-15`` → ``"2026-08"``。空 release_date 时用当前月份（fallback）。"""
    if release_date:
        m = re.match(r"(\d{4})[-/](\d{2})", release_date)
        if m:
            return f"{m.group(1)}-{m.group(2)}"
    if fallback_now:
        return datetime.now().strftime("%Y-%m")
    return "unknown"


def _record_scan_error(errors: Optional[List[str]], message: str) -> None:
    """记录 NAS 扫描失败：写日志 + 追加到调用方的错误列表（若提供）。"""
    logger.warning(message)
    if errors is not None:
        errors.append(message)


def find_nas_download_candidates(
    nas_root: Path,
    code: str,
    *,
    errors: Optional[List[str]] = None,
) -> List[Path]:
    """返回 NAS 下载目录里所有**可能**属于 ``code`` 的下载项（按优先级）。

    顺序：先「顶层名字匹配」的候选（体积大的在前），再「内容匹配」的候选
    （文件夹第一层有含该车牌的视频；体积大的在前）。调用方应逐个尝试，
    才能在第一个候选没有可用正片时自动退到下一个可用副本。

    ``errors`` 传入列表时，枚举 / 读取失败会追加进去：调用方据此区分
    「目录读不了」（应返回可重试的失败）与「确实没有下载」。

    符号链接 / 目录联接一律跳过，且内容匹配的视频必须 resolve 后仍在
    ``nas_root`` 内 —— 防止把下载目录之外的文件搬进库。
    """
    if not nas_root.exists() or not nas_root.is_dir():
        return []

    code_u = code.upper()
    name_hits: List[Tuple[Path, int]] = []
    try:
        for entry in nas_root.iterdir():
            if entry.is_symlink():
                continue
            if not _name_matches(entry.name, code_u, expand_ranges=entry.is_dir()):
                continue
            name_hits.append((entry, _entry_size(entry)))
    except OSError as e:
        _record_scan_error(errors, f"无法枚举 NAS 下载目录 {nas_root}: {e}")
        return []

    name_hits.sort(key=lambda p_s: (-p_s[1], p_s[0].name.lower()))
    if name_hits:
        return [p for p, _ in name_hits]

    # 第二轮：按内容找（文件夹名不带车牌，但第一层视频文件名带）
    try:
        entries = list(nas_root.iterdir())
    except OSError as e:
        _record_scan_error(errors, f"无法枚举 NAS 下载目录 {nas_root}: {e}")
        return []

    content_hits: List[Tuple[Path, int]] = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        best_size = -1
        try:
            for f in entry.iterdir():
                if f.is_symlink() or not f.is_file():
                    continue
                # 带 .part/.xltd 后缀的候选也要算进来：文件夹名不带车牌、
                # 只有「视频 + 未完成后缀」时，否则内容匹配永远发现不了它。
                if not _is_video_candidate(f):
                    continue
                if not _name_matches(f.name, code_u, expand_ranges=False):
                    continue
                if not _is_within(f, nas_root):
                    continue
                try:
                    size = f.stat().st_size
                except OSError:
                    size = 0
                best_size = max(best_size, size)
        except OSError as e:
            # 单个下载项读不了：记录后继续看其它候选（不能当作「不存在」）
            _record_scan_error(errors, f"无法读取 NAS 下载项 {entry}: {e}")
            continue
        if best_size >= 0:
            content_hits.append((entry, best_size))

    content_hits.sort(key=lambda p_s: (-p_s[1], p_s[0].name.lower()))
    return [p for p, _ in content_hits]


def find_nas_download(
    nas_root: Path,
    code: str,
    *,
    errors: Optional[List[str]] = None,
) -> Tuple[Optional[Path], Optional[Path]]:
    """兼容旧接口：返回优先级最高的候选 ``(item_path, parent_path)``。

    完整候选列表见 :func:`find_nas_download_candidates`；需要「第一个候选不
    可用时换下一个」的调用方应使用 :func:`_pick_download_for_code`。
    """
    candidates = find_nas_download_candidates(nas_root, code, errors=errors)
    if not candidates:
        return None, None
    return candidates[0], nas_root


def _norm_carid(cid: str) -> str:
    """车牌规范化：大写、分隔符统一、后缀去前导 0。

    ``AVOP-00127`` / ``AVOP_00127`` / ``AVOP00127`` 都归一成 ``AVOP-127``
    （与 normalize_carid / utils.car 的口径一致）。
    """
    if not cid:
        return ""
    s = cid.strip().upper().replace("_", "-")
    prefix, sep, num = s.partition("-")
    if sep and num.isdigit():
        return f"{prefix}-{int(num)}"
    m = re.fullmatch(r"([A-Z]+)([0-9]+)", s)
    if m:
        return f"{m.group(1)}-{int(m.group(2))}"
    return s


def _fallback_matches(name: str, code_u: str) -> bool:
    """抽不出车牌时的兜底匹配：完整边界，且排除 ``@SIS001@`` 这类站点标签。

    无分隔符写法要求匹配后不能紧跟字母数字（``PLUS18GAMES`` 不命中
    ``PLUS-18``），但带分隔写法允许 ``ABC-123C`` 这种后缀标记。
    """
    upper = name.upper().replace("_", "-").replace(".", "-")
    separated = code_u.upper()
    compact = re.sub(r"[-_. ]", "", separated)
    patterns = (
        re.compile(r"(?<![A-Z0-9])" + re.escape(separated) + r"(?![0-9])"),
        re.compile(r"(?<![A-Z0-9])" + re.escape(compact) + r"(?![0-9A-Z])"),
    )
    for pattern in patterns:
        for m in pattern.finditer(upper):
            before = upper[m.start() - 1] if m.start() > 0 else ""
            after = upper[m.end()] if m.end() < len(upper) else ""
            if before == "@" and after == "@":
                continue  # @SIS001@ 是站点标签，不是车牌
            return True
    return False


def _name_matches(name: str, code_u: str, *, expand_ranges: bool = True) -> bool:
    """文件名 / 目录名是否属于 ``code_u``。

    能抽出车牌片段时按**完整车牌**比较（``ABC-123`` 不会命中 ``ABC-1234``）；
    抽不出车牌片段时（``video.mp4`` 等）退回带边界的子串匹配，同时兼容
    无分隔符 / 短后缀写法（``IPZZ07``）。``expand_ranges`` 见
    :func:`_carids_in_name`（文件夹名才按范围展开）。
    """
    ids = _carids_in_name(name, expand_ranges=expand_ranges)
    if ids:
        target = _norm_carid(code_u)
        if target in {_norm_carid(cid) for cid in ids}:
            return True
    return _fallback_matches(name, code_u)


def _carids_in_name(name: str, *, expand_ranges: bool = True) -> set:
    """从文件名里抽出所有「像车牌」的片段（统一大写，形如 ``ABC-123``）。

    覆盖 ``normalize_carid`` 接受的格式：带分隔符（``ABC-123`` / ``ABC.123`` /
    ``ABC_123``）和无分隔符（``ABC123`` / ``IPZZ907``）。排除画质/编码数字
    （``1080p``、``x264``）与站点名前缀（``hhd800.com@...``）。

    ``expand_ranges`` 仅对**文件夹名**开启：``ABF-375~377`` 这种范围命名是
    下载文件夹的写法，单个视频文件只对应一个车牌，不应按范围匹配。
    """
    if not name:
        return set()
    upper = name.upper()
    out: set = set()

    for m in _CARID_TOKEN_RE.finditer(upper):
        prefix, digits = m.group(1), m.group(2)
        if prefix in _CARID_FALSE_PREFIXES:
            continue
        # 单字母前缀 + 画质数字（C-1080）不是车牌
        if len(prefix) == 1 and digits in _CARID_QUALITY_DIGITS:
            continue
        out.add(f"{prefix}-{digits}")

    for m in _COMPACT_CARID_RE.finditer(upper):
        prefix, digits = m.group(1), m.group(2)
        if prefix in _CARID_FALSE_PREFIXES:
            continue
        if digits in _CARID_QUALITY_DIGITS:
            continue
        # 紧跟 .com. / .xyz@ 等 → 站点名前缀，不是车牌
        if _SITE_NAME_SUFFIX_RE.match(upper[m.end():m.end() + 6]):
            continue
        # 站点标签形如 @SIS001@ → 两翼都是 @，不当作车牌
        start = m.start()
        if start > 0 and upper[start - 1] == "@" and upper[m.end():m.end() + 1] == "@":
            continue
        out.add(f"{prefix}-{digits}")

    # 范围写法（ABF-375~377）展开成 375/376/377，便于按其中任意一部整理
    # 仅用于文件夹名；单个视频文件不按范围展开。
    rejected_endpoints: List[Tuple[str, Tuple[int, int]]] = []
    for m in _RANGE_RE.finditer(upper) if expand_ranges else ():
        prefix, lo_s, hi_s = m.group(1), m.group(2), m.group(3)
        if prefix in _CARID_FALSE_PREFIXES:
            continue
        lo, hi = int(lo_s), int(hi_s)
        if lo > hi:
            lo, hi = hi, lo
        if hi - lo > 99:
            # 跨度太大不像「一包几部」：忽略范围；它的端点若只出现在范围里，
            # 也不能当作独立车牌（否则 ABC-1~9999 会命中 ABC-1）
            rejected_endpoints.append((f"{prefix}-{lo_s}", m.span()))
            rejected_endpoints.append((f"{prefix}-{hi_s}", m.span()))
            continue
        width = max(len(lo_s), len(hi_s))
        for n in range(lo, hi + 1):
            # 单字母前缀 + 画质数字（C-264~265）是编码标签，不是车牌
            if len(prefix) == 1 and str(n) in _CARID_QUALITY_DIGITS:
                continue
            out.add(f"{prefix}-{str(n).zfill(width)}")

    # 去掉「只作为被拒绝范围端点出现」的假车牌
    for cid, span in rejected_endpoints:
        pattern = re.compile(
            r"(?<![A-Z0-9])" + re.escape(cid) + r"(?![0-9])", re.IGNORECASE
        )
        has_outside = any(
            not (span[0] <= mm.start() < span[1]) for mm in pattern.finditer(upper)
        )
        if not has_outside:
            out.discard(cid)

    return out


def _has_ambiguous_range(name: str) -> bool:
    """名字里是否存在跨度 2..100 的车牌范围（成员 > 1）。

    范围命名的下载项（``ABF-375~377``）若里面的视频文件名都不带车牌，就无法
    判断哪个视频属于哪一部 —— 调用方应拒绝按体积兜底，避免把任意一部塞进
    目标车牌。
    """
    if not name:
        return False
    for m in _RANGE_RE.finditer(name.upper()):
        prefix = m.group(1)
        if prefix in _CARID_FALSE_PREFIXES:
            continue
        lo, hi = int(m.group(2)), int(m.group(3))
        if lo > hi:
            lo, hi = hi, lo
        if 1 <= hi - lo <= 99:
            return True
    return False


def _video_matches_code(name: str, code_u: str) -> bool:
    """文件名是否属于 ``code_u`` 这部车。

    能抽出车牌片段时按**完整车牌**比较（避免 ``ABP-123`` 误命中 ``ABP-1234``）；
    抽不出、或抽出了别的车牌但本车以短后缀/无分隔符出现时，仍用
    :func:`_fallback_matches` 兜底（``IPZZ07_ABC-123.mp4`` 命中 ``IPZZ-07``）。
    """
    ids = _carids_in_name(name, expand_ranges=False)
    if ids:
        target = _norm_carid(code_u)
        if target in {_norm_carid(cid) for cid in ids}:
            return True
    return _fallback_matches(name, code_u)


def _split_videos_by_code(
    videos: List[Path],
    code_u: str,
    folder_matched: bool,
    *,
    ambiguous_range: bool = False,
) -> Tuple[List[Path], List[Path], List[str]]:
    """把候选视频分成「属于本车」和「其它车牌」。

    返回 ``(selected, others, other_codes)``：
    - ``selected``：属于本车的视频（交给 ``_move_videos`` 再选最大的那部）
    - ``others``：属于其它车牌 / 认不出车牌的剩余视频（不搬、不删）
    - ``other_codes``：``others`` **以及 selected 文件名里**能识别的其它车牌
      （排序后，用于日志/前端提示）；单文件多车牌时，提示「文件本身含多车牌」

    规则：
    1. 有本车候选 → 只搬本车的，其它车的留下（目录因此不会被删）
    2. 没有本车候选、但能认出别的车牌 → 返回空 + 其它车牌（**宁可不动，也不搬错片**）
    3. 完全认不出车牌（``video.mp4`` 等）且下载项目录名已匹配本车 → 沿用旧行为
       （按体积选最大）；但 ``ambiguous_range=True``（范围命名、成员>1）时
       **不兜底**，否则任意一部会被塞进目标车牌
    """
    target = _norm_carid(code_u)
    matching: List[Path] = []
    others: List[Path] = []
    for v in videos:
        (matching if _video_matches_code(v.name, code_u) else others).append(v)

    other_raw = {
        cid
        for v in others
        for cid in _carids_in_name(v.name, expand_ranges=False)
        if _norm_carid(cid) != target
    }
    # 同一部车可能同时被识别成 ABC-123 / ABC123，按规范化去重后只展示一个
    other_by_norm: Dict[str, str] = {}
    for cid in sorted(other_raw):
        other_by_norm.setdefault(_norm_carid(cid), cid)
    other_codes = sorted(other_by_norm.values())
    if matching:
        return matching, others, other_codes
    if other_codes:
        return [], others, other_codes
    # 文件名里认不出车牌：只有「下载项目录名已经匹配本车」时才沿用旧行为；
    # 范围命名的下载项（ABF-375~377）里无车牌视频无法判断归属，不兜底。
    if folder_matched and not ambiguous_range:
        return list(videos), others, []
    return [], others, []


def _multi_code_warning(
    code_norm: str,
    other_codes: List[str],
    *,
    other_videos: List[Path],
    moved: bool = True,
) -> Optional[str]:
    """下载文件夹里还有其它车牌的文件时的 warning（单个文件只属于一个车牌）。"""
    if not other_codes:
        return None
    codes = ", ".join(other_codes)
    if not moved:
        return (
            f"下载项里还包含其它车牌：{codes}；本次未搬走 {code_norm} 的视频"
            f"（目标已存在或搬移失败），其它文件保留在下载目录"
        )
    if other_videos:
        return (
            f"下载项里还包含其它车牌：{codes}；只搬走 {code_norm} 的视频，"
            f"其余文件保留在下载目录"
        )
    return (
        f"下载项里发现其它车牌：{codes}；它们不在本次可搬移的候选里，"
        f"未搬任何其它文件"
    )


def _pick_download_for_code(
    nas_root: Path,
    code_u: str,
    *,
    errors: Optional[List[str]] = None,
    accept_partials: bool = False,
    partial_deadline: Optional[float] = None,
) -> Tuple[
    Optional[Path],
    List[Path],
    List[Path],
    List[str],
    List[Dict[str, str]],
    List[Dict[str, Any]],
]:
    """选出「本车可用正片」所在的下载项，并返回分组结果。

    逐个尝试 ``find_nas_download_candidates`` 的候选：第一个能分出本车视频的
    就用它（避免只挑体积最大的候选、结果它只有广告/别的车牌）。全部候选都
    没有本车可用视频时，返回第一个候选的诊断（``selected`` 为空），供调用方
    给出「只有其它车牌 / 只有广告或未下完」的具体原因。

    Returns ``(item, selected, others, other_codes, rejected, verified)``；
    ``verified`` 只包含**最终被选中**的 .part 校验记录（探索性分类产生的
    其它记录不会混进结果）。
    """
    candidates = find_nas_download_candidates(nas_root, code_u, errors=errors)
    first: Optional[
        Tuple[
            Path,
            List[Path],
            List[Path],
            List[str],
            List[Dict[str, str]],
            List[Dict[str, Any]],
        ]
    ] = None
    for cand in candidates:
        cand_verified: List[Dict[str, Any]] = []
        videos, rejected = _select_best_videos(
            cand,
            accept_partials=accept_partials,
            verified_out=cand_verified,
            partial_deadline=partial_deadline,
        )
        folder_matched = _name_matches(cand.name, code_u, expand_ranges=cand.is_dir())
        selected, others, other_codes = _split_videos_by_code(
            videos,
            code_u,
            folder_matched,
            ambiguous_range=(
                _has_ambiguous_range(cand.name) if cand.is_dir() else False
            ),
        )
        selected_names = {v.name for v in selected}
        verified = [r for r in cand_verified if r.get("name") in selected_names]
        if first is None:
            first = (cand, selected, others, other_codes, rejected, verified)
        if selected:
            return cand, selected, others, other_codes, rejected, verified
    if first is None:
        return None, [], [], [], [], []
    return first


def _entry_size(entry: Path) -> int:
    """获取文件 / 目录的"体积"（目录递归求和）。"""
    if entry.is_file():
        try:
            return entry.stat().st_size
        except OSError:
            return 0
    if entry.is_dir():
        total = 0
        try:
            for p in entry.rglob("*"):
                if p.is_file():
                    try:
                        total += p.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total
    return 0


def _collect_videos(src: Path, *, include_partials: bool = True) -> List[Path]:
    """从 ``src``（文件或目录）里收集视频文件列表（仅一层）。

    ``include_partials=True`` 时也收集 ``x.mp4.part`` / ``x.mkv.xltd`` 这类
    「视频 + 未完成后缀」的文件 —— 是否能用由 :func:`_classify_videos` 决定
    （默认拒绝，开启 ``accept_partials`` 后走内容校验）。
    """
    if src.is_file() and _is_video_candidate(src, include_partials=include_partials):
        return [src]
    if src.is_dir():
        out: List[Path] = []
        for p in src.iterdir():
            if p.is_file() and _is_video_candidate(p, include_partials=include_partials):
                out.append(p)
        return out
    return []


def _is_video_candidate(p: Path, *, include_partials: bool = True) -> bool:
    """是否是候选视频：正常视频扩展名，或（可选）带未完成后缀的视频。"""
    if p.suffix.lower() in _VIDEO_EXTS:
        return True
    return include_partials and is_partial_video_name(p.name)


def _real_video_ext(p: Path) -> str:
    """取「真实」视频扩展名：``x.mp4.part`` → ``.mp4``，普通文件原样返回。"""
    partial = split_partial_name(p.name)
    return partial[1] if partial else p.suffix.lower()


def _safe_title_for_filename(title: str) -> str:
    """把标题清洗成文件名可用的片段（Windows 不允许 <>:"/\\|?*）。"""
    return re.sub(r'[<>:"/\\|?*]', "_", title).strip()


def _target_path(code: str, title: str, ext: str, dst_dir: Path) -> Path:
    """整理后视频的目标路径 —— dry-run 与执行路径必须算出同一个结果。"""
    return dst_dir / f"{code} {_safe_title_for_filename(title)}{ext}"


def _scan_videos(d: Path) -> Tuple[List[Path], bool]:
    """递归扫描目录里的视频文件，返回 ``(视频列表, 扫描是否完整)``。

    **必须递归**：下载包常把正片放在子目录里（例如 ``XXX/part1/XXX.mp4``），
    只查第一层会漏掉它们，随后 rmtree 把子目录里的候选视频一并删掉 —— 而
    dry-run 预览承诺的是 [keep]。

    **扫描完整性必须显式追踪**：``Path.rglob`` 遇到不可读目录 / 超长路径 /
    悬空符号链接时会**静默跳过**，调用方无法分辨「目录确实空了」和「有些子
    树没读成功」。据此删目录就会把没扫到的视频一起删掉。所以这里改用
    ``os.walk(onerror=...)``，任何扫描错误都记进 ``complete=False``，调用方
    见到不完整就一律保留源目录。
    """
    found: List[Path] = []
    errors: List[OSError] = []

    def _onerror(e: OSError) -> None:
        errors.append(e)

    # os.walk 对「目录不存在」会静默返回空列表而不报错，那样就分不清「真的空了」
    # 和「路径没了」。先显式确认顶层可访问；不存在按「无视频、扫描完整」处理
    # （没有东西可删，也就不存在误删）。
    # 但 stat 抛 OSError（SMB 抖动）必须当「扫描不完整」：调用方会因此保留源目录，
    # 绝不能在读不出来的时候判成「空目录」再删掉。
    try:
        if not d.exists():
            return found, True
    except OSError as e:
        logger.warning(f"无法确认目录是否存在：{d}（{e}）—— 按扫描不完整处理")
        return found, False
    if not os.access(d, os.R_OK):
        logger.warning(f"目录不可读：{d} —— 按保守策略保留")
        return found, False

    try:
        for root, _dirs, files in os.walk(d, onerror=_onerror):
            for name in files:
                p = Path(root) / name
                # 带 .part/.xltd 后缀的「潜在正片」也算视频：内容校验失败时它们
                # 仍是未下完的片子，目录不能当成「已搬空」删掉。
                if _is_video_candidate(p):
                    found.append(p)
    except OSError as e:  # os.walk 自身抛（如 d 本身不可读）
        errors.append(e)

    if errors:
        logger.warning(
            f"扫描 {d} 时有 {len(errors)} 处错误，无法确认是否还有视频"
            f"（首个：{errors[0]}）—— 按保守策略保留源目录"
        )
        return found, False
    return found, True


def _videos_remaining(
    d: Path, exclude: Optional[Path] = None
) -> Tuple[List[Path], bool]:
    """``_scan_videos`` 的薄封装，排除 ``exclude``。

    ``exclude`` 用于 dry-run：那时被选中的视频**还没被搬走**，必须先排除它，
    否则任何目录都会被误判成「还有视频」而显示 [keep]。

    返回 ``(剩余视频列表, 扫描是否完整)``。
    """
    found, complete = _scan_videos(d)
    if exclude is not None:
        found = [p for p in found if p != exclude]
    return found, complete


# ---------------------------------------------------------------------------
# 视频质量过滤 —— 排除下载包里的广告 / 预告片
# ---------------------------------------------------------------------------
#
# 背景（真实事故）：下载站会把推广视频塞进正片同一个文件夹，例如
#   ``(PLUS18GAMES) 下载APP签到领代币游戏免费玩~.mp4``  (11.6 MB / 32 秒)
#   ``★還在看A片撸管嗎~註冊送代幣,來脫光女神主播~.mp4``      (13.0 MB)
#   ``<CODE>-NP.mp4`` / ``-TP.mp4`` / ``-GP.mp4``            (13~14 MB 预告)
# 这些都和正片（数 GB）同目录。旧逻辑对**所有**候选视频用同一个目标文件名，
# 于是文件名排序靠前的广告片会先占住 ``<CARID> <title>.mp4``，真片反而被
# 当成重复文件跳过 —— 结果库里存的是 11.6 MB 的广告。
#
# 两道闸：
#   1. 体积下限 ``MIN_VIDEO_BYTES`` —— 最可靠的信号。广告/预告 10~30 MB，
#      而本库 p1 分位是 1034 MB，100 MB 门槛不会误伤正常影片。
#   2. 广告文件名特征 —— 纵深防御，挡住少数体积偏大的推广片。
#
# 只做「拒绝入队」，不删除任何文件 —— 源目录的清理仍走原有流程。

_MIN_VIDEO_BYTES = 100 * 1024 * 1024  # 100 MB

# 「完整 .part」校验的总预算（秒）：共享盘很慢时，别让整理请求为了几个候选文件
# 卡上几分钟。超预算后剩下的候选一律按「未下完」处理，源目录保留。
_PARTIAL_VERIFY_BUDGET_SEC = 180.0

# 「未下完」判定所需的最小体积变化观察窗口。若文件在窗口内仍在增长，视为下载中。
_STABILITY_WINDOW_SEC = 2.0
_STABILITY_MAX_WAIT_SEC = 30.0

# 高置信度广告特征（命中即判为推广物料）
#
# 注意：只保留**广告专用**词组。像「女神」「主播」「直播」这类词在正常影片
# 标题里也常见（例如「女神」出现在片名里），单独命中会误杀真片，所以它们必须
# 和广告上下文词一起出现才算数 —— 见 _is_promo_name 的 strong/weak 判定。
_PROMO_NAME_STRONG_RE = re.compile(
    r"★"                                   # ★…★ 包裹的广告标题
    r"|(?:PLUS18|杏吧|偶像紀元|國漫風月錄|戀姬物語|春色三國|海贼王18|全次元18)"
    r"|下\s*载\s*APP|下\s*載\s*APP"
    r"|注\s*册|註\s*冊|兑\s*换|兌\s*換|代\s*币|代\s*幣"
    r"|扫\s*码|掃\s*碼|免\s*费\s*玩|免费体验"
    r"|不\s*迷\s*路|收\s*藏\s*不"
    r"|最\s*新\s*情\s*報|最\s*新\s*位\s*址"
    r"|色\s*情|成人\s*遊|色情遊戲"
    r"|20\s*年\s*信\s*誉",                # 「20年信誉保证」之类
    re.IGNORECASE,
)

# 弱信号：单独出现可能属于正常标题，只有和强信号/网址/端口等组合时才算广告
_PROMO_NAME_WEAK_RE = re.compile(
    r"女\s*神|主\s*播|直\s*播|平\s*台|网\s*址|網\s*址"
    r"|A\s*片|脱\s*衣|换\s*脸",
    re.IGNORECASE,
)

# 弱信号 + 下列任一「广告上下文」才判定为推广物料
_PROMO_CONTEXT_RE = re.compile(
    r"www\.|\.com|\.cc|\.xyz|http|点\s*击|点\s*擊|访\s*问|註\s*冊|注\s*册"
    r"|免费|免費|got|下載|下载|app|APP",
    re.IGNORECASE,
)

# 预告片 / 样片后缀（和正片同目录的小体积渲染）
# 必须覆盖 _VIDEO_EXTS 里的**所有**扩展名，否则像 xyz-NP.ts 这种会漏网。
_PREVIEW_SUFFIX_RE = re.compile(
    r"(?:-[GHNRT]P|-[Rr]|-sample|-preview|-trailer)"
    r"\.(?:mp4|mkv|avi|wmv|ts|m2ts|flv|iso)$",
    re.IGNORECASE,
)


def _is_promo_name(name: str) -> bool:
    """文件名是否带广告 / 推广物料特征。

    只看文件名，不看大小。用于挡住体积偏大、靠体积门槛漏网的推广片。

    分两级判定，避免误杀正常影片：
    - 强信号（广告专用词组）→ 直接判定
    - 弱信号（女神/主播/直播等也可能是正常片名）→ 需要配合广告上下文才判定
    """
    if _PROMO_NAME_STRONG_RE.search(name):
        return True
    if _PREVIEW_SUFFIX_RE.search(name):
        return True
    # 大写 .GIF 是广告动图（内容里的 .gif 通常小写且是真实动图）
    if name.endswith(".GIF"):
        return True
    # 弱信号需要广告上下文佐证，否则可能是正常标题
    if _PROMO_NAME_WEAK_RE.search(name) and _PROMO_CONTEXT_RE.search(name):
        return True
    return False


def _classify_videos(
    videos: List[Path],
    *,
    accept_partials: bool = False,
    verified_out: Optional[List[Dict[str, Any]]] = None,
    partial_deadline: Optional[float] = None,
) -> Tuple[List[Path], List[Dict[str, str]]]:
    """把候选视频分成「正片」和「被拒」两组。

    返回 ``(real, rejected)``：
    - ``real``：通过体积门槛、不带广告特征、且**确认已下完**的视频，
      **按体积从大到小排序**（排序是关键 —— 后续取第一个作正片，
      从此与目录枚举顺序无关）
    - ``rejected``：``[{"name": ..., "reason": ...}, ...]`` 用于日志/前端提示

    体积在分类时**捕获一次**并随记录一起保存，排序用捕获值 —— 避免排序阶段
    再 stat() 时文件被并发删除而抛 OSError（曾经导致整次整理失败）。

    未下完检测有三道：
    1. 文件自己带 ``.part`` / ``.xltd`` 之类后缀：
       - 默认直接拒绝（``partial``）
       - ``accept_partials=True`` 时交给 :func:`library.partials.verify_partial_cached`
         做「内容是否其实已完整」校验：通过则当正片（记进 ``verified_out``），
         不通过记 ``partial_incomplete:<原因>``
    2. 同目录存在 ``.part`` / ``.!qb`` 等同名标记 → 直接拒绝
    3. 体积在短时间内仍在增长 → 拒绝（下载器有时先占最终文件名再写入）
    """
    real: List[Tuple[Path, int]] = []
    rejected: List[Dict[str, str]] = []

    for v in videos:
        name = v.name
        if _is_promo_name(name):
            rejected.append({"name": name, "reason": "promo_name"})
            continue
        try:
            # 不跟随符号链接（lstat 语义）：避免把别处的文件当成候选统计进来
            size = v.lstat().st_size
        except OSError:
            rejected.append({"name": name, "reason": "stat_failed"})
            continue
        if size < _MIN_VIDEO_BYTES:
            rejected.append({"name": name, "reason": f"too_small:{size}"})
            continue
        # 第 0 道：文件自己带未完成后缀（x.mp4.part）—— 可选的内容校验
        if is_partial_video_name(name):
            if not accept_partials:
                rejected.append({"name": name, "reason": "partial"})
                continue
            # 还在增长就别浪费时间校验了
            if _is_growing(v, size):
                rejected.append({"name": name, "reason": "still_growing"})
                continue
            # 总预算用完就停止校验（共享盘很慢时别把整理拖成几分钟）
            if partial_deadline is not None and time.monotonic() > partial_deadline:
                rejected.append({"name": name, "reason": "partial_verify_deadline"})
                continue
            verdict = verify_partial_cached(v)
            if not verdict.ok:
                rejected.append(
                    {"name": name, "reason": f"partial_incomplete:{verdict.short_reason()}"}
                )
                continue
            if verified_out is not None and not any(
                rec.get("name") == name for rec in verified_out
            ):
                verified_out.append(
                    {
                        "name": name,
                        "duration": round(verdict.duration, 1),
                        "checks": verdict.checks,
                    }
                )
            real.append((v, size))
            continue
        # 第 1 道：同名未完成后缀
        if _has_inprogress_marker(v):
            rejected.append({"name": name, "reason": "in_progress_marker"})
            continue
        # 第 2 道：体积仍在增长 → 还在写入
        if _is_growing(v, size):
            rejected.append({"name": name, "reason": "still_growing"})
            continue
        real.append((v, size))

    # 用捕获的 size 排序，不再二次 stat —— 文件中途消失也不会抛异常
    real.sort(key=lambda ps: (-ps[1], ps[0].name.lower()))
    return [p for p, _ in real], rejected


def _is_growing(path: Path, known_size: int) -> bool:
    """在短窗口内观察文件是否仍在变大（= 还在下载）。

    读不到大小变化就当作「稳定」，避免一次 OSError 把可用视频永久判死。
    """
    try:
        first = path.lstat().st_size
        time.sleep(_STABILITY_WINDOW_SEC)
        second = path.lstat().st_size
    except OSError:
        return False
    # 出现明显增长即认为仍在写入；known_size 只用于日志语境，不参与判定
    return second > first


def _is_within(path: Path, root: Path) -> bool:
    """``path`` 解析后是否仍在 ``root`` 之内（防止符号链接把外部文件搬走）。"""
    try:
        return root.resolve() in path.resolve().parents or path.resolve() == root.resolve()
    except (OSError, RuntimeError):
        return False


# 判定「还在下载中」的扩展名（partial 标记）。即使文件已经带上视频扩展名，
# 同目录若存在同名 .part / .!qb / .td 之类，说明它尚未下完，不能搬。
_INPROGRESS_SUFFIXES = (".part", ".!qb", ".td", ".xltd", ".tmp", ".crdownload", ".downloading")


def _has_inprogress_marker(video: Path) -> bool:
    """同目录下是否存在指向该文件的「未下完」标记文件。"""
    parent = video.parent
    base = video.name
    try:
        for p in parent.iterdir():
            lname = p.name.lower()
            # 同一 basename 加未完成后缀，例如 x.mp4.part / x.mp4.!qb
            if lname.startswith(base.lower()) and lname.endswith(_INPROGRESS_SUFFIXES):
                return True
            # 一些客户端只在同 stem 上加标记
            stem = video.stem.lower()
            if lname.startswith(stem) and lname.endswith(_INPROGRESS_SUFFIXES):
                return True
    except OSError:
        # 读不了目录就无法确认，保守视为「不安全」，交给上层跳过
        return True
    return False


def _select_best_videos(
    src: Path,
    *,
    accept_partials: bool = False,
    verified_out: Optional[List[Dict[str, Any]]] = None,
    partial_deadline: Optional[float] = None,
) -> Tuple[List[Path], List[Dict[str, str]]]:
    """从 NAS 下载项里选出真正该搬走的视频。

    策略：
    1. 先扫顶层，得到 ``(real, rejected)``
    2. 顶层没有合格正片时，扫**一层子目录**；所有子目录的候选**合并后再排序**，
       避免「先到先得」选出较小的一个（旧实现一遇到第一个有候选的子目录就 return）
    3. 符号链接子目录一律跳过，且候选必须 resolve 后仍在下载项内 —— 防止把
       下载项之外的文件改名搬进库
    4. 子目录读不了（OSError）只记录、不中止；单个坏目录不该让整次整理失败
    5. 全程只在内存里判断，不动文件

    ``accept_partials=True`` 时，带 ``.part``/``.xltd`` 后缀但内容已完整的文件
    也算正片（见 :mod:`javlibraryscrapy.library.partials`），校验通过的会追加
    到 ``verified_out``。

    Returns ``(real, rejected)``；``real`` 为空表示「还没有可搬的正片」。
    """
    if src.is_symlink():
        return [], [{"name": src.name, "reason": "symlink"}]

    if src.is_file():
        return _classify_videos(
            [src] if _is_video_candidate(src) else [],
            accept_partials=accept_partials,
            verified_out=verified_out,
            partial_deadline=partial_deadline,
        )

    if not src.is_dir():
        return [], []

    # 顶层候选：符号链接 / resolve 到下载项之外的文件一律拒绝（防止搬库外文件）
    safety_rejected: List[Dict[str, str]] = []
    top_videos: List[Path] = []
    for v in _collect_videos(src):
        if v.is_symlink() or not _is_within(v, src):
            safety_rejected.append({"name": v.name, "reason": "symlink_or_outside"})
        else:
            top_videos.append(v)

    top_real, top_rejected = _classify_videos(
        top_videos,
        accept_partials=accept_partials,
        verified_out=verified_out,
        partial_deadline=partial_deadline,
    )
    rejected = safety_rejected + top_rejected
    if top_real:
        return top_real, rejected

    # 顶层没有正片 → 扫一层子目录，但**收集全部**子目录的候选后再统一排序
    nested_real: List[Path] = []
    try:
        children = list(src.iterdir())
    except OSError as e:
        rejected.append({"name": f"<{src.name}>", "reason": f"listdir_failed:{e}"})
        return [], rejected

    for sub in children:
        if not sub.is_dir() or sub.is_symlink():
            # 符号链接目录直接跳过（否则可把库外文件搬走）
            if sub.is_symlink():
                rejected.append({"name": f"{sub.name}/", "reason": "symlink_dir"})
            continue
        try:
            sub_real, sub_rejected = _classify_videos(
                _collect_videos(sub),
                accept_partials=accept_partials,
                verified_out=verified_out,
                partial_deadline=partial_deadline,
            )
        except OSError as e:
            # 一个子目录读不了，记录后继续看其它子目录
            rejected.append({"name": f"{sub.name}/", "reason": f"listdir_failed:{e}"})
            continue
        rejected.extend(
            {"name": f"{sub.name}/{r['name']}", "reason": r["reason"]} for r in sub_rejected
        )
        # 候选必须仍在下载项内部，且自身不能是符号链接
        for v in sub_real:
            if v.is_symlink():
                rejected.append({"name": f"{sub.name}/{v.name}", "reason": "symlink"})
            elif _is_within(v, src):
                nested_real.append(v)
            else:
                rejected.append({"name": f"{sub.name}/{v.name}", "reason": "outside_download_item"})

    if not nested_real:
        return [], rejected

    # 合并后按体积重排，保证跨子目录也选最大
    return _classify_videos(
        nested_real,
        accept_partials=accept_partials,
        verified_out=verified_out,
        partial_deadline=partial_deadline,
    )[0], rejected


def _copy_wanted_files(src_dir: Path, dst_dir: Path) -> Dict[str, int]:
    """把 wanted 目录里的元数据文件复制到 dst_dir。

    复制：NFO（统一改成 ``<目录名>.nfo`` = 与视频同名）/ poster.{jpg,png} /
    fanart.{jpg,png} / sample_NNN.jpg
    不复制：视频文件（视频来自 NAS，不在 wanted 目录里）

    返回 ``{copied: N, skipped: M, errors: K}`` 供前端 toast 展示。
    """
    out = {"copied": 0, "skipped": 0, "errors": 0}
    dst_dir.mkdir(parents=True, exist_ok=True)

    wanted_patterns: List[str] = []
    wanted_patterns.extend(COVER_NAMES)      # poster / folder / cover
    wanted_patterns.extend(FANART_NAMES)     # fanart
    wanted_patterns.extend(["sample_*.jpg", "sample_*.png"])  # samples

    # NFO 目标名：与视频同名（= 目录名，整理时视频按 ``<CARID> <title>.<ext>`` 落地）
    nfo_dst = nfo_path_for_folder(dst_dir)
    # 只搬 find_nfo() 选中的那一个 NFO：一个目录里可能有多个 NFO（movie.nfo /
    # <CARID>.nfo / 同名），按 glob 顺序随便挑一个会把「名字用的元数据」和
    # 「落地的元数据」搞成两份不同的东西。
    nfo_src = find_nfo(src_dir)
    if nfo_src is not None:
        if nfo_dst.exists():
            out["skipped"] += 1
        else:
            try:
                shutil.copy2(nfo_src, nfo_dst)
                out["copied"] += 1
                if nfo_dst.name != nfo_src.name:
                    logger.info(f"NFO 按视频同名落地：{nfo_src.name} → {nfo_dst.name}")
            except OSError as e:
                logger.warning(f"复制 {nfo_src.name} -> {nfo_dst} 失败：{e}")
                out["errors"] += 1

    for pattern in wanted_patterns:
        for src_file in src_dir.glob(pattern):
            if not src_file.is_file():
                continue
            dst_file = dst_dir / src_file.name
            if dst_file.exists():
                # 已存在（之前整理过）→ 跳过，不覆盖
                out["skipped"] += 1
                continue
            try:
                shutil.copy2(src_file, dst_file)
                out["copied"] += 1
            except OSError as e:
                logger.warning(f"复制 {src_file.name} -> {dst_file} 失败：{e}")
                out["errors"] += 1

    # --- 后处理：保证 dest_dir 里 fanart.jpg + poster.jpg 都存在 ---
    # 历史 wanted refresh（MovieExporter 迁移 #10 之前）写的是 cover.jpg，不是
    # fanart.jpg / poster.jpg。library/refresher.refresh_library_movie 跟我们要做的
    # 一样：从 cover.jpg 派生 fanart.jpg（重命名）+ poster.jpg（split）。
    # 这里复用同一逻辑，让组织出来的目录三种封面都有，Plex/Kodi 读起来一致。
    _ensure_fanart_and_poster(dst_dir, out)
    return out


def _ensure_fanart_and_poster(dst_dir: Path, out: Dict[str, int]) -> None:
    """如果 dest_dir 里 fanart.jpg / poster.jpg 不存在，尝试从 cover.jpg 派生。

    派生策略（与 library/refresher.refresh_library_movie 保持一致）：
    - 有 cover.jpg / cover.png + 无 fanart.* → 重命名为 fanart.jpg / fanart.png
    - 有 fanart.* + 无 poster.* → split_poster_from_fanart 派生 poster

    fanart/poster 都缺 + 也没有 cover：跳过（cover 由 JavBus 抓，理论上整理时已存在）。
    """
    # 找 cover（j优先 jpg）
    cover_jpg = dst_dir / "cover.jpg"
    cover_png = dst_dir / "cover.png"
    cover = cover_jpg if cover_jpg.exists() else (cover_png if cover_png.exists() else None)

    if cover is not None:
        # 决定 fanart 后缀
        ext = cover.suffix.lower()  # .jpg 或 .png
        fanart_dst = dst_dir / f"fanart{ext}"
        if not fanart_dst.exists():
            try:
                # shutil.copy2 + unlink cover（fanart 才是标准命名）
                shutil.copy2(cover, fanart_dst)
                try:
                    cover.unlink()
                except OSError:
                    pass
                out["copied"] += 1
                logger.info(f"从 cover 派生 fanart：{fanart_dst.name}")
            except OSError as e:
                logger.warning(f"派生 fanart 失败 {cover} → {fanart_dst}: {e}")

    # 找 fanart（j优先 jpg）
    fanart_jpg = dst_dir / "fanart.jpg"
    fanart_png = dst_dir / "fanart.png"
    fanart = fanart_jpg if fanart_jpg.exists() else (fanart_png if fanart_png.exists() else None)

    # 找 poster（j优先 jpg）
    poster_jpg = dst_dir / "poster.jpg"
    poster_png = dst_dir / "poster.png"
    poster = poster_jpg if poster_jpg.exists() else (poster_png if poster_png.exists() else None)

    if fanart is not None and poster is None:
        # 用 jpg 后缀的 poster
        try:
            split_poster_from_fanart(fanart, dst_dir / "poster.jpg")
            out["copied"] += 1
            logger.info(f"从 fanart 派生 poster：{dst_dir / 'poster.jpg'}")
        except Exception as e:  # noqa: BLE001
            logger.warning(f"派生 poster 失败 {fanart}: {e}")


def _is_symlink(path: Path) -> bool:
    """``path`` 自身是否是符号链接（不跟随）。"""
    try:
        return stat.S_ISLNK(path.lstat().st_mode)
    except OSError:
        return False


def _safe_exists(path: Path) -> bool:
    """``Path.exists()`` 的安全版。

    SMB / NFS 共享上，刚落位或被搬走后立刻 ``stat`` 可能抛 ``OSError``
    （实测极空间返回 ``WinError 59 出现了意外的网络错误``）。``Path.exists()``
    内部就是 stat，会把异常直接冒泡、打断整次整理；这里统一吞掉当作「不存在」。
    """
    try:
        return path.exists()
    except OSError:
        return False


def _same_content_quick(a: Path, b: Path, *, span: int = 1024 * 1024) -> bool:
    """宽松但足够用的「同一份文件」判断：头 1MB + 尾 1MB 的 sha256 相同。

    用于 ``_move_videos`` 里「目标已存在，源还要不要删」的判断：只比大小会把
    「同大小不同内容」的另一个版本误删。读两个 1MB 比全量哈希快得多，且对
    「不同压制/不同片源」这种同大小场景足够敏感。
    """
    try:
        sa, sb = a.stat().st_size, b.stat().st_size
    except OSError:
        return False
    if sa != sb:
        return False
    span = max(1, min(span, sa))
    try:
        with a.open("rb") as fa, b.open("rb") as fb:
            if fa.read(span) != fb.read(span):
                return False
            fa.seek(-span, os.SEEK_END)
            fb.seek(-span, os.SEEK_END)
            if fa.read(span) != fb.read(span):
                return False
    except OSError:
        return False
    return True


def _copy_nofollow(src: Path, tmp: Path, expected_size: int) -> None:
    """把 ``src`` 复制到 ``tmp``，**不跟随符号链接**，并校验源在复制期间未变化。

    选片与复制之间，下载目录里的文件可能被下载器继续写入、或被替换成指向
    下载项之外的符号链接。这里用 ``O_NOFOLLOW`` 打开 fd（再用 fstat 挡一次
    symlink），复制后比对源文件大小 —— 任何变化都报错并保留源文件，绝不
    复制一个「半截」视频后把源删掉。
    """
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd: Optional[int] = os.open(str(src), flags)
    try:
        st = os.fstat(fd)
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"源文件是符号链接，拒绝复制：{src}")
        with os.fdopen(fd, "rb") as fsrc:
            fd = None  # 交给 fdopen 关闭
            with open(tmp, "wb") as fdst:
                shutil.copyfileobj(fsrc, fdst, length=1024 * 1024)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    try:
        current = src.lstat()
    except OSError as e:
        raise OSError(
            getattr(e, "errno", None) or errno.EIO, f"复制后源文件不可读：{src}"
        ) from e
    if stat.S_ISLNK(current.st_mode) or current.st_size != expected_size:
        raise OSError(
            errno.EIO,
            f"复制过程中源文件发生变化（期望 {expected_size} bytes，实际 {current.st_size}），"
            f"已保留源文件",
        )
    if tmp.stat().st_size != expected_size:
        raise OSError(
            errno.EIO,
            f"复制后大小不匹配（{tmp.stat().st_size} != {expected_size}），已保留源文件",
        )


def _install_noclobber(tmp: Path, dst: Path) -> None:
    """把 ``tmp`` 安装到 ``dst``，且**绝不覆盖**已存在的 dst。

    优先硬链接（原子；EEXIST 即表示并发写入者已落位）。文件系统不支持硬
    链接时退回「独占创建 + 复制」——仍然不会覆盖别人的文件。
    """
    try:
        os.link(tmp, dst)
        return
    except FileExistsError:
        raise
    except OSError:
        pass

    try:
        out_fd: Optional[int] = os.open(
            str(dst), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        )
    except FileExistsError:
        raise
    try:
        with os.fdopen(out_fd, "wb") as out:
            out_fd = None
            with open(tmp, "rb") as inp:
                shutil.copyfileobj(inp, out, length=1024 * 1024)
        shutil.copystat(tmp, dst)
    finally:
        if out_fd is not None:
            try:
                os.close(out_fd)
            except OSError:
                pass


def _remove_source_after_copy(src: Path, dst: Path, expected_size: int) -> None:
    """落位后删源；删之前再确认源没有被继续写入。

    若源在复制/落位期间发生变化（下载器仍在写），撤销刚落位的不完整 dst
    并报错，保留源文件等下次重试。
    """
    try:
        current = src.lstat()
    except OSError:
        return  # 源已经不在了（并发删除），无需再删
    if stat.S_ISLNK(current.st_mode) or current.st_size != expected_size:
        try:
            dst.unlink()
        except OSError:
            pass
        raise OSError(
            errno.EIO,
            f"源文件在落位期间继续变化（期望 {expected_size} bytes，实际 {current.st_size}），"
            f"已撤销目标并保留源文件",
        )
    try:
        src.unlink()
    except OSError as e:
        raise OSError(getattr(e, "errno", None) or errno.EIO, f"删除源文件失败：{e}") from e


def _move_videos(
    videos: List[Path],
    code: str,
    title: str,
    dst_dir: Path,
) -> Dict[str, Any]:
    """把视频文件移到 ``dst_dir`` 并重命名为 ``<CARID> <title>.<ext>``。

    只搬第一个（已按体积排序的最大正片）；其余候选不搬、不删源。

    移动策略（按安全优先级）：
    1. 目标已存在 → 跳过，**绝不覆盖**；只有「同大小且头尾内容一致」才顺手
       清掉源（上次「落位成功但删源失败」留下的重复副本），否则保留源并报
       ``exists_conflict``，绝不同大小就假定相同。
    2. 带 ``.part`` 后缀的源：搬之前**再校验一次**内容完整性（缓存按大小+mtime
       失效），落位后确认源在搬移期间没有被继续写入，变了就撤销目标。
    3. 同盘 → 硬链接落位（原子、EEXIST 不覆盖）后删源。
    4. 跨盘 / 不支持硬链接 → 不跟随符号链接地复制到临时文件，校验源大小
       未变，再独占安装到目标，最后确认后才删源。
    5. 复制失败 / 源在复制期间被继续写入 → 保留源、撤销目标，记录 errors。

    返回：
      {
        "moved":     [{"src": "...", "dst": "..."}, ...],   # 至多 1 条
        "skipped":   [{"src": "...", "reason": "..."}, ...],
        "errors":    [{"src": "...", "error": "..."}, ...],
      }
    """
    out: Dict[str, Any] = {"moved": [], "skipped": [], "errors": []}
    dst_dir.mkdir(parents=True, exist_ok=True)

    if not videos:
        return out
    primary, extras = videos[0], videos[1:]
    for extra in extras:
        out["skipped"].append({"src": str(extra), "reason": "not_primary"})

    ext = _real_video_ext(primary)
    safe_title = re.sub(r'[<>:"/\\|?*]', "_", title).strip()
    dst_name = f"{code} {safe_title}{ext}"
    dst = dst_dir / dst_name

    is_partial = is_partial_video_name(primary.name)

    if _safe_exists(dst):
        # 上次可能已落位但删源失败：**同大小且头尾内容一致**才清理源。
        # 只比大小是不够的：同大小的不同版本（不同压制/不同码率）会被误删。
        reason = "exists"
        try:
            if (
                _safe_exists(primary)
                and not _is_symlink(primary)
                and not _is_symlink(dst)
                and primary.stat().st_size == dst.stat().st_size
                and _same_content_quick(primary, dst)
            ):
                primary.unlink()
                reason = "exists_source_removed"
            elif _safe_exists(primary):
                reason = "exists_conflict"
        except OSError:
            pass
        out["skipped"].append({"src": str(primary), "reason": reason})
        return out

    if is_partial:
        # 校验发生在分类阶段，落位前再确认一次（缓存键含大小+mtime：
        # 文件若被下载器改过，会重新走完整校验）
        recheck = verify_partial_cached(primary)
        if not recheck.ok:
            out["errors"].append(
                {
                    "src": str(primary),
                    "error": f"搬移前复查未通过：{recheck.short_reason()}",
                }
            )
            return out

    try:
        st = primary.lstat()
        if stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"源文件是符号链接，拒绝搬移：{primary}")
        expected_size = st.st_size
        expected_mtime = st.st_mtime_ns

        try:
            # 同盘：硬链接落位（原子且绝不覆盖）
            os.link(primary, dst)
        except FileExistsError:
            out["skipped"].append({"src": str(primary), "reason": "exists"})
            return out
        except OSError:
            # 跨盘 / 文件系统不支持硬链接 → 安全复制 + 独占落位
            tmp = dst_dir / f".{dst_name}.{os.getpid()}.{uuid.uuid4().hex}.part"
            try:
                _copy_nofollow(primary, tmp, expected_size)
                _install_noclobber(tmp, dst)
            finally:
                try:
                    if _safe_exists(tmp):
                        tmp.unlink()
                except OSError:
                    pass
            _remove_source_after_copy(primary, dst, expected_size)
        else:
            # 硬链接成功：dst 与源同 inode（后续写入会同时可见）
            if _is_symlink(dst):
                try:
                    dst.unlink()
                except OSError:
                    pass
                raise OSError(errno.ELOOP, f"落位后目标是符号链接，已拒绝：{dst}")
            if is_partial:
                # 下载器可能在校验/落位期间继续写：源一旦变了，库里的副本就不是
                # 被校验过的那份 —— 撤销目标、保留源，等下次重试。
                try:
                    now = primary.stat()
                except OSError as e:
                    try:
                        dst.unlink()
                    except OSError:
                        pass
                    raise OSError(errno.EIO, f"落位后无法确认源文件状态：{e}") from e
                if now.st_size != expected_size or now.st_mtime_ns != expected_mtime:
                    try:
                        dst.unlink()
                    except OSError:
                        pass
                    raise OSError(
                        errno.EIO,
                        "校验后源文件仍在变化（下载器可能仍在写入），已撤销目标并保留源文件",
                    )
            try:
                primary.unlink()
            except OSError as e:
                raise OSError(
                    getattr(e, "errno", None) or errno.EIO, f"删除源文件失败：{e}"
                ) from e

        if not _safe_exists(dst):
            raise OSError(errno.EIO, f"移动后目标文件不存在：{dst}")
        out["moved"].append({"src": str(primary), "dst": str(dst)})
    except FileExistsError:
        out["skipped"].append({"src": str(primary), "reason": "exists"})
    except OSError as e:
        out["errors"].append({"src": str(primary), "error": str(e)})
    return out


def _cleanup_empty_dir(path: Path) -> bool:
    """如果目录真为空（或仅含隐藏文件），删掉它。返回是否成功删除。

    **绝不做递归删除**：清理阶段的目录内容可能随时变化（下载器仍在写、
    别的整理任务并发），递归删除会把「扫描之后才落地」的文件一并删掉。
    这里只做非递归判定 + 非递归删除：

      - 顶层还有任何非隐藏条目（含子目录）→ 不动它
      - 只剩隐藏杂物 → 先逐个删掉这些隐藏文件，再 rmdir
      - rmdir 遇到 ENOTEMPTY（期间有新文件落地）→ 保留，返回 False
    """
    if not _safe_exists(path) or not path.is_dir():
        return False
    try:
        entries = list(path.iterdir())
        non_hidden = [p for p in entries if not p.name.startswith(".")]
        if non_hidden:
            return False
        # 仅剩隐藏杂物：逐个删除（只删文件/空目录，仍不递归）
        for p in entries:
            try:
                if p.is_dir() and not p.is_symlink():
                    p.rmdir()  # 非空会抛 OSError → 落到 except，保留
                else:
                    p.unlink()
            except OSError:
                return False
        path.rmdir()
        return True
    except OSError as e:
        logger.warning(f"清理空目录 {path} 失败：{e}")
        return False


def ensure_nfo(
    wanted_dir: Path,
    code: str,
    javbus_url: str,
    javbus_proxy: Optional[str] = None,
) -> Tuple[bool, Optional[Dict[str, Any]]]:
    """确保 wanted 目录里有 NFO，没有就实时从 JavBus 抓一份。

    NFO 名沿用「与视频同名」规则：wanted 阶段还没有视频，所以写成
    ``<wanted 目录名>.nfo``；整理时视频按同名落地，NFO 不用再改名。

    历史 wanted refresh（MovieExporter 迁移 #10 之前）经常漏写 movie.nfo，
    导致后续 organize 时目标目录也缺 NFO（Plex/Kodi 读不到 metadata）。

    实测「先抓 NFO → 再 organize」的模式：
    - 已有 NFO（含历史 movie.nfo）→ 立即返回 (True, None) 零开销
    - 没 NFO → 跑一次 JavBus 详情页（带 timeout），只取 info dict 不下载封面/sample
    - 写回 wanted 目录 ``<目录名>.nfo``（也顺手补，让后续 refresh 不必重抓）
    - 抓失败 → 返回 (False, error_str)，让上层决定怎么处理

    返回 ``(nfo_ok, info_or_error)``：
    - ``nfo_ok=True`` + ``info_or_error=None`` → 已有 NFO，无需抓
    - ``nfo_ok=True`` + ``info_or_error=dict`` → 没 NFO 但刚补上了，dict 是 JavBus info
    - ``nfo_ok=False`` + ``info_or_error=str`` → 抓失败，错误信息
    """
    nfo_path = nfo_path_for_folder(wanted_dir)
    if find_nfo(wanted_dir) is not None:
        return True, None

    logger.info(f"[{code}] wanted 目录缺 NFO，从 JavBus 实时补一份")

    try:
        from javlibraryscrapy.scraping.javbus import JavbusSpider
    except ImportError as e:
        return False, f"导入 JavbusSpider 失败：{e}"

    # JavbusSpider.parse() 内部会顺手调 download_cover 写到 root_dir/<carid>.png（cover temp）。
    # 我们只需要 NFO，不想污染 wanted_dir → 临时把 root_dir 指向一个 tempdir，
    # 抓完后清理掉 cover temp。
    import asyncio
    import concurrent.futures
    import shutil as _shutil
    import tempfile
    from javlibraryscrapy.scraping.compat import AsyncBrowserSession

    with tempfile.TemporaryDirectory(prefix="javlibraryscrapy_ensure_nfo_") as tmp_root:
        spider = JavbusSpider(root_dir=Path(tmp_root))
        spider.proxy_enabled = javbus_proxy is not None
        spider.proxy = javbus_proxy

    async def _fetch() -> Optional[Dict[str, Any]]:
        async with AsyncBrowserSession(
            load_dom=spider.load_dom,
            network_idle=spider.network_idle,
            disable_resources=spider.disable_resources,
            proxy=spider.proxy,
            headless=spider.headless,
            timeout=spider.timeout,
        ) as session:
            page = await session.fetch(f"{javbus_url.rstrip('/')}/{code}")
            info = await spider.parse(page)
            return info if isinstance(info, dict) else None

    try:
        # 在独立线程跑 asyncio.run（uvicorn 事件循环下不能直接 asyncio.run）
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
            future = ex.submit(lambda: asyncio.run(_fetch()))
            info = future.result(timeout=60)
    except concurrent.futures.TimeoutError:
        return False, "JavBus 抓取超时（>60s）"
    except Exception as e:  # noqa: BLE001
        return False, f"JavBus 抓取失败：{e}"

    if not info or not info.get("title") or not info.get("carid"):
        return False, "JavBus 抓取结果缺标题/车牌"

    # 写 NFO 到 wanted 目录（不写其它文件 —— 调用方自己处理 cover/sample）
    try:
        wanted_dir.mkdir(parents=True, exist_ok=True)
        write_xml(nfo_path, info)
        logger.info(f"[{code}] 已补写 NFO 到 {wanted_dir}（{nfo_path.name}）")
    except OSError as e:
        return False, f"写 NFO 失败：{e}"

    return True, info


def organize_movie(
    code: str,
    mw_root: Path,
    lib_root: Path,
    nas_download_path: Path,
    *,
    on_library_change: Optional[Callable[[], None]] = None,
    dry_run: bool = False,
    javbus_url: Optional[str] = None,
    javbus_proxy: Optional[str] = None,
    accept_complete_partials: bool = False,
) -> Dict[str, Any]:
    """整理单部已下载 wanted 影片。

    参数
    ----
    code : 车牌（大小写不敏感）
    mw_root : wanted 库根目录（``MOSTWANTED_LIBRARY_ROOT``）
    lib_root : 本地影片库根目录（``LIBRARY_ROOT``）
    nas_download_path : NAS 下载目录（``ZSPACE_DOWNLOAD_PATH`` 的本地挂载路径）
    on_library_change : 整理成功后回调（通常是触发 library scanner）
    dry_run : True 时只读不写，返回每一步「将要做什么」但不实际执行
             （copy / move / rmtree / mkdir 全部跳过）；返回 dict 额外带
             ``dry_run: True`` + ``plan: [str, ...]`` 列出所有计划动作。
    accept_complete_partials : 允许把「还带 ``.part``/``.xltd`` 后缀、但内容已
             经完整」的文件当正片搬走（``ORGANIZE_ACCEPT_COMPLETE_PARTIALS``）。
             校验由 :mod:`javlibraryscrapy.library.partials` 完成：容器可解析 +
             头/中/尾抽样解码无错 + 全文件无全零块，三道全过才算完整。
             校验通过的文件会出现在返回值的 ``verified_partials`` 里。

    返回 dict（直接 jsonify）：
        {
            "ok": bool,
            "code": str,
            "skipped": "already_organized" | None,
            "wanted_folder": str | None,
            "dest_folder": str | None,
            "month": "2026-08",
            "files_copied": int,        # dry_run 时 = 预计复制数：目标已存在的不计，
                                        # 也不含执行时从 cover 派生的 fanart / poster
            "files_skipped": int,
            "files_errored": int,
            "videos_moved": int,        # dry_run 时 = 预计移动数：只搬最大的那部正片，
                                        # 所以是 0 或 1；目标文件已存在则为 0
            "videos_skipped": int,      # dry_run 时 = 预计跳过数
            "verified_partials": [{"name", "duration", "checks"}, ...],
            "nas_source": str | None,
            "nas_source_removed": bool, # dry_run 时固定 False
            "error": str | None,
            "warning": str | None,
            "dry_run": bool,
            "plan": [str, ...],         # dry_run=True 时才有
        }
    """
    plan: List[str] = []
    # 通过「内容完整性校验」的 .part 文件（accept_complete_partials=True 时）
    verified_partials: List[Dict[str, Any]] = []
    # 校验总预算：共享盘很慢时提前停止校验，避免整理请求被拖成几分钟
    partial_deadline: Optional[float] = (
        time.monotonic() + _PARTIAL_VERIFY_BUDGET_SEC
        if accept_complete_partials
        else None
    )

    def _add_plan(msg: str) -> None:
        plan.append(msg)
        logger.info(f"[DRY-RUN] {msg}")
    code_norm = (code or "").strip().upper()
    if not code_norm:
        return {
            "ok": False,
            "code": code_norm,
            "error": "空车牌",
            "verified_partials": verified_partials,
            "dry_run": dry_run,
            "verified_partials": verified_partials,
        }

    # 1) 找 wanted 目录
    wanted_dir = find_wanted_folder(Path(mw_root), code_norm)
    if wanted_dir is None:
        return {
            "ok": False,
            "code": code_norm,
            "error": f"wanted 目录里没找到 {code_norm} 文件夹",
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    # 2) 读 NFO 拿 title + release_date。
    # 如果 wanted 目录里没有 NFO（历史 wanted refresh 漏写），
    # 实时从 JavBus 抓一份补上 —— 否则目标目录会缺 NFO，Plex/Kodi/极影视读不到 metadata。
    # parse_nfo 传目录：内部按「视频同名 → 目录同名 → movie.nfo → <CARID>.nfo」查找。
    title, release_date = parse_nfo(wanted_dir)
    if not title:
        # 兜底：先尝试用目录名当 title，尝试 ensure_nfo 抓 JavBus
        dir_name = wanted_dir.name
        fallback_title = dir_name[len(code_norm) + 1:].strip() if dir_name.upper().startswith(code_norm) else dir_name
        if javbus_url:
            # 不是 dry_run 才真抓；dry_run 也照样抓（用户预览时也想看到 NFO 来源信息）
            ok, payload = ensure_nfo(
                wanted_dir, code_norm, javbus_url, javbus_proxy
            )
            if ok and isinstance(payload, dict):
                # 抓到了 → 重读 NFO
                title, release_date = parse_nfo(wanted_dir)
            elif not ok:
                # 抓失败 → 用目录名兜底，但 result 里写 warning 让前端知道
                # 后续调用方把这个 warning 透传给前端 toast
                logger.warning(f"[{code_norm}] ensure_nfo 失败：{payload}")
                title = fallback_title
        else:
            # 没配 javbus_url（NFO 缺失但又不能联网）→ 兜底
            title = fallback_title

    # 最后兜底：title 还是空（NFO 缺、JavBus 也没抓到、目录名又解析失败）
    if not title:
        return {
            "ok": False,
            "code": code_norm,
            "error": f"无法确定 {code_norm} 的标题（缺 NFO 且 JavBus 也抓不到）",
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    month = month_bucket(release_date, fallback_now=True)

    # 3) 目标目录
    safe_title = re.sub(r'[<>:"/\\|?*]', "_", title).strip()
    dest_dir = Path(lib_root) / month / f"{code_norm} {safe_title}"

    if _safe_exists(dest_dir):
        # 只有「已经有视频」才算真的已整理。若目标目录里只有元数据
        # （海报/NFO/样图）而没有视频（上一轮因为没找到合格正片留下了
        # 空壳），必须允许继续往下走到找视频的步骤，否则正片永远补不上。
        has_video = False
        try:
            for p in dest_dir.iterdir():
                if p.is_file() and p.suffix.lower() in _VIDEO_EXTS:
                    has_video = True
                    break
        except OSError:
            # 读不了目标目录 → 保守按已整理处理，不重复搬
            has_video = True

        if has_video:
            return {
                "ok": False,
                "skipped": "already_organized",
                "code": code_norm,
                "dest_folder": str(dest_dir),
                "error": f"目标目录已存在且有视频（{dest_dir.name}），跳过",
                "verified_partials": verified_partials,
                "dry_run": dry_run,
            }
        # 只有元数据的空壳目录 → 继续走，允许补齐视频
        logger.info(
            f"[{code_norm}] 目标目录存在但缺少视频（仅元数据），继续尝试补齐：{dest_dir}"
        )

    if dry_run:
        # dry_run 路径：只列计划，不实际写盘 / 不触发回调
        _add_plan(f"[mkdir] {dest_dir}")
        # 多车牌分组的结果（找不到下载项时保持空，供返回体使用）
        other_codes: List[str] = []
        other_videos: List[Path] = []
        # 预计是否搬走正片（返回体的 videos_moved）；找不到下载项 / 没有合格正片时为 False
        planned_move = False
        # 列出 wanted 元数据文件将复制哪些（用 set 去重：多个 pattern 会重复命中
        # 同一个文件，必须 dedupe 避免 plan 里出现两次）。口径与执行路径
        # _copy_wanted_files 一致：目标已存在的文件不覆盖，也不计入 files_copied。
        planned_files: set[str] = set()
        planned_copies = 0
        wanted_patterns: List[str] = []
        wanted_patterns.extend(COVER_NAMES)
        wanted_patterns.extend(FANART_NAMES)
        wanted_patterns.extend(["sample_*.jpg", "sample_*.png"])
        nfo_dst = nfo_path_for_folder(dest_dir)
        # NFO 单独列：只搬 find_nfo() 选中的那一个（与执行路径一致）
        nfo_src = find_nfo(wanted_dir)
        if nfo_src is not None:
            if _safe_exists(nfo_dst):
                _add_plan(f"[skip] {nfo_dst.name} 已存在，不覆盖")
            else:
                planned_copies += 1
                _add_plan(f"[copy] {nfo_src.name} -> {nfo_dst}")
        for pattern in wanted_patterns:
            for src_file in wanted_dir.glob(pattern):
                if not src_file.is_file() or src_file.name in planned_files:
                    continue
                planned_files.add(src_file.name)
                dst_file = dest_dir / src_file.name
                if _safe_exists(dst_file):
                    _add_plan(f"[skip] {src_file.name} 已存在，不覆盖")
                else:
                    planned_copies += 1
                    _add_plan(f"[copy] {src_file.name} -> {dst_file}")
        # NAS 下载（与执行路径共用 _pick_download_for_code：多候选逐个尝试 + 多车牌分组）
        scan_errors: List[str] = []
        (
            nas_item,
            videos,
            other_videos,
            other_codes,
            rejected,
            verified_partials,
        ) = _pick_download_for_code(
            Path(nas_download_path),
            code_norm,
            errors=scan_errors,
            accept_partials=accept_complete_partials,
            partial_deadline=partial_deadline,
        )
        if nas_item is None:
            if scan_errors:
                _add_plan(
                    f"[scan] 读取 NAS 下载目录失败：{scan_errors[0]}（稍后可重试）"
                )
            else:
                _add_plan(f"[scan] 未在 NAS 下载目录找到 {code_norm} 的下载文件")
        else:
            src_was_dir = nas_item.is_dir()
            ambiguous_range = _has_ambiguous_range(nas_item.name) if nas_item.is_dir() else False
            if src_was_dir:
                _add_plan(f"[scan] 下载项：{nas_item}")
            for r in rejected:
                _add_plan(f"[skip] {r['name']}  ({r['reason']})")
            for v in other_videos:
                ids = sorted(
                    cid
                    for cid in _carids_in_name(v.name)
                    if _norm_carid(cid) != _norm_carid(code_norm)
                )
                reason = ",".join(ids) if ids else "no_code_in_name"
                _add_plan(f"[skip] {v.name}  (other_code:{reason})")
            if not videos:
                if other_codes:
                    _add_plan(
                        f"[wait] {nas_item.name} 里没有 {code_norm} 的视频"
                        f"（发现其它车牌：{', '.join(other_codes)}），不会搬任何视频"
                    )
                elif ambiguous_range:
                    _add_plan(
                        f"[wait] {nas_item.name} 是范围命名，且视频文件名没有车牌，"
                        f"无法确定归属，不会搬任何视频"
                    )
                else:
                    _add_plan(
                        f"[wait] {nas_item.name} 里没有合格正片（全部是广告/预告/未下完），不会搬任何视频"
                    )
            else:
                # 只搬最大的那部正片 —— 与 _move_videos 的行为一致
                v = videos[0]
                ext = _real_video_ext(v)
                dst_name = f"{code_norm} {safe_title}{ext}"
                # 目标文件已存在 → 执行时 _move_videos 会跳过（绝不覆盖），预计移动数为 0。
                # 扩展名用 _real_video_ext：.part 源按真实扩展名落位，和执行路径算出
                # 同一个目标，否则「目标是否已存在」会判错。
                planned_move = not _safe_exists(
                    _target_path(code_norm, safe_title, ext, dest_dir)
                )
                if is_partial_video_name(v.name):
                    _add_plan(f"[verify] {v.name} 内容已完整（.part 校验通过），按正片搬")
                _add_plan(f"[move+rename] {v.name} -> {dest_dir / dst_name}")
                if other_codes and other_videos:
                    _add_plan(
                        f"[warn] 下载项里还有其它车牌：{', '.join(other_codes)}；"
                        f"实际只搬走本车视频，其余文件保留"
                    )
                for extra in videos[1:]:
                    _add_plan(f"[skip] {extra.name}  (not_primary)")
                if src_was_dir:
                    # 预览必须与实际执行一致：共用 _videos_remaining 和 _target_path。
                    # dry-run 时正片还没搬走，所以用 exclude 排除它 —— 但**只有
                    # 在正片确实会被移走时**才排除。_move_videos 有三种失败路径
                    # 会让正片留在源目录（目标已存在 -> skipped、copy 失败 ->
                    # errors、copy 成功但 unlink 失败），那时执行路径会看到正片
                    # 还在并保留目录，预览若报 [rmtree] 就是在骗用户。
                    move_expected = planned_move
                    remaining, complete = _videos_remaining(
                        nas_item, exclude=v if move_expected else None
                    )
                    if not complete:
                        _add_plan(
                            f"[keep] {nas_item} —— 扫描不完整，无法确认是否还有视频，"
                            f"按保守策略保留源目录"
                        )
                    elif remaining:
                        _add_plan(
                            f"[keep] {nas_item} —— 仍有未搬走的视频文件"
                            f"（含被拒候选/备份/子目录内的候选），实际执行会保留源目录"
                        )
                    elif not move_expected:
                        _add_plan(
                            f"[keep] {nas_item} —— 目标文件已存在，正片不会被移走，"
                            f"实际执行会保留源目录"
                        )
                    else:
                        _add_plan(f"[rmtree] {nas_item}")
        return {
            "ok": True,
            "code": code_norm,
            "wanted_folder": str(wanted_dir),
            "dest_folder": str(dest_dir),
            "month": month,
            "files_copied": planned_copies,
            "files_skipped": 0,
            "files_errored": 0,
            # 预计数，不是「仅预览所以记 0」：确认框直接展示这两个数字（三.1
            # 「确认页显示…将搬正片」），回 0 等于每次都告诉用户什么都不搬。
            "videos_moved": int(planned_move),
            # 口径同执行路径的成功分支：非首选候选 + 被质量门拒掉的 + 其它车牌的
            "videos_skipped": (
                (len(videos) - 1 if videos else 0) + len(rejected) + len(other_videos)
            ),
            "nas_source": str(nas_item) if nas_item else None,
            "nas_source_removed": False,
            # 多车牌下载包：本车候选被搬走，其它车候选保留
            "other_codes": other_codes,
            "other_code_videos": [v.name for v in other_videos],
            "warning": _multi_code_warning(
                code_norm,
                other_codes,
                other_videos=other_videos,
                moved=planned_move,
            ),
            "error": None,
            "verified_partials": verified_partials,
            "dry_run": True,
            "plan": plan,
        }

    # 4) 复制 wanted 元数据文件
    files_stats = _copy_wanted_files(wanted_dir, dest_dir)
    logger.info(
        f"[{code_norm}] 元数据复制完成：{files_stats['copied']} 个新文件，"
        f"{files_stats['skipped']} 个已存在跳过"
    )

    # 5) 找 NAS 上的下载项（按候选逐个尝试，选第一个有可用本车视频的）
    scan_errors: List[str] = []
    (
        nas_item,
        videos,
        other_videos,
        other_codes,
        rejected,
        verified_partials,
    ) = _pick_download_for_code(
        Path(nas_download_path),
        code_norm,
        errors=scan_errors,
        accept_partials=accept_complete_partials,
        partial_deadline=partial_deadline,
    )
    if nas_item is None:
        if scan_errors:
            # 目录读不了 ≠ 没有下载：要返回可重试的失败，别伪装成「元数据已整理」
            logger.warning(f"[{code_norm}] 读取 NAS 下载目录失败：{scan_errors[0]}")
            return {
                "ok": False,
                "code": code_norm,
                "wanted_folder": str(wanted_dir),
                "dest_folder": str(dest_dir),
                "month": month,
                "files_copied": files_stats["copied"],
                "files_skipped": files_stats["skipped"],
                "files_errored": files_stats["errors"],
                "videos_moved": 0,
                "videos_skipped": 0,
                "nas_source": None,
                "nas_source_removed": False,
                "warning": (
                    f"读取 NAS 下载目录失败（{scan_errors[0]}），未整理视频；"
                    f"源目录已保留，可稍后重试"
                ),
                "retryable": True,
                "error": None,
                "verified_partials": verified_partials,
                "dry_run": dry_run,
            }
        return {
            "ok": True,  # 元数据已复制成功（只是没找到视频）
            "code": code_norm,
            "wanted_folder": str(wanted_dir),
            "dest_folder": str(dest_dir),
            "month": month,
            "files_copied": files_stats["copied"],
            "files_skipped": files_stats["skipped"],
            "files_errored": files_stats["errors"],
            "videos_moved": 0,
            "videos_skipped": 0,
            "nas_source": None,
            "nas_source_removed": False,
            "warning": f"未在 NAS 下载目录找到 {code_norm} 的下载文件",
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    # 6) 分组结果（本车 / 其它车牌）已由上一步给出；只搬本车视频
    src_was_dir = nas_item.is_dir()
    ambiguous_range = _has_ambiguous_range(nas_item.name) if nas_item.is_dir() else False
    if rejected:
        logger.info(
            f"[{code_norm}] 已跳过 {len(rejected)} 个非正片候选："
            + ", ".join(f"{r['name']}({r['reason']})" for r in rejected[:5])
        )
    if other_codes:
        logger.info(
            f"[{code_norm}] 下载项里发现其它车牌：{', '.join(other_codes)}；"
            f"只搬本车视频，其余 {len(other_videos)} 个候选保留在下载目录"
        )

    if not videos and other_codes:
        # 下载项里能认出别的车牌，但没有本车的视频：宁可不动，也不把别的车搬进本车库。
        logger.warning(
            f"[{code_norm}] 下载项里没有本车视频（发现其它车牌 {', '.join(other_codes)}），"
            f"未搬任何文件，保留源目录：{nas_item}"
        )
        return {
            "ok": False,
            "code": code_norm,
            "wanted_folder": str(wanted_dir),
            "dest_folder": str(dest_dir),
            "month": month,
            "files_copied": files_stats["copied"],
            "files_skipped": files_stats["skipped"],
            "files_errored": files_stats["errors"],
            "videos_moved": 0,
            "videos_skipped": len(other_videos) + len(rejected),
            "videos_errored": 0,
            "nas_source": str(nas_item),
            "nas_source_removed": False,
            "other_codes": other_codes,
            "other_code_videos": [v.name for v in other_videos],
            "rejected_videos": rejected,
            "warning": (
                f"下载项里没有 {code_norm} 的视频（发现其它车牌：{', '.join(other_codes)}），"
                f"未搬任何文件；源目录已保留，可稍后重试"
            ),
            "retryable": True,
            "error": None,
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    if not videos:
        # 目录里没有任何合格正片（只剩广告 / 预告 / 未下完）。
        # **绝不**搬广告片，也**不**删除源目录 —— 正片可能还没下完，
        # 删掉会让用户丢失下载进度。保留源，等下次整理时再选。
        #
        # 关键：这里返回 ok=False。若返回 ok=True，调用方会把这个
        # 「只有元数据、没有视频」的目录当成已整理成功并写进索引，
        # 之后重试会撞上 already_organized 而永远补不上正片。
        logger.warning(
            f"[{code_norm}] 未找到合格正片（大小门槛 {_MIN_VIDEO_BYTES} bytes），"
            f"保留源目录不移动、不删除：{nas_item}"
        )
        return {
            "ok": False,
            "code": code_norm,
            "wanted_folder": str(wanted_dir),
            "dest_folder": str(dest_dir),
            "month": month,
            "files_copied": files_stats["copied"],
            "files_skipped": files_stats["skipped"],
            "files_errored": files_stats["errors"],
            "videos_moved": 0,
            "videos_skipped": 0,
            "videos_errored": 0,
            "nas_source": str(nas_item),
            "nas_source_removed": False,
            "warning": (
                (
                    f"{code_norm} 的下载项是范围命名（{nas_item.name}）且视频文件名没有车牌，"
                    f"无法确定归属；未搬任何文件，源目录已保留，可稍后重试"
                )
                if ambiguous_range
                else (
                    f"{code_norm} 的下载项里只有广告/预告或未下完的视频，"
                    f"没有合格正片（已跳过 {len(rejected)} 个候选）；源目录已保留，可稍后重试"
                )
            ),
            "rejected_videos": rejected,
            # 让调用方能区分「没视频」和「真失败」，并允许稍后重试而不被
            # already_organized 挡住
            "retryable": True,
            "error": None,
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    move_stats = _move_videos(videos, code_norm, title, dest_dir)
    logger.info(
        f"[{code_norm}] 视频移动：{len(move_stats['moved'])} 个移动，"
        f"{len(move_stats['skipped'])} 个跳过，{len(move_stats['errors'])} 个失败"
    )

    # NFO 名对齐视频名：wanted 目录里可能还是历史 ``movie.nfo``，视频落地名也可能
    # 跟目录名不同（多车牌 / 改名场景）。统一成 ``<视频名>.nfo``，极影视才会认。
    normalize_nfo_name(dest_dir)

    if move_stats["errors"]:
        # 搬移失败绝不当成功：库里可能没有视频（源文件已保留），返回可重试失败，
        # 让前端不要把卡片标成「已整理」。
        logger.warning(
            f"[{code_norm}] 视频搬移失败：{move_stats['errors'][0]['error']}"
        )
        return {
            "ok": False,
            "code": code_norm,
            "wanted_folder": str(wanted_dir),
            "dest_folder": str(dest_dir),
            "month": month,
            "files_copied": files_stats["copied"],
            "files_skipped": files_stats["skipped"],
            "files_errored": files_stats["errors"],
            "videos_moved": len(move_stats["moved"]),
            "videos_skipped": (
                len(move_stats["skipped"]) + len(rejected) + len(other_videos)
            ),
            "videos_errored": len(move_stats["errors"]),
            "nas_source": str(nas_item),
            "nas_source_removed": False,
            "other_codes": other_codes,
            "other_code_videos": [v.name for v in other_videos],
            "rejected_videos": rejected,
            "skipped_videos": move_stats["skipped"],
            "errors": move_stats["errors"],
            "warning": (
                f"{code_norm} 视频搬移失败（{move_stats['errors'][0]['error']}），"
                f"源目录已保留，可稍后重试"
            ),
            "retryable": True,
            "error": None,
            "verified_partials": verified_partials,
            "dry_run": dry_run,
        }

    # 7) 清理源（如果是文件夹）
    #
    # **关键**：只删「确认可以删」的内容，绝不连带删掉不该消失的文件。
    # 历史 bug：整理完直接 unlink 剩余视频 + rmtree 整个目录，把被判定为
    # 广告/预告/非首选的候选、以及可能还在下载的数据一起删了 —— 用户因此
    # 丢失下载进度和备用文件。
    #
    # 现在的规则：
    #   - 只删已成功搬走的那一个文件（若它还在）
    #   - 目录里若还有**其它视频或被拒候选**，保留整目录，仅在结果里报告
    #   - 只有目录已空 / 只剩纯广告杂物时才考虑删除
    moved_srcs = {Path(m["src"]) for m in move_stats["moved"]}
    rejected_names = {r["name"] for r in rejected}

    source_removed = False
    if src_was_dir:
        # 1) 只清掉已搬走的那个源文件
        #
        # 注意：刚搬走的文件在 SMB 共享上 stat 可能抛 OSError（实测极空间返回
        # WinError 59）—— ``Path.exists()`` 内部就是 stat，会把异常直接冒泡，
        # 把整次整理在「视频已落位」之后打断（元数据/视频都在，但接口报失败、
        # 索引也不更新）。所以 exists() 本身也必须包在 try 里。
        for v in list(moved_srcs):
            try:
                if _safe_exists(v):
                    v.unlink()
            except OSError:
                pass

        # 2) 还有候选视频（备用版本 / 被拒的广告 / 未下完的正片 / 子目录里的候选）
        #    → 保留目录。此时已搬走的文件刚被 unlink，所以不必再 exclude。
        #
        #    **扫描不完整一律保留**：os.walk 若在某些子树上报错（无权限 / 超长
        #    路径 / 悬空链接），我们无法确认目录是否真的空了，此时删目录可能
        #    连带删掉没扫到的视频。
        #
        #    **移动失败也一律保留**：正片因 dst 已存在 / copy 失败 / unlink 失败
        #    而留在源目录时，它仍然是一个视频，trivially 会被 remaining 捕获；
        #    但若扫描失败则连这个都看不到，所以上面的 complete 判断是必须的。
        remaining, complete = _videos_remaining(nas_item)
        if remaining or not complete:
            kept = sorted(rejected_names)[:8]
            reason = (
                "扫描不完整，无法确认是否还有视频"
                if not complete
                else "源目录仍有视频文件"
            )
            logger.info(
                f"[{code_norm}] {reason}，保留不删除：{nas_item}"
                + (f"（保留候选：{', '.join(kept)}）" if kept else "")
            )
        else:
            # 3) 确认没有视频了 → 只删「本次确实搬走」的那一个源文件，然后
            #    仅在目录已空（或只剩隐藏杂物）时删目录。
            #
            #    不使用 shutil.rmtree 兜底：rmtree 是无条件递归删除，一旦扫描
            #    与删除之间有新视频落地（下载器仍在写 / 别的整理任务并发），
            #    它会被静默删掉。改为「逐个删已知搬走的文件 + 非递归检查目录
            #    是否真空了」，真空才 rmdir。新出现的文件会让 rmdir 以
            #    ENOTEMPTY 失败，从而被保留下来。
            source_removed = _cleanup_empty_dir(nas_item)

    # 8) 触发 library scanner 更新索引（让前端的"本地已有"徽章立刻亮起）
    if on_library_change is not None:
        try:
            on_library_change()
        except Exception as e:  # noqa: BLE001
            logger.warning(f"library 索引更新回调失败：{e}")

    return {
        "ok": True,
        "code": code_norm,
        "wanted_folder": str(wanted_dir),
        "dest_folder": str(dest_dir),
        "month": month,
        "files_copied": files_stats["copied"],
        "files_skipped": files_stats["skipped"],
        "files_errored": files_stats["errors"],
        "videos_moved": len(move_stats["moved"]),
        # 跳过数 = 移动阶段跳过 + 被质量门拒掉的候选 + 其它车牌的候选，让调用方看到全貌
        "videos_skipped": len(move_stats["skipped"]) + len(rejected) + len(other_videos),
        "videos_errored": len(move_stats["errors"]),
        "verified_partials": verified_partials,
        "nas_source": str(nas_item),
        "nas_source_removed": source_removed,
        # 暴露被拒候选及原因，前端/API 可以看到「哪些文件被过滤、为什么」
        "rejected_videos": rejected,
        "skipped_videos": move_stats["skipped"],
        # 多车牌下载包：只搬本车视频，其它车的候选原样保留在下载目录
        "other_codes": other_codes,
        "other_code_videos": [v.name for v in other_videos],
        "warning": _multi_code_warning(
            code_norm,
            other_codes,
            other_videos=other_videos,
            moved=bool(move_stats["moved"]),
        ),
        "error": None,
        "dry_run": dry_run,
    }


def organize_movie_sync(*args, **kwargs) -> Dict[str, Any]:
    """同步便捷封装（路由层用 to_thread 包调用，避免阻塞事件循环）。"""
    return organize_movie(*args, **kwargs)
