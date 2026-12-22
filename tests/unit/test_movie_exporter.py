"""
javlibraryscrapy.scraping.exporter 的单元测试。

完全离线：不发起真实网络请求；通过 monkey-patch JavbusSpider 的 ``crawl_and_process``、
``download_cover``、``download_samples``，以及 ``_download_javlibrary_cover``，让
``MovieExporter.process_movie`` 在确定性环境下被测试。

运行：
    uv run pytest tests/unit/test_movie_exporter.py -v
"""

import asyncio
import base64
import json
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

# 把 src/ 加到 sys.path，方便直接 ``python -m`` 跑。
_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.scraping.exporter import MovieExporter  # noqa: E402


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _fake_png_bytes() -> bytes:
    """最小合法 PNG（1×1 透明），用于 cover temp。"""
    return base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkAAIAAAoAAv/lxKUAAAAASUVORK5CYII="
    )


def _make_info(
    carid: str = "ABF-340",
    title: str = "Test Title",
    magnet: str = "magnet:?xt=urn:btih:DEADBEEF",
    samples: list[str] | None = None,
    video_path: str = "",
    cover_path: str = "",
) -> dict:
    return {
        "carid": carid,
        "title": title,
        "release_date": "2024-01-15",
        "director": "",
        "producer": "Test Studio",
        "publisher": "",
        "category": "Drama / Romance",
        "actors": "Actor A / Actor B",
        "magnet": magnet,
        "samples": samples or [],
        "path": video_path,
        "cover": cover_path,
    }


def _stub_download_methods(exporter: MovieExporter, cover_path: Path):
    """Stub：让 base class 的 cover/sample 下载直接生成空文件。

    返回值是 (cover_patch, samples_patch) 两个 context manager，调用方需
    ``with cover_patch, samples_patch:`` 同时进入。

    同时 stub MovieExporter._download_samples_concurrent（如果有），
    因为并发版默认走自己的实现，不会落到父类 download_samples。
    """
    from javlibraryscrapy.scraping.javbus import JavbusSpider

    def fake_download_cover(self, img_url, car_id):
        cover_path.write_bytes(_fake_png_bytes())
        return cover_path

    def fake_download_samples(self, sample_urls, car_id):
        paths = []
        for i, _ in enumerate(sample_urls, start=1):
            p = self.root_dir / f"{car_id}_sample_{i:03d}.jpg"
            p.write_bytes(b"fake_sample")
            paths.append(p)
        return paths

    def fake_download_samples_concurrent(self, sample_urls, car_id, *, max_workers=6, per_request_timeout=30):
        # 与 fake_download_samples 行为一致，让测试不依赖网络
        return fake_download_samples(self, sample_urls, car_id)

    cover_patch = patch.object(JavbusSpider, "download_cover", fake_download_cover)
    samples_patch = patch.object(JavbusSpider, "download_samples", fake_download_samples)
    # 也 patch 并发版（如果 MovieExporter 有这个方法）
    concurrent_patch = patch.object(
        MovieExporter, "_download_samples_concurrent", fake_download_samples_concurrent
    )
    # 把 concurrent_patch 也返回，让调用方一起进入
    return cover_patch, samples_patch, concurrent_patch


def _stub_javlibrary_cover(exporter: MovieExporter, succeed: bool = True):
    """Stub：MovieExporter._download_javlibrary_cover 不发请求。"""
    def fake(url, dest, timeout=10):
        if not succeed:
            return False
        dest.write_bytes(b"fake_poster")
        return True
    return patch.object(exporter, "_download_javlibrary_cover", fake)


