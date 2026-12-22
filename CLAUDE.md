# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

Python 网络爬虫，用于从 **JAVBus**（按视频抓取元数据 → 生成 Kodi/Plex NFO）和 **JAVLibrary**（多页 "Most Wanted" 列表 → JSON/CSV）抓取成人视频元数据。基于 [Scrapling](https://github.com/D4Vinci/Scrapling) 框架实现 JavaScript 渲染和 Cloudflare 绕过。`pyproject.toml` 中项目名为 `javlibraryscrapy`，Python 3.11，使用 `uv` 管理依赖。主要面向 Windows 平台（工作流用 `robocopy` 处理大文件；`scripts/` 下还有 PowerShell 脚本）。

项目按标准 src-layout 组织：所有 Python 包在 `src/javlibraryscrapy/` 下；`scripts/` 仅放 PowerShell 运维脚本；`tests/` 复数（pytest 习惯）按 `unit/` 和 `integration/` 分。

## 常用命令

```bash
# 安装/同步依赖
uv sync                   # 仅运行时依赖（默认）
uv sync --group dev       # 含 pytest + pytest-asyncio（跑 `uv run pytest` 之前需要）

# JAVBus：扫描视频目录，抓取元数据，生成 NFO + 封面
uv run python -m javlibraryscrapy.scraping.javbus
# （会交互式提示输入视频目录）

# JAVLibrary：爬取 "Most Wanted" 列表，输出 JSON/CSV
uv run python -m javlibraryscrapy.scraping.javlibrary

# 最想要列表 → 本地库（每部一个文件夹，含 <CARID> <title>.nfo / poster.jpg / fanart.jpg）
uv run python -m javlibraryscrapy.cli.export_mostwanted
# 等价于：uv run python -m javlibraryscrapy.cli.export_mostwanted --source output/javlibrary_movies.json --library-root "$MOSTWANTED_LIBRARY_ROOT"
uv run python -m javlibraryscrapy.cli.export_mostwanted --library-root "Z:\\JAV\\MostWanted" --overwrite  # 强制覆盖已存在
uv run python -m javlibraryscrapy.cli.export_mostwanted --dry-run  # 只打印计划，不写文件
uv run python -m javlibraryscrapy.cli.export_mostwanted --limit 5  # 只处理前 5 部（调试用）
uv run python -m javlibraryscrapy.cli.export_mostwanted --skip-javbus  # 只下 poster.jpg，跳过 JAVBus 抓取

# 影片画廊（FastAPI + uvicorn，把 output/ 的结果以卡片展示，勾选后一键抓磁力链接）
uv run python -m javlibraryscrapy.cli.gallery [--port 8000] [--data output/javlibrary_movies.json] [--open-browser]
# 加上本地库（需在 .env 配置 LIBRARY_ROOT）：
uv run python -m javlibraryscrapy.cli.gallery --library-root "Z:\\JAV"
# 等价的 console_script（pyproject [project.scripts] 暴露）：
javlibraryscrapy-gallery --help
# 极空间下载任务管理：列出未完成任务 / 清理僵尸任务（目录已不存在、或超过 N 小时没写入）
uv run python -m javlibraryscrapy.cli.zspace_tasks list [--all] [--json output/tasks.json]
uv run python -m javlibraryscrapy.cli.zspace_tasks prune [--hours 24] [--yes]
# 后台启停（Windows）：用 PowerShell 脚本管理 uvicorn 进程（PID 持久化 + 日志）
pwsh scripts/Start-GalleryServer.ps1 -Action Start     # 后台启动（pythonw），PID 写入 output/.gallery_server.pid
pwsh scripts/Start-GalleryServer.ps1 -Action Status   # 显示 PID/内存/端点探活/最近日志
pwsh scripts/Start-GalleryServer.ps1 -Action Stop      # 优雅停止（PID 文件 + 端口双定位）
pwsh scripts/Start-GalleryServer.ps1 -Action Restart   # Stop 后自动 Start
pwsh scripts/Start-GalleryServer.ps1 -Action Start -Port 8080 -LibraryRoot "Z:\\JAV" -OpenBrowser  # 默认不打开浏览器，加 -OpenBrowser 才打开

# Docker 一键打包 / 启停（容器内只跑 FastAPI 画廊，爬虫/CLI 工作流仍在宿主机）
pwsh scripts/Start-DockerGallery.ps1 -Action Build      # 首次构建镜像（装 chromium，约 5-10 分钟）
pwsh scripts/Start-DockerGallery.ps1 -Action Up         # 后台启动（首次会自动从 .env.docker.example 复制成 .env.docker）
pwsh scripts/Start-DockerGallery.ps1 -Action Status     # 容器/镜像/端口探测
pwsh scripts/Start-DockerGallery.ps1 -Action Restart     # 仅重启容器
pwsh scripts/Start-DockerGallery.ps1 -Action Logs -Tail 100   # 跟踪画廊日志
pwsh scripts/Start-DockerGallery.ps1 -Action Down       # 停掉容器（数据卷保留）

# 单独跑本地库扫描（不启动 server）：
uv run python -m javlibraryscrapy.library.scanner --root "Z:\\JAV" --index output/library_index.json
# 把本地库的 "<carid> <title>-poster.jpg" 之类命名复制成 scanner 识别的标准名（PowerShell）：
pwsh scripts/Sync-LibraryCoverNames.ps1 [-LibraryRoot "Z:\\JAV"] [-DryRun | -Force]
# 把历史 movie.nfo 改名成「与视频同名」的 <CARID> <title>.nfo（极影视/Kodi/Plex 都认）：
uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV"          # dry-run
uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV" --apply  # 真改名
uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root "Z:\\Private\\JAV" --apply --prune-legacy  # 改名 + 删掉「内容完全相同」的 movie.nfo 残留（内容不同的保留）
# 清理历史 NFO 里被误写成独立条目的 "/"（旧 split_text 把 "A / B" 拆出 "/"，极空间会显示成 "A /// B"）：
uv run python -m javlibraryscrapy.cli.fix_nfo_separators --library-root "Z:\\Private\\JAV"          # dry-run
uv run python -m javlibraryscrapy.cli.fix_nfo_separators --library-root "Z:\\Private\\JAV" --apply  # 真正清理
# 一键登录极空间 NAS，更新画廊容器使用的 GHCR 镜像（拉取 + 重建容器 + 探活）：
pwsh scripts/Update-NasGalleryImage.ps1 [-Image ghcr.io/izumihoshi/javlibraryscrapy:latest] [-Container javlibraryscrapy-gallery] [-Timeout 3600] [-TaskWait 30] [-Port 8000] [-SkipHealthCheck]
# 网络受限时更新画廊：不拉 GHCR，在 NAS 当前镜像上叠当前 git 源码构建增量镜像并重建容器
# （通过 SSH 操作，需要 NAS SSH 凭据 + sudo；包装层自动带 `uv run --group deploy`）：
# 默认先通过极空间接口确认没有进行中的「更新镜像」任务（有则中止），-SkipPullTaskCheck 可跳过
pwsh scripts/Update-NasGalleryImageIncremental.ps1 [-Ref HEAD] [-Container javlibraryscrapy-gallery] [-Image ghcr.io/izumihoshi/javlibraryscrapy:latest] [-BaseImage <本地镜像>] [-Port 8000] [-HealthTimeout 90] [-Force] [-BuildOnly] [-SkipHealthCheck] [-SkipPullTaskCheck]

# 端到端工作流：移动大视频 → 去除 "@" 前缀 → 抓取
uv run python -m javlibraryscrapy.cli.workflow <download_path> <output_path> [--min-size 500] [--dry-run]
# --dry-run 全程只读：只打印计划（含 _staging 恢复 / 目标冲突情况），不建目录、不移动、不改名、不删除

# 按大小过滤移动视频（Windows 下 ≥100MB 文件使用 robocopy）
uv run python -m javlibraryscrapy.cli.move_videos <source> <destination> [--min-size 500]

# 去除文件名中的 "@site.com@" 前缀
uv run python -m javlibraryscrapy.cli.rename_at_symbol <path> [--preview]

# 恢复 wanted JSON（NFS folder → JSON）：若 javlibrary_movies.json 丢失/回滚，用 NFS 上现存的电影 folder 反推数据
uv run python scripts/restore_wanted_from_folders.py [--dry-run] [--mw-root Z:/JAV/MostWanted] [--json output/javlibrary_movies.json]

# 调试辅助脚本（手动脚本，不是 pytest；tests/ 里 .py 是 Python，.ps1 是 PowerShell 辅助）
uv run pytest tests/unit/                 # 单元测试（pytest 在 [dependency-groups].dev，uv sync --group dev 安装）
uv run pytest tests/integration/          # 集成测试（启动子进程画廊服务）
uv run python tests/unit/debug_scraper.py  # 诊断 AsyncDynamicSession 加载
uv run python tests/unit/test_scraper.py   # 仅爬取 JAVLibrary 首页
uv run python tests/unit/verify_parsing.py # 解析 temp/ 中保存的 HTML 文件
uv run python tests/unit/verify_abf.py     # 校验具体车牌 ABF-* 的解析
uv run python tests/unit/test_library_scanner.py # 离线跑 library_scanner 单元测试
uv run python tests/integration/test_gallery_server_library.py # 离线跑画廊 + 本地库集成测试
```

> `tests/` 目录下是手动调试脚本 + pytest 测试，按 `unit/` / `integration/` 分目录。

## 架构

### 爬虫（顶层入口）

- **`src/javlibraryscrapy/scraping/javbus.py`** — `JavbusSpider`：扫描视频目录，提取车牌，通过 `AsyncDynamicSession` 抓取 JAVBus 视频详情页，下载封面，在 `<root>/<CARID> <title>/` 下生成 NFO + poster/fanart。
  - `parse()` 提取标题、发行日期、制作商/发行商、类别、演员、封面 URL、**樣品圖像 URL 列表**（`#sample-waterfall a.sample-box[href]`）和磁力链接（`_extract_magnet_link` 中按 HD+字幕 > HD > 标准 优先级）。
  - **`download_cover()`** 与新增的 **`download_samples()`**：cover 落地为 `<root>/<CARID>.png`；samples 落地为 `<root>/<CARID>_sample_NNN.jpg`（按 URL 顺序编号）。两者都带 JAVBus Referer 头，幂等（已存在跳过）。Caller 负责把临时文件移动到目标目录 —— wanted refresh 的 Phase 3 会把 cover 重命名为 `cover.jpg`、samples 重命名为 `sample_NNN.jpg` 落到 `<MOSTWANTED_LIBRARY_ROOT>/<CARID> <title>/`。
  - **磁链解析鲁棒性**（commit `45e0d9a`）：`_extract_magnet_link` 优先尝试 `a.magnet-link` / `link-magnet` class；若页面里没有这些 class（部分画廊详情页的 HTML 结构），回退到全文正则匹配 `magnet:?xt=urn:btih:...`，避免漏抓；解析过程会写 debug 日志便于追踪。
  - `download_cover()` 使用同步 `requests`（而非 Scrapling session）以便显式设置 `Referer` 头指向视频页面 —— 这是避免 403 的必需操作。封面初次保存到 `root_dir/<car_id>.png`，然后 `process_movie()` 在每个视频子目录中将其重命名为 `fanart.png`。
  - `process_movie()` 被 `cli/workflow.py` 子类化以重定向输出到不同目录（构造后设置 `spider.output_dir = output_path`；子类把封面复制到子目录，而不是原地重命名）。

### `src/javlibraryscrapy/scraping/exporter.py` —— `MovieExporter`（统一削刮入口）

设计目标：把三套并行的 JAVBus 削刮代码（`cli/workflow.py` step3、`cli/export_mostwanted.py`、`server/services/wanted_refresh.py:scrape_one_javbus`）合并到单一接口。所有"按车号削刮并写本地库"的需求都走这个类。

继承自 `JavbusSpider`，沿用其：
- `javbus_url` / `javbus_base_url` / `proxy`（从 .env 读）
- `parse()` / `_extract_magnet_link()` / `download_cover()` / `download_samples()`
- `crawl_and_process()`（AsyncDynamicSession 生命周期管理）

**4 个开关**：
| 参数 | 用途 | 默认 |
|---|---|---|
| `move_video` | 把源视频移进子目录（workflow=True，其它=False） | False |
| `download_samples` | 下载 JAVBus sample waterfall（wanted_refresh=False，其它=True） | True |
| `collect_magnets` | 收集 magnet 到集中 `magnets.json` | True |
| `magnets_index` | 集中 magnet JSON 路径（None → `<output_root>/magnets.json`） | None |
| `javlibrary_proxy` | JAVLibrary 缩略图下载代理（None → 沿用 `self.proxy`） | None |

**主入口**：`await exporter.export_movies(car_list, cover_urls=...)`，返回 `{total, written, failed, skipped, magnets_collected}`。

**输出布局**（每部影片统一）：
```
<output_root>/<CARID> <title>/
├── <CARID> <title>.<ext>        # 视频（move_video=True 时）
├── <CARID> <title>.nfo          # 与视频同名（Kodi/Plex/极影视通用）
├── poster.jpg                   # JAVLibrary 缩略图
├── fanart.jpg                   # JAVBus 原图（统一扩展名）
└── sample_NNN.jpg               # JAVBus sample waterfall
<output_root>/
├── magnets.json                 # 集中索引（schema v2）
└── magnets_links.txt            # 一行一条 magnet（仅 status=ok）
```

**调用方配置矩阵**：

| 调用方 | move_video | download_samples | collect_magnets | magnets_index |
|---|---|---|---|---|
| `cli/workflow.py` step3 | ✅ | ✅ | ✅ | `<output_path>/magnets.json` |
| `cli/export_mostwanted.py` | ❌ | ✅ | ✅ | `<library_root>/magnets.json` |
| `wanted_refresh.scrape_one_javbus` | ❌ | ❌ | ❌ | （不主动写；gallery 单独管） |

⚠️ **注意**：`MovieExporter` 内部存 `download_samples` 开关到 `self._download_samples_enabled`，避免遮蔽父类的 `download_samples()` 方法。

**旧库迁移**：见 `scripts/migrate_to_unified_naming.py` —— 把 `cover.jpg` → `fanart.jpg`、`fanart.png` → `fanart.jpg`、`poster.png` → `poster.jpg`。NFO 不在这个脚本里（规则已改成「与视频同名」），用 `uv run python -m javlibraryscrapy.cli.normalize_nfo --library-root <库根>` 把历史 `movie.nfo` 改名成 `<CARID> <title>.nfo`（默认 dry-run，加 `--apply` 执行）。两个脚本默认都 dry-run。

设计文档：`docs/workflow-design.md`。

- **`src/javlibraryscrapy/scraping/javlibrary.py`** — `JAVLibrarySpider`：爬取 JAVLibrary `vl_mostwanted.php`（或可配置的基础 URL），自动检测总页数，页间休眠 3 秒，导出 `movies.json` + `movies.csv`。输出位置优先级：`.env` 的 `MOSTWANTED_INDEX`（直接控制 JSON 文件路径）> `MOSTWANTED_LIBRARY_ROOT`（库根目录）> 项目内 `output/`。使用 `stealth_mode=True` 和 90 秒超时以通过 Cloudflare 验证。
- **`src/javlibraryscrapy/cli/export_mostwanted.py`** — 把 JAVLibrary `movies.json` 导出到本地库。对每部影片建 `<root>/<CARID> <title>/`，写 `<CARID> <title>.nfo`（用 `JavbusSpider.parse()` 拉 JAVBus 详情页元数据填 NFO，文件名与视频同名）+ `poster.jpg`（JAVLibrary 缩略图）+ `fanart.jpg`（JAVBus 横版原图）。复用 `JavbusSpider` 处理 JAVBus 部分，仅覆写 `process_movie` 把 `fanart.png → fanart.jpg`、不做 `split_poster_from_fanart`。默认跳过已存在文件夹；排除列表与 `find_car_bus` 一致（`HEYZO/PONDO/CARIB/OKYOHOT`，这些在 JAVBus 上没页面）。`--source` 默认优先级：`MOSTWANTED_INDEX` > `MOSTWANTED_LIBRARY_ROOT/javlibrary_movies.json` > `output/javlibrary_movies.json`；`--library-root` 仍只从 `MOSTWANTED_LIBRARY_ROOT` 读。

两个爬虫都使用 `scrapling.fetchers.AsyncDynamicSession` 进行 JS 渲染。

### `src/javlibraryscrapy/utils/`

- **`car.py`** — `find_car_bus(file, list_suren_car)` 从大写后的文件名中提取 JAVBus 车牌号。三个正则分支按优先级顺序：`T28-###`、`##ID-###`（如 `20ID-020`）、标准 `[A-Z]+-###`。从长后缀中去除前导零（`AVOP00127` → `AVOP-127`）。`find_car_bus` 内部硬编码的排除列表：`HEYZO`、`PONDO`、`CARIB`、`OKYOHOT`（这些在 JAVBus 上不存在页面）。`javbuscar(root_dir)` 包装器遍历目录，对每个视频调用 `find_car_bus(file, ["LUXU", "MIUM"])`（`LUXU`/`MIUM` 由调用方传入，不由 `find_car_bus` 自身强制），返回 `[(car_id, file_path), ...]`。
- **`filesave.py`** — `write_xml(nfo_path, info)` 生成 Kodi/Plex NFO，硬编码 `mpaa=NC-17`、`countrycode=JP`、`country=日本`；按空格分割类别/演员；转义 XML。`rename()` 是 `Path.rename` 的安全包装，目标存在时 no-op。
- **`nfo.py`** — NFO 命名/查找的单一来源。规则：NFO **与视频同名**（`<视频名>.nfo`），这是极影视/Kodi/Plex 的公共超集；不再生成 `movie.nfo`。提供 `pick_video()`（按体积取主视频）、`nfo_path_for_video()` / `nfo_path_for_folder()`（无视频时用目录名，供 wanted 阶段用）、`find_nfo()`（读时优先级：视频同名 → 目录同名 → `movie.nfo` → `<CARID>.nfo` → 唯一 `*.nfo`，向后兼容老库）、`normalize_nfo_name()`（把历史 `movie.nfo` 改名成同名，冲突不覆盖）。`VIDEO_EXTENSIONS` 也定义在这里，`library.scanner` re-export。
- **`fanart.py`** — `split_poster_from_fanart(fanart, poster)` 从 fanart 的**右边缘**裁剪出 5:7 比例（这就是 JAVBus 海报叠在 fanart 上的布局）。注意：`process_all_fanarts()` 是死代码 —— `poster_path` 赋值在循环体的错误作用域内。

### `src/javlibraryscrapy/cli/`

- **`move_videos.py`** — 递归复制视频文件，带 `--min-size` 过滤（默认 500 MB）。≥100 MB 文件通过 `robocopy`（Windows）处理以显示进度；较小文件使用 `shutil.move`。文件名冲突时交互式提示（覆盖 / 跳过 / 重命名）。
- **`rename_at_symbol.py`** — 去除文件名中第一个 `@` 之前的所有内容（`hkbisi.com@ABF-340-C.mp4` → `ABF-340-C.mp4`）。支持 `--preview`。
- **`gallery.py`** — CLI 入口（argparse + uvicorn.run）。等价于 `python -m javlibraryscrapy.cli.gallery` 或 `javlibraryscrapy-gallery`（[project.scripts] 暴露）。

### `src/javlibraryscrapy/server/`

- FastAPI + uvicorn 的重构版本。包布局：
  - `app.py` — `create_app()` 工厂 + `local_ip_address()`（局域网展示用）
  - `config.py` — 从 `.env` 读取的 `Settings`（pydantic-settings）
  - `models.py` — 请求/响应 Pydantic 模型（保留原服务的 JSON shape）
  - `services/` — 业务逻辑：`jobs.py`（`ScrapeJob` 状态机 + `JobLogHandler`）、`jobs_runner.py`、`wanted.py`（wanted 列表）、`wanted_refresh.py`（单部刷新）、`library.py`（本地库查询 / 详情 / 报警）、`covers.py`（封面代理）、`reviews.py`（JAVLibrary 评论抓取缓存；30 分钟内存 TTL）、`download_tasks.py`（下载任务的磁盘体检与僵尸判定，纯函数、可单测）
  - `routes/` — HTTP 路由层：仅做请求解析 + 响应包装。模块按资源拆分：`movies`、`scrape`、`covers`、`folder`、`library`、`reviews`、`rescan`、`wanted`（合并了 refresh + images）、`pages`
  - 关键行为：
    - 读取 javlibrary_movies.json（路径由 `.env` 的 `MOSTWANTED_INDEX` 决定，缺失时回退 `.csv`），以卡片 + 复选框形式展示；勾选后点"抓取选中的磁力"，后端在**后台线程**里 `asyncio.run(MagnetSpider.crawl_and_process(...))`，结果写入 `<MAGNETS_INDEX>` + 同目录派生的 `magnets_links.txt`（纯磁力链接，每行一条；`MAGNETS_INDEX` 默认 `output/magnets.json`）。
    - **`output/` 仅承载临时数据**：服务日志（`.gallery_server.log`）、PID 文件（`.gallery_server.pid`）、封面缓存（`.cover_cache/`）、磁力抓取的 scratch 目录。**所有持久化文件都通过 .env 变量单独指定**：`MOSTWANTED_INDEX`（wanted JSON）/ `LIBRARY_INDEX`（本地库索引）/ `MAGNETS_INDEX`（磁力结果），不设时退回 `output/` 兜底。**zspace 配置全部走 .env 的 `ZSPACE_*`，运行时只读**（不再有 UI 编辑入口；改完重启服务）。
    - `MagnetSpider(JavbusSpider)` 覆写 `download_cover()` 返回 `None`（跳过封面下载）和 `process_movie()`（不落地 NFO/视频，只把磁力记录到 `ScrapeJob`）；`crawl_and_process` 要求 `[(car_id, video_path), ...]`，这里视频路径传空串占位。
    - 进度靠 `ScrapeJob` 状态机 + 一个临时挂到 root logger 的 `JobLogHandler` 实时回传日志。因为 `crawl_and_process` 按顺序处理且仅在成功时回调，"正在抓取 X" 取的是首个仍为 `pending` 的车牌；任务结束时残留的 `pending` 统一标记为 `failed`。
    - 同一时刻只允许一个任务（第二次提交返回 409；`saving` 状态也算进行中）；`code` 必须匹配 `[A-Z0-9_-]{2,32}` 才会被拼进 URL。
    - 全部车牌本地已有正片 → HTTP 200 + `{"outcome": "no_work", "error", "skipped"}`，**没有 `job_id`**，前端不启动轮询。
    - 任务状态 `running → saving → done | error`；结果文件写盘失败时 `save_failed=true`，`POST /api/job/{id}/save` 只重写 `magnets.json` / `magnets_links.txt`、不重新联网。
    - 「本地已有」统一用 `LibraryIndex.find_video_match`（命中目录必须含正片；仅有海报/NFO 的目录在 `/api/wanted` 里以 `local_meta_only=true` 区分）。同片查找走惰性构建的查找表（归一化车牌 / 基础车牌 → 索引键，`upsert` 后失效），命中和未命中都不扫全索引。
    - **删除候选**：`POST /api/wanted/{carid}/delete?confirm=true` **默认只标记** `_status="deleted"`、不碰磁盘；带 `remove_assets=true` 才清素材目录，且只在显式 `MOSTWANTED_LIBRARY_ROOT` 下、唯一匹配且不含视频（含 `.part`）时才 `rmtree`，提交时按此刻的磁盘状态重判（回执里 `record_marked` 与 `assets_removed` 分开给）。`GET /api/wanted/{carid}/delete-preview` 是只读预演，返回素材目录与文件数；前端 `delete-confirm.js` 用它展示，「同时删除素材目录」默认不勾选。
    - 磁力任务里没有要抓的车牌（全部命中 wanted 缓存）时不建 spider、不开浏览器会话，直接写结果文件。
    - `/api/cover?url=` 用 `requests` + `.env` 代理在服务端拉封面并缓存到 `output/.cover_cache/`（`--image-proxy auto` 时，配了代理才启用）—— `pics.dmm.co.jp` 的图在部分网络下浏览器直连拿不到。
    - **单部刷新**（commit `0471157`）：`wanted_refresh` 路由对单条车牌重新拉 JAVBus，可保留已选状态、避免整页重抓。
    - **影片评论**（`scraping/javlibrary_reviews.py` + `services/reviews.py` + `routes/reviews.py`）：`GET /api/reviews/{carid}[?refresh=true]` 按需抓 JAVLibrary 的「使用者评论」(`videoreviews.php`) 与「使用者文章」(`videocomments.php`，逐页最多 10 页)，合并后过滤明显广告、纯链接、纯图片、空评论，再按 `scoreup` 降序（同赞数按日期、评论 id 降序）返回；结果在服务进程内缓存 30 分钟。wanted JSON 有影片 `id` 就直接用，没有（本地库卡片 / 手动添加）则走 `vl_searchbyid.php?keyword=<carid>` 搜索。抓取层显式 `trust_env=False`，避免系统 `HTTP_PROXY/HTTPS_PROXY` 覆盖 `.env` 的 `PROXY_JAVLIBRARY_ENABLED`（c99i.com 走 Clash 会 403，直连 200）。前端 `static/js/reviews.js` 提供 wanted / library 共用的评论弹窗，卡片上的「💬 评论」按钮触发。
    - **下载任务管理**（`cli/zspace_tasks.py` + `services/download_tasks.py`）：`/downloader/list` 默认只回最近 20 条（全量要传 `size=<total>`，`{"type":"loading"}` 只回未完成项）；删任务端点是 `POST /downloader/del`，必须 **form 编码** + `id`/`type` 字段（`ids`/`task_ids` 等写法一律 `N202003 参数错误`），而且**只删任务、不删文件**。僵尸判定只看磁盘事实：未完成 +（下载目录已不存在 或 目录内超过 N 小时没写入），已完成任务永不动。
  - 页面入口在 `src/javlibraryscrapy/static/index.html`，由 `app.py` 的 `StaticFiles` 挂载在 `/static/` 提供；`pages.py` 的 4 个 GET 路由（`/`、`/index.html`、`/wanted`、`/library`）统一返回同一份 `index.html`（`FileResponse`，浏览器 `If-Modified-Since` 自动 304，改完前端文件刷新即生效，不需重启服务）。模板同时承载 `/wanted`（爬取结果）和 `/library`（本地库）双页面 + 顶部导航 + 海报灯箱（commit `0471157` 的双页面灯箱指 wanted/library 两个页面共用一个灯箱组件）。
   - 前端拆分为零构建的原生 ES modules（`src/javlibraryscrapy/static/js/`）：`main.js` 入口根据 `location.pathname` 路由；通用工具 `utils.js`、接口错误解析 `api.js`、任务快照/汇总 `job-model.js`、任务轮询 `poller.js`、确认框通用管线 `confirm-dialog.js`（等待决定 / 执行期锁按钮 / 触发按钮禁用与焦点还原）、整理预览确认 `organize-confirm.js`（确认后先重新预演复核，计划有变化就要求重新确认）、删除确认 `delete-confirm.js`、月份选择器 `month-picker.js`、Tooltip `tooltip.js`、多图灯箱 `lightbox.js`、评论弹窗 `reviews.js` 是共用叶子；`wanted.js` / `library.js` 是页面初始化（单函数闭包持有本地状态）。CSS 拆为 `app.css`（变量 + 布局 + 组件）+ `responsive.css`（触屏/窄屏 `@media`）。

> `scripts/README.md` 引用的 `scripts/workflow.py` 不存在 —— 工作流位于 `src/javlibraryscrapy/cli/workflow.py`。`scripts/` 下只有 PowerShell 脚本：
> - `Start-GalleryServer.ps1` —— FastAPI 画廊的后台启停 / 探活（PID + 端口双定位，日志写到 `output/.gallery_server.log`）。
> - `Sync-LibraryCoverNames.ps1` —— 把本机 `<carid> <title>-poster.jpg` 等命名复制成 `library_scanner` 识别的标准名。
> - `Update-NasGalleryImage.ps1` —— 一键登录极空间 NAS，拉取最新镜像、重建画廊容器并探活 `/api/movies`。
> - `Update-NasGalleryImageIncremental.ps1` —— 通过 SSH 在 NAS 上以当前容器镜像为基镜像叠当前 git 快照，构建本地增量镜像并重建画廊容器（不拉 GHCR；只覆盖代码，不执行 `uv sync`）。运行前和切换容器前会确认极空间没有进行中的「更新镜像」任务（那种任务完成时会重建容器），有则中止，`-SkipPullTaskCheck` 可跳过。依赖 `deploy` 依赖组的 `paramiko`，细节见 `scripts/README.md`。
> - `Move-VideoFiles.ps1` / `Rename-FilesByAtSymbol.ps1` —— 对应早期的 `src/javlibraryscrapy/cli/move_videos.py` / `src/javlibraryscrapy/cli/rename_at_symbol.py`，保留以备旧流程使用。

### `src/javlibraryscrapy/cli/workflow.py`（权威的端到端流水线）

三步流程（视频先落到 `<output_path>/_staging/`，最终按月份桶 `<output_path>/<YYYY-MM>/<CARID> <title>/` 落地，由 `MovieExporter` 完成）：
1. `step1_move_videos()` — 用 `shutil.move` 将 `download_path` 中所有 ≥`--min-size` MB 的文件移动到 `_staging/` 顶层，清掉变空的原父目录；返回路径列表。
2. `step2_clean_at_prefix_for_paths()` — 去掉这批文件名的 `@` 前缀，通过 `renamed={旧路径: 新路径}` 把新路径交回调用方（**必须沿新路径继续**，否则 step3 整批跳过）。
3. `step3_scrape_from_paths()` — 识别车牌后交给 `MovieExporter(output_root=output_path, bucket_by_month=True)`。

**恢复路径**：`_staging/` 顶层已有视频、或月份桶里有"已完整影片目录"时跳过 step1/2，先把完整目录搬回 `output_path`（目标已存在则**保留在 staging 并汇报**）。

**安全约束**：`--dry-run` 全程只读；`_cleanup_staging()` 只删**本批次车牌**的临时产物（`<CARID>.png` / `<CARID>_sample_NNN.jpg`，不按文件名形状猜）和**确认已空**的目录（`rmdir`），绝不 `rmtree` 非空目录。`workflow()` 返回 `{"status": dry_run|done|no_videos|nothing_exported|error, ...}`，`main()` 据此返回非零退出码。

### 本地影片库（`src/javlibraryscrapy/library/scanner.py` + `javlibraryscrapy.cli.gallery` 集成）

从 `Z:\JAV`（`LIBRARY_ROOT`）扫描已下载影片，在画廊服务里新增 `/library` 页面，并在 JAVLibrary 页面上给已下载的车牌打 badge。设计文档：[`docs/library-feature.md`](docs/library-feature.md)。

- `src/javlibraryscrapy/library/scanner.py` — 独立模块，提供：
  - `scan_library(root)` — 递归扫描 `root`（策略：遇到任一含视频文件的目录就停止深入），返回 `(Dict[carid, MovieEntry], ScanStats)`
  - `LibraryIndex` — 索引包装类；`find_match(code)` 判定"同片"：精确 / 忽略分隔符相等（`IPX688` ↔ `IPX-688`）/ 同一基础车牌（`字母数字-数字`）的不同版本（`ABC-123` ↔ `ABC-123-C`、`ABC-123-CH`）；`ABC-123` 与 `ABC-1234` **不算**同片。`find_video_match(code)` 在全部同片条目里找含正片的那个（精确键目录只有资料、别名目录有正片也算本地已有），画廊里"本地已有 / 已整理 / 抓取跳过"都用它。
  - `scan_library()` 在根目录不可读 / 子目录遍历失败时把错误写进 `ScanStats.errors`；`GalleryState._run_rescan` 遇到 errors **不替换已有索引**（只在没有旧索引时落盘），错误通过 `/api/library/status` 暴露。
  - `save_index` / `load_index` — 原子写入 + 加载 `output/library_index.json`（schema_version=1）
  - CLI：`uv run python -m javlibraryscrapy.library.scanner --root Z:\JAV`
- 画廊集成（实际逻辑在 `src/javlibraryscrapy/server/` 包）：
  - `GalleryState.library_root` / `library_index` / `scan_state`：启动时按需加载索引（root 不一致则等手动刷新），后台线程扫描
  - `/library` 页面 + `/api/library*` 端点（列表/详情/状态/重扫/报警）；`/api/movies` 返回时附加 `local_exists` / `library_folder`；`/api/scrape` 自动跳过本地已存在的车牌（**不入 `magnets_links.txt`**，但 `magnets.json` v2 仍记录 `status=local_skip` 与 `library_folder`）
  - **路径归一化**（commit `c0ab1d7`）：用户传入的 `LIBRARY_ROOT` 和索引里已存的路径可能一个用映射盘（`Z:\JAV`）一个用 UNC（`\\nas\JAV`），形参上看着不一样但其实指向同一物理卷；服务启动 / 扫描 / 查询时统一走规范化比较，避免"索引被判定为 root 不一致 → 强制重扫"的误判。
  - `/api/local-cover` 读本地 `poster.jpg`（按 poster/folder/cover 顺序自动挑选，受 `library_root` 越界检查保护）
  - 前端入口 `src/javlibraryscrapy/static/index.html` 重构为支持 `/wanted` + `/library` 双路由 + 顶部导航 + badge tooltip + 搜索/分页/翻页/打开文件夹 + 双页面共用的海报灯箱（commit `0471157`）。原 117 KB 单 HTML 拆为 `static/index.html`（入口 HTML）+ `css/{app,responsive}.css` + `js/{main,utils,month-picker,tooltip,lightbox,wanted,library}.js`，每个 JS 文件 <900 行，最大文件是 `wanted.js`（869 行）而非 2901 行。
- `src/javlibraryscrapy/library/partials.py` — 「完整 .part 识别」：下载器常卡在 9x% 不动，正片其实已下完但文件名一直保留 `.part`/`.xltd`。光看后缀判断不了，光看 ffprobe 能读时长也不够（moov 在、但中间整段是零）。所以用三道闸判定：① ffprobe 能解析容器且时长合理；② 头/中/尾抽样解码 `-v error` 无报错；③ 全文件等距抽 64 个 64KB 块，不能出现「几乎全零」的空洞。三道全过才算完整。提供 `split_partial_name()` / `verify_partial()` / `verify_partial_cached()` / `iter_partials()`，CLI 体检：
  `uv run python -m javlibraryscrapy.library.partials --root "Z:\\Private\\UnScraper" [--code ABC-123] [--min-size 1] [--json out.json]`
  需要 `ffprobe`/`ffmpeg` 在 PATH（可用 `FFMPEG_BIN`/`FFPROBE_BIN` 覆盖）；找不到工具时一律判「不可校验」，绝不瞎猜。
- `src/javlibraryscrapy/library/organizer.py` 的接入：`organize_movie(..., accept_complete_partials=True)`（对应 `.env` 的 `ORGANIZE_ACCEPT_COMPLETE_PARTIALS`）时，带 `.part` 后缀但校验通过的文件会被当正片搬走（目标名去掉标记、用真实扩展名 `.mp4`），并通过返回值的 `verified_partials` 暴露；校验不通过仍按未下完处理（源目录保留）。此外 `_safe_exists()` 兜住 SMB 上「刚删/刚搬走的路径 stat 抛 WinError 59」的问题。
- `scripts/Sync-LibraryCoverNames.ps1` — 一次性工具：把本地库里 `<carid> <title>-poster.jpg` / `...-fanart.jpg` / `<carid> <title>.nfo` 这类本机实际命名，复制一份成 `library_scanner` 识别的标准名（`poster.jpg` / `fanart.jpg` / `<视频名>.nfo`（与视频同名））。原文件不动；`-DryRun` 只打印计划，`-Force` 覆盖已存在的标准名文件。一次 `Get-ChildItem` 拿齐文件夹内容再做批量决策，避免大量 PSObject 实例化。

## 仓库布局（精选）

- `output/` — `cli/workflow.py` 结果和 JAVLibrary `movies.json`/`movies.csv` 的默认目的地。仓库中已存在（可能是历史运行产物）。画廊的磁力结果也写在这里（`magnets.json` v2 含 `local_skip`、`magnets_links.txt`），封面缓存在 `output/.cover_cache/`（已 gitignore），本地库索引 `output/library_index.json`（已 gitignore），画廊后台运行 PID 在 `output/.gallery_server.pid`、日志在 `output/.gallery_server.log`。**⚠️ 整个 `output/` 在 `.gitignore` 里**，包括 `javlibrary_movies.json` —— 任何 `git rm`/`git reset`/分支回滚都会丢数据。若被误删，用 `scripts/restore_wanted_from_folders.py` 从 NFS `<MOSTWANTED_LIBRARY_ROOT>` 上的 `<CODE> <title>/` folder 反推；release_date 会留空，下次 `refresh_wanted` 自动补回。
- `src/javlibraryscrapy/` — 主包（见上方架构一节），按 `scraping/`、`library/`、`cli/`、`server/`、`utils/`、`static/` 分子包。
- `src/javlibraryscrapy/static/` — 前端静态资源（由 FastAPI `StaticFiles` 挂载在 `/static/`）：`index.html` 入口、`css/{app,responsive}.css`、`js/{main,utils,month-picker,tooltip,lightbox,reviews,wanted,library}.js`。零构建链，改完文件刷新页面即生效。
- `tests/` — pytest 测试 + 手动调试脚本，按 `unit/` / `integration/` 分目录。`tests/ps1/` 下是 PowerShell 调试脚本。
- `temp/` — `tests/unit/verify_parsing.py` 的测试夹具：调试 JAVLibrary 解析时把 HTML 响应文件保存到这里。
- `.claude/` — 本项目的 Claude Code 配置（`settings.json` 启用 `frontend-design` 插件、`settings.local.json` 放行 `Bash(*)`）。添加允许的权限或 hooks 时编辑这里。
- `.pytest_cache/` — pytest 跑测试时的本地缓存目录（自动生成），可安全删除；项目里 `tests/` 既有 pytest 套件也有手动调试脚本。
- `pyproject.toml` — 默认索引为阿里云 PyPI 镜像，`torch` 从 NJU 镜像拉取（显式 override）。`uv sync` 会使用这些配置；在镜像不可达的网络环境下，可用 `UV_INDEX_URL` 覆盖。运行时依赖包含 `fastapi`/`starlette`/`uvicorn`/`pydantic`/`pydantic-settings`（画廊用）。`[project.scripts]` 暴露 5 个 console_script 入口：`javlibraryscrapy-gallery` / `javlibraryscrapy-export` / `javlibraryscrapy-workflow` / `javlibraryscrapy-move` / `javlibraryscrapy-rename`。`[dependency-groups] deploy` 里的 `paramiko` 只给增量 NAS 镜像脚本用，不装进运行镜像。
- `docs/archive/` — 历史开发文档（Scrapling 迁移、403 排查、归档的 JAVLibrary-scraper skill 描述在 `docs/archive/SKILL.md`）。`docs/library-feature.md` 是本地库功能的设计文档。`docs/refresh-flows.md` 整理了画廊里 3 个刷新按钮（手动刷新 / 刷新库 / 单部 ↻）的完整工作流程（前端 → API → 后台 → 落盘 → 轮询）。

## 配置（`.env`）

```env
JAVBUS_URL=https://www.javbus.com        # JAVBus 站点根 URL（视频页 + 封面拼接）
JAVLIBRARY_URL=https://www.c99i.com/cn/vl_mostwanted.php  # JAVLibrary 镜像入口
PROXY=http://127.0.0.1:10808             # HTTP/HTTPS/SOCKS5 代理地址
PROXY_JAVBUS_ENABLED=false               # JAVBus 抓取 + 磁力 + 封面代理（开关 + PROXY 都得有值）
PROXY_JAVLIBRARY_ENABLED=false           # JAVLibrary 镜像抓取（开关 + PROXY 都得有值）
PROXY=http://127.0.0.1:10808              # HTTP/HTTPS/SOCKS5
SCRAPLING_LOAD_DOM=true
SCRAPLING_NETWORK_IDLE=true
SCRAPLING_DISABLE_RESOURCES=true
SCRAPLING_HEADLESS=true
SCRAPLING_TIMEOUT=30000                   # 毫秒；JAVLibrary 内部用 90 秒
LIBRARY_ROOT=Z:\JAV                       # 本地影片库根目录；不设则禁用本地库功能
LIBRARY_INDEX=output/library_index.json   # 索引输出路径（已 gitignore）
ORGANIZE_ACCEPT_COMPLETE_PARTIALS=false   # 整理时是否接受「内容已完整但还带 .part」的文件（默认关）
MOSTWANTED_INDEX=output/javlibrary_movies.json # wanted JSON 路径（默认 output/）
MAGNETS_INDEX=output/magnets.json         # 磁力结果 JSON 路径（默认 output/）
ZSPACE_ENABLED=false                       # 极空间 NAS 集成（所有 ZSPACE_* 都在 .env，运行时只读）
NAS_SSH_HOST=192.168.0.47                 # 增量镜像脚本 SSH 主机（默认取 ZSPACE_HOST）
NAS_SSH_PORT=18188                        # 增量镜像脚本 SSH 端口
# NAS_SSH_USER / NAS_SSH_PASSWORD 或 NAS_SSH_PASSWORD_FILE（两行：用户名/密码）提供 SSH 凭据
USER_AGENT=Mozilla/5.0 (...)
DOWNLOAD_TIMEOUT=10
VERIFY_SSL=false
```

JAVLibrary 在 `main()` 中直接读取 `JAVLIBRARY_URL` / `PROXY_JAVLIBRARY_ENABLED` / `PROXY`，忽略 Scrapling 前缀的变量。

## 关键技术细节

- **Cloudflare 绕过**：JAVBus 使用 `AsyncDynamicSession`，`disable_resources=True`（快约 25%）和 30 秒超时。JAVLibrary 使用 `stealth_mode=True`、`disable_resources=False`、90 秒超时。
- **封面 403 修复**：封面图片下载必须设置 `Referer: <JAVBUS_URL><car_id>` —— JAVBus 图片 CDN 不带该头会拒绝请求。
- **磁链优先级**：`HD + 字幕` > `HD` > `标准`。命中最高优先级时短路循环。
- **文件名编码**：所有 I/O 使用 UTF-8；车牌正则期望大写文件名。
- **JAVLibrary 评论代理**：`scraping/javlibrary_reviews.py` 用 `curl_cffi` Session 并显式 `trust_env=False`，只认调用方传入的 `proxy`（由 `PROXY_JAVLIBRARY_ENABLED` 决定），不被系统 `HTTP_PROXY/HTTPS_PROXY` 覆盖；c99i.com 经 10808 代理会 403，直连 200。
- **输出布局**（每个视频）：`<CARID> <title>/` 包含 `<prefix>.<ext>`（视频）、`<prefix>.nfo`（与视频同名，极影视只认同名 NFO）、`fanart.png`、`poster.png`。根目录的 `JavbusSpider.process_movie()` 把封面放到 `fanart.png`；`cli/workflow.py` 的子类同样如此。
- **测试**：`tests/unit/` 与 `tests/integration/` 下是可 pytest 跑的离线测试；`tests/unit/{debug_scraper,verify_*,check_iptd}.py` 是依赖网络/夹具的手动调试脚本。手动调试脚本生成的 HTML 夹具放到 `temp/`。

## 范围外 / 已废弃

- `deprecated/javbus.py`、`deprecated/javbus_scrapy.py` — 旧的 Selenium/Scrapy 实现，仅作参考保留。
- `docs/archive/` — 历史开发文档（Scrapling 迁移、403 排查等）。归档的 JAVLibrary-scraper skill 描述见 `docs/archive/SKILL.md`。

## PR review workflow

Sourcery reviews pull requests in this repository. After opening or pushing to a pull request, wait for the `Sourcery review` check to finish, read its summary, and follow the `<agent_instructions>` in it. If no `Sourcery review` check appears within **5 minutes**, or the check appears but has not finished within **10 minutes**, carry on without it and note in the PR that the review did not complete.
