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

from javlibraryscrapy.cli.update_nas_image_incremental import (  # noqa: E402
    UpdateError,
    _create_context_tar,
    _detect_port_binding,
    _image_repo,
    _local_image_tag,
    _normalize_image_ref,
    _parse_ssh_credentials_text,
    _remaining_image_tags,
    _render_overlay_dockerfile,
    _render_switch_script,
    _rollback_tag,
    _short_sha,
)

IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"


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


def test_detect_port_binding_and_override():
    container = {
        "HostConfig": {
            "PortBindings": {
                "8000/tcp": [{"HostIp": "192.168.0.47", "HostPort": "18000"}]
            }
        }
    }
    assert _detect_port_binding(container) == ("192.168.0.47", 18000)
    assert _detect_port_binding(container, override_host_port=9000) == ("192.168.0.47", 9000)
    assert _detect_port_binding({}) == ("", 8000)
    with pytest.raises(UpdateError, match="--port"):
        _detect_port_binding(container, override_host_port=0)


def test_switch_script_contains_expected_mounts_and_rollback():
    script = _render_switch_script(
        container="gallery",
        new_image="repo:local-abc1234",
        target_image="repo:latest",
        old_image_id="sha256:old",
        backup_name="gallery-old-1",
        env_file="/tmp/gallery.env",
        port_arg="8000:8000",
    )
    assert "set -euo pipefail" in script
    assert 'docker tag "$NEW_IMAGE_TAG" "$TARGET_IMAGE"' in script
    assert "--volumes-from \"$BACKUP_NAME\"" in script
    assert "--env-file \"$ENV_FILE\"" in script
    assert "--restart always" in script
    assert "ROLLED_BACK" in script
    assert "{{range .Config.Env}}" in script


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
    )
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True, text=True)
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
    )
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repo, text=True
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
