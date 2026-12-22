"""检视整改（docs/architecture-ux-review.md）的回归测试。

覆盖：
- LibraryIndex.find_match 只把"版本后缀"当同片，ABC-123 与 ABC-1234 不再互相命中；
  同片查找表与逐条比对的旧定义等价、查询不再扫索引、upsert 后失效
- scan_library 根目录不可读 / 遍历出错时上报 errors；GalleryState 扫描出错不替换旧索引
- WantedService.delete_one 的物理删除边界（未配根目录 / 多目录歧义 / 含视频 → 只标记）；
  默认只标记，清素材要显式要求；删除预演只读并给出目标目录与文件数
- 后台刷新与手动写入的三方合并：用户的删除标记、新增条目不会被整表覆盖；
  反方向（后台刷新改写过的条目）也不会把用户刚提交的删除冲掉
- cleanup_failed_unknown 只清理 JavBus 明确 404 的死条目
- POST /api/scrape 全部本地已存在 → outcome=no_work（无 job_id）
- 磁力任务 saving 状态 + 写盘失败后 retry_save_job 不联网补写；全部命中缓存时不启动抓取器
- wanted 数据源的唯一解析优先级
- 整理预演的数字：预演 = 执行 = 浏览器回归用的样例（确认框展示的「预计移动 N 个正片」）
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    # tests.browser.organize_sample：浏览器 mock 与后端契约检查共用的样例
    sys.path.append(str(ROOT))

from javlibraryscrapy.library import organizer as og  # noqa: E402
from javlibraryscrapy.library import scanner  # noqa: E402
from javlibraryscrapy.library.scanner import (  # noqa: E402
    LibraryIndex,
    MovieEntry,
    ScanStats,
    save_index,
    scan_library,
)
from javlibraryscrapy.server.app import create_app, resolve_wanted_data_path  # noqa: E402
from javlibraryscrapy.server.config import Settings  # noqa: E402
from javlibraryscrapy.server.services import jobs_runner  # noqa: E402
from javlibraryscrapy.server.services.jobs import ScrapeJob  # noqa: E402
from javlibraryscrapy.server.services.library import GalleryState  # noqa: E402
from javlibraryscrapy.server.services.wanted import WantedService  # noqa: E402
from javlibraryscrapy.server.services.wanted_refresh import (  # noqa: E402
    cleanup_failed_unknown,
    merge_disk_changes,
    save_wanted_json,
)
from tests.browser.organize_sample import (  # noqa: E402
    DISPLAY_ONLY_FIELDS,
    SCENE,
    organize_payloads,
)


def _entry(code: str, folder: str = "", has_video: bool = True) -> MovieEntry:
    return MovieEntry(carid=code, folder=folder or f"/lib/{code}", has_video=has_video)


# --------------------------------------------------------------------------- #
# 1. 身份匹配
# --------------------------------------------------------------------------- #
def test_find_match_separator_rules():
    idx = LibraryIndex({
        "ABC-123": _entry("ABC-123"),
        "ABC-123-C": _entry("ABC-123-C"),
        "ABC-1234": _entry("ABC-1234"),
        "IPX-688": _entry("IPX-688"),
    })
    assert idx.find_match("ABC-123").carid == "ABC-123"
    # 版本后缀 ↔ 主版本：同片
    only_sub = LibraryIndex({"ABC-123-C": _entry("ABC-123-C")})
    assert only_sub.find_match("ABC-123").carid == "ABC-123-C"
    assert idx.find_match("ABC-123-CH").carid == "ABC-123-C"
    # 纯数字前缀：不同片
    assert LibraryIndex({"ABC-1234": _entry("ABC-1234")}).find_match("ABC-123") is None
    assert LibraryIndex({"ABC-123": _entry("ABC-123")}).find_match("ABC-1234") is None
    # 只差分隔符：同片
    assert idx.find_match("IPX688").carid == "IPX-688"
    # 没有正片 → find_video_match 不算"本地已有"，find_match 仍能找到元数据
    meta_only = LibraryIndex({"ABC-123": _entry("ABC-123", has_video=False)})
    assert meta_only.find_match("ABC-123") is not None
    assert meta_only.find_video_match("ABC-123") is None
    # 精确键目录只有资料、别名目录有正片 → 仍算本地已有（「精确或明确别名且有正片」）。
    # find_video_match 不能只看最佳命中（精确键），要继续看其余同片条目。
    mixed = LibraryIndex({
        "ABC-123": _entry("ABC-123", has_video=False),
        "ABC-123-C": _entry("ABC-123-C"),
    })
    assert mixed.find_match("ABC-123").carid == "ABC-123"  # 元数据查询仍给精确命中
    assert mixed.find_video_match("ABC-123").carid == "ABC-123-C"
    # 不同片的条目有正片，不能拿来充数
    assert LibraryIndex({
        "ABC-123": _entry("ABC-123", has_video=False),
        "ABC-1234": _entry("ABC-1234"),
    }).find_video_match("ABC-123") is None
    print("✅ test_find_match_separator_rules")


def _reference_same_movie_keys(index: LibraryIndex, target: str) -> list:
    """查找表化之前的定义：逐条比对每个索引键。排序规则与现在相同（精确键最前，
    其余按车牌长度降序、同长度按加入顺序）。"""
    if not target or not target.strip():
        return []
    t = target.strip().upper()
    t_norm, t_base = scanner._norm_code(t), scanner._base_code(t)
    hits = [
        key for key in index._movies
        if scanner._norm_code(key) == t_norm
        or (t_base and scanner._base_code(key) == t_base)
    ]
    exact = t if t in index._movies else None
    rank = {key: i for i, key in enumerate(index._movies)}
    rest = sorted((k for k in hits if k != exact), key=lambda k: (-len(k), rank[k]))
    return ([exact] if exact is not None else []) + rest


def test_library_index_lookup_matches_pairwise_definition():
    """同片查找表必须和逐条比对的旧定义给出同样的命中、同样的顺序。"""
    keys = [
        "ABC-123", "ABC-123-C", "ABC-123-CH", "ABC-123_uncensored", "ABC-1234",
        "IPX-688", "IPX688", "20ID-020", "T28-543", "FC2-PPV-1234567", "ABF-375~377",
    ]
    index = LibraryIndex({
        k: _entry(k, has_video=k not in ("ABC-123", "ABC-123-C")) for k in keys
    })
    targets = keys + [
        "", "   ", "abc-123", " ABC-123-C ", "ABC-123-U", "ipx-688", "IPX 688",
        "ZZZ-999", "ABC-12", "ABC-12345", "FC2-PPV-1234567-C",
    ]
    for target in targets:
        expected = _reference_same_movie_keys(index, target)
        assert index._same_movie_keys(target) == expected, target
        assert index.find_match(target) is (index._movies[expected[0]] if expected else None), target
        with_video = next(
            (index._movies[k] for k in expected if index._movies[k].has_video), None
        )
        assert index.find_video_match(target) is with_video, target
    # 几个具体结论，免得参考实现和被测实现一起跑偏
    assert index.find_match("ABC-123-CH").carid == "ABC-123-CH"  # 精确键优先
    assert index.find_match("ABC-123-U").carid == "ABC-123_uncensored"  # 更长的别名优先
    assert index.find_video_match("ABC-123").carid == "ABC-123_uncensored"  # 精确键仅资料
    assert index.find_match("ABC-12345") is None and index.find_match("ZZZ-999") is None
    assert index.find_match("ABF-376") is None  # ABC-375~377 的范围名不展开成成员
    print("✅ test_library_index_lookup_matches_pairwise_definition")


def test_library_index_lookup_does_not_rescan_index():
    """/api/wanted 的全局状态计数对每条 wanted 查一次「本地已有」。查找表建好之后，
    命中和未命中都不能再逐条归一化索引键：之前未命中每次扫完整个索引（实测 1224
    条约 1.5 ms，1000 条 wanted 就是 1.5 秒，而且是在事件循环上同步算的）。"""
    index = LibraryIndex({f"ABC-{i:04d}": _entry(f"ABC-{i:04d}") for i in range(2000)})
    index.find_video_match("ABC-0001")  # 预热查找表
    calls = []
    real_norm = scanner._norm_code

    def counting_norm(code):
        calls.append(code)
        return real_norm(code)

    with patch.object(scanner, "_norm_code", counting_norm):
        assert index.find_video_match("ABC-0001").carid == "ABC-0001"
        assert index.find_video_match("ZZZ-9999") is None
        assert index.find_match("ABC-0002") is not None
    assert len(calls) == 3, f"每次查询只应归一化目标车牌一次，实际调用 {len(calls)} 次"
    print("✅ test_library_index_lookup_does_not_rescan_index")


def test_library_index_upsert_invalidates_lookup_tables():
    index = LibraryIndex({"ABC-123": _entry("ABC-123", has_video=False)})
    assert index.find_video_match("ABC-123-C") is None  # 建表：唯一的同片条目没有正片
    index.upsert(_entry("ABC-123-C"))  # 整理完别名版本后增量更新索引
    assert index.find_video_match("ABC-123").carid == "ABC-123-C", "upsert 后查找表必须重建"
    assert index.find_match("NEW-001") is None
    index.upsert(_entry("NEW-001"))
    assert index.find_match("NEW-001").carid == "NEW-001"
    print("✅ test_library_index_upsert_invalidates_lookup_tables")


# --------------------------------------------------------------------------- #
# 2. 扫描失败不替换旧索引
# --------------------------------------------------------------------------- #
def test_scan_library_reports_unreadable_root():
    with tempfile.TemporaryDirectory() as td:
        movies, stats = scan_library(Path(td) / "absent")
        assert movies == {}
        assert stats.errors and "扫描根目录不可读" in stats.errors[0]
        # 可读但确实为空：0 条、无错误
        movies, stats = scan_library(Path(td))
        assert movies == {} and not stats.errors
    print("✅ test_scan_library_reports_unreadable_root")


def test_run_rescan_keeps_index_when_scan_errors():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        lib_root = root / "lib"
        (lib_root / "ABC-123 film").mkdir(parents=True)
        (lib_root / "ABC-123 film" / "ABC-123.mp4").write_bytes(b"x")
        index_path = root / "library_index.json"
        movies, stats = scan_library(lib_root)
        save_index(movies, stats, index_path, lib_root)
        good = index_path.read_text(encoding="utf-8")

        settings = Settings(library_root=lib_root, library_index=index_path)
        (root / "wanted.json").write_text("[]", encoding="utf-8")
        state = GalleryState(
            data_path=root / "wanted.json",
            output_dir=root,
            image_proxy_mode="auto",
            proxy=None,
            proxy_javbus_enabled=False,
            user_agent="x",
            verify_ssl=False,
            download_timeout=1,
            javbus_url="https://www.javbus.com/",
            library_root=lib_root,
            library_index_path=index_path,
        )
        assert len(state.library_index) == 1

        # 模拟共享盘掉线：扫描返回空 + errors → 旧索引必须原样保留
        with patch(
            "javlibraryscrapy.server.services.library.scan_library",
            return_value=({}, ScanStats(errors=["扫描根目录不可读 /gone: timeout"])),
        ):
            state._run_rescan()
        assert index_path.read_text(encoding="utf-8") == good
        assert len(state.library_index) == 1
        assert state.scan_state.error and "已保留原索引" in state.scan_state.error
        assert state.scan_state.is_running is False
    print("✅ test_run_rescan_keeps_index_when_scan_errors")


# --------------------------------------------------------------------------- #
# 3. 删除边界
# --------------------------------------------------------------------------- #
def _wanted_with_one(tmp: Path) -> tuple[WantedService, Path]:
    data = tmp / "wanted.json"
    data.write_text(json.dumps([{"code": "ABF-340", "title": "T", "release_date": "",
                                 "_bucket": "unknown", "_status": "ready"}]), encoding="utf-8")
    return WantedService(data_path=data, javlibrary_proxy=None, javbus_proxy=None), data


def test_delete_one_without_root_only_marks():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        svc, data = _wanted_with_one(tmp)
        # 索引同目录下有一个像素材的文件夹：未配置根目录时绝不能碰它
        lookalike = tmp / "ABF-340 T"
        lookalike.mkdir()
        (lookalike / "poster.jpg").touch()

        # 默认只标记（§6③「默认只移出候选，清素材另确认」）：不碰磁盘，也不报「删除失败」
        result = svc.delete_one("ABF-340")
        assert result["record_marked"] is True and result["folder_deleted"] is False
        assert result["remove_assets_requested"] is False and result["assets_removed"] is False
        assert result["error"] is None, "没要求清素材时不应报错"
        assert lookalike.exists()
        saved = json.loads(data.read_text(encoding="utf-8"))
        assert saved[0]["_status"] == "deleted"
    print("✅ test_delete_one_without_root_only_marks")


def test_delete_one_refuses_ambiguous_or_video_folders():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        mw = tmp / "mw"
        # 歧义：两个候选目录
        (mw / "ABF-340 A").mkdir(parents=True)
        (mw / "ABF-340 B").mkdir()
        svc, data = _wanted_with_one(tmp)
        r = svc.delete_one("ABF-340", mw_root=mw, remove_assets=True)
        assert r["record_marked"] and not r["folder_deleted"] and "2 个目录" in r["error"]
        assert (mw / "ABF-340 A").exists() and (mw / "ABF-340 B").exists()

        # 含视频：拒绝（先把另一个候选也挪走，保证唯一匹配）
        (mw / "ABF-340 A").rename(mw / "ZZZ-000 A")
        (mw / "ABF-340 B").rename(mw / "ZZZ-001 B")
        video_dir = mw / "ABF-340 C"
        video_dir.mkdir()
        (video_dir / "ABF-340.mp4").write_bytes(b"v")
        svc, data = _wanted_with_one(tmp)
        r = svc.delete_one("ABF-340", mw_root=mw, remove_assets=True)
        assert r["record_marked"] and not r["folder_deleted"] and "含视频" in r["error"]
        assert (video_dir / "ABF-340.mp4").exists()

        # 唯一且无视频 + 显式要求清素材：才真删
        video_dir.rename(mw / "QQQ-111 C")
        clean = mw / "ABF-340 D"
        clean.mkdir()
        (clean / "poster.jpg").touch()
        svc, data = _wanted_with_one(tmp)
        r = svc.delete_one("ABF-340", mw_root=mw, remove_assets=True)
        assert r["folder_deleted"] is True and r["assets_removed"] is True and not clean.exists()
        saved = json.loads(data.read_text(encoding="utf-8"))
        assert saved[0]["_status"] == "deleted" and saved[0]["_deleted_folder"] == "ABF-340 D"

        # 同样「唯一且无视频」，但没显式要求（默认）：只标记，素材目录原样保留
        svc, data = _wanted_with_one(tmp)
        keep = mw / "ABF-340 E"
        keep.mkdir()
        (keep / "poster.jpg").touch()
        r = svc.delete_one("ABF-340", mw_root=mw)
        assert r["record_marked"] and not r["folder_deleted"] and r["error"] is None
        assert keep.exists() and (keep / "poster.jpg").exists()
    print("✅ test_delete_one_refuses_ambiguous_or_video_folders")


def test_delete_preview_is_read_only_and_reports_target():
    """删除确认框的数据来源：目标目录 + 文件数 + 能不能删；预演本身不改任何东西。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        mw = tmp / "mw"
        removable = mw / "ABF-340 D"
        (removable / "sub").mkdir(parents=True)
        (removable / "poster.jpg").touch()
        (removable / "sub" / "sample_001.jpg").touch()
        svc, data = _wanted_with_one(tmp)
        before = data.read_text(encoding="utf-8")

        p = svc.preview_delete_one("abf-340", mw_root=mw)
        assert p["code"] == "ABF-340" and p["record_exists"] is True
        assert p["already_deleted"] is False
        assert p["folder"] == str(removable) and p["file_count"] == 2, "文件数要递归数（目录不计）"
        assert p["can_remove_assets"] is True and p["reason"] is None
        assert data.read_text(encoding="utf-8") == before, "预演不能写 wanted JSON"
        assert removable.exists() and (removable / "poster.jpg").exists()

        # 不能删的几种情形：原因与提交时一致
        assert svc.preview_delete_one("ABF-340")["can_remove_assets"] is False
        assert "未配置" in svc.preview_delete_one("ABF-340")["reason"]
        (mw / "ABF-340 B").mkdir()
        p = svc.preview_delete_one("ABF-340", mw_root=mw)
        assert p["can_remove_assets"] is False and "2 个目录" in p["reason"] and p["folder"] is None
        (removable / "ABF-340.mp4").write_bytes(b"v")
        (mw / "ABF-340 B").rename(mw / "ZZZ-000 B")
        p = svc.preview_delete_one("ABF-340", mw_root=mw)
        assert p["can_remove_assets"] is False and "含视频" in p["reason"]
        assert svc.preview_delete_one("ABF-340", mw_root=mw / "missing")["reason"]
        # 没有记录 / 已经是已删除
        assert svc.preview_delete_one("ZZZ-999", mw_root=mw)["record_exists"] is False
        svc.delete_one("ABF-340")
        assert svc.preview_delete_one("ABF-340")["already_deleted"] is True
    print("✅ test_delete_preview_is_read_only_and_reports_target")


