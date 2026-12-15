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
import sys
import time
from dataclasses import dataclass
from typing import Any, List, Optional

import httpx
from dotenv import load_dotenv

from javlibraryscrapy._paths import REPO_ROOT

DEFAULT_IMAGE = "ghcr.io/izumihoshi/javlibraryscrapy:latest"
DEFAULT_PORT = 8000

PULL_COMPLETED = "===Pull Completed==="
PULL_CANCELLED = "===Pull Cancelled==="
PULL_ERROR = "Error"
PULL_TERMINAL = {PULL_COMPLETED, PULL_CANCELLED, PULL_ERROR}


class UpdateError(RuntimeError):
    """更新流程中的可预期失败（直接打印给用户）。"""


def _load_nas_env() -> str:
    """加载 .env 并把 ZSPACE_* 映射成 vendored NasClient 读取的 NAS_*。

    必须在 import ``zspace_nas`` 之前调用：client.py 在 import 时读
    ``NAS_USER / NAS_PASSWORD``，proto.py 在 import 时算 ``NAS_BASE``。
    """
    load_dotenv(REPO_ROOT / ".env", override=False)
    host = (os.getenv("ZSPACE_HOST") or "").strip()
    user = (os.getenv("ZSPACE_USER") or "").strip()
    password = os.getenv("ZSPACE_PASSWORD") or ""
    device_id = (os.getenv("ZSPACE_DEVICE_ID") or "").strip()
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
            return raw[:300]
    else:
        data = raw
    if isinstance(data, dict):
        text = data.get("progress") or data.get("status") or data.get("error")
        if text:
            return str(text)[:300]
    return "" if raw is None else str(raw)[:300]


@dataclass
class DockerApi:
    """极空间内部 Docker API 的最小客户端（复用 NasClient 的登录态）。"""

    nas: Any
    client: httpx.AsyncClient
    base: str

    def _query(self) -> dict:
        cookies = self.nas._cookies
        return {
            "token": cookies.get("token", ""),
            "nasid": cookies.get("nas_id", ""),
        }

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict] = None,
        json_body: Optional[dict] = None,
    ) -> dict:
        for attempt in range(2):
            try:
                response = await self.client.request(
                    method,
                    f"{self.base}{path}",
                    params={**(params or {}), **self._query()},
                    json=json_body,
                )
                body = response.json()
            except (httpx.HTTPError, ValueError) as e:
                raise UpdateError(f"NAS API {path} 请求失败：{e}") from e
            if not isinstance(body, dict):
                raise UpdateError(f"NAS API {path} 返回了非预期内容")
            code = str(body.get("code", ""))
            if code == "N001208" and attempt == 0:
                print("  NAS 登录已过期，重新登录…", flush=True)
                await self.nas.login()
                self.client.cookies.update(self.nas._cookies)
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
) -> Optional[dict]:
    last_status: Optional[str] = None
    last_progress: Optional[str] = None
    last_print = 0.0
    while True:
        tasks = await api.pull_tasks()
        task = next((t for t in tasks if _task_id(t) == task_id), None)
        if task is None:
            return None
        status = str(task.get("status") or "")
        progress = _task_progress(task)
        now = time.monotonic()
        if status != last_status or (
            progress != last_progress and now - last_print >= 30
        ):
            print(f"  镜像下载：{status or '（无状态）'}  {progress}".rstrip(), flush=True)
            last_status = status
            last_progress = progress
            last_print = now
        if status in PULL_TERMINAL:
            if status != PULL_COMPLETED:
                detail = task.get("error") or progress or status
                raise UpdateError(f"镜像拉取失败（{status}）：{detail}")
            return task
        if now >= deadline:
            raise UpdateError("等待镜像拉取超时（可用 --timeout 调大等待时间）")
        await asyncio.sleep(poll)


