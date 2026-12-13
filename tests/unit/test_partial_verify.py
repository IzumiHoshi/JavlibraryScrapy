"""``library.partials`` 与 organizer「完整 .part 识别」的单元测试。

覆盖：文件名解析、零块扫描、三道闸判定、判定缓存，以及 organizer 侧
（``_collect_videos`` / ``_classify_videos`` / ``_move_videos``）的接入。
"""

from pathlib import Path

import pytest

from javlibraryscrapy.library import organizer as org
from javlibraryscrapy.library import partials
from javlibraryscrapy.library.partials import (
    PartialVerdict,
    is_partial_video_name,
    split_partial_name,
    verify_partial,
    verify_partial_cached,
    zero_blocks,
)

MB = 1024 * 1024


def make_sparse(path: Path, size_mb: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size_mb * MB)
    return path


# ── 文件名解析 ──────────────────────────────────────────────────────────────


class TestSplitPartialName:
    @pytest.mark.parametrize(
        "name,expected",
        [
            ("ABC-123.mp4.part", ("ABC-123.mp4", ".mp4")),
            ("ABC-123.mkv.part", ("ABC-123.mkv", ".mkv")),
            ("ABC-123.mp4.!qB", ("ABC-123.mp4", ".mp4")),
            ("ABC-123.mp4.xltd", ("ABC-123.mp4", ".mp4")),
            ("abc-123.MP4.PART", ("abc-123.MP4", ".mp4")),
            ("ABC-123.ts.downloading", ("ABC-123.ts", ".ts")),
        ],
    )
    def test_parses_video_partials(self, name, expected):
        assert split_partial_name(name) == expected

    @pytest.mark.parametrize(
        "name",
        [
            "ABC-123.mp4",
            "封面.jpg.part",          # 不是视频
            ".part",                  # 只有标记
            "ABC-123.part",           # 没有视频扩展名
            "",
        ],
    )
    def test_rejects_non_video(self, name):
        assert split_partial_name(name) is None
        assert is_partial_video_name(name) is False


# ── 零块扫描 ────────────────────────────────────────────────────────────────


class TestZeroBlocks:
    def test_random_data_has_no_zero_block(self, tmp_path):
        p = tmp_path / "a.mp4.part"
        p.write_bytes(bytes(range(256)) * (4 * 4096))  # 1MB 非零数据
        assert zero_blocks(p, chunks=4) == []

    def test_detects_zero_hole(self, tmp_path):
        p = tmp_path / "b.mp4.part"
        p.write_bytes(b"\x01" * MB + b"\x00" * MB + b"\x01" * MB)
        hits = zero_blocks(p, chunks=3)
        assert hits, "中间 1MB 全零应当被发现"

    def test_small_file_does_not_crash(self, tmp_path):
        p = tmp_path / "c.mp4.part"
        p.write_bytes(b"\x00" * 10)
        assert zero_blocks(p, chunks=64) != []


# ── 三道闸 ──────────────────────────────────────────────────────────────────


@pytest.fixture
def stub_probe(monkeypatch):
    """默认：容器可解析、头/中/尾都能解、没有零块。"""
    state = {"duration": 7200.0, "has_video": True, "fail_window": None, "zeros": []}

    def _probe(path, timeout=60):
        if state["duration"] is None:
            return None, "moov atom not found"
        return {
            "duration": state["duration"],
            "has_video": state["has_video"],
            "width": 1920,
            "height": 1080,
        }, ""

    def _decode(path, *, start=None, tail_seconds=15, length=3.0, duration=None, timeout=180):
        label = "tail" if start is None else "head" if float(start) < 60 else "mid"
        if state["fail_window"] == label:
            return False, "Invalid NAL unit size"
        return True, ""

    monkeypatch.setattr(partials, "probe_container", _probe)
    monkeypatch.setattr(partials, "decode_window_ok", _decode)
    monkeypatch.setattr(partials, "zero_blocks", lambda *a, **k: list(state["zeros"]))
    return state


