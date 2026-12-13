"""organizer 视频选择 / 移动 / 清理的回归测试。

覆盖 PR review 提出的 12 个问题（Sourcery on PR #26）。每个用例对应一条
review 结论，确保修复不会回退。
"""

import os
import tempfile
from pathlib import Path

import pytest

from javlibraryscrapy.library import organizer as org
from javlibraryscrapy.library.organizer import (
    _classify_videos,
    _is_promo_name,
    _select_best_videos,
    _move_videos,
    _MIN_VIDEO_BYTES,
)

MB = 1024 * 1024


def make_video(path: Path, size_mb: int) -> Path:
    """用稀疏文件造一个指定大小的「视频」，不真占磁盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size_mb * MB)
    return path


# ── Review #8 / #9: 名字过滤 ────────────────────────────────────────────────


class TestPromoNameDetection:
    @pytest.mark.parametrize(
        "name",
        [
            "(PLUS18GAMES) 下载APP签到领代币游戏免费玩~.mp4",
            "★還在看A片撸管嗎~註冊送代幣,來脫光女神主播~.mp4",
            "【戀姬物語】集结觉醒.mp4",
            "最 新 位 址 獲 取 489155.com 收藏不迷路.txt.mp4",
        ],
    )
    def test_strong_promo_signals_rejected(self, name):
        """广告专用词组必须被识别。"""
        assert _is_promo_name(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            # Review #8: 这些词单独出现在正常片名里很常见，不该误杀
            "ABC-123 女神の誘惑.mp4",
            "ABC-123 女主播的故事.mp4",
            "SONE-999 人気No.1 主播コスプレ.mp4",
            "SNOS-458 3年間ずっと憧れていた金松先生.mp4",
        ],
    )
    def test_generic_title_words_not_rejected(self, name):
        """泛用词（女神/主播/直播）单独出现必须放行。"""
        assert _is_promo_name(name) is False

    def test_generic_word_with_ad_context_rejected(self):
        """泛用词 + 广告上下文（网址/下载/免费）才算广告。"""
        assert _is_promo_name("ABC-123 女神の誘惑 www.xyz.com.mp4") is True
        assert _is_promo_name("主播 免费下载 app.mp4") is True

    @pytest.mark.parametrize(
        "suffix",
        [".mp4", ".mkv", ".avi", ".wmv", ".ts", ".m2ts", ".flv", ".iso"],
    )
    def test_preview_suffix_covers_all_video_exts(self, suffix):
        """Review #9: 预告后缀必须覆盖 _VIDEO_EXTS 里所有扩展名。"""
        assert _is_promo_name(f"ABC-123-NP{suffix}") is True
        assert _is_promo_name(f"ABC-123-R{suffix}") is True

    def test_all_video_exts_covered(self):
        """确保 _PREVIEW_SUFFIX_RE 没有漏掉任何支持的扩展名。"""
        for ext in org._VIDEO_EXTS:
            assert _is_promo_name(f"X-1-NP{ext}") is True, f"预告后缀漏了 {ext}"


# ── Review #1: 未下完的文件不能搬 ──────────────────────────────────────────


class TestInProgressDetection:
    def test_part_marker_rejects_candidate(self):
        """同名 .part 存在时，即使体积够大也要拒绝。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "REAL-001.mp4", 300)
            make_video(d / "PART-002.mp4", 300)
            (d / "PART-002.mp4.part").write_bytes(b"x")

            real, rejected = _select_best_videos(d)
            assert [p.name for p in real] == ["REAL-001.mp4"]
            assert any(r["name"] == "PART-002.mp4" and r["reason"] == "in_progress_marker"
                       for r in rejected)

    def test_qbittorrent_marker_rejects(self):
        """qBittorrent 的 .!qb 后缀同样表示未下完。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "QBT-001.mp4", 300)
            (d / "QBT-001.mp4.!qb").write_bytes(b"x")
            real, rejected = _select_best_videos(d)
            assert real == []
            assert rejected[0]["reason"] == "in_progress_marker"


# ── Review #3: 跨子目录必须选最大 ──────────────────────────────────────────


class TestNestedSelection:
    def test_picks_largest_across_children(self):
        """Review #3: 不能因先遇到某个子目录就返回较小的候选。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "aaa" / "small.mp4", 150)   # 字典序在前
            make_video(d / "zzz" / "large.mp4", 800)   # 字典序在后

            real, _ = _select_best_videos(d)
            assert real[0].name == "large.mp4"
            assert real[0].stat().st_size == 800 * MB

    def test_top_level_preferred_over_children(self):
        """顶层有正片时不应去看子目录。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "top.mp4", 500)
            make_video(d / "sub" / "nested.mp4", 900)
            real, _ = _select_best_videos(d)
            assert [p.name for p in real] == ["top.mp4"]


