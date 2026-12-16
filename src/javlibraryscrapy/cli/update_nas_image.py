"""一键更新极空间 NAS 上运行的影片画廊镜像。

用法：
    uv run python -m javlibraryscrapy.cli.update_nas_image
    uv run python -m javlibraryscrapy.cli.update_nas_image --container javlibraryscrapy-gallery
    uv run python -m javlibraryscrapy.cli.update_nas_image --timeout 3600
    uv run python -m javlibraryscrapy.cli.update_nas_image --skip-health-check

流程：
1. 读项目根 ``.env`` 里的 ``ZSPACE_HOST / ZSPACE_USER / ZSPACE_PASSWORD /
   ZSPACE_DEVICE_ID``，复用 vendored ``zspace_nas.NasClient`` 的 RSA 登录；
2. 通过 NAS 内部 Docker API（``/zdocker/*``，端口固定 5055）找到画廊容器；
3. 调 ``/zdocker/image_update`` 触发「拉取镜像 + 由 NAS 重建容器」；
4. 轮询 ``/zdocker/image_pull_task_list`` 直到拉取完成（镜像较大，可能需要
   十几分钟）；
5. 确认容器正在运行、``ImageID`` 已切换到最新 ``:latest`` 镜像；
6. 从容器的端口映射推导出画廊地址，探活 ``/api/movies``。

镜像名默认 ``ghcr.io/izumihoshi/javlibraryscrapy:latest``；容器默认按镜像
自动查找，找不到或找到多个时用 ``--container`` 指定。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, List, Optional

import httpx
from dotenv import load_dotenv

from javlibraryscrapy._paths import REPO_ROOT

DEFAULT_IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"
DEFAULT_PORT = 8000
DEFAULT_TASK_WAIT = 30.0
_DEVICE_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")

PULL_COMPLETED = "===Pull Completed==="
PULL_CANCELLED = "===Pull Cancelled==="
PULL_ERROR = "Error"
PULL_TERMINAL = {PULL_COMPLETED, PULL_CANCELLED, PULL_ERROR}


class UpdateError(RuntimeError):
    """更新流程中的可预期失败（直接打印给用户）。"""


_CONTROL_CHARS = frozenset([*range(0x20), *range(0x7F, 0xA0)])


def _safe_text(text: str) -> str:
    """把控制字符转义成可见的 \\xNN，防止终端被镜像进度/错误文本操纵。"""
    return "".join(
        f"\\x{ord(ch):02x}" if ord(ch) in _CONTROL_CHARS else ch for ch in str(text)
    )


def _image_repo(image: str) -> str:
    """去掉镜像 tag，只保留 repository（不含 @sha256:...）。"""
    image = image.split("@", 1)[0]
    slash = image.rfind("/")
    colon = image.rfind(":")
    return image[:colon] if colon > slash else image


def _image_digest(image_item: dict, image: str) -> str:
    """取本地镜像 item 里与镜像 repository 对应的不可变 digest。"""
    repo = _image_repo(image)
    for ref in image_item.get("RepoDigests") or []:
        ref = str(ref)
        if ref.startswith(repo + "@"):
            return ref.split("@", 1)[1]
    return ""


def _image_matches(expected: dict, actual: Optional[dict], image: str) -> bool:
    """actual 是否是 expected 那个镜像（Id 相同，且 digest 未变）。"""
    if actual is None or actual.get("Id") != expected.get("Id"):
        return False
    expected_digest = _image_digest(expected, image)
    return not expected_digest or _image_digest(actual, image) == expected_digest


@contextmanager
def _update_lock() -> Iterator[None]:
    """同一台机器上的脚本并发时串行化更新（基于文件锁，进程退出自动释放）。"""
    lock_path = REPO_ROOT / "output" / ".update_nas_image.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+", encoding="utf-8")
    locked = False
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write("x")
            handle.flush()
        if os.name == "nt":
            import msvcrt

            try:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as e:
                raise UpdateError("另一个更新脚本正在运行，请等它完成后重试") from e
        else:
            import fcntl

            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as e:
                raise UpdateError("另一个更新脚本正在运行，请等它完成后重试") from e
        locked = True
        yield
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt

                    try:
                        handle.seek(0)
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            handle.close()


def _normalize_device_id(value: str) -> str:
    """校验可选的 ZSPACE_DEVICE_ID；留空允许 vendored 客户端自动生成。

    ``dotenv`` 对 ``ZSPACE_DEVICE_ID=   # 注释`` 这种「空值 + 注释」会把注释
    当成值，所以先按 ``#`` 截断，避免把说明文字误判成设备 ID。
    """
    device_id = (value or "").split("#", 1)[0].strip()
    if device_id and not _DEVICE_ID_RE.fullmatch(device_id):
        raise UpdateError(
            f"ZSPACE_DEVICE_ID 格式不正确（应为 32 位十六进制，当前 {len(device_id)} 位）；"
            "请填 .env 的 ZSPACE_DEVICE_ID，或删除该项让本机自动生成（首次可能需验证）"
        )
    return device_id


def _login_error_message(exc: Exception) -> str:
    """把 vendored 客户端里的 NAS_* 变量名换成脚本实际使用的 ZSPACE_*。"""
    text = str(exc)
    for source, target in (
        ("NAS_DEVICE_ID", "ZSPACE_DEVICE_ID"),
        ("NAS_USER", "ZSPACE_USER"),
        ("NAS_PASSWORD", "ZSPACE_PASSWORD"),
        ("NAS_HOST", "ZSPACE_HOST"),
    ):
        text = text.replace(source, target)
    return text


def _load_nas_env() -> str:
    """加载 .env 并把 ZSPACE_* 映射成 vendored NasClient 读取的 NAS_*。

    必须在 import ``zspace_nas`` 之前调用：client.py 在 import 时读
    ``NAS_USER / NAS_PASSWORD``，proto.py 在 import 时算 ``NAS_BASE``。
    """
    load_dotenv(REPO_ROOT / ".env", override=False)
    host = (os.getenv("ZSPACE_HOST") or "").strip()
    user = (os.getenv("ZSPACE_USER") or "").strip()
    password = os.getenv("ZSPACE_PASSWORD") or ""
    device_id = _normalize_device_id(os.getenv("ZSPACE_DEVICE_ID") or "")
    missing = [
        name
        for name, value in (
            ("ZSPACE_HOST", host),
            ("ZSPACE_USER", user),
            ("ZSPACE_PASSWORD", password.strip()),
        )
        if not value
    ]
    if missing:
        raise UpdateError(
            "缺少 .env 配置：" + ", ".join(missing)
            + "（需要先配置极空间登录信息）"
        )
    if not device_id:
        print(
            "提示：ZSPACE_DEVICE_ID 为空，将使用本机自动生成的设备 ID；"
            "首次可能需要短信/扫码验证。",
            flush=True,
        )
    os.environ["NAS_HOST"] = host
    os.environ["NAS_USER"] = user
    os.environ["NAS_PASSWORD"] = password
    if device_id:
        os.environ["NAS_DEVICE_ID"] = device_id
    os.environ["NAS_BASE"] = f"http://{host}:5055"
    return host


def _container_name(container: dict) -> str:
    names = container.get("Names") or []
    return str(names[0]).lstrip("/") if names else ""


def _select_container(
    containers: List[dict],
    name: Optional[str],
    image: str,
) -> dict:
    if name:
        wanted = name.lstrip("/")
        for container in containers:
            if _container_name(container) == wanted:
                return container
        raise UpdateError(f"NAS 上找不到容器：{wanted}")
    matches = [c for c in containers if c.get("Image") == image]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise UpdateError(
            f"NAS 上没有使用镜像 {image} 的容器；请用 --container 指定容器名"
        )
    names = ", ".join(_container_name(c) for c in matches)
    raise UpdateError(f"找到多个使用 {image} 的容器（{names}），请用 --container 指定")


def _find_local_image(images: List[dict], image: str) -> Optional[dict]:
    for item in images:
        if image in (item.get("RepoTags") or []):
            return item
    return None


def _revision(image: dict) -> str:
    labels = image.get("Labels") or {}
    return str(labels.get("org.opencontainers.image.revision") or "")


def _task_id(task: dict) -> str:
    return str(task.get("id") or "")


def _task_id_key(task: dict) -> int:
    try:
        return int(_task_id(task))
    except ValueError:
        return 0


def _task_is_active(task: dict) -> bool:
    return str(task.get("status") or "") not in PULL_TERMINAL


def _task_progress(task: dict) -> str:
    raw = task.get("progress")
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return _safe_text(raw)[:300]
    else:
        data = raw
    if isinstance(data, dict):
        text = data.get("progress") or data.get("status") or data.get("error")
        if text:
            return _safe_text(str(text))[:300]
    return "" if raw is None else _safe_text(str(raw))[:300]


@dataclass
class DockerApi:
    """极空间内部 Docker API 的最小客户端（复用 NasClient 的登录态）。"""

    nas: Any
    client: httpx.AsyncClient
    base: str
    deadline: float

    async def _relogin(self) -> None:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise UpdateError("更新超时（--timeout 太小）")
        try:
            await asyncio.wait_for(self.nas.login(), timeout=remaining)
        except TimeoutError as e:
            raise UpdateError("重新登录 NAS 超时") from e
        except (RuntimeError, httpx.HTTPError, OSError) as e:
            raise UpdateError(f"重新登录 NAS 失败：{_login_error_message(e)}") from e
        self.client.cookies.update(self.nas._cookies)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: Optional[dict] = None,
    ) -> dict:
        for attempt in range(2):
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise UpdateError("NAS API 请求超时（--timeout 太小）")
            try:
                response = await self.client.request(
                    method,
                    f"{self.base}{path}",
                    json=json_body,
                    timeout=min(60.0, remaining),
                )
                body = response.json()
            except (httpx.HTTPError, ValueError) as e:
                raise UpdateError(f"NAS API {path} 请求失败：{e}") from e
            if not isinstance(body, dict):
                raise UpdateError(f"NAS API {path} 返回了非预期内容")
            code = str(body.get("code", ""))
            if code == "N001208" and attempt == 0:
                print("  NAS 登录已过期，重新登录…", flush=True)
                await self._relogin()
                continue
            if code not in ("200", "S000200"):
                raise UpdateError(f"NAS API {path} 失败（code={code}）：{body.get('msg', '')}")
            return body
        raise UpdateError(f"NAS API {path} 在重新登录后仍然失败")

    async def containers(self) -> List[dict]:
        body = await self._request("GET", "/zdocker/container_list")
        data = body.get("data") or []
        return data if isinstance(data, list) else []

    async def images(self) -> List[dict]:
        body = await self._request("GET", "/zdocker/local_image_list")
        data = body.get("data") or []
        return data if isinstance(data, list) else []

    async def pull_tasks(self) -> List[dict]:
        body = await self._request("GET", "/zdocker/image_pull_task_list")
        data = body.get("data") or []
        return data if isinstance(data, list) else []

    async def update_image(self, image: str, containers: List[str]) -> Any:
        body = await self._request(
            "POST",
            "/zdocker/image_update",
            json_body={"repotag": image, "containers": containers},
        )
        return body.get("data")


async def _wait_task(
    api: DockerApi,
    task_id: str,
    *,
    deadline: float,
    poll: float,
) -> dict:
    last_status: Optional[str] = None
    last_progress: Optional[str] = None
    last_print = 0.0
    while True:
        tasks = await api.pull_tasks()
        task = next((t for t in tasks if _task_id(t) == task_id), None)
        if task is None:
            raise UpdateError(
                "镜像下载任务从列表中消失，无法确认是否成功；请到 NAS Docker 页面检查"
            )
        raw_status = str(task.get("status") or "")
        status = _safe_text(raw_status)
        progress = _task_progress(task)
        now = time.monotonic()
        if raw_status != last_status or (
            progress != last_progress and now - last_print >= 30
        ):
            print(f"  镜像下载：{status or '（无状态）'}  {progress}".rstrip(), flush=True)
            last_status = raw_status
            last_progress = progress
            last_print = now
        if raw_status in PULL_TERMINAL:
            if raw_status != PULL_COMPLETED:
                detail = _safe_text(str(task.get("error") or progress or status))
                raise UpdateError(f"镜像拉取失败（{status}）：{detail}")
            return task
        if now >= deadline:
            raise UpdateError("等待镜像拉取超时（可用 --timeout 调大等待时间）")
        await asyncio.sleep(poll)


async def _wait_existing_tasks(
    api: DockerApi,
    image: str,
    *,
    deadline: float,
    poll: float,
) -> List[dict]:
    """等所有同镜像的已有下载任务结束，避免旧任务稍后把 :latest 改回旧版本。"""
    while True:
        tasks = await api.pull_tasks()
        active = [
            t
            for t in tasks
            if t.get("image_name") == image and _task_is_active(t)
        ]
        if not active:
            return tasks
        task = max(active, key=_task_id_key)
        print(
            f"发现已有镜像下载任务 {_safe_text(_task_id(task))}，等待它完成…",
            flush=True,
        )
        await _wait_task(api, _task_id(task), deadline=deadline, poll=poll)


async def _trigger_update(
    api: DockerApi,
    image: str,
    container_names: List[str],
    before_ids: set[str],
    *,
    task_wait: float,
    deadline: float,
    poll: float,
) -> dict:
    await api.update_image(image, container_names)
    search_deadline = min(deadline, time.monotonic() + task_wait)
    while time.monotonic() < search_deadline:
        tasks = await api.pull_tasks()
        candidates = [
            t
            for t in tasks
            if t.get("image_name") == image and _task_id(t) not in before_ids
        ]
        if candidates:
            task = max(candidates, key=_task_id_key)
            return await _wait_task(
                api, _task_id(task), deadline=deadline, poll=poll
            )
        await asyncio.sleep(poll)
    raise UpdateError(
        f"等待 {task_wait:g} 秒没有发现本次触发的新镜像下载任务（{image}）。"
        "如果镜像本来已是最新，NAS 可能无需拉取；但脚本无法确认远端是否还有更新。"
        "请到 NAS Docker 页面的镜像/任务列表确认，或用 --task-wait 调大等待时间后重试"
    )


async def _wait_container(
    api: DockerApi,
    container_name: str,
    image: str,
    expected_image: dict,
    *,
    deadline: float,
    poll: float,
) -> tuple[dict, dict]:
    expected_id = expected_image.get("Id")
    last_line = None
    while True:
        containers = await api.containers()
        images = await api.images()
        current = next(
            (c for c in containers if _container_name(c) == container_name), None
        )
        local_image = _find_local_image(images, image)
        if local_image is None:
            raise UpdateError("latest 标签在更新期间消失，请重试")
        if not _image_matches(expected_image, local_image, image):
            raise UpdateError("latest 标签在更新期间被其它任务改写，请重试")
        if current is not None:
            state = str(current.get("State") or "")
            if state == "running" and current.get("ImageID") == expected_id:
                return current, local_image
            line = _safe_text(
                f"  容器：{state or '未知'}  "
                f"ImageID={str(current.get('ImageID'))[:19]}  "
                f"latest={str(local_image.get('Id'))[:19]}"
            )
            if line != last_line:
                print(line, flush=True)
                last_line = line
        if time.monotonic() >= deadline:
            raise UpdateError("等待容器切换到新镜像超时")
        await asyncio.sleep(poll)


def _detect_port(container: dict, override: Optional[int]) -> int:
    if override:
        return override
    for port in container.get("Ports") or []:
        if port.get("PrivatePort") == DEFAULT_PORT and port.get("PublicPort"):
            return int(port["PublicPort"])
    return DEFAULT_PORT


async def _health_check(host: str, port: int, *, deadline: float, poll: float) -> bool:
    url = f"http://{host}:{port}/api/movies"
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        last_error = ""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                response = await client.get(url, timeout=min(10.0, remaining))
                if response.status_code == 200:
                    print(f"✓ 健康检查通过：{url}", flush=True)
                    return True
                last_error = f"HTTP {response.status_code}"
            except httpx.HTTPError as e:
                last_error = str(e)
            await asyncio.sleep(poll)
    print(f"⚠ 健康检查未通过：{url}（{last_error or '超时'}）", flush=True)
    return False


async def _run(args: argparse.Namespace) -> int:
    deadline = time.monotonic() + args.timeout
    with _update_lock():
        return await _run_locked(args, deadline)


async def _run_locked(args: argparse.Namespace, deadline: float) -> int:
    host = _load_nas_env()
    from javlibraryscrapy.server.services.zspace_nas import NasClient  # noqa: PLC0415

    print(f"登录 NAS {host}:5055 …", flush=True)
    nas = NasClient()
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpdateError("更新超时（--timeout 太小）")
        try:
            await asyncio.wait_for(nas.login(), timeout=remaining)
        except TimeoutError as e:
            raise UpdateError("登录 NAS 超时") from e
        except (RuntimeError, httpx.HTTPError, OSError) as e:
            raise UpdateError(f"登录 NAS 失败：{_login_error_message(e)}") from e
        print("✓ 登录成功", flush=True)
        async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
            http.cookies.update(nas._cookies)
            api = DockerApi(
                nas=nas,
                client=http,
                base=os.environ["NAS_BASE"],
                deadline=deadline,
            )
            containers = await api.containers()
            target = _select_container(containers, args.container, args.image)
            container_name = _container_name(target)
            images = await api.images()
            local_image = _find_local_image(images, args.image)
            print(
                f"画廊容器：{container_name}（当前镜像 {target.get('Image')}）",
                flush=True,
            )
            if local_image is not None:
                print(
                    f"当前本地镜像：{local_image.get('Id')} "
                    f"revision={_revision(local_image)[:10] or '未知'}",
                    flush=True,
                )

            tasks = await _wait_existing_tasks(
                api, args.image, deadline=deadline, poll=args.poll
            )
            before_ids = {
                _task_id(t)
                for t in tasks
                if t.get("image_name") == args.image and _task_id(t)
            }
            print("触发 NAS 更新镜像（拉取 + 更新容器）…", flush=True)
            task = await _trigger_update(
                api,
                args.image,
                [container_name],
                before_ids,
                task_wait=args.task_wait,
                deadline=deadline,
                poll=args.poll,
            )
            print(f"✓ 镜像拉取完成（任务 {_safe_text(_task_id(task))}）", flush=True)

            images = await api.images()
            expected_image = _find_local_image(images, args.image)
            if expected_image is None:
                raise UpdateError(f"NAS 上找不到镜像标签 {args.image}")
            current, local_image = await _wait_container(
                api,
                container_name,
                args.image,
                expected_image,
                deadline=deadline,
                poll=args.poll,
            )

            port = _detect_port(current, args.port)
            healthy = True
            if args.skip_health_check:
                print("（跳过健康检查）", flush=True)
            else:
                healthy = await _health_check(
                    host,
                    port,
                    deadline=min(deadline, time.monotonic() + 120),
                    poll=args.poll,
                )

            # 健康检查期间再来一个旧任务可能把 :latest 改写；最终确认标签没变。
            final_images = await api.images()
            final_image = _find_local_image(final_images, args.image)
            if not _image_matches(local_image, final_image, args.image):
                raise UpdateError("latest 标签在更新结束前又被其它任务改写，请重试")

            print(
                f"✓ 容器运行中，镜像 revision={_revision(local_image)[:10] or '未知'}",
                flush=True,
            )
            old_id = target.get("ImageID")
            new_id = current.get("ImageID")
            if old_id == new_id:
                print("✓ 画廊已是最新镜像（镜像未变化）", flush=True)
            else:
                print("✓ 画廊镜像已更新", flush=True)
            print(f"画廊地址：http://{host}:{port}", flush=True)
            return 0 if healthy else 1
    finally:
        await nas.aclose()


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="一键更新极空间 NAS 上的画廊镜像并重建容器"
    )
    parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help=f"要更新的镜像（默认 {DEFAULT_IMAGE}）",
    )
    parser.add_argument(
        "--container",
        default=None,
        help="容器名（默认按镜像名自动查找唯一容器）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=3600,
        help="总等待超时秒数（默认 3600；镜像较大时可能需要十几分钟）",
    )
    parser.add_argument(
        "--task-wait",
        type=float,
        default=DEFAULT_TASK_WAIT,
        help=f"触发更新后等待新下载任务出现的秒数（默认 {DEFAULT_TASK_WAIT:g}）",
    )
    parser.add_argument(
        "--poll",
        type=float,
        default=5.0,
        help="轮询间隔秒数（默认 5）",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="画廊宿主端口（默认从容器端口映射推断，回退 8000）",
    )
    parser.add_argument(
        "--skip-health-check",
        action="store_true",
        help="更新完成后不探测 /api/movies",
    )
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    # 屏蔽 vendored NAS client 的 httpx INFO 日志 —— 它会打印带 token 的完整
    # URL，既刷屏又泄露登录凭据。只保留 WARNING 以上。
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    for name in ("httpx", "httpcore", "zspace-mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args = _build_parser().parse_args(argv)
    if args.timeout <= 0:
        print("✗ --timeout 必须大于 0", flush=True)
        return 2
    if args.task_wait <= 0:
        print("✗ --task-wait 必须大于 0", flush=True)
        return 2
    if args.poll <= 0:
        print("✗ --poll 必须大于 0", flush=True)
        return 2
    try:
        return asyncio.run(_run(args))
    except UpdateError as e:
        print(f"✗ {e}", flush=True)
        return 1
    except KeyboardInterrupt:
        print("\n已中断（NAS 上的拉取任务仍在继续，可稍后重跑本脚本等待完成）", flush=True)
        return 130
    except (RuntimeError, httpx.HTTPError, OSError, TimeoutError) as e:
        print(f"✗ 更新失败：{type(e).__name__}: {e}", flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