# --------------------------------------------------------------------------- #
# 基本流程
# --------------------------------------------------------------------------- #
def test_process_movie_basic():
    """单部 process_movie：建子目录 + 写 NFO + fanart + cover + magnet 收集。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(
            output_root=root,
            move_video=False,
            download_samples=False,
            collect_magnets=True,
        )
        with _stub_javlibrary_cover(e, succeed=False):  # 不下 poster
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))

        save_dir = root / "ABF-340 Test Title"
        assert save_dir.is_dir()
        assert (save_dir / "ABF-340 Test Title.nfo").is_file()
        assert (save_dir / "fanart.jpg").is_file()
        # cover_urls 没给 → 用 fanart 兜底生成 poster.jpg（妥协：让 GUI 有图）
        assert (save_dir / "poster.jpg").is_file()
        assert not cover_temp.exists()  # temp PNG 被 rename / unlink

        assert len(e._magnet_results) == 1
        assert e._magnet_results[0]["status"] == "ok"
        assert e._magnet_results[0]["code"] == "ABF-340"
        assert "ABF-340" in e._written_codes
        print("✅ test_process_movie_basic")


# --------------------------------------------------------------------------- #
# move_video 开关
# --------------------------------------------------------------------------- #
def test_move_video_true():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        video_src = root / "src.mp4"
        video_src.write_bytes(b"video")
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, move_video=True)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(
                video_path=str(video_src),
                cover_path=str(cover_temp),
            )))

        assert not video_src.exists(), "video 应当被移走"
        assert (root / "ABF-340 Test Title" / "ABF-340 Test Title.mp4").is_file()
        print("✅ test_move_video_true")


def test_move_video_false():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        video_src = root / "src.mp4"
        video_src.write_bytes(b"video")
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, move_video=False)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(
                video_path=str(video_src),
                cover_path=str(cover_temp),
            )))

        assert video_src.exists(), "video 不应被移走"
        print("✅ test_move_video_false")


def test_move_video_empty_path():
    """info['path']=''（wanted/单部刷新场景）不能被 Path('') 解释成 cwd。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        e = MovieExporter(output_root=root, move_video=True)
        with _stub_javlibrary_cover(e, succeed=False):
            # path='' + 无 cover → 只写 NFO
            asyncio.run(e.process_movie(_make_info(video_path="", cover_path="")))
        # 应当不抛异常；NFO 仍写入
        assert (root / "ABF-340 Test Title" / "ABF-340 Test Title.nfo").is_file()
        print("✅ test_move_video_empty_path")


# --------------------------------------------------------------------------- #
# download_samples 开关
# --------------------------------------------------------------------------- #
def test_download_samples_true():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, download_samples=True)
        cover_patch, samples_patch, concurrent_patch = _stub_download_methods(e, cover_temp)
        with cover_patch, samples_patch, concurrent_patch, _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(
                cover_path=str(cover_temp),
                samples=["https://example.com/s1.jpg", "https://example.com/s2.jpg"],
            )))

        save_dir = root / "ABF-340 Test Title"
        assert (save_dir / "sample_001.jpg").is_file()
        assert (save_dir / "sample_002.jpg").is_file()
        # 临时 <CARID>_sample_*.jpg 应被清理
        assert not list(root.glob("ABF-340_sample_*.jpg"))
        print("✅ test_download_samples_true")


def test_download_samples_false():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, download_samples=False)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(
                cover_path=str(cover_temp),
                samples=["https://example.com/s1.jpg"],
            )))

        save_dir = root / "ABF-340 Test Title"
        assert not (save_dir / "sample_001.jpg").exists()
        print("✅ test_download_samples_false")


# --------------------------------------------------------------------------- #
# collect_magnets 开关
# --------------------------------------------------------------------------- #
def test_collect_magnets_true_writes_files():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, collect_magnets=True)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))
            e._write_magnets_index()

        assert (root / "magnets.json").is_file()
        assert (root / "magnets_links.txt").is_file()
        data = json.loads((root / "magnets.json").read_text())
        assert data["schema_version"] == 2
        assert len(data["items"]) == 1
        links = (root / "magnets_links.txt").read_text()
        assert "magnet:?xt=urn:btih:DEADBEEF" in links
        print("✅ test_collect_magnets_true_writes_files")