class TestVerifyPartial:
    def test_complete_file_passes(self, tmp_path, stub_probe):
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is True
        assert v.duration == 7200.0
        assert v.checks["zero_blocks"] == 0

    def test_unparseable_container_fails(self, tmp_path, stub_probe):
        stub_probe["duration"] = None
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "容器解析失败" in v.reasons[0]

    def test_no_video_stream_fails(self, tmp_path, stub_probe):
        stub_probe["has_video"] = False
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "没有视频流" in v.reasons[0]

    def test_short_duration_fails(self, tmp_path, stub_probe):
        stub_probe["duration"] = 90.0
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "时长过短" in v.reasons[0]

    @pytest.mark.parametrize("window", ["head", "mid", "tail"])
    def test_decode_errors_fail(self, tmp_path, stub_probe, window):
        stub_probe["fail_window"] = window
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "解码失败" in v.reasons[0]

    def test_zero_blocks_fail(self, tmp_path, stub_probe):
        stub_probe["zeros"] = [600_000_000]
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "全零块" in v.reasons[0]

    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_nonfinite_duration_rejected(self, tmp_path, stub_probe, bad):
        """nan/inf 参与比较恒为 False，绝不能漏过时长门槛（还会让 int() 抛异常）。"""
        stub_probe["duration"] = bad
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "时长非法" in v.reasons[0]

    def test_zero_scan_read_error_is_failure(self, tmp_path, stub_probe, monkeypatch):
        """零块扫描读不出来 = 无法确认完整，必须判失败而不是当成没有空洞。"""
        def boom(*args, **kwargs):
            raise OSError("WinError 59")

        monkeypatch.setattr(partials, "zero_blocks", boom)
        v = verify_partial(make_sparse(tmp_path / "x.mp4.part"))
        assert v.ok is False
        assert "零块扫描读取失败" in v.reasons[0]


class TestVerifyCache:
    def test_same_file_verified_once(self, tmp_path, monkeypatch):
        calls = []

        def fake_verify(path, **kwargs):
            calls.append(path)
            return PartialVerdict(path=str(path), ok=True, duration=7000)

        partials.clear_cache()
        monkeypatch.setattr(partials, "verify_partial", fake_verify)
        p = make_sparse(tmp_path / "y.mp4.part")
        assert verify_partial_cached(p).ok is True
        assert verify_partial_cached(p).ok is True
        assert len(calls) == 1

    def test_changed_size_invalidates_cache(self, tmp_path, monkeypatch):
        calls = []

        def fake_verify(path, **kwargs):
            calls.append(path)
            return PartialVerdict(path=str(path), ok=True, duration=7000)

        partials.clear_cache()
        monkeypatch.setattr(partials, "verify_partial", fake_verify)
        p = make_sparse(tmp_path / "z.mp4.part", 1)
        verify_partial_cached(p)
        with open(p, "ab") as fh:
            fh.write(b"x")
        verify_partial_cached(p)
        assert len(calls) == 2


# ── organizer 接入 ──────────────────────────────────────────────────────────