def test_delete_routes_preview_and_default_mark_only():
    """/delete-preview 与 /delete 的 HTTP 契约：默认只标记；清素材要显式 remove_assets=true。"""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        mw = tmp / "mw"
        for code in ("ABC-123", "META-001"):
            folder = mw / f"{code} film"
            folder.mkdir(parents=True)
            (folder / "poster.jpg").touch()
        app = _make_app(tmp, mostwanted_library_root=mw)

        res = _async("GET", app, "/api/wanted/abc-123/delete-preview")
        assert res.status_code == 200
        body = res.json()
        assert body["code"] == "ABC-123" and body["can_remove_assets"] is True
        assert body["folder"] == str(mw / "ABC-123 film") and body["file_count"] == 1
        assert (mw / "ABC-123 film" / "poster.jpg").exists(), "预演不能删文件"
        assert _async("GET", app, "/api/wanted/bad%20code/delete-preview").status_code == 400

        # 不带 confirm → 403（防误触）；带 confirm 但没要求清素材 → 只标记
        assert _async("POST", app, "/api/wanted/ABC-123/delete").status_code == 403
        res = _async("POST", app, "/api/wanted/ABC-123/delete?confirm=true")
        assert res.status_code == 200
        body = res.json()
        assert body["record_marked"] is True and body["assets_removed"] is False
        assert body["remove_assets_requested"] is False and body["error"] is None
        assert (mw / "ABC-123 film").exists(), "默认不删素材目录"

        # 显式 remove_assets=true → 唯一匹配且不含视频，才真删
        res = _async("POST", app, "/api/wanted/META-001/delete?confirm=true&remove_assets=true")
        body = res.json()
        assert body["record_marked"] is True and body["assets_removed"] is True
        assert not (mw / "META-001 film").exists()

        by_code = {i["code"]: i for i in _async("GET", app, "/api/wanted").json()["items"]}
        assert by_code["ABC-123"]["_status"] == "deleted" and by_code["META-001"]["_status"] == "deleted"
    print("✅ test_delete_routes_preview_and_default_mark_only")