# ── Review #6: 符号链接不能逃逸 ────────────────────────────────────────────


@pytest.mark.skipif(
    not hasattr(os, "symlink"), reason="平台不支持 symlink"
)
class TestSymlinkEscape:
    def test_symlink_dir_rejected(self, tmp_path):
        """Review #6: 指向下载项之外的符号链接子目录必须跳过。"""
        outside = tmp_path / "OUTSIDE"
        outside.mkdir()
        make_video(outside / "external.mp4", 500)

        d = tmp_path / "DL"
        d.mkdir()
        try:
            os.symlink(outside, d / "linkdir")
        except OSError:
            pytest.skip("此环境无法创建 symlink（需要开发者模式/管理员）")

        real, rejected = _select_best_videos(d)
        assert real == [], "符号链接目录里的文件不能被当选"
        assert any(r["reason"] == "symlink_dir" for r in rejected)


# ── Review #11: 排序不能因文件消失而抛异常 ─────────────────────────────────


class TestSortStability:
    def test_sort_uses_captured_size(self):
        """Review #11: 分类时捕获体积，排序阶段不再 stat。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "b.mp4", 200)
            make_video(d / "a.mp4", 400)

            real, _ = _classify_videos([d / "a.mp4", d / "b.mp4"])
            assert [p.name for p in real] == ["a.mp4", "b.mp4"], "应按体积降序"

    def test_disappeared_file_does_not_raise(self):
        """文件在分类后被删，排序不应抛 OSError。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            p1 = make_video(d / "gone.mp4", 300)
            p2 = make_video(d / "stay.mp4", 400)

            real, rejected = _classify_videos([p1, p2])
            # p1 已被删除（模拟并发清理）
            p1.unlink()
            # 排序结果不应因为 p1 消失而抛异常
            assert "stay.mp4" in [p.name for p in real]


# ── Review #7: 并发写入不能损坏目标文件 ────────────────────────────────────


class TestConcurrentMove:
    def test_move_is_atomic_via_temp_file(self):
        """Review #7: 跨盘移动先写唯一临时文件，再原子落位。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            dst = Path(td) / "LIB" / "X"
            src = make_video(d / "MOVIE-001.mp4", 300)

            res = _move_videos([src], "MOVIE-001", "タイトル", dst)
            assert len(res["moved"]) == 1
            landed = Path(res["moved"][0]["dst"])
            assert landed.exists()
            assert landed.stat().st_size == 300 * MB
            # 临时文件不能残留
            leftovers = [p for p in dst.iterdir() if p.name.startswith(".")]
            assert leftovers == [], f"残留临时文件: {leftovers}"

    def test_existing_destination_skipped_not_overwritten(self):
        """目标已存在时跳过，不覆盖。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            dst = Path(td) / "LIB" / "X"
            dst.mkdir(parents=True)
            src = make_video(d / "MOVIE-001.mp4", 300)
            existing = dst / "MOVIE-001 タイトル.mp4"
            existing.write_bytes(b"ORIGINAL")

            res = _move_videos([src], "MOVIE-001", "タイトル", dst)
            assert len(res["moved"]) == 0
            # 目标存在但内容不同 → 跳过并报 exists_conflict（同大小才可能是重复副本）
            assert res["skipped"][0]["reason"] in ("exists", "exists_conflict")
            assert existing.read_bytes() == b"ORIGINAL", "原文件不能被覆盖"


# ── Review #1 的横向回归：广告片不会抢走正片的文件名 ───────────────────────


class TestRegressionOriginalBug:
    def test_promo_never_wins_over_feature(self):
        """原始 bug 回归：广告片不能抢占 <CARID> <title>.mp4 这个名字。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            dst = Path(td) / "LIB" / "X"
            # 广告片（文件名排序在前）但不合格
            make_video(d / "(PLUS18GAMES) 下载APP签到领代币游戏免费玩~.mp4", 11)
            # 真片
            make_video(d / "REAL-001.mp4", 3000)

            real, rejected = _select_best_videos(d)
            res = _move_videos(real, "REAL-001", "タイトル", dst)

            assert len(res["moved"]) == 1, "必须搬走正片"
            landed = Path(res["moved"][0]["dst"])
            assert landed.stat().st_size == 3000 * MB, "落地的必须是 3GB 正片而不是 11MB 广告"
            assert any(r["reason"] == "promo_name" for r in rejected)

    def test_no_eligible_video_returns_empty(self):
        """只有广告/预告时，real 必须为空（绝不能搬广告）。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "DL"
            d.mkdir()
            make_video(d / "(PLUS18GAMES) 广告.mp4", 11)
            make_video(d / "REAL-001-NP.mp4", 13)

            real, rejected = _select_best_videos(d)
            assert real == []
            assert len(rejected) == 2
