"""画廊服务入口：解析 CLI 参数 → 构造 FastAPI app → uvicorn 启动。"""

from __future__ import annotations

import argparse
import logging
import os
import sys
import threading
import warnings
import webbrowser
from pathlib import Path
from typing import List, Optional

import uvicorn

# ``VERIFY_SSL=false`` 是用户显式配置（常见于 MITM 代理用自签 CA 的场景）。
# urllib3 默认会对每次 ``verify=False`` 的 HTTPS 请求发 InsecureRequestWarning，
# 拉一批封面就把日志刷爆；这里统一静默。CLI 仍可通过 python -W all / 改 VERIFY_SSL
# 看到这些警告。
from urllib3.exceptions import InsecureRequestWarning  # noqa: E402

warnings.filterwarnings("ignore", category=InsecureRequestWarning)

# 必须早于 argparse default 表达式：原 gallery_server.py 显式 load_dotenv(.env)
# 后再解析命令行，这样 --library-root 的默认值才能拿到 .env 里的 LIBRARY_ROOT。
from dotenv import load_dotenv  # noqa: E402

from javlibraryscrapy.server.app import create_app, local_ip_address  # noqa: E402
from javlibraryscrapy.server.config import ROOT, load_settings  # noqa: E402

load_dotenv(ROOT / ".env", override=False)

logger = logging.getLogger("gallery.main")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="影片画廊本地服务器（FastAPI 重构版）",
    )
    # --data 默认路径：MOSTWANTED_INDEX > MOSTWANTED_LIBRARY_ROOT/javlibrary_movies.json
    # > output/javlibrary_movies.json（保持旧行为）。
    _mw_index = os.getenv("MOSTWANTED_INDEX", "").strip()
    if _mw_index:
        _default_data = _mw_index
    else:
        _mw_root = os.getenv("MOSTWANTED_LIBRARY_ROOT", "").strip()
        _default_data = (
            str(Path(_mw_root) / "javlibrary_movies.json")
            if _mw_root
            else str(ROOT / "output" / "javlibrary_movies.json")
        )
    p.add_argument(
        "--data",
        default=None,
        help=(
            "影片数据文件（JSON 或 CSV）。不传时按 .env 解析：MOSTWANTED_INDEX > "
            f"MOSTWANTED_LIBRARY_ROOT/javlibrary_movies.json > {_default_data}。"
            "显式传入后 /api/movies 与 /api/wanted 都读写这一个文件"
        ),
    )
    p.add_argument(
        "--output-dir",
        default=str(ROOT / "output"),
        help=(
            "临时数据目录：服务日志（.gallery_server.log）、封面缓存（.cover_cache/）、"
            "磁力抓取的 scratch 目录等。**持久化文件（javlibrary_movies.json / "
            "library_index.json / magnets.json）请通过 .env 的对应变量或 "
            "--magnets-index 单独指定。** zspace 配置全部走 .env 的 ZSPACE_*，"
            "运行时只读。"
        ),
    )
    p.add_argument(
        "--magnets-index",
        default=None,
        help=(
            "磁力抓取结果 JSON 路径（覆盖 .env 的 MAGNETS_INDEX；"
            "默认 output/magnets.json）。magnets_links.txt 与之同目录派生。"
        ),
    )
    p.add_argument(
        "--library-root",
        default=os.getenv("LIBRARY_ROOT", "").strip() or None,
        help="本地影片库根目录（默认从 .env 的 LIBRARY_ROOT 读取，未配置则禁用本地库功能）",
    )
    p.add_argument(
        "--library-index",
        default=None,
        help=(
            "本地库索引路径（默认沿用 LIBRARY_INDEX；未设则 output/library_index.json）。"
            "容器部署时把 LIBRARY_INDEX 指到持久目录，避免索引和临时文件混在 output/。"
        ),
    )
    p.add_argument(
        "--no-rescan-on-startup",
        action="store_true",
        help="启动时不自动扫描本地库（仅当索引缺失或 root 不一致时才会扫描）",
    )
    p.add_argument(
        "--host",
        default="0.0.0.0",
        help="监听地址（默认 0.0.0.0，允许局域网访问）",
    )
    p.add_argument("--port", type=int, default=8000, help="监听端口（默认 8000）")
    p.add_argument(
        "--image-proxy",
        choices=["auto", "on", "off"],
        default="auto",
        help="封面是否经服务端代理拉取（auto：配置了代理时启用）",
    )
    p.add_argument(
        "--open-browser",
        action="store_true",
        help="启动后自动打开浏览器（默认不打开）",
    )
    return p.parse_args(argv)


def _validate_library_root(p: Optional[str]) -> Optional[Path]:
    if not p:
        return None
    root = Path(p).resolve()
    if not root.exists():
        logger.error(f"LIBRARY_ROOT 不存在：{root}")
        sys.exit(1)
    if not root.is_dir():
        logger.error(f"LIBRARY_ROOT 不是目录：{root}")
        sys.exit(1)
    return root


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    args = parse_args(argv)

    library_root = _validate_library_root(args.library_root)
    settings = load_settings()
    # CLI 参数覆盖 .env 中的 LIBRARY_ROOT
    if library_root is not None:
        settings.library_root = library_root
    if args.library_index:
        settings.library_index = Path(args.library_index).resolve()
    if args.magnets_index:
        settings.magnets_index = Path(args.magnets_index).resolve()

    # 不传 --data → 交给 create_app 按 .env 解析（与 WantedService 同一套优先级）
    data_path = Path(args.data).resolve() if args.data else None
    output_dir = Path(args.output_dir).resolve()

    app = create_app(
        settings=settings,
        data_path=data_path,
        output_dir=output_dir,
        image_proxy_mode=args.image_proxy,
        magnets_index=settings.magnets_index,
        no_rescan_on_startup=args.no_rescan_on_startup,
    )

    # 启动 banner（保留原服务的输出风格）
    state = app.state.gallery
    local_url = f"http://127.0.0.1:{args.port}"
    display_url = (
        f"http://{local_ip_address()}:{args.port}"
        if args.host == "0.0.0.0"
        else f"http://{args.host}:{args.port}"
    )
    logger.info(f"影片画廊已启动：{local_url}")
    logger.info(f"候选数据文件：{state.data_path}")
    if args.host == "0.0.0.0":
        logger.info(f"局域网访问地址：{display_url}")
    logger.info(
        f"共 {len(state.movies)} 部影片，磁力抓取代理：{'开启' if state.proxy else '关闭'}，"
        f"封面代理：{'开启' if state.image_proxy else '关闭'}"
    )
    if library_root:
        if len(state.library_index) > 0:
            logger.info(
                f"本地库已就绪：{len(state.library_index)} 部（{library_root}），"
                f"上次扫描 {state.library_scanned_at}"
            )
        else:
            logger.info(f"本地库已配置但索引为空：{library_root}，可在页面上点击「刷新库」")
    logger.info("按 Ctrl+C 停止服务")

    if args.open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(local_url)).start()

    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        access_log=False,  # 原 stdlib 服务也没开 access log；保持安静
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