# --------------------------------------------------------------------------- #
# 4. 三方合并
# --------------------------------------------------------------------------- #
def test_merge_disk_changes_keeps_user_deletion_and_new_entries():
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "wanted.json"
        base = [
            {"code": "AAA-001", "release_date": "", "_status": "pending"},
            {"code": "BBB-002", "release_date": "", "_status": "pending"},
        ]
        # 磁盘：用户在刷新期间删除了 AAA-001，并手动添加了 CCC-003
        disk = [
            {"code": "AAA-001", "release_date": "", "_status": "deleted", "_deleted_at": "x"},
            {"code": "BBB-002", "release_date": "", "_status": "pending"},
            {"code": "CCC-003", "release_date": "2026-01-02", "_status": "ready"},
        ]
        data.write_text(json.dumps(disk), encoding="utf-8")
        # 刷新线程手里的版本：AAA 被抓到了日期（ready），BBB 抓失败
        target = [
            {"code": "AAA-001", "release_date": "2026-01-01", "_bucket": "2026-01", "_status": "ready"},
            {"code": "BBB-002", "release_date": "", "_bucket": "unknown", "_status": "failed"},
        ]
        merged = merge_disk_changes(target, base, data)
        by = {e["code"]: e for e in target}
        assert by["AAA-001"]["_status"] == "deleted", "用户的删除标记优先于后台刷新"
        assert by["CCC-003"]["release_date"] == "2026-01-02", "刷新期间手动新增的条目要保留"
        assert by["BBB-002"]["_status"] == "failed", "磁盘未变的条目用刷新结果"
        assert merged >= 2
    print("✅ test_merge_disk_changes_keeps_user_deletion_and_new_entries")


