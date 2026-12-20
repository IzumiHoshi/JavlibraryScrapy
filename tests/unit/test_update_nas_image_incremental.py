"""``update_nas_image_incremental`` 的离线单元测试。"""

from __future__ import annotations

import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

import javlibraryscrapy.cli.update_nas_image_incremental as inc
from javlibraryscrapy.cli.update_nas_image_incremental import (  # noqa: E402
    ContainerSwitch,
    RemoteResult,
    SshConfig,
    UpdateError,
    _active_pull_tasks_for,
    _assert_no_active_pull_tasks,
    _build_parser,
    _container_run_args,
    _create_context_tar,
    _image_repo,
    _local_image_tag,
    _normalize_image_ref,
    _parse_ssh_credentials_text,
    _port_publish_args,
    _remaining_image_tags,
    _render_health_check_script,
    _render_overlay_dockerfile,
    _render_switch_script,
    _restart_policy,
    _rollback_container,
    _rollback_tag,
    _short_sha,
)

IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"


def _switch_context(restart_policy: str = "on-failure:4") -> ContainerSwitch:
    return ContainerSwitch(
        container="gallery",
        backup_name="gallery-old-1",
        old_image_id="sha256:old",
        target_image="repo:latest",
        old_restart_policy=restart_policy,
    )


def test_image_repo_and_tags():
    assert _image_repo(IMAGE) == "ghcr.io/izumihoshi/javlibraryscrapy"
    assert _image_repo("ghcr.io/izumihoshi/javlibraryscrapy") == "ghcr.io/izumihoshi/javlibraryscrapy"
    assert _short_sha("f88d33ce79440ad247014257427291295db2b498") == "f88d33c"
    assert _local_image_tag(IMAGE, "f88d33ce79440ad247014257427291295db2b498") == (
        "ghcr.io/izumihoshi/javlibraryscrapy:local-f88d33c"
    )
    assert _rollback_tag(IMAGE, "7b015c6d976895d3978037197613b2974e770ade", "20261218-010000") == (
        "ghcr.io/izumihoshi/javlibraryscrapy:rollback-20261218-010000-7b015c6"
    )
    assert _rollback_tag(IMAGE, "", "20261218-010000") == (
        "ghcr.io/izumihoshi/javlibraryscrapy:rollback-20261218-010000-unknown"
    )


def test_remaining_image_tags_ignore_target_and_temporary_base():
    tags = [IMAGE, "ghcr.io/izumihoshi/javlibraryscrapy:ovlbase-abc", "ghcr.io/izumihoshi/javlibraryscrapy:local-old"]
    assert _remaining_image_tags(
        tags,
        target_image=IMAGE,
        temporary_tag="ghcr.io/izumihoshi/javlibraryscrapy:ovlbase-abc",
    ) == ["ghcr.io/izumihoshi/javlibraryscrapy:local-old"]
    assert _remaining_image_tags(
        [IMAGE, "ghcr.io/izumihoshi/javlibraryscrapy:ovlbase-abc"],
        target_image=IMAGE,
        temporary_tag="ghcr.io/izumihoshi/javlibraryscrapy:ovlbase-abc",
    ) == []


def test_normalize_image_ref():
    assert _normalize_image_ref("ghcr.io/a/b") == "ghcr.io/a/b:latest"
    assert _normalize_image_ref("ghcr.io/a/b:v1") == "ghcr.io/a/b:v1"
    with pytest.raises(UpdateError, match="digest"):
        _normalize_image_ref("ghcr.io/a/b@sha256:deadbeef")


def test_overlay_dockerfile_has_clean_copy_steps():
    text = _render_overlay_dockerfile("ghcr.io/a/b:base")
    assert text.startswith("FROM ghcr.io/a/b:base\n")
    assert "RUN rm -rf /app/src /app/scripts" in text
    assert "COPY src ./src" in text
    assert "COPY scripts ./scripts" in text


def test_parse_ssh_credentials_file():
    assert _parse_ssh_credentials_text("alice\nsecret\n") == ("alice", "secret")
    assert _parse_ssh_credentials_text("\n alice \n\n secret \n") == ("alice", "secret")
    with pytest.raises(UpdateError, match="两行"):
        _parse_ssh_credentials_text("only-user\n")


