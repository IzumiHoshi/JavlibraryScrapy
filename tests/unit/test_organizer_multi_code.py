"""整理时「一个下载文件夹里有多个不同车牌」的处理。

覆盖：
- 从文件名抽车牌（避免把 1080p / x264 这类标记当成车牌）
- 按车牌把候选分成「本车 / 其它车」
- 下载项目录名不带车牌时，按内容（第一层视频文件名）找到它
"""

from pathlib import Path

from javlibraryscrapy.library import organizer as og


def test_carids_in_name_extracts_expected_codes():
    assert og._carids_in_name("hhd800.com@SNOS-458-C.mp4") == {"SNOS-458"}
    assert og._carids_in_name("T28-001.mp4") == {"T28-001"}
    assert og._carids_in_name("20ID-020.mp4") == {"20ID-020"}
    assert og._carids_in_name("SNOS.458.1080p.mkv") == {"SNOS-458"}
    # 画质/编码标记不是车牌
    assert og._carids_in_name("ABC-123-HD-1080p.mkv") == {"ABC-123"}
    assert og._carids_in_name("video.mp4") == set()


def test_video_matches_code_uses_full_code_not_substring():
    assert og._video_matches_code("ABC-123-C.mp4", "ABC-123") is True
    # ABP-123 不能误命中 ABP-1234
    assert og._video_matches_code("ABP-1234.mp4", "ABP-123") is False


def test_split_prefers_target_code_and_reports_others(tmp_path):
    files = [
        tmp_path / "ABC-123.mp4",
        tmp_path / "XYZ-456.mkv",
        tmp_path / "ABC-123-cd2.mp4",
    ]
    selected, others, other_codes = og._split_videos_by_code(files, "ABC-123", True)

    assert {p.name for p in selected} == {"ABC-123.mp4", "ABC-123-cd2.mp4"}
    assert {p.name for p in others} == {"XYZ-456.mkv"}
    assert other_codes == ["XYZ-456"]


def test_split_refuses_when_folder_has_only_other_codes(tmp_path):
    files = [tmp_path / "XYZ-456.mp4", tmp_path / "QWE-789.mkv"]
    selected, others, other_codes = og._split_videos_by_code(files, "ABC-123", True)

    assert selected == []
    assert others == files
    assert other_codes == ["QWE-789", "XYZ-456"]


def test_split_generic_names_fallback_only_when_folder_name_matched(tmp_path):
    files = [tmp_path / "video.mp4", tmp_path / "sample2.mkv"]

    selected, _, _ = og._split_videos_by_code(files, "ABC-123", folder_matched=True)
    assert selected == files

    selected_no_match, _, _ = og._split_videos_by_code(files, "ABC-123", folder_matched=False)
    assert selected_no_match == []


def test_find_nas_download_falls_back_to_folder_contents(tmp_path):
    pack = tmp_path / "some-pack"
    pack.mkdir()
    (pack / "ABC-123.mp4").write_bytes(b"x" * 10)
    (pack / "XYZ-456.mp4").write_bytes(b"x" * 20)

    item, parent = og.find_nas_download(tmp_path, "ABC-123")

    assert item == pack
    assert parent == tmp_path


def test_find_nas_download_prefers_name_match_over_contents(tmp_path):
    named = tmp_path / "ABC-123"
    named.mkdir()
    (named / "video.mp4").write_bytes(b"x" * 5)

    pack = tmp_path / "some-pack"
    pack.mkdir()
    (pack / "ABC-123.mp4").write_bytes(b"x" * 50)

    item, _ = og.find_nas_download(tmp_path, "ABC-123")

    assert item == named


def _make_organize_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    mw_root = tmp_path / "MostWanted"
    lib_root = tmp_path / "JAV"
    nas_root = tmp_path / "UnScraper"
    for d in (mw_root, lib_root, nas_root):
        d.mkdir()

    wanted_dir = mw_root / "ABC-123 标题"
    wanted_dir.mkdir()
    (wanted_dir / "movie.nfo").write_text(
        "<movie><title>标题</title><premiered>2026-12-01</premiered></movie>",
        encoding="utf-8",
    )

    pack = nas_root / "some-pack"
    pack.mkdir()
    (pack / "ABC-123.mp4").write_bytes(b"a" * 10)
    # 体积更大的「其它车牌」视频 —— 旧逻辑会把它当正片搬走
    (pack / "XYZ-456.mp4").write_bytes(b"b" * 30)
    return mw_root, lib_root, nas_root, pack