def test_service_commit_refuses_to_overwrite_corrupt_file():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        data = tmp / "wanted.json"
        data.write_text("{not json", encoding="utf-8")
        svc = WantedService(data_path=data, javlibrary_proxy=None, javbus_proxy=None)
        result = svc.delete_one("ABF-340")
        assert result["record_marked"] is False and "拒绝" in result["error"]
        assert data.read_text(encoding="utf-8") == "{not json"
    print("✅ test_service_commit_refuses_to_overwrite_corrupt_file")


def _wanted_service(data: Path) -> WantedService:
    return WantedService(data_path=data, javlibrary_proxy=None, javbus_proxy=None)


def test_user_delete_survives_concurrent_refresh_write():
    """R02：刷新中删除 A，刷新结束及重启后 A 仍已删除。

    上面那条用例测的是「刷新线程提交」的方向；这里测反方向——后台刷新已经把
    AAA-001 的新详情落盘、但还没走到 on_complete（服务内存仍是旧快照）时，用户
    删除 AAA-001。合并若对用户操作也「磁盘优先」，删除标记会被刷新版本冲掉，
    而接口照样回报 record_marked=True。
    """
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "wanted.json"
        disk0 = [
            {"code": "AAA-001", "title": "old", "magnet": "", "release_date": "2026-01-01",
             "_status": "ready"},
            {"code": "BBB-002", "title": "b", "release_date": "2026-02-02", "_status": "ready"},
        ]
        data.write_text(json.dumps(disk0), encoding="utf-8")
        svc = _wanted_service(data)

        # 后台刷新线程：基线是它开工时读到的原始磁盘内容；改写了 AAA / BBB 并落盘
        save_wanted_json(
            [dict(disk0[0], title="new", magnet="magnet:?xt=urn:btih:AAA"),
             dict(disk0[1], title="b2")],
            data, None, baseline=disk0,
        )

        result = svc.delete_one("AAA-001")
        assert result["record_marked"] is True
        by = {e["code"]: e for e in json.loads(data.read_text(encoding="utf-8"))}
        assert by["AAA-001"]["_status"] == "deleted", "刷新期间提交的删除必须落盘"
        assert by["AAA-001"]["title"] == "new" and by["AAA-001"]["magnet"], \
            "刷新拿到的元数据保留，只叠加用户改过的字段"
        assert by["BBB-002"]["title"] == "b2", "本次没碰的条目沿用磁盘上的刷新结果"
        assert svc.get("AAA-001")["_status"] == "deleted", "内存快照与磁盘一致"
        assert result["movie"]["_status"] == "deleted"
    print("✅ test_user_delete_survives_concurrent_refresh_write")