def test_write_magnets_index_merges_with_existing():
    """**关键回归**：写入 magnets.json 时必须合并旧记录，不能覆盖式重写。

    Bug 历史：之前 _write_magnets_index 用 json.dump 直接重写整个文件，
    每次跑都丢失之前抓的磁力。修复后读旧 → 按 code 去重合并 → 写回。
    """
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        magnets_path = root / "magnets.json"
        # 预先写一份旧 magnets.json
        old_data = {
            "schema_version": 2,
            "scraped_at": "2026-08-29T01:00:00",
            "items": [
                {"code": "ABF-375", "title": "old title", "magnet": "magnet:?xt=old",
                 "status": "ok", "release_date": "2026-08-07", "actors": "",
                 "javbus_url": "https://www.javbus.com/ABF-375"},
                {"code": "PPPE-435", "title": "to be kept", "magnet": "magnet:?xt=keep",
                 "status": "ok", "release_date": "2026-08-14", "actors": "",
                 "javbus_url": "https://www.javbus.com/PPPE-435"},
            ],
        }
        magnets_path.write_text(
            json.dumps(old_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        # 新跑只抓 2 部（1 部覆盖 ABF-375 旧记录，1 部新加 SNOS-309）
        e = MovieExporter(output_root=root, collect_magnets=True, magnets_index=magnets_path)
        e._magnet_results = [
            {"code": "ABF-375", "title": "new title", "magnet": "magnet:?xt=new",
             "status": "ok", "release_date": "2026-08-07", "actors": "",
             "javbus_url": "https://www.javbus.com/ABF-375"},
            {"code": "SNOS-309", "title": "fresh", "magnet": "magnet:?xt=fresh",
             "status": "ok", "release_date": "2026-08-07", "actors": "",
             "javbus_url": "https://www.javbus.com/SNOS-309"},
        ]
        e._write_magnets_index()

        # 合并后应该有 3 条
        result = json.loads(magnets_path.read_text(encoding="utf-8"))
        items = result["items"]
        codes = {it["code"] for it in items}
        assert codes == {"ABF-375", "PPPE-435", "SNOS-309"}, codes
        # ABF-375 被新抓的覆盖（magnet 变了）
        abf375 = next(it for it in items if it["code"] == "ABF-375")
        assert abf375["magnet"] == "magnet:?xt=new", "新抓的应该覆盖旧的"
        assert abf375["title"] == "new title"
        # PPPE-435 保留旧记录（没重抓）
        pppe = next(it for it in items if it["code"] == "PPPE-435")
        assert pppe["magnet"] == "magnet:?xt=keep", "未重抓的车应保留旧记录"
        # SNOS-309 是新加的
        snos = next(it for it in items if it["code"] == "SNOS-309")
        assert snos["magnet"] == "magnet:?xt=fresh"

        # magnets_links.txt：合并后的所有 ok magnet
        links = (root / "magnets_links.txt").read_text(encoding="utf-8").strip().split("\n")
        assert set(links) == {"magnet:?xt=new", "magnet:?xt=keep", "magnet:?xt=fresh"}
        print("✅ test_write_magnets_index_merges_with_existing")


def test_write_magnets_index_no_old_file_still_works():
    """没有旧 magnets.json 时也能正常写入（首次跑 / 全新文件）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        magnets_path = root / "magnets.json"  # 不创建

        e = MovieExporter(output_root=root, collect_magnets=True, magnets_index=magnets_path)
        e._magnet_results = [
            {"code": "ABF-375", "title": "t", "magnet": "magnet:?xt=ok",
             "status": "ok", "release_date": "2026-08-07", "actors": "",
             "javbus_url": "https://www.javbus.com/ABF-375"},
        ]
        e._write_magnets_index()

        result = json.loads(magnets_path.read_text(encoding="utf-8"))
        assert len(result["items"]) == 1
        assert result["items"][0]["code"] == "ABF-375"
        print("✅ test_write_magnets_index_no_old_file_still_works")


def test_collect_magnets_false_no_files():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root, collect_magnets=False)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))
            e._write_magnets_index()  # 收集为空，不写文件

        assert not (root / "magnets.json").exists()
        assert not (root / "magnets_links.txt").exists()
        print("✅ test_collect_magnets_false_no_files")


# --------------------------------------------------------------------------- #
# magnet status 映射
# --------------------------------------------------------------------------- #
def test_magnet_status_mapping():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)

        e = MovieExporter(output_root=root, collect_magnets=True)
        with _stub_javlibrary_cover(e, succeed=False):
            # ok：有 magnet
            asyncio.run(e.process_movie(_make_info(carid="OK-001", title="A",
                                                   magnet="magnet:?xt=OK")))
            # no_magnet：解析成功但 magnet 空
            asyncio.run(e.process_movie(_make_info(carid="NM-001", title="B",
                                                   magnet="")))
            # failed：title 空（解析失败）
            asyncio.run(e.process_movie(_make_info(carid="FAIL-001", title="",
                                                   magnet="")))

        statuses = {r["code"]: r["status"] for r in e._magnet_results}
        assert statuses["OK-001"] == "ok"
        assert statuses["NM-001"] == "no_magnet"
        assert "FAIL-001" not in statuses  # failed 的不入 _magnet_results
        # failed codes 走 _failed_codes
        assert "FAIL-001" in e._failed_codes
        print("✅ test_magnet_status_mapping")


# --------------------------------------------------------------------------- #
# fanart.jpg 已存在
# --------------------------------------------------------------------------- #
def test_existing_fanart_not_overwritten():
    """fanart.jpg 已存在时，cover temp 不被 rename 到 fanart，且 temp 被 unlink。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        # 预先放一个 fanart.jpg
        save_dir = root / "ABF-340 Test Title"
        save_dir.mkdir()
        fanart = save_dir / "fanart.jpg"
        fanart.write_bytes(b"existing_fanart")

        e = MovieExporter(output_root=root)
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))

        assert fanart.read_bytes() == b"existing_fanart", "fanart 不应被覆盖"
        assert not cover_temp.exists(), "cover temp 应当被清理"
        print("✅ test_existing_fanart_not_overwritten")


