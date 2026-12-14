"""极空间下载任务管理 CLI：列出任务 / 清理僵尸任务。

用法::

    # 列出未完成的任务（默认只列未完成，--all 列全部）
    uv run python -m javlibraryscrapy.cli.zspace_tasks list
    uv run python -m javlibraryscrapy.cli.zspace_tasks list --all --json output/tasks.json

    # 找出僵尸任务（目录已不存在 / 超过 24h 没写入），只打印不删除
    uv run python -m javlibraryscrapy.cli.zspace_tasks prune
    # 真正删除
    uv run python -m javlibraryscrapy.cli.zspace_tasks prune --yes
    # 放宽到 72 小时
    uv run python -m javlibraryscrapy.cli.zspace_tasks prune --hours 72 --yes

``prune`` 的判定标准见 :mod:`javlibraryscrapy.server.services.download_tasks`：
未完成 + （下载目录不存在 或 目录内最新写入早于阈值）。已完成的任务永远不动。

注意：极空间 ``/downloader/del`` **只删任务、不删文件**；本 CLI 也不会替你删
下载目录里的半成品 —— 需要的话按 ``prune`` 打印出的路径自己清理。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import List, Optional

from dotenv import load_dotenv

from javlibraryscrapy.server.config import ROOT, load_settings
from javlibraryscrapy.server.services.download_tasks import (
    DEFAULT_IDLE_HOURS,
    format_task_line,
    inspect_task,
    zombie_reason,
)
from javlibraryscrapy.server.services.zspace import ZSpaceClient, ZSpaceError
from javlibraryscrapy.server.services.zspace_config import ZSpaceConfigStore

load_dotenv(ROOT / ".env", override=False)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="javlibraryscrapy-zspace-tasks",
        description="极空间下载任务管理（列出 / 清理僵尸任务）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="列出下载任务")
    p_list.add_argument("--all", action="store_true", help="列出全部任务（默认只看未完成）")
    p_list.add_argument("--json", default=None, help="把原始任务列表写成 JSON")
    p_list.add_argument(
        "--download-root",
        default=None,
        help="下载目录（用于统计磁盘占用；默认取 .env 的 LOCAL_DOWNLOAD_PATH）",
    )

    p_prune = sub.add_parser("prune", help="找出并删除僵尸任务")
    p_prune.add_argument(
        "--hours",
        type=float,
        default=DEFAULT_IDLE_HOURS,
        help=f"多少小时没有写入算僵尸（默认 {DEFAULT_IDLE_HOURS:.0f}）",
    )
    p_prune.add_argument(
        "--yes",
        action="store_true",
        help="真正删除（默认只打印计划）",
    )
    p_prune.add_argument(
        "--download-root",
        default=None,
        help="下载目录（默认取 .env 的 LOCAL_DOWNLOAD_PATH / ZSPACE_DOWNLOAD_PATH）",
    )
    return parser.parse_args(argv)


def _download_root(args: argparse.Namespace, settings) -> Path:
    root = args.download_root or getattr(settings, "local_download_path", None) or getattr(
        settings, "zspace_download_path", None
    )
    if not root:
        raise SystemExit("未配置下载目录：请设置 LOCAL_DOWNLOAD_PATH 或用 --download-root")
    return Path(root)


async def _client(settings) -> ZSpaceClient:
    store = ZSpaceConfigStore(settings)
    if not store.get().is_configured():
        raise SystemExit("极空间未配置：请在 .env 设置 ZSPACE_HOST / ZSPACE_USER / ZSPACE_PASSWORD")
    return ZSpaceClient(store.get)


async def cmd_list(args: argparse.Namespace) -> int:
    settings = load_settings()
    client = await _client(settings)
    try:
        res = await client.list_downloads(all_tasks=True)
    except ZSpaceError as e:
        raise SystemExit(f"读取下载任务失败：{e}")
    tasks = (res.get("data") or {}).get("list") or []
    if not args.all:
        tasks = [t for t in tasks if not t.get("isFinished")]
    if args.json:
        Path(args.json).write_text(
            json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"已写入 {args.json}（{len(tasks)} 条）")
    root = _download_root(args, settings)
    for t in tasks:
        view = inspect_task(t, root)
        print(format_task_line(view, zombie_reason(view)))
    print(f"\n共 {len(tasks)} 条")
    return 0


async def cmd_prune(args: argparse.Namespace) -> int:
    settings = load_settings()
    client = await _client(settings)
    root = _download_root(args, settings)
    try:
        res = await client.list_downloads(all_tasks=True)
    except ZSpaceError as e:
        raise SystemExit(f"读取下载任务失败：{e}")

    tasks = [t for t in (res.get("data") or {}).get("list") or [] if not t.get("isFinished")]
    zombies = []
    for t in tasks:
        view = inspect_task(t, root)
        reason = zombie_reason(view, idle_hours=args.hours)
        if reason:
            zombies.append((view, reason))

    if not zombies:
        print("没有发现僵尸任务")
        return 0

    print(f"发现 {len(zombies)} 个僵尸任务：")
    for view, reason in zombies:
        print(format_task_line(view, reason))

    if not args.yes:
        print("\n这是预演；加 --yes 才会真正删除（只删任务，不删文件）")
        return 0

    ok = fail = 0
    for view, _ in zombies:
        task_type = str(view.task.get("type") or "bt")
        try:
            r = await client.delete_task(view.id, task_type=task_type)
        except ZSpaceError as e:
            print(f"  ✗ id={view.id} {view.name[:40]}: {e}")
            fail += 1
            continue
        if str(r.get("code")) == "200":
            ok += 1
            print(f"  ✓ id={view.id} {view.name[:40]}")
        else:
            fail += 1
            print(f"  ✗ id={view.id} {view.name[:40]}: {r.get('code')} {r.get('msg')}")
    print(f"\n删除成功 {ok}，失败 {fail}")
    if ok:
        print("提示：任务已删，但下载目录里的半成品文件还在；需要时手动清理。")
    return 0 if fail == 0 else 1


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.command == "list":
        return asyncio.run(cmd_list(args))
    if args.command == "prune":
        return asyncio.run(cmd_prune(args))
    return 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