def test_user_first_write_survives_when_file_lacks_bucket():
    """reload() 只在内存里补 ``_bucket``：磁盘条目缺这个字段时，内存基线与磁盘
    不逐字相等，不能因此把用户的第一次写入当成"磁盘被别人改过"而丢弃。"""
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "wanted.json"
        data.write_text(json.dumps([
            {"code": "AAA-001", "title": "t", "release_date": "2026-01-01",
             "_status": "ready"},
        ]), encoding="utf-8")
        svc = _wanted_service(data)
        result = svc.delete_one("AAA-001")
        assert result["record_marked"] is True
        saved = json.loads(data.read_text(encoding="utf-8"))[0]
        assert saved["_status"] == "deleted", "第一次操作就要生效，不能要用户删两次"
        assert saved["_bucket"] == "2026-01"
        assert svc.get("AAA-001")["_status"] == "deleted"
    print("✅ test_user_first_write_survives_when_file_lacks_bucket")


def test_merge_disk_changes_writer_wins_overlays_changed_fields():
    with tempfile.TemporaryDirectory() as td:
        data = Path(td) / "wanted.json"
        base = [
            {"code": "AAA-001", "title": "old", "magnet": "m1", "note": "x", "_status": "ready"},
            {"code": "BBB-002", "title": "b", "_status": "ready"},
        ]
        # 磁盘：别的写入方刷新了 AAA 的 title / magnet 和 BBB 的 title
        disk = [
            {"code": "AAA-001", "title": "new", "magnet": "m2", "note": "x", "_status": "ready"},
            {"code": "BBB-002", "title": "b-refreshed", "_status": "ready"},
        ]
        # 写入方（用户操作）：改 AAA 的 title、删 note、标 deleted；BBB 没碰
        target = [
            {"code": "AAA-001", "title": "mine", "magnet": "m1", "_status": "deleted"},
            {"code": "BBB-002", "title": "b", "_status": "ready"},
        ]
        data.write_text(json.dumps(disk), encoding="utf-8")
        merged = merge_disk_changes(target, base, data, writer_wins=True)
        a, b = target
        assert a["title"] == "mine", "写入方改过的字段用写入方的值"
        assert a["magnet"] == "m2", "写入方没碰的字段用磁盘上的最新值"
        assert "note" not in a, "写入方删掉的字段保持删除"
        assert a["_status"] == "deleted"
        assert b["title"] == "b-refreshed", "写入方没动的条目用磁盘版本"
        assert merged == 2

        # 默认（后台刷新）方向不变：双方都改 → 磁盘优先
        target = [dict(base[0], title="from-refresh", _status="ready"), dict(base[1])]
        merge_disk_changes(target, base, data)
        assert target[0]["title"] == "new" and target[1]["title"] == "b-refreshed"
    print("✅ test_merge_disk_changes_writer_wins_overlays_changed_fields")