# --------------------------------------------------------------------------- #
# poster.jpg（cover_urls）
# --------------------------------------------------------------------------- #
def test_cover_urls_triggers_poster_download():
    """给 cover_urls 时，poster.jpg 被下载。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root)
        # process_movie 通过 self._cover_urls 拿 cover_url；调用 export_movies
        # 之外的场景下手动注入。
        e._cover_urls = {"ABF-340": "https://example.com/cover.jpg"}
        with _stub_javlibrary_cover(e, succeed=True):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))

        save_dir = root / "ABF-340 Test Title"
        assert (save_dir / "poster.jpg").is_file()
        assert (save_dir / "poster.jpg").read_bytes() == b"fake_poster"
        print("✅ test_cover_urls_triggers_poster_download")


def test_cover_urls_missing_falls_back_to_fanart():
    """没给 cover_urls 时：从 fanart 右半边裁切生成 poster.jpg（5:7 竖版）。"""
    from PIL import Image, ImageDraw
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 生成真实大小的 fanart（1400x700 横版），让 split_poster_from_fanart
        # 能裁出有意义尺寸的 poster（500x700 = 5:7 竖版）。1x1 fixture 太小，
        # 会触发 fallback 复制整图路径而不是裁切路径。
        cover_temp = root / "ABF-340.png"
        fanart_img = Image.new("RGB", (1400, 700), (100, 150, 200))
        # 标个角到右半边，方便断言 poster 是从右半边裁出来的
        ImageDraw.Draw(fanart_img).rectangle(
            [700, 0, 1400, 700], fill=(255, 0, 0)
        )
        cover_temp.parent.mkdir(parents=True, exist_ok=True)
        fanart_img.save(cover_temp, "PNG")
        fanart_img.close()

        e = MovieExporter(output_root=root)
        with _stub_javlibrary_cover(e, succeed=True):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))
        save_dir = root / "ABF-340 Test Title"
        assert (save_dir / "fanart.jpg").is_file()
        assert (save_dir / "poster.jpg").is_file()
        # 兜底：从 fanart 右半边裁切（5:7）
        fanart = Image.open(save_dir / "fanart.jpg")
        poster = Image.open(save_dir / "poster.jpg")
        try:
            assert poster.size[0] / poster.size[1] == pytest.approx(5 / 7, rel=0.05)
            # poster 来自 fanart 右半边（宽度 = 高 * 5/7）
            assert poster.size[0] == int(fanart.size[1] * 5 / 7)
            # poster 的中心应是 fanart 红色区域（裁切自右半边）
            center_color = poster.getpixel((poster.size[0] // 2, poster.size[1] // 2))
            assert center_color[0] > 200  # R 通道 > 200 = 红色
        finally:
            fanart.close()
            poster.close()
        print("✅ test_cover_urls_missing_falls_back_to_fanart")


# --------------------------------------------------------------------------- #
# 幂等性：第二次 process_movie 不报错
# --------------------------------------------------------------------------- #
def test_idempotent_rerun():
    """同一个车跑两次：第二次不报错，NFO 仍写，poster/fanart/sample 跳过。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        e = MovieExporter(output_root=root)
        e._cover_urls = {"ABF-340": "https://example.com/cover.jpg"}
        with _stub_javlibrary_cover(e, succeed=True):
            info = _make_info(cover_path=str(cover_temp))
            asyncio.run(e.process_movie(info))
            # 第二次：cover temp 已被消费（不存在）
            asyncio.run(e.process_movie(info))

        # 没有异常；NFO 写了
        save_dir = root / "ABF-340 Test Title"
        assert (save_dir / "ABF-340 Test Title.nfo").is_file()
        assert (save_dir / "fanart.jpg").is_file()
        assert (save_dir / "poster.jpg").is_file()
        # 第二次 cover 没东西可处理 → fanart 没被覆盖
        assert (save_dir / "fanart.jpg").read_bytes() == _fake_png_bytes()
        print("✅ test_idempotent_rerun")


