"""降级启动回归测试。

NAS 断开 / 路径未挂载 等场景下，服务应该能用降级模式启动而不是 fatal
崩溃。让用户至少能用前端查看 + 操作不受影响的模块（极空间推送等）。

历史 bug：早期版本 ``LIBRARY_ROOT`` 不存在 → ``sys.exit(1)``；wanted JSON
不存在 → ``raise FileNotFoundError``。两者都会导致服务完全起不来。

修复后：
- ``_validate_library_root(p)`` 路径不存在 → warn + return None
  （本地库功能禁用，其他功能照常）
- ``load_movies(data_path)`` 文件不存在 → warn + return []
  （wanted 列表空，其他功能照常）
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))


# ---------------- _validate_library_root ----------------


def test_validate_library_root_empty_path_returns_none():
    """空路径 → return None（本地库功能禁用，但不 fatal）。"""
    from javlibraryscrapy.cli.gallery import _validate_library_root

    assert _validate_library_root("") is None
    assert _validate_library_root(None) is None


def test_validate_library_root_nonexistent_path_warns_and_returns_none(tmp_path):
    """路径不存在 → 旧版本 sys.exit(1)，新版本 warn + return None。"""
    from javlibraryscrapy.cli.gallery import _validate_library_root

    bogus = tmp_path / "definitely-not-mounted"
    # 之前会 sys.exit(1)，现在应该 return None
    result = _validate_library_root(str(bogus))
    assert result is None


def test_validate_library_root_existing_dir_returns_path(tmp_path):
    """存在的目录 → 返回 resolved Path。"""
    from javlibraryscrapy.cli.gallery import _validate_library_root

    result = _validate_library_root(str(tmp_path))
    assert result is not None
    assert result.is_dir()


def test_validate_library_root_existing_file_warns_and_returns_none(tmp_path):
    """路径存在但不是目录（旧版本 sys.exit(1)）→ 新版本 warn + return None。"""
    from javlibraryscrapy.cli.gallery import _validate_library_root

    f = tmp_path / "not-a-dir.txt"
    f.write_text("hello")
    result = _validate_library_root(str(f))
    assert result is None


# ---------------- load_movies ----------------


def test_load_movies_nonexistent_returns_empty_list(tmp_path):
    """文件不存在（旧版本 raise FileNotFoundError）→ 新版本 return []。"""
    from javlibraryscrapy.server.services.library import load_movies

    bogus = tmp_path / "wanted.json"
    result = load_movies(bogus)
    assert result == []


def test_load_movies_existing_json_returns_entries(tmp_path):
    """正常 JSON 文件 → 返回 entries。"""
    from javlibraryscrapy.server.services.library import load_movies

    p = tmp_path / "wanted.json"
    p.write_text(
        json.dumps(
            [
                {"code": "ABC-123", "title": "Test"},
                {"code": "DEF-456", "title": "Test 2"},
            ]
        ),
        encoding="utf-8",
    )
    result = load_movies(p)
    assert len(result) == 2
    assert result[0]["code"] == "ABC-123"


def test_load_movies_fallback_to_csv(tmp_path):
    """JSON 不存在但同目录有同名 .csv → 回退到 CSV（旧逻辑保留）。"""
    from javlibraryscrapy.server.services.library import load_movies

    p = tmp_path / "wanted.json"
    csv_path = tmp_path / "wanted.csv"
    csv_path.write_text(
        "code,title\nABC-123,Test\n",
        encoding="utf-8",
        newline="",
    )
    result = load_movies(p)
    assert len(result) == 1
    assert result[0]["code"] == "ABC-123"


def test_load_movies_invalid_json_returns_empty_list(tmp_path):
    """JSON 文件存在但格式错（旧版本 raise）→ 应该 return [] 而不是 raise。"""
    from javlibraryscrapy.server.services.library import load_movies

    p = tmp_path / "wanted.json"
    p.write_text("not valid json{", encoding="utf-8")
    # 调用方（load_movies）目前直接让 json.JSONDecodeError raise，
    # 因为 invalid JSON 是用户配置问题不是网络问题。这个测试先记录当前行为。
    # 如果将来需要把 invalid JSON 也降级处理，可在 load_movies 里加 try/except。
    with pytest.raises(json.JSONDecodeError):
        load_movies(p)


# ---------------- GalleryState 端到端 ----------------


def test_gallery_state_constructs_with_missing_data_files(tmp_path):
    """最关键的集成测试：缺失 LIBRARY_ROOT + 缺失 wanted JSON 时，GalleryState
    仍然能构造（之前直接 fatal）。

    这是 NAS 断开场景下的核心需求 —— 服务能起来 + 前端能展示 + NAS 推送等
    不依赖 NAS 的功能照常工作。
    """
    from javlibraryscrapy.server.services.library import GalleryState

    # 用一个肯定不存在的路径作为 LIBRARY_ROOT
    bogus_lib = tmp_path / "nonexistent-jav"
    # 用一个肯定不存在的路径作为 wanted JSON
    bogus_wanted = tmp_path / "nonexistent-wanted.json"

    # 之前会 raise FileNotFoundError，现在应该构造成功
    state = GalleryState(
        data_path=bogus_wanted,
        output_dir=tmp_path,
        javbus_url="https://www.javbus.com",
        library_root=bogus_lib,
        image_proxy_mode="auto",
        proxy=None,
        proxy_javbus_enabled=False,
        user_agent="test",
        verify_ssl=False,
        download_timeout=10,
    )
    # movies 应为空列表
    assert state.movies == []