# --------------------------------------------------------------------------- #
# 5. 死条目清理口径
# --------------------------------------------------------------------------- #
def test_cleanup_failed_unknown_only_not_found():
    local = [
        {"code": "A-1", "_status": "failed", "_bucket": "unknown", "_fail_kind": "not_found"},
        {"code": "B-2", "_status": "failed", "_bucket": "unknown", "_fail_kind": "transient"},
        {"code": "C-3", "_status": "failed", "_bucket": "unknown"},  # 旧数据，没有 fail_kind → 不清
        {"code": "D-4", "_status": "failed", "_bucket": "unknown", "_fail_kind": "not_found",
         "missing_in_remote": True},
        {"code": "E-5", "_status": "ready", "_bucket": "unknown"},
    ]
    removed = cleanup_failed_unknown(local)
    assert removed == 1 and [e["code"] for e in local] == ["B-2", "C-3", "D-4", "E-5"]
    print("✅ test_cleanup_failed_unknown_only_not_found")


# --------------------------------------------------------------------------- #
# 6. /api/scrape no_work + 任务 saving / 重试保存
# --------------------------------------------------------------------------- #
def _make_app(tmp: Path, **settings_over):
    data_path = tmp / "wanted.json"
    data_path.write_text(json.dumps([
        {"code": "ABC-123", "title": "owned", "release_date": "2026-01-01",
         "_bucket": "2026-01", "_status": "ready"},
        {"code": "META-001", "title": "meta only", "release_date": "2026-01-02",
         "_bucket": "2026-01", "_status": "ready"},
    ]), encoding="utf-8")
    lib_root = tmp / "lib"
    (lib_root / "ABC-123 film").mkdir(parents=True)
    (lib_root / "ABC-123 film" / "ABC-123.mp4").write_bytes(b"x")
    # 只有海报 + 样图的目录：会进索引，但没有正片 → 不算"本地已有"
    meta_dir = lib_root / "META-001 only"
    meta_dir.mkdir()
    (meta_dir / "poster.jpg").touch()
    (meta_dir / "sample_001.jpg").touch()
    index_path = tmp / "library_index.json"
    movies, stats = scan_library(lib_root)
    save_index(movies, stats, index_path, lib_root)
    settings = Settings(
        zspace_enabled=False,
        library_root=lib_root,
        library_index=index_path,
        magnets_index=tmp / "magnets.json",
        **settings_over,
    )
    return create_app(
        settings=settings,
        data_path=data_path,
        output_dir=tmp,
        magnets_index=tmp / "magnets.json",
        no_rescan_on_startup=True,
    )


def _async(method: str, app, url: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)

    async def _do() -> httpx.Response:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)

    return asyncio.run(_do())


def test_scrape_all_local_returns_no_work():
    with tempfile.TemporaryDirectory() as td:
        app = _make_app(Path(td))
        # 列表：local_exists 只认有正片的目录；纯素材目录用 local_meta_only 区分
        res = _async("GET", app, "/api/wanted")
        assert res.status_code == 200
        body = res.json()
        assert body["nas_status"] == "not_configured"
        by_code = {i["code"]: i for i in body["items"]}
        assert by_code["ABC-123"]["local_exists"] is True
        assert by_code["META-001"]["local_exists"] is False
        assert by_code["META-001"]["local_meta_only"] is True
        assert body["status_counts"]["organized"] == 1
        res = _async("POST", app, "/api/scrape", json={"codes": ["ABC-123"]})
        assert res.status_code == 200
        body = res.json()
        assert body["outcome"] == "no_work" and "job_id" not in body
        assert body["skipped"] == ["ABC-123"]
        # 版本后缀（本地只有 ABC-123）也视为本地已有；ABC-1234 与「纯素材目录」META-001
        # 都不算本地已有 → 真正起任务（crawl_and_process 打桩：单测不联网）
        with patch.object(jobs_runner.MagnetSpider, "crawl_and_process", new_callable=AsyncMock):
            res = _async("POST", app, "/api/scrape", json={"codes": ["ABC-123-C", "ABC-1234", "META-001"]})
            body = res.json()
            assert body["outcome"] == "started" and body["skipped"] == ["ABC-123-C"]
            assert body["job_id"] and body["scrape_total"] == 2
            # 409 用可读的 detail；提交非法车牌 → 400 + detail
            res = _async("POST", app, "/api/scrape", json={"codes": ["bad code!"]})
            assert res.status_code == 400 and res.json()["detail"]
    print("✅ test_scrape_all_local_returns_no_work")