@pytest.fixture
def small_threshold(monkeypatch):
    monkeypatch.setattr(org, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(org, "_is_growing", lambda *a, **k: False)
    return None


class TestOrganizerIntegration:
    def test_collect_videos_includes_partials(self, tmp_path, small_threshold):
        make_sparse(tmp_path / "A-1.mp4", 1)
        make_sparse(tmp_path / "A-2.mp4.part", 1)
        names = {p.name for p in org._collect_videos(tmp_path)}
        assert names == {"A-1.mp4", "A-2.mp4.part"}

    def test_real_video_ext_strips_marker(self, tmp_path):
        assert org._real_video_ext(tmp_path / "A-1.mp4.part") == ".mp4"
        assert org._real_video_ext(tmp_path / "A-1.mkv") == ".mkv"

    def test_partial_rejected_by_default(self, tmp_path, small_threshold):
        p = make_sparse(tmp_path / "A-1.mp4.part", 2)
        real, rejected = org._classify_videos([p])
        assert real == []
        assert rejected == [{"name": "A-1.mp4.part", "reason": "partial"}]

    def test_verified_partial_accepted(self, tmp_path, small_threshold, monkeypatch):
        p = make_sparse(tmp_path / "A-1.mp4.part", 2)

        monkeypatch.setattr(
            org,
            "verify_partial_cached",
            lambda path: PartialVerdict(path=str(path), ok=True, duration=7200.0, checks={"tail": True}),
        )
        verified: list = []
        real, rejected = org._classify_videos([p], accept_partials=True, verified_out=verified)
        assert [x.name for x in real] == ["A-1.mp4.part"]
        assert rejected == []
        assert verified and verified[0]["duration"] == 7200.0

    def test_incomplete_partial_rejected_with_reason(self, tmp_path, small_threshold, monkeypatch):
        p = make_sparse(tmp_path / "A-1.mp4.part", 2)
        monkeypatch.setattr(
            org,
            "verify_partial_cached",
            lambda path: PartialVerdict(path=str(path), ok=False, reasons=["尾部解码失败：x"]),
        )
        real, rejected = org._classify_videos([p], accept_partials=True)
        assert real == []
        assert rejected[0]["reason"].startswith("partial_incomplete:")

    def test_move_uses_real_extension(self, tmp_path, monkeypatch):
        src_dir = tmp_path / "dl"
        dst_dir = tmp_path / "lib"
        p = make_sparse(src_dir / "ABC-123.mp4.part", 1)
        dst_dir.mkdir()
        # _move_videos 对 .part 会在落位前再校验一次
        monkeypatch.setattr(
            org,
            "verify_partial_cached",
            lambda path: PartialVerdict(path=str(path), ok=True, duration=7200.0),
        )
        stats = org._move_videos([p], "ABC-123", "标题", dst_dir)
        assert stats["errors"] == []
        names = [x.name for x in dst_dir.iterdir()]
        assert names == ["ABC-123 标题.mp4"]
        assert not p.exists()

    def test_failed_partial_recheck_blocks_move(self, tmp_path, monkeypatch):
        """校验后文件被下载器改过：落位前复查失败 → 不搬、源保留。"""
        src_dir = tmp_path / "dl"
        dst_dir = tmp_path / "lib"
        p = make_sparse(src_dir / "ABC-123.mp4.part", 1)
        dst_dir.mkdir()
        monkeypatch.setattr(
            org,
            "verify_partial_cached",
            lambda path: PartialVerdict(path=str(path), ok=False, reasons=["发现全零块"]),
        )
        stats = org._move_videos([p], "ABC-123", "标题", dst_dir)
        assert stats["moved"] == []
        assert "复查未通过" in stats["errors"][0]["error"]
        assert p.exists()
        assert not any(dst_dir.iterdir())

    def test_same_size_different_content_keeps_source(self, tmp_path):
        """目标同名同大小但内容不同 → 保留源并报 exists_conflict。"""
        src_dir = tmp_path / "dl"
        dst_dir = tmp_path / "lib"
        dst_dir.mkdir()
        p = make_sparse(src_dir / "ABC-123.mp4", 1)
        dst = dst_dir / "ABC-123 标题.mp4"
        dst.write_bytes(b"\x01" * p.stat().st_size)
        assert org._same_content_quick(p, dst) is False
        stats = org._move_videos([p], "ABC-123", "标题", dst_dir)
        assert stats["skipped"][0]["reason"] == "exists_conflict"
        assert p.exists(), "内容不同绝不能删源"

    def test_same_content_removes_duplicate_source(self, tmp_path):
        src_dir = tmp_path / "dl"
        dst_dir = tmp_path / "lib"
        dst_dir.mkdir()
        p = make_sparse(src_dir / "ABC-123.mp4", 1)
        dst = dst_dir / "ABC-123 标题.mp4"
        dst.write_bytes(p.read_bytes())
        stats = org._move_videos([p], "ABC-123", "标题", dst_dir)
        assert stats["skipped"][0]["reason"] == "exists_source_removed"
        assert not p.exists()


# ── CLI 过滤 / 缓存过期 ─────────────────────────────────────────────────────


class TestIterPartials:
    def test_single_file_respects_code_filter(self, tmp_path):
        p = make_sparse(tmp_path / "ABC-123.mp4.part", 1)
        assert list(partials.iter_partials(p, code="ABC-123")) == [p]
        assert list(partials.iter_partials(p, code="XYZ-999")) == []

    def test_single_file_respects_min_size(self, tmp_path):
        p = make_sparse(tmp_path / "ABC-123.mp4.part", 1)
        assert list(partials.iter_partials(p, min_size=2 * MB)) == []
        assert list(partials.iter_partials(p, min_size=1)) == [p]


class TestCacheExpiry:
    def test_failed_verdict_expires(self, tmp_path, monkeypatch):
        calls = []

        def fake_verify(path, **kwargs):
            calls.append(path)
            return PartialVerdict(path=str(path), ok=False, reasons=["尾部解码失败"])

        partials.clear_cache()
        monkeypatch.setattr(partials, "verify_partial", fake_verify)
        monkeypatch.setattr(partials, "_FAILED_VERDICT_TTL", 0.0)
        p = make_sparse(tmp_path / "q.mp4.part", 1)
        verify_partial_cached(p)
        verify_partial_cached(p)
        assert len(calls) == 2, "失败结果过期后应重新校验"

    def test_success_verdict_stays_cached(self, tmp_path, monkeypatch):
        calls = []

        def fake_verify(path, **kwargs):
            calls.append(path)
            return PartialVerdict(path=str(path), ok=True, duration=7000)

        partials.clear_cache()
        monkeypatch.setattr(partials, "verify_partial", fake_verify)
        p = make_sparse(tmp_path / "r.mp4.part", 1)
        verify_partial_cached(p)
        verify_partial_cached(p)
        assert len(calls) == 1
