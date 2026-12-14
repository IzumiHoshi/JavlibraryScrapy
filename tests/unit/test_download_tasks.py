"""``download_tasks`` / ``zspace_tasks`` CLI / ``ZSpaceClient`` 任务方法的单元测试。

覆盖 Sourcery 复审提出的边界（目录缺失、非法任务名、扫描出错、四舍五入、
空目录、字符串布尔、负数阈值、任务在分类后被续传等）。
"""
from __future__ import annotations

import argparse
import asyncio
import os
import time
from pathlib import Path

import pytest

from javlibraryscrapy.cli import zspace_tasks
from javlibraryscrapy.server.services import download_tasks as dt
from javlibraryscrapy.server.services.download_tasks import (
    DEFAULT_IDLE_HOURS,
    FolderScan,
    as_bool,
    format_task_line,
    inspect_task,
    is_task_finished,
    safe_task_folder,
    scan_folder,
    task_changed,
    zombie_reason,
)
from javlibraryscrapy.server.services.zspace import ZSpaceClient


def make_task(**overrides) -> dict:
    task = {
        "id": "192",
        "name": "ABC-123",
        "type": "bt",
        "totalSize": 1000,
        "completeSize": 250,
        "isFinished": False,
    }
    task.update(overrides)
    return task


def age(path: Path, hours: float) -> None:
    ts = time.time() - hours * 3600
    os.utime(path, (ts, ts))


# ── 布尔解析 ────────────────────────────────────────────────────────────────


class TestAsBool:
    @pytest.mark.parametrize("value", [True, 1, "true", "TRUE", "yes", "1"])
    def test_truthy(self, value):
        assert as_bool(value) is True

    @pytest.mark.parametrize("value", [False, 0, "false", "0", "", None])
    def test_falsy(self, value):
        assert as_bool(value) is False

    def test_string_false_is_not_finished(self):
        """NAS 把 isFinished 序列化成 "false" 时不能当已完成。"""
        assert is_task_finished(make_task(isFinished="false")) is False

    def test_complete_size_implies_finished(self):
        assert is_task_finished(make_task(isFinished=False, completeSize=1000, totalSize=1000)) is True


# ── 任务名安全 ──────────────────────────────────────────────────────────────


class TestSafeTaskFolder:
    def test_normal_name(self, tmp_path):
        folder, invalid = safe_task_folder(tmp_path, "ABC-123")
        assert invalid is None
        assert folder == tmp_path / "ABC-123"

    @pytest.mark.parametrize(
        "name",
        ["", ".", "..", "/etc/passwd", "C:\\Windows\\x", "..\\escape", "a/../../b"],
    )
    def test_rejects_unsafe_names(self, tmp_path, name):
        folder, invalid = safe_task_folder(tmp_path, name)
        assert folder is None
        assert invalid


# ── 目录扫描 ────────────────────────────────────────────────────────────────


class TestScanFolder:
    def test_counts_nested_files(self, tmp_path):
        (tmp_path / "sub").mkdir()
        (tmp_path / "a.mp4").write_bytes(b"x" * 100)
        (tmp_path / "sub" / "b.txt").write_bytes(b"y" * 50)
        scan = scan_folder(tmp_path)
        assert scan.total_bytes == 150
        assert scan.files == 2
        assert scan.newest_mtime is not None
        assert scan.errors == 0

    def test_empty_folder_uses_dir_mtime(self, tmp_path):
        age(tmp_path, 48)
        scan = scan_folder(tmp_path)
        assert scan.total_bytes == 0
        assert scan.newest_mtime is not None
        view = inspect_task(make_task(name=tmp_path.name), tmp_path.parent)
        assert view.idle_hours == pytest.approx(48, abs=1)

    def test_scan_errors_are_reported(self, tmp_path, monkeypatch):
        (tmp_path / "ABC-123").mkdir()
        monkeypatch.setattr(
            dt, "scan_folder", lambda folder: FolderScan(errors=1)
        )
        view = inspect_task(make_task(), tmp_path)
        assert view.scan_errors == 1
        assert zombie_reason(view) is None, "扫描出错不能判僵尸"


# ── inspect_task ────────────────────────────────────────────────────────────


