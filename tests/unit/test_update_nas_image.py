"""``javlibraryscrapy.cli.update_nas_image`` 的离线单元测试。

只覆盖纯函数（容器选择、任务状态、端口推断等），不访问 NAS。

运行：
    uv run pytest tests/unit/test_update_nas_image.py -v
"""

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.cli.update_nas_image import (  # noqa: E402
    PULL_COMPLETED,
    UpdateError,
    _container_name,
    _detect_port,
    _find_local_image,
    _image_digest,
    _image_matches,
    _login_error_message,
    _normalize_device_id,
    _revision,
    _safe_text,
    _select_container,
    _task_is_active,
    _task_progress,
    _trigger_update,
)

IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"


def _container(name: str, image: str = IMAGE, **extra) -> dict:
    return {"Names": [f"/{name}"], "Image": image, **extra}


def test_container_name_strips_leading_slash():
    assert _container_name(_container("gallery")) == "gallery"


def test_select_container_by_name():
    containers = [_container("other"), _container("gallery")]
    assert _container_name(_select_container(containers, "gallery", IMAGE)) == "gallery"


def test_select_container_auto_unique_match():
    containers = [_container("other", "redis:latest"), _container("gallery")]
    assert _container_name(_select_container(containers, None, IMAGE)) == "gallery"


def test_select_container_ambiguous_requires_name():
    containers = [_container("a"), _container("b")]
    with pytest.raises(UpdateError, match="--container"):
        _select_container(containers, None, IMAGE)


def test_select_container_missing_raises():
    with pytest.raises(UpdateError, match="找不到容器"):
        _select_container([_container("a")], "nope", IMAGE)


def test_find_local_image_and_revision():
    images = [
        {"RepoTags": ["redis:latest"], "Id": "sha256:1"},
        {
            "RepoTags": [IMAGE],
            "Id": "sha256:2",
            "Labels": {"org.opencontainers.image.revision": "7b015c6"},
        },
    ]
    image = _find_local_image(images, IMAGE)
    assert image is not None
    assert image["Id"] == "sha256:2"
    assert _revision(image) == "7b015c6"
    assert _find_local_image(images, "missing:latest") is None


def test_task_terminal_statuses():
    assert _task_is_active({"status": "Downloading"}) is True
    assert _task_is_active({"status": "Pulling"}) is True
    assert _task_is_active({"status": "===Pull Completed==="}) is False
    assert _task_is_active({"status": "===Pull Cancelled==="}) is False
    assert _task_is_active({"status": "Error"}) is False


def test_task_progress_parses_json_and_falls_back():
    task = {"progress": '{"progress": "[===>] 1MB/2MB"}'}
    assert _task_progress(task) == "[===>] 1MB/2MB"
    assert _task_progress({"progress": "plain text"}) == "plain text"
    assert _task_progress({"progress": None}) == ""


def test_task_progress_escapes_control_sequences():
    assert _task_progress({"progress": "a\x1b[31mred"}) == "a\\x1b[31mred"
    assert _safe_text("ok\nnext") == "ok\\x0anext"


def test_image_digest_matches_repository():
    item = {
        "Id": "sha256:abc",
        "RepoDigests": [
            "ghcr.io/izumihoshi/javlibraryscrapy@sha256:deadbeef",
            "other/repo@sha256:other",
        ],
    }
    assert _image_digest(item, IMAGE) == "sha256:deadbeef"
    assert _image_digest({}, IMAGE) == ""


def test_detect_port_from_mapping_or_override():
    container = {
        "Ports": [
            {"PrivatePort": 80, "PublicPort": 8080, "Type": "tcp"},
            {"PrivatePort": 8000, "PublicPort": 8123, "Type": "tcp"},
        ]
    }
    assert _detect_port(container, None) == 8123
    assert _detect_port(container, 9000) == 9000
    assert _detect_port({}, None) == 8000


def test_normalize_device_id_accepts_optional_32_hex():
    valid = "0123456789abcdef0123456789abcdef"
    assert _normalize_device_id(valid) == valid
    assert _normalize_device_id(valid + "  # comment") == valid
    assert _normalize_device_id("  ") == ""
    assert _normalize_device_id("   # 注释") == ""
    with pytest.raises(UpdateError, match="ZSPACE_DEVICE_ID"):
        _normalize_device_id("not-32-hex")


def test_login_error_message_uses_zspace_env_names():
    message = _login_error_message(
        RuntimeError("请贴到 .env 的 NAS_DEVICE_ID=；检查 NAS_USER / NAS_PASSWORD")
    )
    assert "ZSPACE_DEVICE_ID" in message
    assert "NAS_DEVICE_ID" not in message
    assert "ZSPACE_USER" in message
    assert "NAS_USER" not in message


def test_image_matches_checks_id_and_digest():
    repo = IMAGE.rsplit(":", 1)[0]
    expected = {
        "Id": "sha256:1",
        "RepoDigests": [f"{repo}@sha256:aaa"],
    }
    same = {
        "Id": "sha256:1",
        "RepoDigests": [f"{repo}@sha256:aaa"],
    }
    other_digest = {
        "Id": "sha256:1",
        "RepoDigests": [f"{repo}@sha256:bbb"],
    }
    other_id = {
        "Id": "sha256:2",
        "RepoDigests": [f"{repo}@sha256:aaa"],
    }
    assert _image_matches(expected, same, IMAGE) is True
    assert _image_matches(expected, other_digest, IMAGE) is False
    assert _image_matches(expected, other_id, IMAGE) is False
    assert _image_matches(expected, None, IMAGE) is False


class _FakeApi:
    def __init__(self, tasks):
        self.tasks = tasks
        self.updated = None

    async def update_image(self, image, containers):
        self.updated = (image, containers)

    async def pull_tasks(self):
        return list(self.tasks)


def test_trigger_update_does_not_adopt_existing_active_task():
    api = _FakeApi([{"id": "1", "image_name": IMAGE, "status": "Pulling"}])
    with pytest.raises(UpdateError, match="没有发现本次触发的新镜像下载任务"):
        asyncio.run(
            _trigger_update(
                api,
                IMAGE,
                ["gallery"],
                {"1"},
                task_wait=0,
                deadline=time.monotonic() + 5,
                poll=0,
            )
        )
    assert api.updated == (IMAGE, ["gallery"])


def test_trigger_update_selects_new_task():
    api = _FakeApi(
        [
            {"id": "1", "image_name": IMAGE, "status": "Pulling"},
            {
                "id": "2",
                "image_name": IMAGE,
                "status": PULL_COMPLETED,
                "progress": "Status: Image is up to date",
            },
        ]
    )
    task = asyncio.run(
        _trigger_update(
            api,
            IMAGE,
            ["gallery"],
            {"1"},
            task_wait=1,
            deadline=time.monotonic() + 5,
            poll=0,
        )
    )
    assert task["id"] == "2"