# --------------------------------------------------------------------------- #
# Bug #1 回归：download_samples 部分失败时，sample idx 不错位、不缺失
# --------------------------------------------------------------------------- #
def test_download_samples_partial_failure_preserves_idx():
    """download_samples 返回不连续 path 列表时，_move_samples_to_target 仍按 URL idx 命名。

    场景：原 8 张 URL，下载时 idx=3 失败 → download_samples 返回 [path_1, path_2,
    path_4, ..., path_8]（7 个，缺 idx=3）。修复前调用方用 enumerate(start=1)，
    path_2 被命名为 sample_002.jpg（应该是 sample_003），idx=8 真的缺失。
    修复后从 src.name 反推 idx → 各自归位，idx=3 留空（不假造文件）。
    """
    from javlibraryscrapy.scraping.javbus import JavbusSpider

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())

        # Stub：模拟 idx=3 失败（其余成功）。每个 path 用不同字节便于断言谁是谁
        def fake_download_samples_partial(self, sample_urls, car_id, **kwargs):
            paths = []
            for idx, _ in enumerate(sample_urls, start=1):
                if idx == 3:
                    continue  # 模拟失败 → 不在 paths 里
                p = self.root_dir / f"{car_id}_sample_{idx:03d}.jpg"
                p.write_bytes(f"sample_idx_{idx}".encode())
                paths.append(p)
            return paths

        def fake_download_cover(self, img_url, car_id):
            cover_temp.write_bytes(_fake_png_bytes())
            return cover_temp

        e = MovieExporter(output_root=root, download_samples=True)
        with patch.object(JavbusSpider, "download_cover", fake_download_cover), \
             patch.object(MovieExporter, "_download_samples_concurrent", fake_download_samples_partial), \
             _stub_javlibrary_cover(e, succeed=False):
            urls = [f"https://x.com/s{i}.jpg" for i in range(1, 9)]  # 8 张
            asyncio.run(e.process_movie(_make_info(
                cover_path=str(cover_temp),
                samples=urls,
            )))

        save_dir = root / "ABF-340 Test Title"
        # 期望：sample_001.jpg 来自 idx=1，sample_002.jpg 来自 idx=2，
        # sample_003.jpg 不存在（idx=3 失败），sample_004~008 各归其位
        assert (save_dir / "sample_001.jpg").read_bytes() == b"sample_idx_1"
        assert (save_dir / "sample_002.jpg").read_bytes() == b"sample_idx_2"
        assert not (save_dir / "sample_003.jpg").exists(), "idx=3 真失败，不假造文件"
        assert (save_dir / "sample_004.jpg").read_bytes() == b"sample_idx_4"
        assert (save_dir / "sample_005.jpg").read_bytes() == b"sample_idx_5"
        assert (save_dir / "sample_006.jpg").read_bytes() == b"sample_idx_6"
        assert (save_dir / "sample_007.jpg").read_bytes() == b"sample_idx_7"
        assert (save_dir / "sample_008.jpg").read_bytes() == b"sample_idx_8"
        # 临时文件全部清理
        assert not list(root.glob("ABF-340_sample_*.jpg"))
        print("✅ test_download_samples_partial_failure_preserves_idx")


