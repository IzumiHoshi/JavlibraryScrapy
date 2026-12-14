"""``javlibraryscrapy.utils.nfo`` 的单元测试。

覆盖同命名规则：
- ``nfo_path_for_folder``：有视频跟随视频名，无视频用目录名
- ``find_nfo`` 的优先级（视频同名 → 目录同名 → movie.nfo → <CARID>.nfo → 唯一 *.nfo）
- ``normalize_nfo_name``：把历史 movie.nfo 改名成同名，冲突时不覆盖
- ``library.scanner.scan_movie_folder`` 也走同一优先级

运行：
    uv run pytest tests/unit/test_nfo_utils.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.library.scanner import scan_movie_folder  # noqa: E402
from javlibraryscrapy.utils.nfo import (  # noqa: E402
    find_nfo,
    nfo_path_for_folder,
    nfo_path_for_video,
    normalize_nfo_name,
    pick_video,
)

NFO = "<movie><title>{}</title></movie>"


def _make_folder(root: Path, name: str = "ABF-340 标题", video: str = "ABF-340 標題.mp4") -> Path:
    folder = root / name
    folder.mkdir(parents=True)
    (folder / video).write_bytes(b"\x00" * 16)
    return folder


class TestPaths:
    def test_video_same_name(self):
        video = Path("/movies/ABF-340 标题.mkv")
        assert nfo_path_for_video(video) == Path("/movies/ABF-340 标题.nfo")

    def test_folder_with_video(self, tmp_path):
        folder = _make_folder(tmp_path)
        assert nfo_path_for_folder(folder).name == "ABF-340 標題.nfo"

    def test_folder_without_video(self, tmp_path):
        folder = _make_folder(tmp_path, video="ignore.txt")
        (folder / "ignore.txt").rename(folder / "note.txt")
        assert nfo_path_for_folder(folder).name == "ABF-340 标题.nfo"

    def test_pick_video_chooses_largest(self, tmp_path):
        folder = tmp_path / "X-1"
        folder.mkdir()
        (folder / "small.mp4").write_bytes(b"\x00" * 8)
        (folder / "big.mp4").write_bytes(b"\x00" * 64)
        assert pick_video(folder).name == "big.mp4"

    def test_pick_video_none(self, tmp_path):
        folder = tmp_path / "X-1"
        folder.mkdir()
        assert pick_video(folder) is None


class TestFindNfo:
    def test_prefers_video_same_name(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        (folder / "ABF-340 標題.nfo").write_text(NFO.format("same"), encoding="utf-8")
        assert find_nfo(folder).name == "ABF-340 標題.nfo"

    def test_falls_back_to_movie_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        assert find_nfo(folder).name == "movie.nfo"

    def test_falls_back_to_carid_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "ABF-340.nfo").write_text(NFO.format("carid"), encoding="utf-8")
        assert find_nfo(folder, "ABF-340").name == "ABF-340.nfo"

    def test_single_unknown_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "whatever.nfo").write_text(NFO.format("x"), encoding="utf-8")
        assert find_nfo(folder).name == "whatever.nfo"

    def test_no_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        assert find_nfo(folder) is None


class TestNormalize:
    def test_renames_legacy_movie_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        result = normalize_nfo_name(folder)
        assert result == folder / "ABF-340 標題.nfo"
        assert result.is_file()
        assert not (folder / "movie.nfo").exists()

    def test_noop_when_already_same_name(self, tmp_path):
        folder = _make_folder(tmp_path)
        target = folder / "ABF-340 標題.nfo"
        target.write_text(NFO.format("same"), encoding="utf-8")
        assert normalize_nfo_name(folder) == target
        assert target.is_file()

    def test_does_not_overwrite_existing_target(self, tmp_path):
        folder = _make_folder(tmp_path)
        target = folder / "ABF-340 標題.nfo"
        target.write_text(NFO.format("new"), encoding="utf-8")
        (folder / "movie.nfo").write_text(NFO.format("old"), encoding="utf-8")
        normalize_nfo_name(folder)
        # 目标保留原内容，旧文件不删（交人工判断）
        assert "new" in target.read_text(encoding="utf-8")
        assert (folder / "movie.nfo").is_file()

    def test_no_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        assert normalize_nfo_name(folder) is None


class TestScannerIntegration:
    def test_scanner_reads_same_name_nfo(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "ABF-340 標題.nfo").write_text(
            NFO.format("同名校驗"), encoding="utf-8"
        )
        entry = scan_movie_folder(folder)
        assert entry is not None
        assert entry.has_nfo is True
        assert entry.title == "同名校驗"

    def test_scanner_falls_back_to_legacy(self, tmp_path):
        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("历史"), encoding="utf-8")
        entry = scan_movie_folder(folder)
        assert entry is not None
        assert entry.has_nfo is True
        assert entry.title == "历史"


class TestNormalizeCli:
    """``cli.normalize_nfo`` 的改名 / dry-run / 清理重复 NFO。"""

    def test_dry_run_does_not_touch_files(self, tmp_path):
        from javlibraryscrapy.cli.normalize_nfo import Stats, normalize_folder

        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        stats = Stats()
        lines = normalize_folder(folder, apply=False, stats=stats)
        assert stats.renamed == 1
        assert stats.pruned == 0
        assert lines and "[计划]" in lines[0]
        assert (folder / "movie.nfo").is_file()  # 没动

    def test_apply_renames(self, tmp_path):
        from javlibraryscrapy.cli.normalize_nfo import Stats, normalize_folder

        folder = _make_folder(tmp_path)
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        stats = Stats()
        normalize_folder(folder, apply=True, stats=stats)
        assert stats.renamed == 1
        assert (folder / "ABF-340 標題.nfo").is_file()
        assert not (folder / "movie.nfo").exists()

    def test_prune_legacy_removes_duplicates(self, tmp_path):
        from javlibraryscrapy.cli.normalize_nfo import Stats, normalize_folder

        folder = _make_folder(tmp_path)
        target = folder / "ABF-340 標題.nfo"
        target.write_text(NFO.format("same"), encoding="utf-8")
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")
        (folder / "ABF-340.nfo").write_text(NFO.format("carid"), encoding="utf-8")

        stats = Stats()
        normalize_folder(folder, apply=True, stats=stats, prune_legacy=True)
        assert stats.already_ok == 1
        assert stats.pruned == 2
        assert target.is_file()
        assert not (folder / "movie.nfo").exists()
        assert not (folder / "ABF-340.nfo").exists()

    def test_prune_legacy_keeps_files_without_flag(self, tmp_path):
        from javlibraryscrapy.cli.normalize_nfo import Stats, normalize_folder

        folder = _make_folder(tmp_path)
        (folder / "ABF-340 標題.nfo").write_text(NFO.format("same"), encoding="utf-8")
        (folder / "movie.nfo").write_text(NFO.format("legacy"), encoding="utf-8")

        stats = Stats()
        normalize_folder(folder, apply=True, stats=stats)
        assert stats.pruned == 0
        assert (folder / "movie.nfo").is_file()