def test_organize_movie_moves_only_matching_video(tmp_path, monkeypatch):
    mw_root, lib_root, nas_root, pack = _make_organize_fixture(tmp_path, monkeypatch)
    target_bytes = (pack / "ABC-123.mp4").read_bytes()

    result = og.organize_movie("ABC-123", mw_root, lib_root, nas_root)

    assert result["ok"] is True
    assert result["other_codes"] == ["XYZ-456"]
    assert result["videos_moved"] == 1
    assert result["nas_source_removed"] is False
    assert "XYZ-456" in (result["warning"] or "")

    dest = lib_root / "2026-12" / "ABC-123 标题"
    dest_video = dest / "ABC-123 标题.mp4"
    assert dest_video.exists()
    # 目标文件内容必须就是 ABC-123 的视频，而不是其它车的
    assert dest_video.read_bytes() == target_bytes
    # 本车视频已搬走，其它车视频原样留在下载包
    assert not (pack / "ABC-123.mp4").exists()
    assert (pack / "XYZ-456.mp4").exists()


def test_organize_movie_dry_run_matches_execution(tmp_path, monkeypatch):
    mw_root, lib_root, nas_root, pack = _make_organize_fixture(tmp_path, monkeypatch)

    result = og.organize_movie("ABC-123", mw_root, lib_root, nas_root, dry_run=True)

    assert result["dry_run"] is True
    assert result["other_codes"] == ["XYZ-456"]
    assert any("other_code:XYZ-456" in line for line in result["plan"])
    # 预览必须明确列出本车视频将被搬走并重命名
    assert any("[move+rename] ABC-123.mp4" in line for line in result["plan"])
    # 预览不能建目标目录、也不能动源文件
    assert not (lib_root / "2026-12" / "ABC-123 标题").exists()
    assert (pack / "ABC-123.mp4").exists()
    assert (pack / "XYZ-456.mp4").exists()


def test_name_matches_requires_complete_code():
    # ABC-123 不能命中 ABC-1234（前缀匹配旧实现会误选）
    assert og._name_matches("ABC-1234", "ABC-123") is False
    assert og._name_matches("hhd800.com@ABC-123-C.mp4", "ABC-123") is True
    # 下划线 / 无分隔符写法
    assert og._name_matches("ABC_123.mp4", "ABC-123") is True
    assert og._name_matches("IPZZ907.mp4", "IPZZ-907") is True
    assert og._name_matches("IPZZ9074.mp4", "IPZZ-907") is False


def test_codec_and_quality_tags_are_not_car_codes():
    assert og._carids_in_name("video-x264-1080p.mkv") == set()
    assert og._carids_in_name("movie-x265-1080p.mp4") == set()
    assert og._carids_in_name("ABC-123-HD-1080p.mkv") == {"ABC-123"}
    assert og._carids_in_name("video1080p.mp4") == set()
    # 单字母前缀 + 画质数字不是车牌；但单字母 + 正常后缀可以
    assert og._carids_in_name("C-1080p.mp4") == set()
    assert og._carids_in_name("A-1234.mp4") == {"A-1234"}


def test_compact_codes_are_recognized_but_site_prefixes_are_not():
    # normalize_carid 接受的无分隔符写法（抽取时统一成 ABC-123 形式）
    assert og._carids_in_name("SNOS458.mp4") == {"SNOS-458"}
    assert og._video_matches_code("SNOS458.mp4", "SNOS-458") is True
    # 站点名前缀（hhd800.com@...）不是车牌
    assert og._carids_in_name("hhd800.com@video.mp4") == set()
    assert og._carids_in_name("hhd800.com@XYZ-456.mp4") == {"XYZ-456"}


def test_range_names_expand_to_member_codes():
    # 一个下载项覆盖 375~377：任意一部都能匹配到它
    assert og._carids_in_name("ABF-375~377") == {"ABF-375", "ABF-376", "ABF-377"}
    assert og._carids_in_name("ABF-375～377.mp4") == {"ABF-375", "ABF-376", "ABF-377"}
    assert og._name_matches("ABF-375~377", "ABF-376") is True
    # 跨度离谱的不展开（避免把 "ABC-1-9999" 当范围）
    assert "ABC-9999" not in og._carids_in_name("ABC-1~9999")


def test_site_names_do_not_produce_fake_codes():
    # madoubt.com 239929.xyz 这类站点名不能变成 COM-239929
    assert og._carids_in_name("madoubt.com 239929.xyz ABF-376") == {"ABF-376"}
    # @SIS001@ 站点标签不能变成 SIS-001
    assert og._carids_in_name("@SIS001@HSODA-003") == {"HSODA-003"}
    # 游戏/画质标签
    assert og._carids_in_name("PLUS18GAMES.mp4") == set()