def test_container_run_args_preserve_non_default_host_config():
    container = {
        "HostConfig": {
            "RestartPolicy": {"Name": "on-failure", "MaximumRetryCount": 7},
            "ShmSize": 2147483648,
            "LogConfig": {
                "Type": "syslog",
                "Config": {"tag": "gallery", "syslog-address": "udp://loghost:514"},
            },
            "NetworkMode": "gallery-net",
            "PortBindings": {
                "8000/tcp": [
                    {"HostIp": "192.168.0.47", "HostPort": "18000"},
                    {"HostIp": "::", "HostPort": "18000"},
                ],
                "9000/udp": [{"HostIp": "", "HostPort": "19000"}],
                "9999/tcp": [{"HostIp": "", "HostPort": ""}],
            },
        }
    }
    assert _container_run_args(container) == [
        "--restart=on-failure:7",
        "--shm-size=2147483648",
        "--log-driver=syslog",
        "--log-opt=syslog-address=udp://loghost:514",
        "--log-opt=tag=gallery",
        "--network=gallery-net",
        "--publish=192.168.0.47:18000:8000/tcp",
        "--publish=[::]:18000:8000/tcp",
        "--publish=19000:9000/udp",
        "--publish=9999/tcp",
    ]


@pytest.mark.parametrize(
    ("policy", "expected"),
    [
        ({}, "no"),
        ({"Name": "always"}, "always"),
        ({"Name": "unless-stopped"}, "unless-stopped"),
        ({"Name": "on-failure", "MaximumRetryCount": 0}, "on-failure"),
        ({"Name": "on-failure", "MaximumRetryCount": 4}, "on-failure:4"),
    ],
)
def test_restart_policy_preserves_name_and_retry_limit(policy, expected):
    assert _restart_policy({"HostConfig": {"RestartPolicy": policy}}) == expected


def test_port_override_changes_only_application_bindings():
    container = {
        "HostConfig": {
            "PortBindings": {
                "8000/tcp": [{"HostIp": "192.168.0.47", "HostPort": "18000"}],
                "9000/udp": [{"HostIp": "", "HostPort": "19000"}],
            }
        }
    }
    assert _port_publish_args(container, override_host_port=9000) == [
        "--publish=192.168.0.47:9000:8000/tcp",
        "--publish=19000:9000/udp",
    ]


def test_unpublished_container_does_not_gain_default_port_mapping():
    container = {"HostConfig": {"NetworkMode": "bridge", "PortBindings": {}}}
    assert _port_publish_args(container) == []
    assert _port_publish_args(container, override_host_port=9000) == [
        "--publish=9000:8000/tcp"
    ]
    with pytest.raises(UpdateError, match="--port"):
        _port_publish_args(container, override_host_port=0)
    with pytest.raises(UpdateError, match="--port"):
        _port_publish_args(container, override_host_port=65536)


@pytest.mark.parametrize("network_mode", ["host", "none", "container:database"])
def test_network_modes_without_publishing_reject_port_override(network_mode):
    container = {
        "HostConfig": {
            "NetworkMode": network_mode,
            "PortBindings": {
                "8000/tcp": [{"HostIp": "", "HostPort": "18000"}],
            },
        }
    }
    assert _port_publish_args(container) == []
    with pytest.raises(UpdateError, match="--port"):
        _port_publish_args(container, override_host_port=9000)


def test_switch_script_uses_inspected_config_and_restores_old_restart_policy():
    script = _render_switch_script(
        switch=_switch_context(),
        new_image="repo:local-abc1234",
        env_file="/tmp/gallery.env",
        run_args=[
            "--restart=on-failure:4",
            "--shm-size=2147483648",
            "--log-driver=syslog",
            "--log-opt=tag=my gallery",
            "--publish=18000:8000/tcp",
        ],
    )
    assert "set -euo pipefail" in script
    assert 'docker tag "$NEW_IMAGE_TAG" "$TARGET_IMAGE"' in script
    assert '"${DOCKER_CONFIG_ARGS[@]}"' in script
    assert "--restart=on-failure:4" in script
    assert "--shm-size=2147483648" in script
    assert "--log-driver=syslog" in script
    assert "'--log-opt=tag=my gallery'" in script
    assert "--publish=18000:8000/tcp" in script
    assert "--restart always" not in script
    assert "--shm-size=1g" not in script
    assert "--log-driver json-file" not in script
    assert '--volumes-from "$BACKUP_NAME"' in script
    assert '--env-file "$ENV_FILE"' in script
    assert 'docker update --restart="$OLD_RESTART_POLICY" "$BACKUP_NAME"' in script
    assert "ROLLED_BACK" in script
    assert "{{range .Config.Env}}" in script


def test_health_check_runs_inside_container_network_namespace():
    script = _render_health_check_script("gallery", 30)
    assert "docker exec gallery" in script
    assert "/app/.venv/bin/python -c" in script
    assert "http.client" in script
    assert "127.0.0.1" in script
    assert "/api/movies" in script
    assert "curl " not in script


class _SuccessfulSsh:
    def __init__(self):
        self.commands = []

    def run(self, command, **_kwargs):
        self.commands.append(command)
        return RemoteResult(returncode=0, stdout="", stderr="")