async def _trigger_update(
    api: DockerApi,
    image: str,
    container_names: List[str],
    before_ids: set[str],
    *,
    deadline: float,
    poll: float,
) -> Optional[dict]:
    await api.update_image(image, container_names)
    search_deadline = min(deadline, time.monotonic() + 60)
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
        active = [
            t for t in tasks if t.get("image_name") == image and _task_is_active(t)
        ]
        if active:
            task = max(active, key=_task_id_key)
            return await _wait_task(
                api, _task_id(task), deadline=deadline, poll=poll
            )
        await asyncio.sleep(poll)
    return None


async def _wait_container(
    api: DockerApi,
    container_name: str,
    image: str,
    *,
    deadline: float,
    poll: float,
) -> tuple[dict, dict]:
    last_line = None
    while True:
        containers = await api.containers()
        images = await api.images()
        current = next(
            (c for c in containers if _container_name(c) == container_name), None
        )
        local_image = _find_local_image(images, image)
        if current is not None and local_image is not None:
            state = str(current.get("State") or "")
            same = current.get("ImageID") == local_image.get("Id")
            if state == "running" and same:
                return current, local_image
            line = (
                f"  容器：{state or '未知'}  ImageID={str(current.get('ImageID'))[:19]}  "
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
        if port.get("PrivatePort") == 8000 and port.get("PublicPort"):
            return int(port["PublicPort"])
    return DEFAULT_PORT


async def _health_check(host: str, port: int, *, deadline: float, poll: float) -> bool:
    url = f"http://{host}:{port}/api/movies"
    async with httpx.AsyncClient(timeout=10, trust_env=False) as client:
        last_error = ""
        while time.monotonic() < deadline:
            try:
                response = await client.get(url)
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
    host = _load_nas_env()
    from javlibraryscrapy.server.services.zspace_nas import NasClient  # noqa: PLC0415

    print(f"登录 NAS {host}:5055 …", flush=True)
    nas = NasClient()
    try:
        await nas.login()
        print("✓ 登录成功", flush=True)
        async with httpx.AsyncClient(timeout=60, trust_env=False) as http:
            http.cookies.update(nas._cookies)
            api = DockerApi(nas=nas, client=http, base=os.environ["NAS_BASE"])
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

            tasks = await api.pull_tasks()
            active = [
                t
                for t in tasks
                if t.get("image_name") == args.image and _task_is_active(t)
            ]
            deadline = time.monotonic() + args.timeout
            if active:
                task = max(active, key=_task_id_key)
                print(
                    f"发现已有镜像下载任务 {_task_id(task)}，等待它完成…",
                    flush=True,
                )
                await _wait_task(
                    api, _task_id(task), deadline=deadline, poll=args.poll
                )
                tasks = await api.pull_tasks()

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
                deadline=deadline,
                poll=args.poll,
            )
            if task is None:
                current_containers = await api.containers()
                current = next(
                    (
                        c
                        for c in current_containers
                        if _container_name(c) == container_name
                    ),
                    None,
                )
                current_images = await api.images()
                local_image = _find_local_image(current_images, args.image)
                if (
                    current is not None
                    and local_image is not None
                    and current.get("State") == "running"
                    and current.get("ImageID") == local_image.get("Id")
                ):
                    print("✓ NAS 未产生新的下载任务，容器已在使用最新本地镜像", flush=True)
                else:
                    raise UpdateError(
                        "未发现新的镜像下载任务；请到 NAS 的 Docker 页面确认镜像状态"
                    )
            else:
                print("✓ 镜像拉取完成", flush=True)

            current, local_image = await _wait_container(
                api,
                container_name,
                args.image,
                deadline=deadline,
                poll=args.poll,
            )
            print(
                f"✓ 容器运行中，镜像 revision={_revision(local_image)[:10] or '未知'}",
                flush=True,
            )
            old_id = target.get("ImageID")
            new_id = current.get("ImageID")
            if old_id == new_id:
                print("✓ 画廊已是最新镜像（无需重建容器）", flush=True)
            else:
                print("✓ 画廊镜像已更新", flush=True)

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


if __name__ == "__main__":
    raise SystemExit(main())