def test_single_file_with_multiple_codes_is_organizable(tmp_path, monkeypatch):
    """下载项本身是「一个文件、文件名含多个车牌」时也要能按本车整理。"""
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    f = tmp_path / "ABC-123_XYZ-456.mp4"
    f.write_bytes(b"x" * 10)

    item, selected, others, other_codes, _ = og._pick_download_for_code(
        tmp_path, "ABC-123"
    )

    assert item == f
    assert selected == [f]
    assert other_codes == ["XYZ-456"]


def test_single_range_file_matches_intermediate_code(tmp_path, monkeypatch):
    """单个文件用范围命名（ABC-123~125.mp4）时，中间车牌 124 也能匹配。"""
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    f = tmp_path / "ABC-123~125.mp4"
    f.write_bytes(b"x" * 10)

    item, selected, _, other_codes, _ = og._pick_download_for_code(tmp_path, "ABC-124")

    assert item == f
    assert selected == [f]
    assert other_codes == ["ABC-123", "ABC-125"]


def _make_single_file_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    mw_root = tmp_path / "MostWanted"
    lib_root = tmp_path / "JAV"
    nas_root = tmp_path / "UnScraper"
    for d in (mw_root, lib_root, nas_root):
        d.mkdir()

    wanted_dir = mw_root / "ABC-123 标题"
    wanted_dir.mkdir()
    (wanted_dir / "movie.nfo").write_text(
        "<movie><title>标题</title><premiered>2026-12-01</premiered></movie>",
        encoding="utf-8",
    )

    src = nas_root / "ABC-123_XYZ-456.mp4"
    payload = b"multi-code-file"
    src.write_bytes(payload)
    return mw_root, lib_root, nas_root, src, payload


def test_organize_single_file_with_multiple_codes_end_to_end(tmp_path, monkeypatch):
    """端到端：单个文件含多个车牌时，按本车整理并提示「文件已移走」的限制。"""
    mw_root, lib_root, nas_root, src, payload = _make_single_file_fixture(
        tmp_path, monkeypatch
    )

    result = og.organize_movie("ABC-123", mw_root, lib_root, nas_root)

    assert result["ok"] is True
    assert result["videos_moved"] == 1
    assert result["other_codes"] == ["XYZ-456"]
    warning = result["warning"] or ""
    assert "该下载文件本身包含多个车牌" in warning
    assert "文件已移走" in warning
    assert "其它车牌无法再从它整理" in warning

    dest = lib_root / "2026-12" / "ABC-123 标题" / "ABC-123 标题.mp4"
    assert dest.read_bytes() == payload
    assert not src.exists()


def test_organize_single_file_dry_run_reports_limitation(tmp_path, monkeypatch):
    """dry-run 也要提示「单文件多车牌、实际整理会移走文件」的限制。"""
    mw_root, lib_root, nas_root, src, _ = _make_single_file_fixture(
        tmp_path, monkeypatch
    )

    result = og.organize_movie("ABC-123", mw_root, lib_root, nas_root, dry_run=True)

    assert result["dry_run"] is True
    assert result["other_codes"] == ["XYZ-456"]
    assert "实际整理会移走该文件" in (result["warning"] or "")
    assert any("[warn]" in line and "多个车牌" in line for line in result["plan"])
    # 预览不搬文件
    assert src.exists()


def test_carid_normalization_strips_leading_zeros():
    assert og._norm_carid("AVOP-00127") == "AVOP-127"
    assert og._video_matches_code("AVOP-00127.mp4", "AVOP-127") is True


def test_pick_download_skips_unusable_larger_candidate(tmp_path, monkeypatch):
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    nas_root = tmp_path / "UnScraper"
    nas_root.mkdir()

    # 更大的候选：本车视频还在下载（.part 标记）→ 不可用
    pack_a = nas_root / "pack-a"
    pack_a.mkdir()
    (pack_a / "ABC-123.mp4").write_bytes(b"a" * 30)
    (pack_a / "ABC-123.mp4.part").write_bytes(b"p" * 1)

    # 较小的候选：可用的本车视频
    pack_b = nas_root / "pack-b"
    pack_b.mkdir()
    (pack_b / "ABC-123.mp4").write_bytes(b"b" * 10)

    item, selected, _, _, _ = og._pick_download_for_code(nas_root, "ABC-123")

    assert item == pack_b
    assert [p.name for p in selected] == ["ABC-123.mp4"]


def test_move_videos_falls_back_to_copy_on_cross_device(tmp_path, monkeypatch):
    """EXDEV（跨挂载点 link 失败）必须走安全 copy 分支，不能假成功后再删源。"""
    import errno
    import os as _os

    src = tmp_path / "src" / "ABC-123.mp4"
    src.parent.mkdir()
    src.write_bytes(b"target-bytes")
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()

    real_link = _os.link

    def link_exdev(a, b, *args, **kwargs):
        if _os.path.basename(str(a)) == "ABC-123.mp4":
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(a, b, *args, **kwargs)

    monkeypatch.setattr(og.os, "link", link_exdev)

    stats = og._move_videos([src], "ABC-123", "标题", dst_dir)

    assert stats["errors"] == []
    dst = dst_dir / "ABC-123 标题.mp4"
    assert dst.read_bytes() == b"target-bytes"
    assert not src.exists()
    assert stats["moved"][0]["dst"] == str(dst)


