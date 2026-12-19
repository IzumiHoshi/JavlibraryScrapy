"""在 NAS 上增量更新画廊镜像（不重新拉 GHCR 的完整镜像）。

流程：
0. 通过极空间 Docker 接口确认 NAS 上没有该镜像进行中的「更新镜像」任务
   （有则中止；``--skip-pull-task-check`` 可跳过这项检查）；
1. ``git archive`` 打包本地 ``HEAD``（可用 ``--ref`` 指定）的
   ``pyproject.toml / uv.lock / README.md / src / scripts``；
2. 通过 SSH 上传到 NAS，以当前容器镜像（或用 ``--base-image`` 指定）为基镜像，
   在 NAS 本地 ``docker build`` 一层新源码（不联网、不执行 uv sync）；
3. 校验新镜像可导入 ``javlibraryscrapy.server.app``；
4. 用新镜像重建 ``javlibraryscrapy-gallery`` 容器，保留原 env、挂载、
   端口、重启策略、shm 和日志配置；
5. 探活 ``/api/movies``，失败自动回滚旧容器；
6. 成功后删除旧容器备份，旧镜像保留原标签或创建 ``rollback-`` 回滚标签。

限制：只覆盖代码，不会安装新的 Python / 浏览器依赖。若新版本改了依赖，
需要先把依赖放进基镜像（例如先在可以联网的环境构建官方镜像）。

依赖：``paramiko``（dependency-group ``deploy``），通过 ``uv run --group deploy``
运行。SSH 凭据优先读 ``NAS_SSH_USER / NAS_SSH_PASSWORD``，否则读凭据文件
（默认 ``~/scripts/nas_ssh_pass.txt``，第一行用户名，第二行密码；
可用 ``NAS_SSH_PASSWORD_FILE`` 指定）。需要 NAS 账号有 sudo 权限。

极空间的「更新镜像」任务（``Update-NasGalleryImage.ps1`` 或 Docker 界面触发）在下载
完成后会重建容器；若在它下载期间做增量切换，任务完成时会把刚切换好的容器删除而
不重建。所以默认先查询极空间的镜像拉取任务列表，发现同一仓库的任务尚未结束就中止。
查询使用 ``.env`` 里的 ``ZSPACE_HOST / ZSPACE_USER / ZSPACE_PASSWORD``。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional, Tuple

from dotenv import load_dotenv

from javlibraryscrapy._paths import REPO_ROOT

DEFAULT_IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"
DEFAULT_CONTAINER = "javlibraryscrapy-gallery"
DEFAULT_SSH_PORT = 18188
DEFAULT_SSH_PASSFILE = "~/scripts/nas_ssh_pass.txt"
DEFAULT_HEALTH_TIMEOUT = 90
CONTAINER_APP_PORT = 8000
BUILD_TIMEOUT = 600
SWITCH_TIMEOUT = 180
IMAGE_REVISION_LABEL = "org.opencontainers.image.revision"
IMAGE_CREATED_LABEL = "org.opencontainers.image.created"


class UpdateError(RuntimeError):
    """可预期的更新失败（直接打印给用户）。"""


@dataclass
class RemoteResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SshConfig:
    host: str
    port: int
    user: str
    password: str = field(repr=False)


@dataclass(frozen=True)
class ContainerSwitch:
    """一次容器切换及其回滚所需的稳定上下文。"""

    container: str
    backup_name: str
    old_image_id: str
    target_image: str
    old_restart_policy: str


# --------------------------------------------------------------------------- #
# 纯函数 / 本机侧工具
# --------------------------------------------------------------------------- #
_CONTROL_CHARS = frozenset({*range(0x20), *range(0x7F, 0xA0)})


def _safe_text(text: str) -> str:
    """保留换行/制表符，转义其它控制字符。"""
    return "".join(
        ch
        if ch in "\n\t" or (ord(ch) >= 0x20 and ord(ch) not in _CONTROL_CHARS)
        else f"\\x{ord(ch):02x}"
        for ch in str(text)
    )


def _image_repo(image: str) -> str:
    """去掉镜像 tag / digest，只留 repository。"""
    image = image.split("@", 1)[0]
    slash = image.rfind("/")
    colon = image.rfind(":")
    return image[:colon] if colon > slash else image


def _normalize_image_ref(image: str) -> str:
    """校验并补全目标镜像引用（没有 tag 时补 :latest）。"""
    image = (image or "").strip()
    if not image:
        raise UpdateError("目标镜像不能为空")
    if "@" in image:
        raise UpdateError("--image 必须是带 tag 的镜像引用，不能使用 digest")
    repo = _image_repo(image)
    if image == repo:
        return f"{repo}:latest"
    return image


def _short_sha(commit: str) -> str:
    return commit[:7]


def _local_image_tag(image: str, commit: str) -> str:
    return f"{_image_repo(image)}:local-{_short_sha(commit)}"


def _remaining_image_tags(
    tags: List[str],
    *,
    target_image: str,
    temporary_tag: str,
) -> List[str]:
    """排除目标标签和本次构建用的临时基标签后，旧镜像仍保留的标签。"""
    ignored = {target_image, temporary_tag}
    return [tag for tag in tags if tag not in ignored]


def _rollback_tag(image: str, old_revision: str, stamp: str) -> str:
    revision = (old_revision or "").strip().lower()
    part = revision[:7] if re.fullmatch(r"[0-9a-f]{7,40}", revision) else "unknown"
    return f"{_image_repo(image)}:rollback-{stamp}-{part}"


def _render_overlay_dockerfile(base_tag: str) -> str:
    if not base_tag or any(ch.isspace() for ch in base_tag):
        raise UpdateError("基础镜像 tag 不能包含空白")
    # 先删旧源码目录，避免仓库里已删掉的模块在增量镜像里残留。
    return (
        f"FROM {base_tag}\n"
        "RUN rm -rf /app/src /app/scripts\n"
        "COPY pyproject.toml uv.lock README.md ./\n"
        "COPY src ./src\n"
        "COPY scripts ./scripts\n"
    )


def _parse_ssh_credentials_text(text: str) -> Tuple[str, str]:
    """凭据文件格式：忽略空行，第一行用户名、第二行密码。"""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) < 2:
        raise UpdateError(
            "SSH 凭据文件需要两行：第一行用户名、第二行密码"
        )
    return lines[0], lines[1]


def _restart_policy(container: Dict[str, Any]) -> str:
    """把 inspect 的重启策略转换成 docker run/update 的参数值。"""
    host_config = container.get("HostConfig") or {}
    policy = host_config.get("RestartPolicy") or {}
    name = str(policy.get("Name") or "no").strip() or "no"
    if name != "on-failure":
        return name
    try:
        retries = int(policy.get("MaximumRetryCount") or 0)
    except (TypeError, ValueError) as exc:
        raise UpdateError("原容器的 MaximumRetryCount 不是整数") from exc
    if retries < 0:
        raise UpdateError("原容器的 MaximumRetryCount 不能为负数")
    return f"on-failure:{retries}" if retries else "on-failure"


def _port_publish_args(
    container: Dict[str, Any],
    override_host_port: Optional[int] = None,
) -> List[str]:
    """保留全部 PortBindings；没有发布端口时绝不擅自新增映射。"""
    if override_host_port is not None and not 1 <= override_host_port <= 65535:
        raise UpdateError("--port 必须在 1 到 65535 之间")

    host_config = container.get("HostConfig") or {}
    network_mode = str(host_config.get("NetworkMode") or "").strip()
    network_supports_publish = network_mode not in ("host", "none") and not (
        network_mode.startswith("container:")
    )
    if not network_supports_publish:
        if override_host_port is not None:
            raise UpdateError(f"--port 不能用于 {network_mode} 网络模式")
        return []

    bindings = host_config.get("PortBindings") or {}
    app_port = f"{CONTAINER_APP_PORT}/tcp"
    override_applied = False
    args: List[str] = []
    for container_port in sorted(bindings):
        entries = bindings[container_port] or []
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            host_ip = str(entry.get("HostIp") or "").strip()
            host_port = str(entry.get("HostPort") or "").strip()
            if container_port == app_port and override_host_port is not None:
                host_port = str(override_host_port)
                override_applied = True
            if host_ip:
                if ":" in host_ip and not host_ip.startswith("["):
                    host_ip = f"[{host_ip}]"
                published = f"{host_ip}:{host_port}:{container_port}"
            elif host_port:
                published = f"{host_port}:{container_port}"
            else:
                published = container_port
            args.append(f"--publish={published}")

    if override_host_port is not None and not override_applied:
        args.append(f"--publish={override_host_port}:{app_port}")
    return args


def _container_run_args(
    container: Dict[str, Any],
    override_host_port: Optional[int] = None,
) -> List[str]:
    """从 inspect 结果生成切换时需要保留的 Docker HostConfig 参数。"""
    host_config = container.get("HostConfig") or {}
    args = [f"--restart={_restart_policy(container)}"]

    shm_size = host_config.get("ShmSize")
    if shm_size is not None:
        try:
            shm_bytes = int(shm_size)
        except (TypeError, ValueError) as exc:
            raise UpdateError("原容器的 ShmSize 不是整数") from exc
        if shm_bytes < 0:
            raise UpdateError("原容器的 ShmSize 不能为负数")
        args.append(f"--shm-size={shm_bytes}")

    log_config = host_config.get("LogConfig") or {}
    log_driver = str(log_config.get("Type") or "").strip()
    if log_driver:
        args.append(f"--log-driver={log_driver}")
        for key, value in sorted((log_config.get("Config") or {}).items()):
            args.append(f"--log-opt={key}={value}")

    network_mode = str(host_config.get("NetworkMode") or "").strip()
    if network_mode and network_mode != "default":
        args.append(f"--network={network_mode}")
    args.extend(_port_publish_args(container, override_host_port))
    return args


def _render_switch_script(
    *,
    switch: ContainerSwitch,
    new_image: str,
    env_file: str,
    run_args: List[str],
) -> str:
    q = shlex.quote
    header = "\n".join(
        [
            "#!/usr/bin/env bash",
            "set -euo pipefail",
            f"CONTAINER={q(switch.container)}",
            f"NEW_IMAGE_TAG={q(new_image)}",
            f"TARGET_IMAGE={q(switch.target_image)}",
            f"OLD_IMAGE_ID={q(switch.old_image_id)}",
            f"BACKUP_NAME={q(switch.backup_name)}",
            f"OLD_RESTART_POLICY={q(switch.old_restart_policy)}",
            f"ENV_FILE={q(env_file)}",
            "DOCKER_CONFIG_ARGS=(",
            *(f"  {q(arg)}" for arg in run_args),
            ")",
            "",
        ]
    )
    body = r'''
docker inspect "$CONTAINER" >/dev/null
docker image inspect "$NEW_IMAGE_TAG" >/dev/null

umask 077
docker inspect "$CONTAINER" --format '{{range .Config.Env}}{{println .}}{{end}}' > "$ENV_FILE"
chmod 600 "$ENV_FILE"

if grep -n -v -E '(^$|=)' "$ENV_FILE" >/dev/null 2>&1; then
  rm -f "$ENV_FILE"
  echo "ENV_FILE_INVALID" >&2
  exit 1
fi

docker tag "$NEW_IMAGE_TAG" "$TARGET_IMAGE"
docker stop "$CONTAINER" >/dev/null
docker rename "$CONTAINER" "$BACKUP_NAME"
docker update --restart=no "$BACKUP_NAME" >/dev/null

if ! NEW_ID=$(docker run -d \
  --name "$CONTAINER" \
  "${DOCKER_CONFIG_ARGS[@]}" \
  --env-file "$ENV_FILE" \
  --volumes-from "$BACKUP_NAME" \
  "$TARGET_IMAGE"); then
  echo "NEW_CONTAINER_FAILED" >&2
  docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
  docker tag "$OLD_IMAGE_ID" "$TARGET_IMAGE" >/dev/null 2>&1 || true
  docker update --restart="$OLD_RESTART_POLICY" "$BACKUP_NAME" >/dev/null 2>&1 || true
  docker rename "$BACKUP_NAME" "$CONTAINER" >/dev/null 2>&1 || true
  docker start "$CONTAINER" >/dev/null 2>&1 || true
  rm -f "$ENV_FILE"
  echo "ROLLED_BACK" >&2
  exit 1
fi

rm -f "$ENV_FILE"
echo "NEW_CONTAINER_ID=$NEW_ID"
echo "OLD_BACKUP=$BACKUP_NAME"
'''
    return header + body


# --------------------------------------------------------------------------- #
# Git / 构建上下文
# --------------------------------------------------------------------------- #
def _resolve_commit(ref: str, repo_root: Path = REPO_ROOT) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except FileNotFoundError as exc:
        raise UpdateError("找不到 git 命令，无法生成源码快照") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise UpdateError(f"无法解析 git ref {ref!r}：{detail}")
    commit = proc.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise UpdateError(f"git rev-parse 返回了异常的提交哈希：{commit!r}")
    return commit


def _tracked_dirty(repo_root: Path = REPO_ROOT) -> bool:
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
    except OSError:
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _create_context_tar(
    commit: str,
    base_tag: str,
    dest: Path,
    repo_root: Path = REPO_ROOT,
) -> None:
    """用 git archive 生成干净构建上下文，并打成 tar.gz。"""
    with tempfile.TemporaryDirectory(prefix="jls_overlay_ctx_") as tmp:
        tmp_path = Path(tmp)
        source_tar = tmp_path / "source.tar"
        archive = subprocess.run(
            [
                "git",
                "archive",
                "--format=tar",
                "-o",
                str(source_tar),
                commit,
                "pyproject.toml",
                "uv.lock",
                "README.md",
                "src",
                "scripts",
            ],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        if archive.returncode != 0:
            detail = (archive.stderr or archive.stdout).strip()
            raise UpdateError(f"git archive 失败：{detail}")

        context_dir = tmp_path / "context"
        context_dir.mkdir()
        try:
            with tarfile.open(source_tar) as tf:
                members = []
                for member in tf.getmembers():
                    member_path = Path(member.name)
                    if member_path.is_absolute() or ".." in member_path.parts:
                        raise UpdateError(f"git archive 含有异常路径：{member.name}")
                    members.append(member)
                tf.extractall(context_dir, members=members)
        except (OSError, tarfile.TarError) as exc:
            raise UpdateError(f"解压 git archive 失败：{exc}") from exc

        for required in ("pyproject.toml", "uv.lock", "src"):
            if not (context_dir / required).exists():
                raise UpdateError(f"构建上下文缺少 {required}")

        dockerfile = _render_overlay_dockerfile(base_tag)
        (context_dir / "Dockerfile").write_bytes(dockerfile.encode("utf-8"))

        try:
            with tarfile.open(dest, "w:gz") as tf:
                for path in sorted(context_dir.rglob("*")):
                    if path.is_file() or path.is_symlink():
                        tf.add(
                            path,
                            arcname=path.relative_to(context_dir).as_posix(),
                            recursive=False,
                        )
        except OSError as exc:
            raise UpdateError(f"生成构建包失败：{exc}") from exc


def _render_build_script(
    *,
    base_image_id: str,
    base_tag: str,
    remote_tar: str,
    remote_ctx: str,
    local_tag: str,
    commit: str,
    created_at: str,
) -> str:
    q = shlex.quote
    revision_label = f"{IMAGE_REVISION_LABEL}={commit}"
    created_label = f"{IMAGE_CREATED_LABEL}={created_at}"
    return "\n".join(
        [
            "set -euo pipefail",
            f"docker tag {q(base_image_id)} {q(base_tag)}",
            f"rm -rf {q(remote_ctx)}",
            f"mkdir -p {q(remote_ctx)}",
            f"tar -xzf {q(remote_tar)} -C {q(remote_ctx)}",
            (
                "docker build --pull=false "
                f"--label {q(revision_label)} "
                f"--label {q(created_label)} "
                f"-t {q(local_tag)} {q(remote_ctx)}"
            ),
            "",
        ]
    )


def _render_import_verify_command(local_tag: str) -> str:
    code = "import javlibraryscrapy, javlibraryscrapy.server.app; print(javlibraryscrapy.__file__)"
    return (
        "docker run --rm --entrypoint /app/.venv/bin/python "
        f"{shlex.quote(local_tag)} -c {shlex.quote(code)}"
    )


# --------------------------------------------------------------------------- #
# SSH
# --------------------------------------------------------------------------- #
def _import_paramiko():
    try:
        import paramiko  # noqa: PLC0415
    except ImportError as exc:
        raise UpdateError(
            "缺少 paramiko：请用 `uv run --group deploy python -m "
            "javlibraryscrapy.cli.update_nas_image_incremental` 运行，"
            "或先 `uv sync --group deploy`"
        ) from exc
    return paramiko


def _load_ssh_config() -> SshConfig:
    load_dotenv(REPO_ROOT / ".env", override=False)
    host = (os.getenv("NAS_SSH_HOST") or os.getenv("ZSPACE_HOST") or "192.168.0.47").strip()
    host = host.split("#", 1)[0].strip()
    if not host:
        raise UpdateError("NAS SSH 主机为空")
    port_raw = (os.getenv("NAS_SSH_PORT") or str(DEFAULT_SSH_PORT)).strip()
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise UpdateError(f"NAS_SSH_PORT 不是整数：{port_raw!r}") from exc
    if not 1 <= port <= 65535:
        raise UpdateError(f"NAS_SSH_PORT 超出范围：{port}")

    user = (os.getenv("NAS_SSH_USER") or "").strip()
    password = os.getenv("NAS_SSH_PASSWORD") or ""
    if not user or not password:
        raw_file = os.getenv("NAS_SSH_PASSWORD_FILE") or DEFAULT_SSH_PASSFILE
        cred_path = Path(raw_file).expanduser()
        try:
            text = cred_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise UpdateError(
                f"读取 SSH 凭据失败（{cred_path}）：{exc}；"
                "请设置 NAS_SSH_USER / NAS_SSH_PASSWORD，或配置两行凭据文件"
            ) from exc
        file_user, file_password = _parse_ssh_credentials_text(text)
        user = user or file_user
        password = password or file_password
    if not user or not password:
        raise UpdateError("缺少 SSH 用户名或密码")
    return SshConfig(host=host, port=port, user=user, password=password)


class RemoteSession:
    def __init__(self, config: SshConfig) -> None:
        self.config = config
        self._client: Any = None
        self._sftp: Any = None

    def __enter__(self) -> "RemoteSession":
        self.connect()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def connect(self) -> None:
        paramiko = _import_paramiko()
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                self.config.host,
                port=self.config.port,
                username=self.config.user,
                password=self.config.password,
                timeout=15,
                allow_agent=False,
                look_for_keys=False,
            )
        except Exception as exc:  # noqa: BLE001 - 凭据错误/网络错误统一提示
            raise UpdateError(
                f"连接 NAS SSH 失败（{self.config.host}:{self.config.port}）：{exc}"
            ) from exc
        self._client = client

    def close(self) -> None:
        if self._sftp is not None:
            try:
                self._sftp.close()
            except OSError:
                pass
            self._sftp = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:  # noqa: BLE001
                pass
            self._client = None

    def run(self, command: str, *, sudo: bool = False, timeout: int = 120) -> RemoteResult:
        if self._client is None:
            raise UpdateError("SSH 尚未连接")
        if sudo:
            full_command = "sudo -S -p '' bash -c " + shlex.quote(command)
        else:
            full_command = command
        try:
            stdin, stdout, stderr = self._client.exec_command(
                full_command, timeout=timeout
            )
            if sudo:
                stdin.write(self.config.password + "\n")
                stdin.flush()
            stdin.close()
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            returncode = stdout.channel.recv_exit_status()
        except Exception as exc:  # noqa: BLE001
            raise UpdateError(f"SSH 命令执行失败（{type(exc).__name__}: {exc}）") from exc
        return RemoteResult(returncode=returncode, stdout=out, stderr=err)

    def upload(self, local_path: Path, remote_path: str) -> None:
        if self._client is None:
            raise UpdateError("SSH 尚未连接")
        try:
            if self._sftp is None:
                self._sftp = self._client.open_sftp()
            self._sftp.put(str(local_path), remote_path)
        except Exception as exc:  # noqa: BLE001
            raise UpdateError(f"上传到 NAS 失败（{remote_path}）：{exc}") from exc


# --------------------------------------------------------------------------- #
# NAS Docker 查询 / 切换 / 回滚
# --------------------------------------------------------------------------- #
def _remote_detail(result: RemoteResult) -> str:
    text = (result.stderr.strip() or result.stdout.strip())
    return _safe_text(text[-2000:]) if text else ""


def _require_ok(result: RemoteResult, action: str) -> RemoteResult:
    if result.returncode != 0:
        detail = _remote_detail(result)
        raise UpdateError(action + "失败" + (f"：{detail}" if detail else ""))
    return result


def _inspect_container(ssh: RemoteSession, name: str) -> Dict[str, Any]:
    result = ssh.run(f"docker inspect {shlex.quote(name)}", sudo=True, timeout=60)
    if result.returncode != 0:
        detail = _remote_detail(result)
        raise UpdateError(f"找不到容器 {name}" + (f"：{detail}" if detail else ""))
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise UpdateError(f"docker inspect {name} 返回了非 JSON 内容") from exc
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise UpdateError(f"docker inspect {name} 返回了非预期内容")
    return data[0]


def _image_labels(ssh: RemoteSession, image_id: str) -> Dict[str, str]:
    result = ssh.run(
        "docker image inspect "
        f"{shlex.quote(image_id)} --format {shlex.quote('{{json .Config.Labels}}')}",
        sudo=True,
        timeout=60,
    )
    _require_ok(result, f"读取镜像 {image_id[:19]} 标签")
    raw = result.stdout.strip()
    if not raw or raw == "null":
        return {}
    try:
        labels = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return labels if isinstance(labels, dict) else {}


def _image_id(ssh: RemoteSession, ref: str) -> str:
    result = ssh.run(
        "docker image inspect "
        f"{shlex.quote(ref)} --format {shlex.quote('{{.Id}}')}",
        sudo=True,
        timeout=60,
    )
    _require_ok(result, f"读取本地镜像 {ref}")
    image_id = result.stdout.strip()
    if not image_id:
        raise UpdateError(f"读取本地镜像 {ref} 失败：没有返回 image id")
    return image_id


def _image_tags(ssh: RemoteSession, image_id: str) -> List[str]:
    result = ssh.run(
        "docker image inspect "
        f"{shlex.quote(image_id)} --format {shlex.quote('{{json .RepoTags}}')}",
        sudo=True,
        timeout=60,
    )
    _require_ok(result, f"读取镜像 {image_id[:19]} 标签列表")
    raw = result.stdout.strip()
    if not raw or raw == "null":
        return []
    try:
        tags = json.loads(raw)
    except json.JSONDecodeError:
        return []
    return [str(t) for t in tags] if isinstance(tags, list) else []


def _rollback_container(ssh: RemoteSession, switch: ContainerSwitch) -> List[str]:
    """尽力把容器状态恢回旧镜像；返回失败项（空列表表示成功）。"""
    problems: List[str] = []
    backup_exists = ssh.run(
        f"docker inspect {shlex.quote(switch.backup_name)} >/dev/null 2>&1",
        sudo=True,
        timeout=30,
    ).returncode == 0

    def run_step(label: str, command: str) -> None:
        result = ssh.run(command, sudo=True, timeout=60)
        if result.returncode != 0:
            problems.append(f"{label}：{_remote_detail(result) or '命令失败'}")

    if backup_exists:
        # 先移除可能残留的新容器，再把备份容器改回原名并启动。
        ssh.run(
            f"docker rm -f {shlex.quote(switch.container)} >/dev/null 2>&1 || true",
            sudo=True,
            timeout=60,
        )
        run_step(
            "恢复目标镜像标签",
            f"docker tag {shlex.quote(switch.old_image_id)} "
            f"{shlex.quote(switch.target_image)}",
        )
        run_step(
            "恢复旧容器重启策略",
            f"docker update --restart={shlex.quote(switch.old_restart_policy)} "
            f"{shlex.quote(switch.backup_name)}",
        )
        run_step(
            "恢复旧容器名称",
            f"docker rename {shlex.quote(switch.backup_name)} "
            f"{shlex.quote(switch.container)}",
        )
        run_step(
            "启动旧容器",
            f"docker start {shlex.quote(switch.container)}",
        )
        return problems

    # 切换还没走到 rename 时，旧容器仍在原名下；确保 latest 指回旧镜像。
    run_step(
        "恢复目标镜像标签",
        f"docker tag {shlex.quote(switch.old_image_id)} "
        f"{shlex.quote(switch.target_image)}",
    )
    state = ssh.run(
        f"docker inspect --format {shlex.quote('{{.State.Running}}')} "
        f"{shlex.quote(switch.container)}",
        sudo=True,
        timeout=30,
    )
    if state.returncode == 0:
        if state.stdout.strip().lower() != "true":
            run_step(
                "启动旧容器",
                f"docker start {shlex.quote(switch.container)}",
            )
    else:
        problems.append(f"旧容器和备份容器都不存在：{switch.container}")
    return problems


def _rollback_and_raise(
    ssh: RemoteSession,
    switch: ContainerSwitch,
    failure: str,
) -> NoReturn:
    """统一报告回滚结果，并抛出对应的更新失败。"""
    problems = _rollback_container(ssh, switch)
    if problems:
        print("✗ 回滚未完全成功：", flush=True)
        for item in problems:
            print(f"  - {item}", flush=True)
        raise UpdateError(
            f"{failure}且回滚不完整；请检查容器 {switch.container} "
            f"和备份 {switch.backup_name}"
        )
    print("✓ 已回滚到旧容器。", flush=True)
    raise UpdateError(failure)


def _cleanup_remote(
    ssh: RemoteSession,
    *,
    paths: List[str],
    temporary_tag: str,
) -> None:
    commands: List[str] = []
    if temporary_tag:
        commands.append(f"docker rmi {shlex.quote(temporary_tag)} >/dev/null 2>&1 || true")
    if paths:
        joined = " ".join(shlex.quote(path) for path in paths)
        commands.append(f"rm -rf {joined} || true")
    if not commands:
        return
    try:
        ssh.run("\n".join(commands), sudo=True, timeout=60)
    except UpdateError:
        pass


def _render_health_check_script(
    container: str,
    timeout_seconds: int,
    container_port: int = CONTAINER_APP_PORT,
) -> str:
    """在容器自己的网络命名空间里探活，不依赖宿主端口发布方式。"""
    code = (
        "import http.client; "
        f"c=http.client.HTTPConnection('127.0.0.1', {container_port}, timeout=2); "
        "c.request('GET', '/api/movies'); "
        "r=c.getresponse(); "
        "raise SystemExit(0 if r.status == 200 else 1)"
    )
    probe = (
        f"docker exec {shlex.quote(container)} "
        f"/app/.venv/bin/python -c {shlex.quote(code)} >/dev/null 2>&1"
    )
    return (
        "end=$(( $(date +%s) + "
        + str(max(1, timeout_seconds))
        + " )); "
        'while [ "$(date +%s)" -lt "$end" ]; do '
        + probe
        + " && exit 0; sleep 1; done; exit 1"
    )


def _wait_http_ok(
    ssh: RemoteSession,
    *,
    container: str,
    timeout_seconds: int,
) -> bool:
    health = _render_health_check_script(container, timeout_seconds)
    result = ssh.run(
        "bash -c " + shlex.quote(health),
        sudo=True,
        timeout=timeout_seconds + 30,
    )
    return result.returncode == 0


def _print_container_logs(ssh: RemoteSession, container: str) -> None:
    try:
        result = ssh.run(
            f"docker logs --tail 30 {shlex.quote(container)}",
            sudo=True,
            timeout=30,
        )
        text = (result.stderr + result.stdout).strip()
        if text:
            print("新容器日志（末尾 30 行）：", flush=True)
            print(_safe_text(text[-4000:]), flush=True)
    except UpdateError:
        pass


def _wait_container_image(
    ssh: RemoteSession,
    *,
    container: str,
    expected_image_id: str,
    timeout_seconds: int = 20,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while True:
        result = ssh.run(
            f"docker inspect --format {shlex.quote('{{.Image}}')} {shlex.quote(container)}",
            sudo=True,
            timeout=30,
        )
        if result.returncode == 0 and result.stdout.strip() == expected_image_id:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def _container_running(ssh: RemoteSession, container: str) -> bool:
    result = ssh.run(
        f"docker inspect --format {shlex.quote('{{.State.Running}}')} "
        f"{shlex.quote(container)}",
        sudo=True,
        timeout=30,
    )
    return result.returncode == 0 and result.stdout.strip().lower() == "true"


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# 极空间侧的镜像更新任务
# --------------------------------------------------------------------------- #
def _active_pull_tasks_for(image: str, tasks: List[dict]) -> List[dict]:
    """``tasks`` 里针对 ``image`` 所在仓库、且尚未结束的镜像拉取 / 更新任务。

    极空间按 ``image_name``（带 tag）记录任务；这里按仓库匹配、忽略 tag，
    同一仓库任何 tag 的进行中任务都算。
    """
    from javlibraryscrapy.cli import update_nas_image as standard  # noqa: PLC0415

    repo = _image_repo(image)
    return [
        task
        for task in tasks
        if _image_repo(str(task.get("image_name") or "")) == repo
        and standard._task_is_active(task)
    ]


def _fetch_pull_tasks() -> List[dict]:
    """登录极空间 Docker 接口，读取镜像拉取任务列表（只发 GET 请求）。"""
    import httpx  # noqa: PLC0415

    from javlibraryscrapy.cli import update_nas_image as standard  # noqa: PLC0415

    # 必须先于 import NasClient：它在导入时读取 NAS_* 环境变量。
    standard._load_nas_env()
    from javlibraryscrapy.server.services.zspace_nas import NasClient  # noqa: PLC0415

    async def _query() -> List[dict]:
        nas = NasClient()
        await asyncio.wait_for(nas.login(), timeout=30)
        async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
            http.cookies.update(nas._cookies)
            api = standard.DockerApi(
                nas=nas,
                client=http,
                base=os.environ["NAS_BASE"],
                deadline=time.monotonic() + 60,
            )
            return await api.pull_tasks()

    return list(asyncio.run(_query()))


def _assert_no_active_pull_tasks(image: str) -> None:
    """确认极空间侧没有该镜像进行中的更新任务，否则中止。

    极空间的「更新镜像」任务在下载完成后由 NAS 自己重建容器。如果在它下载期间
    做了增量切换，任务完成时会把刚切换好的容器删除却不重建
    （2026-12-18 因此停服约 10 小时）。
    """
    from javlibraryscrapy.cli import update_nas_image as standard  # noqa: PLC0415

    try:
        tasks = _fetch_pull_tasks()
    except Exception as exc:  # noqa: BLE001 - 查询失败不能当作「没有任务」
        raise UpdateError(
            "无法确认 NAS 上是否有进行中的镜像更新任务"
            f"（{type(exc).__name__}: {_safe_text(exc)}）。"
            "确认没有后可用 --skip-pull-task-check 跳过这项检查"
        ) from exc
    active = _active_pull_tasks_for(image, tasks)
    if active:
        detail = "；".join(
            f"任务 {task.get('id') or '?'}"
            f"（{_safe_text(standard._task_progress(task) or task.get('status') or '')}）"
            for task in active
        )
        raise UpdateError(
            f"NAS 上有 {image} 所在仓库的镜像更新任务仍在进行：{detail}。"
            "请等它完成，或先在极空间 Docker 里取消，再运行增量更新；"
            "否则任务完成时会把当前容器删除。"
        )
    print("✓ NAS 上没有进行中的镜像更新任务", flush=True)


def _run(args: argparse.Namespace) -> int:
    image = _normalize_image_ref(args.image)
    commit = _resolve_commit(args.ref)
    short_sha = _short_sha(commit)
    local_tag = _local_image_tag(image, commit)

    if _tracked_dirty():
        print(
            "⚠ 工作区有未提交改动；镜像只包含提交快照，"
            "未提交改动不会进入镜像。",
            flush=True,
        )
    print(f"目标提交：{short_sha}（{commit}）", flush=True)
    print("增量镜像只覆盖源码，不执行 uv sync / 安装新依赖。", flush=True)

    if not args.skip_pull_task_check:
        _assert_no_active_pull_tasks(image)

    config = _load_ssh_config()
    with RemoteSession(config) as ssh:
        old_container = _inspect_container(ssh, args.container)
        old_image_id = str(old_container.get("Image") or "").strip()
        if not old_image_id:
            raise UpdateError("容器没有 Image 信息")
        old_labels = _image_labels(ssh, old_image_id)
        old_revision = str(old_labels.get(IMAGE_REVISION_LABEL) or "").strip()
        run_args = _container_run_args(old_container, args.port)
        published = [
            arg.removeprefix("--publish=")
            for arg in run_args
            if arg.startswith("--publish=")
        ]

        print(
            f"画廊容器：{args.container} "
            f"（当前镜像 {old_image_id[:19]} revision={old_revision[:10] or '未知'}）",
            flush=True,
        )
        print(
            "端口映射：" + (", ".join(published) if published else "无宿主端口发布"),
            flush=True,
        )

        if old_revision == commit and not args.force and not args.base_image:
            print(
                f"✓ 当前容器已经是提交 {short_sha}，无需更新"
                "（--force 可强制重建，--base-image 可换基镜像）",
                flush=True,
            )
            return 0

        if args.base_image:
            base_image_id = _image_id(ssh, args.base_image)
            base_desc = args.base_image
        else:
            base_image_id = old_image_id
            base_desc = f"当前容器镜像 {old_image_id[:19]}"
        print(f"基镜像：{base_desc}", flush=True)

        nonce = uuid.uuid4().hex[:10]
        repo = _image_repo(image)
        base_tag = f"{repo}:ovlbase-{nonce}"
        remote_tar = f"/tmp/jls_overlay_{nonce}.tar.gz"
        remote_ctx = f"/tmp/jls_overlay_{nonce}_ctx"
        remote_switch = f"/tmp/jls_overlay_{nonce}_switch.sh"
        env_file = f"/tmp/jls_overlay_{nonce}.env"
        backup_name = (
            f"{args.container}-old-"
            f"{time.strftime('%Y%m%d%H%M%S', time.gmtime())}-{nonce[:4]}"
        )
        switch = ContainerSwitch(
            container=args.container,
            backup_name=backup_name,
            old_image_id=old_image_id,
            target_image=image,
            old_restart_policy=_restart_policy(old_container),
        )
        created_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        temporary_paths = [remote_tar, remote_ctx, remote_switch, env_file]
        local_tmp = tempfile.TemporaryDirectory(prefix="jls_overlay_")
        try:
            context_tar = Path(local_tmp.name) / "context.tar.gz"
            _create_context_tar(commit, base_tag, context_tar)
            print(
                f"上传源码包：{context_tar.stat().st_size} 字节",
                flush=True,
            )
            ssh.upload(context_tar, remote_tar)

            build_script = _render_build_script(
                base_image_id=base_image_id,
                base_tag=base_tag,
                remote_tar=remote_tar,
                remote_ctx=remote_ctx,
                local_tag=local_tag,
                commit=commit,
                created_at=created_at,
            )
            print("正在 NAS 上构建增量镜像（不联网）…", flush=True)
            build_result = ssh.run(build_script, sudo=True, timeout=BUILD_TIMEOUT)
            if build_result.returncode != 0:
                detail = _safe_text(
                    (build_result.stderr + "\n" + build_result.stdout).strip()[-4000:]
                )
                if detail:
                    print(detail, flush=True)
                raise UpdateError("docker build 失败")

            new_image_id = _image_id(ssh, local_tag)
            print(
                f"✓ 镜像构建完成：{local_tag}（{new_image_id[:19]}）",
                flush=True,
            )

            verify_result = ssh.run(
                _render_import_verify_command(local_tag),
                sudo=True,
                timeout=120,
            )
            verified_path = verify_result.stdout.strip()
            if verify_result.returncode != 0 or not verified_path.startswith("/app/src/"):
                detail = _safe_text(
                    (verify_result.stderr + "\n" + verify_result.stdout).strip()[-4000:]
                )
                if detail:
                    print(detail, flush=True)
                raise UpdateError("新镜像导入校验失败")
            print(f"✓ 导入校验通过：{verified_path}", flush=True)

            if args.build_only:
                print("已跳过容器切换（--build-only）。", flush=True)
                return 0

            # 构建要花几分钟，期间可能有人在极空间触发「更新镜像」；切换前再确认一次。
            if not args.skip_pull_task_check:
                _assert_no_active_pull_tasks(image)

            old_tags = _image_tags(ssh, old_image_id)
            other_tags = _remaining_image_tags(
                old_tags,
                target_image=image,
                temporary_tag=base_tag,
            )
            if other_tags:
                print(
                    "旧镜像保留标签：" + ", ".join(other_tags),
                    flush=True,
                )
            else:
                stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
                rollback_tag = _rollback_tag(image, old_revision, stamp)
                tag_result = ssh.run(
                    f"docker tag {shlex.quote(old_image_id)} {shlex.quote(rollback_tag)}",
                    sudo=True,
                    timeout=60,
                )
                _require_ok(tag_result, "创建旧镜像回滚标签")
                print(f"旧镜像已打回滚标签：{rollback_tag}", flush=True)

            switch_script = _render_switch_script(
                switch=switch,
                new_image=local_tag,
                env_file=env_file,
                run_args=run_args,
            )
            local_switch = Path(local_tmp.name) / "switch.sh"
            local_switch.write_bytes(switch_script.encode("utf-8"))
            ssh.upload(local_switch, remote_switch)

            print(f"切换容器到 {image} …", flush=True)
            switch_result = ssh.run(
                f"bash {shlex.quote(remote_switch)}",
                sudo=True,
                timeout=SWITCH_TIMEOUT,
            )
            if switch_result.returncode != 0:
                detail = _safe_text(
                    (switch_result.stderr + "\n" + switch_result.stdout).strip()[-3000:]
                )
                if detail:
                    print(detail, flush=True)
                print("容器切换失败，尝试回滚…", flush=True)
                _rollback_and_raise(ssh, switch, "容器切换失败")

            healthy = False
            if args.skip_health_check:
                time.sleep(2)
                healthy = _container_running(ssh, args.container)
                if healthy:
                    healthy = _wait_container_image(
                        ssh,
                        container=args.container,
                        expected_image_id=new_image_id,
                    )
                if not healthy:
                    _print_container_logs(ssh, args.container)
                    _rollback_and_raise(ssh, switch, "新容器未处于运行状态")
                print("（已跳过 HTTP 健康检查）", flush=True)
            else:
                healthy = _wait_http_ok(
                    ssh,
                    container=args.container,
                    timeout_seconds=args.health_timeout,
                )
                if not healthy:
                    _print_container_logs(ssh, args.container)
                    _rollback_and_raise(ssh, switch, "新容器健康检查失败")

            if not _wait_container_image(
                ssh,
                container=args.container,
                expected_image_id=new_image_id,
            ):
                _print_container_logs(ssh, args.container)
                _rollback_and_raise(ssh, switch, "容器镜像校验失败")

            remove_result = ssh.run(
                f"docker rm {shlex.quote(backup_name)}",
                sudo=True,
                timeout=60,
            )
            if remove_result.returncode != 0:
                detail = _remote_detail(remove_result)
                print(
                    f"⚠ 旧容器备份未删除：{backup_name}"
                    + (f"（{detail}）" if detail else ""),
                    flush=True,
                )

            print("✓ 画廊已切换到增量镜像并健康检查通过。", flush=True)
            print(f"镜像：{image}", flush=True)
            print(f"本地镜像 tag：{local_tag}", flush=True)
            print(f"提交：{commit}", flush=True)
            return 0
        finally:
            local_tmp.cleanup()
            _cleanup_remote(
                ssh,
                paths=temporary_paths,
                temporary_tag=base_tag,
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "在 NAS 本地以当前镜像为基镜像叠加源码，构建并切换画廊增量镜像"
            "（不拉 GHCR）。"
        )
    )
    parser.add_argument(
        "--ref",
        default="HEAD",
        help="要打包的 git ref（默认 HEAD；未提交改动不会进入镜像）",
    )
    parser.add_argument(
        "--container",
        default=DEFAULT_CONTAINER,
        help=f"要更新的容器名（默认 {DEFAULT_CONTAINER}）",
    )
    parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help=f"目标镜像 tag（默认 {DEFAULT_IMAGE}）",
    )
    parser.add_argument(
        "--base-image",
        default=None,
        help="自定义基镜像（本地已存在的 tag；默认用当前容器镜像）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="覆盖宿主发布端口（默认从当前容器端口映射推断）",
    )
    parser.add_argument(
        "--health-timeout",
        type=int,
        default=DEFAULT_HEALTH_TIMEOUT,
        help=f"健康检查等待秒数（默认 {DEFAULT_HEALTH_TIMEOUT}）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="即使当前镜像已是目标提交也重新构建/切换",
    )
    parser.add_argument(
        "--build-only",
        action="store_true",
        help="只构建并校验镜像，不切换容器",
    )
    parser.add_argument(
        "--skip-health-check",
        action="store_true",
        help="跳过 /api/movies 探活（仍检查容器运行和镜像 ID）",
    )
    parser.add_argument(
        "--skip-pull-task-check",
        action="store_true",
        help=(
            "不检查极空间侧是否有进行中的镜像更新任务"
            "（默认检查：有则中止；无法查询时也中止）"
        ),
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    args = _build_parser().parse_args(argv)
    if args.health_timeout <= 0:
        print("✗ --health-timeout 必须大于 0", flush=True)
        return 2
    if args.port is not None and args.port <= 0:
        print("✗ --port 必须大于 0", flush=True)
        return 2
    try:
        return _run(args)
    except UpdateError as exc:
        print(f"✗ {exc}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n已中断。请用 docker ps -a 检查是否有 -old- 备份容器。", flush=True)
        return 130
    except Exception as exc:  # noqa: BLE001 - 顶层兜底，避免栈直接刷屏
        print(f"✗ 更新失败：{type(exc).__name__}: {exc}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