def test_rollback_restores_original_restart_policy():
    ssh = _SuccessfulSsh()
    problems = _rollback_container(ssh, _switch_context("on-failure:4"))
    assert problems == []
    assert "docker update --restart=on-failure:4 gallery-old-1" in ssh.commands
    assert not any("--restart=always" in command for command in ssh.commands)


def test_create_context_tar_uses_committed_snapshot_only(tmp_path: Path):
    repo = tmp_path / "repo"
    (repo / "src" / "javlibraryscrapy").mkdir(parents=True)
    (repo / "scripts").mkdir()
    (repo / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (repo / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (repo / "README.md").write_text("# demo\n", encoding="utf-8")
    (repo / "src" / "javlibraryscrapy" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "scripts" / "tool.py").write_text("print('ok')\n", encoding="utf-8")

    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "init"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    subprocess.run(
        ["git", "add", "."],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "init",
        ],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        text=True,
        encoding="utf-8",
    ).strip()
    (repo / "src" / "uncommitted.txt").write_text("should not be packed", encoding="utf-8")

    dest = tmp_path / "context.tar.gz"
    _create_context_tar(commit, "ghcr.io/a/b:base", dest, repo_root=repo)

    with tarfile.open(dest) as tf:
        names = set(tf.getnames())
        assert "Dockerfile" in names
        assert "pyproject.toml" in names
        assert "src/javlibraryscrapy/__init__.py" in names
        assert "scripts/tool.py" in names
        assert "src/uncommitted.txt" not in names
        dockerfile = tf.extractfile("Dockerfile").read().decode("utf-8")
    assert "FROM ghcr.io/a/b:base" in dockerfile
    assert "COPY src ./src" in dockerfile


def test_active_pull_tasks_match_repository_and_skip_finished_tasks():
    tasks = [
        {"id": "1", "image_name": IMAGE, "status": "Downloading"},
        {"id": "2", "image_name": "ghcr.io/izumihoshi/javlibraryscrapy:sha-abc1234", "status": "Pulling"},
        {"id": "3", "image_name": IMAGE, "status": "===Pull Completed==="},
        {"id": "4", "image_name": IMAGE, "status": "Error"},
        {"id": "5", "image_name": "ghcr.io/izumihoshi/other:latest", "status": "Downloading"},
        {"id": "6", "image_name": "ghcr.io/izumihoshi/javlibraryscrapy-extra:latest", "status": "Downloading"},
        {"id": "7", "image_name": "", "status": "Downloading"},
    ]
    assert [task["id"] for task in _active_pull_tasks_for(IMAGE, tasks)] == ["1", "2"]


def test_pull_task_guard_passes_when_nothing_is_running(monkeypatch, capsys):
    monkeypatch.setattr(
        inc,
        "_fetch_pull_tasks",
        lambda: [{"id": "3", "image_name": IMAGE, "status": "===Pull Completed==="}],
    )
    _assert_no_active_pull_tasks(IMAGE)
    assert "没有进行中的镜像更新任务" in capsys.readouterr().out


def test_pull_task_guard_stops_on_active_task(monkeypatch):
    monkeypatch.setattr(
        inc,
        "_fetch_pull_tasks",
        lambda: [
            {"id": "9", "image_name": IMAGE, "status": "Downloading", "progress": "31MB/760MB"}
        ],
    )
    with pytest.raises(UpdateError, match="仍在进行：任务 9（31MB/760MB）"):
        _assert_no_active_pull_tasks(IMAGE)


def test_pull_task_guard_stops_when_query_fails(monkeypatch):
    def _boom():
        raise RuntimeError("login failed")

    monkeypatch.setattr(inc, "_fetch_pull_tasks", _boom)
    with pytest.raises(UpdateError, match="无法确认.*--skip-pull-task-check"):
        _assert_no_active_pull_tasks(IMAGE)


class _AlreadyCurrentSession:
    """极简 RemoteSession 替身：容器已是目标提交，``_run`` 会在切换前返回。"""

    def __init__(self, _config):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_run_checks_pull_tasks_unless_skipped(monkeypatch):
    checked = []
    commit = inc._resolve_commit("HEAD")
    monkeypatch.setattr(inc, "_assert_no_active_pull_tasks", checked.append)
    monkeypatch.setattr(inc, "_load_ssh_config", lambda: SshConfig("nas", 22, "user", "pw"))
    monkeypatch.setattr(inc, "RemoteSession", _AlreadyCurrentSession)
    monkeypatch.setattr(inc, "_inspect_container", lambda ssh, name: {"Image": "sha256:old"})
    monkeypatch.setattr(
        inc, "_image_labels", lambda ssh, image_id: {inc.IMAGE_REVISION_LABEL: commit}
    )

    assert inc._run(_build_parser().parse_args([])) == 0
    assert checked == [IMAGE]
    assert inc._run(_build_parser().parse_args(["--skip-pull-task-check"])) == 0
    assert checked == [IMAGE]