def test_move_videos_keeps_source_when_copy_fails(tmp_path, monkeypatch):
    """copy 失败时必须保留源文件、报错，不能删源。"""
    import errno
    import os as _os

    src = tmp_path / "src" / "ABC-123.mp4"
    src.parent.mkdir()
    src.write_bytes(b"target-bytes")
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()

    real_link = _os.link

    def link_exdev(a, b, *args, **kwargs):
        if _os.path.basename(str(a)) == "ABC-123.mp4":
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_link(a, b, *args, **kwargs)

    def boom_copy(*args, **kwargs):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(og.os, "link", link_exdev)
    monkeypatch.setattr(og, "_copy_nofollow", boom_copy)

    stats = og._move_videos([src], "ABC-123", "标题", dst_dir)

    assert stats["moved"] == []
    assert stats["errors"]
    assert src.exists()
    assert not (dst_dir / "ABC-123 标题.mp4").exists()


def test_move_videos_never_overwrites_existing_destination(tmp_path, monkeypatch):
    """目标已存在（比如用户自己的同名文件）时必须跳过，不能覆盖。"""
    src = tmp_path / "src" / "ABC-123.mp4"
    src.parent.mkdir()
    src.write_bytes(b"new-video")
    dst_dir = tmp_path / "dst"
    dst_dir.mkdir()
    dst = dst_dir / "ABC-123 标题.mp4"
    dst.write_bytes(b"user-existing-video")

    stats = og._move_videos([src], "ABC-123", "标题", dst_dir)

    assert stats["moved"] == []
    assert stats["skipped"][0]["reason"] == "exists"
    assert dst.read_bytes() == b"user-existing-video"
    assert src.exists()


def test_remove_source_after_copy_aborts_when_source_changed(tmp_path):
    """源在落位期间被继续写入时：撤销目标、保留源、报错。"""
    import pytest

    src = tmp_path / "src.mp4"
    src.write_bytes(b"x" * 10)
    dst = tmp_path / "dst.mp4"
    dst.write_bytes(b"x" * 5)

    with pytest.raises(OSError):
        og._remove_source_after_copy(src, dst, expected_size=5)

    assert src.exists()
    assert not dst.exists()

def test_range_quality_labels_are_not_codes():
    # C-264~265 是编码/画质标签，不是车牌范围
    assert og._carids_in_name("C-264~265.mp4") == set()


def test_oversized_range_endpoints_are_not_codes():
    ids = og._carids_in_name("ABC-1~9999.mp4")
    assert "ABC-1" not in ids
    assert "ABC-9999" not in ids


def test_noise_tags_do_not_match_through_fallback():
    assert og._name_matches("PLUS18GAMES.mp4", "PLUS-18") is False
    assert og._name_matches("@SIS001@", "SIS-001") is False
    # 正常出现仍然匹配
    assert og._name_matches("SIS001.mkv", "SIS-001") is True


def test_short_compact_code_in_mixed_name_matches():
    # 2 位后缀的无分隔写法 + 同行还有别的车牌，仍能命中
    assert og._video_matches_code("IPZZ07_ABC-123.mp4", "IPZZ-07") is True


def test_ambiguous_range_folder_does_not_guess_video(tmp_path, monkeypatch):
    """范围命名的目录里全是无车牌视频时，不按体积瞎猜归属。"""
    monkeypatch.setattr(og, "_MIN_VIDEO_BYTES", 1)
    monkeypatch.setattr(og, "_STABILITY_WINDOW_SEC", 0)

    pack = tmp_path / "ABC-100~102"
    pack.mkdir()
    (pack / "video1.mp4").write_bytes(b"a" * 10)
    (pack / "video2.mp4").write_bytes(b"b" * 20)
    files = sorted(pack.glob("*.mp4"))

    selected, others, other_codes = og._split_videos_by_code(
        files, "ABC-101", True, ambiguous_range=True
    )

    assert selected == []
    assert other_codes == []
    assert set(others) == set(files)


def test_multi_code_warning_for_skipped_file():
    msg = og._multi_code_warning(
        "ABC-123", ["XYZ-456"], src_was_dir=False, moved=False, other_videos=[]
    )
    assert msg is not None
    assert "本次未搬走该文件" in msg
    assert "其它车牌仍可从该文件整理" in msg