# --------------------------------------------------------------------------- #
# cleanup：临时 PNG 清理
# --------------------------------------------------------------------------- #
def test_cleanup_temp_pngs():
    """只删本轮登记过的临时 <CARID>.png；根目录下其它 .png 一律不碰。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 本轮登记过的临时封面
        (root / "ABF-340.png").write_bytes(b"x")
        # 不该动的：早先版本遗留的临时封面（车牌不在本轮）、用户自己的图片、子目录里的 png
        (root / "MIAB-001.png").write_bytes(b"x")
        (root / "notes.png").write_bytes(b"x")
        sub = root / "ABF-340 Test"
        sub.mkdir()
        (sub / "fanart.png").write_bytes(b"x")

        e = MovieExporter(output_root=root)
        e._temp_covers.append(root / "ABF-340.png")
        e._cleanup_temp_pngs()

        assert not (root / "ABF-340.png").exists()
        assert (root / "MIAB-001.png").exists(), "车牌不在本轮的旧临时封面不再被顺手清掉"
        assert (root / "notes.png").exists(), "库根目录下用户自己的图片不能被删"
        assert (sub / "fanart.png").exists(), "子目录里的 png 不应被删"
        assert e._temp_covers == []
        print("✅ test_cleanup_temp_pngs")


def test_export_movies_cleans_only_registered_temp_cover():
    """export_movies 收尾只清本轮 download_cover 登记的临时封面。

    旧实现对 output_root 做 glob("*.png")：workflow 里 output_root 是用户的影片库根目录，
    根目录下自己的 .png 会在每次导出后被删光。
    """
    from javlibraryscrapy.scraping.javbus import JavbusSpider

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        # 不是本轮产生的：旧版本遗留的临时封面 + 用户自己的图片
        (root / "MIAB-001.png").write_bytes(b"x")
        (root / "notes.png").write_bytes(b"x")

        e = MovieExporter(output_root=root, collect_magnets=False)

        async def fake_download_cover(self, img_url, car_id):
            tmp = self.root_dir / f"{car_id}.png"
            tmp.write_bytes(_fake_png_bytes())
            return tmp

        async def fake_crawl(self, car_list, session=None):
            # 模拟 parse 下载了封面，但随后 process_movie 因标题为空中途失败 → 临时封面留下
            cover = await self.download_cover("http://img/cover.jpg", "OK-001")
            await self.process_movie(
                _make_info(carid="OK-001", title="", cover_path=str(cover))
            )

        with patch.object(JavbusSpider, "download_cover", fake_download_cover),              patch.object(JavbusSpider, "crawl_and_process", fake_crawl):
            stats = asyncio.run(e.export_movies([("OK-001", "")]))

        assert stats["failed"] == 1
        assert not (root / "OK-001.png").exists(), "本轮登记的临时封面要清掉"
        assert (root / "MIAB-001.png").exists()
        assert (root / "notes.png").exists()
        print("✅ test_export_movies_cleans_only_registered_temp_cover")



# --------------------------------------------------------------------------- #
# magnets_index 自定义路径
# --------------------------------------------------------------------------- #
def test_magnets_index_custom_path():
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        custom_dir = root / "custom"
        custom_dir.mkdir()
        e = MovieExporter(
            output_root=root,
            collect_magnets=True,
            magnets_index=custom_dir / "mag.json",
        )
        cover_temp = root / "ABF-340.png"
        cover_temp.write_bytes(_fake_png_bytes())
        with _stub_javlibrary_cover(e, succeed=False):
            asyncio.run(e.process_movie(_make_info(cover_path=str(cover_temp))))
            e._write_magnets_index()

        assert (custom_dir / "mag.json").is_file()
        assert (custom_dir / "magnets_links.txt").is_file()
        assert not (root / "magnets.json").exists(), "默认路径不应被写"
        print("✅ test_magnets_index_custom_path")


# --------------------------------------------------------------------------- #
# export_movies 整体（mock 掉 crawl_and_process）
# --------------------------------------------------------------------------- #
def test_export_movies_calls_crawl_and_returns_stats():
    """export_movies 应该调 crawl_and_process，统计正确，cleanup 触发。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        e = MovieExporter(output_root=root, collect_magnets=True)

        async def fake_crawl(self, car_list, session=None):
            # 模拟 parse + process_movie 一部成功、一部 failed
            cover1 = root / "OK-001.png"
            cover1.write_bytes(_fake_png_bytes())
            await self.process_movie(_make_info(
                carid="OK-001", title="A", cover_path=str(cover1)
            ))
            await self.process_movie(_make_info(
                carid="FAIL-001", title="", cover_path=""
            ))

        from javlibraryscrapy.scraping.javbus import JavbusSpider
        with _stub_javlibrary_cover(e, succeed=False):
            with patch.object(JavbusSpider, "crawl_and_process", fake_crawl):
                stats = asyncio.run(e.export_movies([
                    ("OK-001", ""),
                    ("FAIL-001", ""),
                ]))

        assert stats["total"] == 2
        assert stats["written"] == 1
        assert stats["failed"] == 1
        assert stats["magnets_collected"] == 1
        print("✅ test_export_movies_calls_crawl_and_returns_stats")