def test_job_save_failure_then_retry_save_without_network():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        magnets = tmp / "magnets.json"
        job = ScrapeJob("job1", ["ABC-123"])
        job.skipped = ["LOC-001"]
        job.extra_cached = [{"code": "CAC-001", "status": "ok", "title": "t",
                             "magnet": "magnet:?xt=urn:btih:CAC", "release_date": "", "actors": ""}]
        with patch.object(jobs_runner.MagnetSpider, "crawl_and_process", new_callable=AsyncMock), \
             patch.object(jobs_runner, "write_job_outputs", side_effect=OSError("disk full")):
            jobs_runner.run_scrape_job(job, magnets, None)
        assert job.status == "error" and job.save_failed is True
        assert job.error and "写入结果文件失败" in job.error
        assert job.snapshot()["save_failed"] is True
        assert not magnets.exists()

        # 补写：不联网（crawl_and_process 未再被调用），文件落盘，状态恢复 done
        snap = jobs_runner.retry_save_job(job, magnets, "https://www.javbus.com/")
        assert snap["status"] == "done" and snap["save_failed"] is False
        payload = json.loads(magnets.read_text(encoding="utf-8"))
        codes = sorted(i["code"] for i in payload["items"])
        assert codes == ["ABC-123", "CAC-001", "LOC-001"]
        links = (tmp / "magnets_links.txt").read_text(encoding="utf-8").split()
        assert links == ["magnet:?xt=urn:btih:CAC"], "local_skip / 无磁力项不进链接文件"
    print("✅ test_job_save_failure_then_retry_save_without_network")


def test_cached_only_job_writes_results_without_starting_spider():
    """P1·R05「缓存全命中无需启动抓取器」。

    提交的车牌全部命中 wanted 缓存时没有要抓的车牌；旧实现对空列表照样调用
    crawl_and_process，白开一次 Chromium 会话（启动一次要几秒）。
    """
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        magnets = tmp / "magnets.json"
        job = ScrapeJob("job2", [])
        job.extra_cached = [{"code": "CAC-001", "status": "ok", "cached": True, "title": "t",
                             "magnet": "magnet:?xt=urn:btih:CAC", "release_date": "", "actors": ""}]
        with patch.object(
            jobs_runner, "create_magnet_spider",
            side_effect=AssertionError("没有要抓的车牌，不应创建 spider / 浏览器会话"),
        ):
            jobs_runner.run_scrape_job(job, magnets, None)
        assert job.status == "done" and job.save_failed is False
        links = (tmp / "magnets_links.txt").read_text(encoding="utf-8").split()
        assert links == ["magnet:?xt=urn:btih:CAC"], "缓存命中项照常写进结果文件"
    print("✅ test_cached_only_job_writes_results_without_starting_spider")


def test_resolve_wanted_data_path_precedence():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        s = Settings(mostwanted_index=tmp / "env.json", mostwanted_library_root=tmp / "mw",
                     library_index=tmp / "idx" / "library_index.json")
        assert resolve_wanted_data_path(s, tmp / "explicit.json") == (tmp / "explicit.json").resolve()
        assert resolve_wanted_data_path(s) == (tmp / "env.json").resolve()
        s.mostwanted_index = None
        assert resolve_wanted_data_path(s) == (tmp / "mw" / "javlibrary_movies.json").resolve()
        s.mostwanted_library_root = None
        assert resolve_wanted_data_path(s) == (tmp / "idx" / "javlibrary_movies.json").resolve()
    print("✅ test_resolve_wanted_data_path_precedence")


# --------------------------------------------------------------------------- #
# 7. 整理预演的数字（三.1「确认页显示…将搬正片」/ §5「将移动 1 个正片…复制 3 个资料文件」）
# --------------------------------------------------------------------------- #
def _organize_scene(tmp: Path, wanted_files, nas_files, dest_files=()):
    """按浏览器样例的布局搭一个整理场景：wanted 目录 + 下载包 +（可选）已有的目标目录。

    返回 ``(mw_root, lib_root, nas_root, dest_dir)``。
    """
    code, title = SCENE["code"], SCENE["title"]
    mw_root, lib_root, nas_root = tmp / "MostWanted", tmp / "JAV", tmp / "UnScraper"
    wanted_dir = mw_root / f"{code} {title}"
    pack = nas_root / "some-pack"
    dest_dir = lib_root / "2025-01" / f"{code} {title}"
    wanted_dir.mkdir(parents=True)
    pack.mkdir(parents=True)
    (wanted_dir / "movie.nfo").write_text(
        f"<movie><title>{title}</title><premiered>{SCENE['release_date']}</premiered></movie>",
        encoding="utf-8",
    )
    for name in wanted_files:
        (wanted_dir / name).write_bytes(b"x")
    for name in nas_files:
        (pack / name).write_bytes(b"v" * 16)
    if dest_files:
        dest_dir.mkdir(parents=True)
        for name in dest_files:
            (dest_dir / name).write_bytes(b"old")
    return mw_root, lib_root, nas_root, dest_dir


