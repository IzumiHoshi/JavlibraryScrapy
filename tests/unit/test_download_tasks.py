"""``download_tasks`` 与 ``ZSpaceClient`` 任务管理方法的单元测试（不碰真实 NAS）。

覆盖：
- ``inspect_task``：磁盘体积 / 最后写入 / 进度换算；目录不存在时的降级
- ``zombie_reason``：已完成 / 目录缺失 / 空闲超阈值 / 新鲜任务
- ``format_task_line``：一行摘要包含关键字段
- ``ZSpaceClient.list_downloads`` 的 ``only_loading`` / ``all_tasks`` 参数、
  ``delete_task`` 的 form 参数（``id`` + ``type``）
"""
from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

from javlibraryscrapy.server.services.download_tasks import (
    DEFAULT_IDLE_HOURS,
    format_task_line,
    folder_usage,
    inspect_task,
    zombie_reason,
)
from javlibraryscrapy.server.services.zspace import ZSpaceClient


# ── 纯逻辑：inspect_task / zombie_reason ────────────────────────────────────


def make_task(**overrides) -> Dict[str, Any]:
    task = {
        "id": "192",
        "name": "第一會所新片@SIS001@MIDA-703",
        "type": "bt",
        "totalSize": 5_460_718_986,
        "completeSize": 5_453_620_051,
        "isFinished": False,
    }
    task.update(overrides)
    return task


class TestInspectTask:
    def test_missing_folder(self, tmp_path):
        view = inspect_task(make_task(), tmp_path / "downloads")
        assert view.folder_exists is False
        assert view.disk_bytes == 0
        assert view.idle_hours is None
        assert view.progress == pytest.approx(99.87, abs=0.01)

    def test_reads_size_and_idle_hours(self, tmp_path):
        root = tmp_path / "downloads"
        folder = root / "ABC-123" / "sub"
        folder.mkdir(parents=True)
        (folder / "a.mp4").write_bytes(b"x" * 100)
        (root / "ABC-123" / "b.txt").write_bytes(b"y" * 50)
        # 3 小时前写过
        old = time.time() - 3 * 3600
        for f in (folder / "a.mp4", root / "ABC-123" / "b.txt"):
            os.utime(f, (old, old))

        view = inspect_task(make_task(name="ABC-123", totalSize=100, completeSize=25), root)
        assert view.folder_exists is True
        assert view.disk_bytes == 150
        assert view.idle_hours == pytest.approx(3.0, abs=0.2)
        assert view.progress == pytest.approx(25.0)

    def test_zero_total_size_does_not_divide_by_zero(self, tmp_path):
        view = inspect_task(make_task(totalSize=0, completeSize=0), tmp_path)
        assert view.progress == 0.0


class TestZombieReason:
    def test_finished_task_is_never_zombie(self, tmp_path):
        view = inspect_task(make_task(isFinished=True), tmp_path)
        assert zombie_reason(view) is None

    def test_missing_folder_is_zombie(self, tmp_path):
        view = inspect_task(make_task(), tmp_path / "nope")
        reason = zombie_reason(view)
        assert reason and "不存在" in reason

    def test_old_writes_are_zombie(self, tmp_path):
        folder = tmp_path / "old"
        folder.mkdir()
        f = folder / "a.mp4.part"
        f.write_bytes(b"x" * 10)
        old = time.time() - 100 * 3600
        os.utime(f, (old, old))
        view = inspect_task(make_task(name="old"), tmp_path)
        reason = zombie_reason(view)
        assert reason and "100.0 小时" in reason

    def test_recent_writes_are_alive(self, tmp_path):
        folder = tmp_path / "fresh"
        folder.mkdir()
        (folder / "a.mp4.part").write_bytes(b"x" * 10)
        view = inspect_task(make_task(name="fresh"), tmp_path)
        assert zombie_reason(view) is None

    def test_custom_threshold(self, tmp_path):
        folder = tmp_path / "mid"
        folder.mkdir()
        f = folder / "a.mp4.part"
        f.write_bytes(b"x" * 10)
        old = time.time() - 10 * 3600
        os.utime(f, (old, old))
        view = inspect_task(make_task(name="mid"), tmp_path)
        assert zombie_reason(view, idle_hours=24) is None
        assert zombie_reason(view, idle_hours=8) is not None

    def test_default_threshold_constant(self):
        assert DEFAULT_IDLE_HOURS == 24.0