def test_export_movies_on_progress_callback():
    """on_progress 被每个车调用一次（成功/失败两种状态）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        e = MovieExporter(output_root=root, collect_magnets=False)

        async def fake_crawl(self, car_list, session=None):
            cover1 = root / "OK-001.png"
            cover1.write_bytes(_fake_png_bytes())
            await self.process_movie(_make_info(
                carid="OK-001", title="A", cover_path=str(cover1)
            ))
            await self.process_movie(_make_info(
                carid="FAIL-001", title="", cover_path=""
            ))

        calls = []
        def progress(code, status):
            calls.append((code, status))

        from javlibraryscrapy.scraping.javbus import JavbusSpider
        with _stub_javlibrary_cover(e, succeed=False):
            with patch.object(JavbusSpider, "crawl_and_process", fake_crawl):
                asyncio.run(e.export_movies(
                    [("OK-001", ""), ("FAIL-001", "")],
                    on_progress=progress,
                ))

        # FAIL-001 不在 parsed_codes（process_movie 早返回）→ 不进 on_progress
        # 但 OK-001 → "ok"
        codes_called = [c for c, _ in calls]
        assert "OK-001" in codes_called
        for code, status in calls:
            if code == "OK-001":
                assert status == "ok"
        print("✅ test_export_movies_on_progress_callback")


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    test_process_movie_basic()
    test_move_video_true()
    test_move_video_false()
    test_move_video_empty_path()
    test_download_samples_true()
    test_download_samples_false()
    test_collect_magnets_true_writes_files()
    test_collect_magnets_false_no_files()
    test_write_magnets_index_merges_with_existing()
    test_write_magnets_index_no_old_file_still_works()
    test_magnet_status_mapping()
    test_existing_fanart_not_overwritten()
    test_cover_urls_triggers_poster_download()
    test_cover_urls_missing_skips_poster()
    test_idempotent_rerun()
    test_cleanup_temp_pngs()
    test_export_movies_cleans_only_registered_temp_cover()
    test_magnets_index_custom_path()
    test_export_movies_calls_crawl_and_returns_stats()
    test_export_movies_on_progress_callback()
    test_download_samples_partial_failure_preserves_idx()
    print("\n🎉 ALL TESTS PASSED")
