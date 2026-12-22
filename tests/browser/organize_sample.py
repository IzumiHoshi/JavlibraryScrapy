"""organize 端点的样例响应：浏览器回归的 mock 与后端契约检查共用这一份。

浏览器 CI 只装 playwright，跑不了真实的 ``organize_movie()``，这里的数字没法在那边
现场生成。``tests/unit/test_review_hardening.py`` 会在完整依赖下按 :data:`SCENE`
搭同一个磁盘场景、跑真实的预演与执行，断言下面的计数与后端一致。改这里或改后端
的返回口径，两边必须一起动——否则前端断言的「预计移动 1 个正片」会再次与真实接口
脱节（真实预演曾恒返回 ``videos_moved: 0``，而这里手写的是 1）。
"""

from __future__ import annotations

# 样例对应的磁盘场景（单测照此搭建）：
#   wanted 目录 ``<DEMO-001 Fixture 00 标题>/``：movie.nfo（上映 2025-01-15）+ WANTED_FILES
#   下载包 ``some-pack/``：NAS_FILES（第二个是别的车牌，留在下载包里不动）
#   目标库为空（首次整理），落位到 ``<lib>/2025-01/DEMO-001 Fixture 00 标题/``
SCENE = {
    "code": "DEMO-001",
    "title": "Fixture 00 标题",
    "release_date": "2025-01-15",
    "wanted_files": ("poster.jpg", "fanart.jpg"),
    "nas_files": ("DEMO-001.mp4", "DEMO-009.mp4"),
}

# 样例里不参与「与后端逐值比对」的字段：给浏览器看的简写文本和绝对路径。
DISPLAY_ONLY_FIELDS = ("plan", "warning", "dest_folder")


def organize_payloads(dest: str) -> dict:
    """``mock.organize = {"dry": …, "apply": …}``。

    除 :data:`DISPLAY_ONLY_FIELDS` 外，每个字段的值都必须等于真实后端在
    :data:`SCENE` 下的返回；键集合必须是真实响应的子集——前端不能依赖后端不发的
    字段。
    """
    return {
        "dry": {
            "ok": True,
            "plan": [f"复制 DEMO-001.nfo → {dest}", f"移动 DEMO-001.mp4 → {dest}"],
            "videos_moved": 1,
            "files_copied": 3,  # movie.nfo + poster.jpg + fanart.jpg
            "dest_folder": dest,
            "other_codes": ["DEMO-009"],
            "warning": "下载目录含 1 个未下完的 .part",
            "nas_source_removed": False,
            "dry_run": True,
        },
        "apply": {"ok": True, "videos_moved": 1, "files_copied": 3, "dest_folder": dest},
    }