class TestInspectTask:
    def test_missing_folder(self, tmp_path):
        view = inspect_task(make_task(), tmp_path / "downloads")
        assert view.folder_exists is False
        assert view.disk_bytes == 0
        assert view.idle_hours is None
        assert view.progress == pytest.approx(25.0)

    def test_reads_size_and_idle(self, tmp_path):
        folder = tmp_path / "ABC-123"
        folder.mkdir()
        f = folder / "a.mp4"
        f.write_bytes(b"x" * 100)
        age(f, 3)
        view = inspect_task(make_task(), tmp_path)
        assert view.folder_exists is True
        assert view.disk_bytes == 100
        assert view.idle_hours == pytest.approx(3.0, abs=0.2)

    def test_zero_total_size(self, tmp_path):
        view = inspect_task(make_task(totalSize=0, completeSize=0), tmp_path)
        assert view.progress == 0.0

    def test_invalid_name_is_flagged(self, tmp_path):
        view = inspect_task(make_task(name="../escape"), tmp_path)
        assert view.invalid_reason
        assert view.folder_exists is False


# ── 僵尸判定 ────────────────────────────────────────────────────────────────


class TestZombieReason:
    def test_finished_task_never_zombie(self, tmp_path):
        view = inspect_task(make_task(isFinished=True), tmp_path)
        assert view.finished is True
        assert zombie_reason(view) is None

    def test_missing_folder(self, tmp_path):
        view = inspect_task(make_task(), tmp_path / "nope")
        reason = zombie_reason(view)
        assert reason and "不存在" in reason

    def test_old_writes(self, tmp_path):
        folder = tmp_path / "ABC-123"
        folder.mkdir()
        f = folder / "a.mp4.part"
        f.write_bytes(b"x" * 10)
        age(f, 100)
        view = inspect_task(make_task(), tmp_path)
        reason = zombie_reason(view)
        assert reason and "100.0 小时" in reason

    def test_recent_writes_alive(self, tmp_path):
        folder = tmp_path / "ABC-123"
        folder.mkdir()
        (folder / "a.mp4.part").write_bytes(b"x")
        view = inspect_task(make_task(), tmp_path)
        assert zombie_reason(view) is None

    def test_custom_threshold(self, tmp_path):
        folder = tmp_path / "ABC-123"
        folder.mkdir()
        f = folder / "a.mp4.part"
        f.write_bytes(b"x")
        age(f, 10)
        view = inspect_task(make_task(), tmp_path)
        assert zombie_reason(view, idle_hours=24) is None
        assert zombie_reason(view, idle_hours=8) is not None

    def test_rounding_boundary_not_pruned_early(self, tmp_path):
        """23.96h 不能因为四舍五入变成 24.0h 就被判僵尸。"""
        folder = tmp_path / "ABC-123"
        folder.mkdir()
        f = folder / "a.mp4.part"
        f.write_bytes(b"x")
        age(f, 23.96)
        view = inspect_task(make_task(), tmp_path)
        assert zombie_reason(view, idle_hours=24) is None

    def test_invalid_name_never_zombie(self, tmp_path):
        view = inspect_task(make_task(name="../x"), tmp_path)
        assert zombie_reason(view) is None

    def test_default_threshold(self):
        assert DEFAULT_IDLE_HOURS == 24.0


class TestTaskChanged:
    def test_more_bytes(self):
        assert task_changed(make_task(), make_task(completeSize=300)) is True

    def test_finished_after(self):
        assert task_changed(make_task(), make_task(isFinished=True)) is True

    def test_unchanged(self):
        assert task_changed(make_task(), make_task()) is False


class TestFormatting:
    def test_line_contains_fields(self, tmp_path):
        view = inspect_task(make_task(), tmp_path)
        line = format_task_line(view, "原因")
        assert "192" in line and "25.00%" in line and "原因" in line


# ── ZSpaceClient 请求参数 ───────────────────────────────────────────────────


class FakeNas:
    def __init__(self, responses=None):
        self.calls = []
        self._responses = list(responses or [])

    async def post(self, path, body=None, as_form=True):  # noqa: ANN001
        self.calls.append((path, dict(body or {}), as_form))
        if self._responses:
            return self._responses.pop(0)
        return {"code": "200", "data": {"list": [], "total": 0}}


def make_client(nas: FakeNas) -> ZSpaceClient:
    client = ZSpaceClient(lambda: None)

    async def _ensure_client():
        return nas

    client._ensure_client = _ensure_client  # type: ignore[attr-defined]
    return client