def test_organize_preview_counts_match_execution_and_browser_sample():
    """预演给出的数字必须就是随后执行得到的数字，也要等于浏览器回归用的样例。

    真实预演曾恒返回 ``videos_moved: 0``，而浏览器夹具手写的是 1——两边各测各的，
    确认框在真实环境里永远显示「预计移动 0 个正片」却没人发现。
    """
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        mw_root, lib_root, nas_root, dest_dir = _organize_scene(
            tmp, SCENE["wanted_files"], SCENE["nas_files"])
        sample = organize_payloads(str(dest_dir))

        with patch.object(og, "_MIN_VIDEO_BYTES", 1), \
             patch.object(og, "_STABILITY_WINDOW_SEC", 0):
            preview = og.organize_movie(
                SCENE["code"], mw_root, lib_root, nas_root, dry_run=True)
            assert not dest_dir.exists(), "预演不能建目标目录"
            applied = og.organize_movie(SCENE["code"], mw_root, lib_root, nas_root)

        for phase, real in (("dry", preview), ("apply", applied)):
            for key, value in sample[phase].items():
                assert key in real, f"样例用了后端不发的字段：{phase}.{key}"
                if key not in DISPLAY_ONLY_FIELDS:
                    assert real[key] == value, (
                        f"{phase}.{key}：样例 {value!r} ≠ 后端 {real[key]!r}")
        assert preview["dest_folder"] == applied["dest_folder"] == str(dest_dir)
        assert (dest_dir / f"{SCENE['code']} {SCENE['title']}.mp4").is_file()
    print("✅ test_organize_preview_counts_match_execution_and_browser_sample")


def test_organize_preview_reports_zero_and_skips_existing_files():
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        with patch.object(og, "_MIN_VIDEO_BYTES", 1), \
             patch.object(og, "_STABILITY_WINDOW_SEC", 0):
            # 下载包里只有别的车牌 → 不搬任何视频
            mw_root, lib_root, nas_root, _ = _organize_scene(
                tmp / "a", ("poster.jpg",), ("DEMO-009.mp4",))
            preview = og.organize_movie(
                SCENE["code"], mw_root, lib_root, nas_root, dry_run=True)
            assert preview["videos_moved"] == 0
            assert not lib_root.exists() or not any(lib_root.iterdir()), "预演不能建目录"

            # 下载包里只有未下完的 .part → 同样是 0
            mw_root, lib_root, nas_root, _ = _organize_scene(
                tmp / "b", ("poster.jpg",), ("DEMO-001.mp4.part",))
            preview = og.organize_movie(
                SCENE["code"], mw_root, lib_root, nas_root, dry_run=True)
            assert preview["videos_moved"] == 0

            # 根本没有下载项 → 不崩，仍是 0
            mw_root, lib_root, nas_root, _ = _organize_scene(tmp / "c", ("poster.jpg",), ())
            preview = og.organize_movie(
                SCENE["code"], mw_root, lib_root, nas_root, dry_run=True)
            assert preview["videos_moved"] == 0 and preview["files_copied"] == 2

            # 目标目录是上一轮留下的「只有资料」空壳：正片仍会搬，
            # 但已有的海报不覆盖、也不计入复制数（口径同 _copy_wanted_files）
            mw_root, lib_root, nas_root, dest_dir = _organize_scene(
                tmp / "d", ("poster.jpg", "fanart.jpg"), ("DEMO-001.mp4",),
                dest_files=("poster.jpg",))
            preview = og.organize_movie(
                SCENE["code"], mw_root, lib_root, nas_root, dry_run=True)
            assert preview["videos_moved"] == 1
            assert preview["files_copied"] == 2, "只算 movie.nfo + fanart.jpg"
            assert any(line.startswith("[skip] poster.jpg") for line in preview["plan"])
            assert (dest_dir / "poster.jpg").read_bytes() == b"old"
            assert not (dest_dir / "fanart.jpg").exists()
    print("✅ test_organize_preview_reports_zero_and_skips_existing_files")


if __name__ == "__main__":
    test_find_match_separator_rules()
    test_library_index_lookup_matches_pairwise_definition()
    test_library_index_lookup_does_not_rescan_index()
    test_library_index_upsert_invalidates_lookup_tables()
    test_scan_library_reports_unreadable_root()
    test_run_rescan_keeps_index_when_scan_errors()
    test_delete_one_without_root_only_marks()
    test_delete_one_refuses_ambiguous_or_video_folders()
    test_delete_preview_is_read_only_and_reports_target()
    test_delete_routes_preview_and_default_mark_only()
    test_merge_disk_changes_keeps_user_deletion_and_new_entries()
    test_service_commit_refuses_to_overwrite_corrupt_file()
    test_user_delete_survives_concurrent_refresh_write()
    test_user_first_write_survives_when_file_lacks_bucket()
    test_merge_disk_changes_writer_wins_overlays_changed_fields()
    test_cleanup_failed_unknown_only_not_found()
    test_scrape_all_local_returns_no_work()
    test_job_save_failure_then_retry_save_without_network()
    test_cached_only_job_writes_results_without_starting_spider()
    test_resolve_wanted_data_path_precedence()
    test_organize_preview_counts_match_execution_and_browser_sample()
    test_organize_preview_reports_zero_and_skips_existing_files()