class TestFormatting:
    def test_line_contains_key_fields(self, tmp_path):
        view = inspect_task(make_task(), tmp_path)
        line = format_task_line(view, "原因")
        assert "192" in line
        assert "99.87%" in line
        assert "原因" in line

    def test_folder_usage_missing_dir(self, tmp_path):
        assert folder_usage(tmp_path / "missing") == (0, None)


# ── ZSpaceClient：list/delete 的请求参数 ────────────────────────────────────


class FakeNas:
    """记录每次 post 的 ``(path, body, as_form)``，按脚本返回响应。"""

    def __init__(self, responses: List[Dict[str, Any]] | None = None):
        self.calls: List[Tuple[str, Dict[str, Any], bool]] = []
        self._responses = list(responses or [])

    async def post(self, path, body=None, as_form=True):  # noqa: ANN001
        self.calls.append((path, dict(body or {}), as_form))
        if self._responses:
            return self._responses.pop(0)
        return {"code": "200", "data": {"list": [], "total": 0}}


def make_client(nas: FakeNas) -> ZSpaceClient:
    client = ZSpaceClient(lambda: None)  # get_config 不会被触发

    async def _ensure_client():
        return nas

    client._ensure_client = _ensure_client  # type: ignore[attr-defined]
    return client


class TestClientDownloadTasks:
    def test_list_downloads_default_body(self):
        nas = FakeNas()
        client = make_client(nas)
        asyncio.run(client.list_downloads())
        assert nas.calls == [("/downloader/list", {}, True)]

    def test_list_downloads_only_loading(self):
        nas = FakeNas()
        client = make_client(nas)
        asyncio.run(client.list_downloads(only_loading=True))
        assert nas.calls == [("/downloader/list", {"type": "loading"}, True)]

    def test_list_downloads_all_tasks_uses_total(self):
        nas = FakeNas(
            responses=[
                {"code": "200", "data": {"list": [], "total": 169}},
                {"code": "200", "data": {"list": [{"id": "1"}], "total": 169}},
            ]
        )
        client = make_client(nas)
        res = asyncio.run(client.list_downloads(all_tasks=True))
        assert nas.calls[0] == ("/downloader/list", {}, True)
        assert nas.calls[1] == ("/downloader/list", {"size": "169"}, True)
        assert res["data"]["list"] == [{"id": "1"}]

    def test_list_tasks_unwraps_data_list(self):
        nas = FakeNas(responses=[{"code": "200", "data": {"list": [{"id": "7"}]}}])
        client = make_client(nas)
        assert asyncio.run(client.list_tasks()) == [{"id": "7"}]

    def test_list_tasks_handles_missing_data(self):
        nas = FakeNas(responses=[{"code": "N202003", "msg": "参数错误"}])
        client = make_client(nas)
        assert asyncio.run(client.list_tasks()) == []

    def test_delete_task_uses_form_id_and_type(self):
        nas = FakeNas(responses=[{"code": "200", "msg": "success"}])
        client = make_client(nas)
        res = asyncio.run(client.delete_task("192"))
        assert nas.calls == [("/downloader/del", {"id": "192", "type": "bt"}, True)]
        assert res["code"] == "200"

    def test_delete_task_custom_type(self):
        nas = FakeNas()
        client = make_client(nas)
        asyncio.run(client.delete_task(42, task_type="http"))
        assert nas.calls[0][1] == {"id": "42", "type": "http"}