class TestClientRequests:
    def test_list_default(self):
        nas = FakeNas()
        asyncio.run(make_client(nas).list_downloads())
        assert nas.calls == [("/downloader/list", {}, True)]

    def test_list_only_loading(self):
        nas = FakeNas()
        asyncio.run(make_client(nas).list_downloads(only_loading=True))
        assert nas.calls == [("/downloader/list", {"type": "loading"}, True)]

    def test_list_all_tasks_requests_full_size(self):
        nas = FakeNas(
            responses=[
                {"code": "200", "data": {"list": [], "total": 169}},
                {"code": "200", "data": {"list": [{"id": "1"}], "total": 1}},
            ]
        )
        res = asyncio.run(make_client(nas).list_downloads(all_tasks=True))
        assert nas.calls[1][1] == {"size": "219"}
        assert res["data"]["list"] == [{"id": "1"}]

    def test_list_all_tasks_retries_when_truncated(self):
        """任务数在两次请求之间变多、返回被截断 → 再要一次更大的窗口。"""
        nas = FakeNas(
            responses=[
                {"code": "200", "data": {"list": [], "total": 5}},
                {"code": "200", "data": {"list": [{"id": str(i)} for i in range(5)], "total": 10}},
                {"code": "200", "data": {"list": [{"id": str(i)} for i in range(10)], "total": 10}},
            ]
        )
        res = asyncio.run(make_client(nas).list_downloads(all_tasks=True))
        assert len(nas.calls) == 3
        assert nas.calls[2][1] == {"size": "210"}
        assert len(res["data"]["list"]) == 10

    def test_list_tasks_unwrap(self):
        nas = FakeNas(responses=[{"code": "200", "data": {"list": [{"id": "7"}]}}])
        assert asyncio.run(make_client(nas).list_tasks()) == [{"id": "7"}]

    def test_list_tasks_error_returns_empty(self):
        nas = FakeNas(responses=[{"code": "N202003", "msg": "参数错误"}])
        assert asyncio.run(make_client(nas).list_tasks()) == []

    def test_delete_task_form_fields(self):
        nas = FakeNas(responses=[{"code": "200"}])
        res = asyncio.run(make_client(nas).delete_task("192"))
        assert nas.calls == [("/downloader/del", {"id": "192", "type": "bt"}, True)]
        assert res["code"] == "200"

    def test_delete_task_custom_type(self):
        nas = FakeNas()
        asyncio.run(make_client(nas).delete_task(42, task_type="http"))
        assert nas.calls[0][1] == {"id": "42", "type": "http"}


# ── CLI 防护 ────────────────────────────────────────────────────────────────


class TestCliGuards:
    def test_negative_hours_rejected_by_parser(self):
        with pytest.raises(SystemExit):
            zspace_tasks.parse_args(["prune", "--hours", "-1"])

    def test_zero_hours_rejected(self):
        with pytest.raises(SystemExit):
            zspace_tasks.parse_args(["prune", "--hours", "0"])

    def test_positive_hours_accepted(self):
        args = zspace_tasks.parse_args(["prune", "--hours", "8"])
        assert args.hours == 8.0

    def test_download_root_prefers_existing_local_path(self, tmp_path, monkeypatch):
        settings = argparse.Namespace(
            local_download_path=str(tmp_path), zspace_download_path="/sata11/nope"
        )
        args = argparse.Namespace(download_root=None)
        assert zspace_tasks._download_root(args, settings) == tmp_path

    def test_download_root_errors_when_unavailable(self, tmp_path):
        settings = argparse.Namespace(
            local_download_path=str(tmp_path / "missing"),
            zspace_download_path="/sata11/nope",
        )
        args = argparse.Namespace(download_root=None)
        with pytest.raises(SystemExit):
            zspace_tasks._download_root(args, settings)

    def test_client_allows_creds_without_enabled_flag(self):
        cfg = argparse.Namespace(
            host="192.168.1.10",
            user="u",
            password="p",
            enabled=False,
        )

        class Store:
            def get(self):
                return cfg

        class FakeZSpaceClient:
            def __init__(self, get_config):
                self.get_config = get_config

        original_store, original_client = zspace_tasks.ZSpaceConfigStore, zspace_tasks.ZSpaceClient
        try:
            zspace_tasks.ZSpaceConfigStore = lambda settings: Store()  # type: ignore[assignment]
            zspace_tasks.ZSpaceClient = FakeZSpaceClient  # type: ignore[assignment]
            client = asyncio.run(zspace_tasks._client(argparse.Namespace()))
            assert isinstance(client, FakeZSpaceClient)
        finally:
            zspace_tasks.ZSpaceConfigStore = original_store  # type: ignore[assignment]
            zspace_tasks.ZSpaceClient = original_client  # type: ignore[assignment]
