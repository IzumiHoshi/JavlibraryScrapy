# 画廊 Playwright 回归测试（离线模拟）

针对 [PR #43](https://github.com/IzumiHoshi/JavlibraryScrapy/pull/43) 的前端改版，
以 main 的合并提交 `53fa0ab9feff8b5cf45d37cb8a5fb2b3eeaee2d1` 为基线。
不改生产代码，不启动 gallery 服务，不运行爬虫，不读取 .env，
不使用 NAS / 共享盘 / 真实影片 / 真实图片 / 网络服务。

## 安装与运行

项目本身使用 Python 3.11 和 uv。浏览器测试依赖独立放在
`tests/browser/requirements.txt`，不更改 `pyproject.toml`、`uv.lock`
或既有 Docker 安装流程；无需安装整个应用及 scraper 依赖。

在仓库根目录执行（Linux/macOS）：

```bash
python -m venv temp/browser-venv
source temp/browser-venv/bin/activate
python -m pip install -r tests/browser/requirements.txt
# 首次准备浏览器（需要网络）；Linux CI 用 --with-deps 安装系统依赖。
python -m playwright install --only-shell chromium

# 本地 fixture 契约检查：无需浏览器二进制，完全离线
python -m unittest -v tests.browser.fixture_contract

# 完整 43 个浏览器用例（浏览器已安装后可断网运行）
python -m unittest -v tests.browser.gallery_regression

# 完整独立测试（与 CI 一致）
python -m unittest -v tests.browser.fixture_contract tests.browser.gallery_regression

# 只复测 PR #43 的两个关键修复
python -m unittest -v \
  tests.browser.gallery_regression.GalleryRegression.test_wanted_batch_add_progress \
  tests.browser.gallery_regression.GalleryRegression.test_library_backfill_stop_and_indicator
```

Windows PowerShell 中使用 `temp/browser-venv/Scripts/Activate.ps1` 激活虚拟环境，
其余 Python 命令相同（多行命令可以写成一行）。
Linux 若缺系统库，可执行 `python -m playwright install --with-deps --only-shell chromium`。
建议系统安装中文字体（CI 使用 fonts-noto-cjk），避免缺字影响窄屏布局。

若本机已有可正常启动的 Chromium、但不能下载 Playwright 对应浏览器，
可显式指定可执行文件（版本兼容性自行确认）。

```bash
PLAYWRIGHT_CHROMIUM_EXECUTABLE=/path/to/chromium \
  python -m unittest -v tests.browser.gallery_regression
```

不设置此环境变量时，使用 Playwright 自带的配套 Chromium headless shell。
失败测试在 `temp/playwright-artifacts/` 保存截图和 trace（文件名为测试名）；
用 `python -m playwright show-trace temp/playwright-artifacts/<test>.zip` 查看。
可用 `PLAYWRIGHT_ARTIFACTS` 覆盖目录。现有 .gitignore 已排除 temp/。

## 测试矩阵

| 范围 | 数量 | 断言 |
| --- | ---: | --- |
| 响应式布局、菜单 | 26 | wanted/library 各 13 个 CSS viewport：280、320、360、390、479、480、599、600、760、980、1280、1281、1440；检查文档/toolbar/grid 横向溢出、20 个卡片、列数、菜单及按钮边界和真实点击可达性、Escape/外部点击关闭与焦点恢复 |
| 折叠屏 | 2 | 同一 coarse-pointer/touch context 390 → 840 → 1100 → 1440 → 390；展开保持触控尺寸、菜单可达和多列，wanted 选择状态及底部操作栏不丢失 |
| wanted 后台任务 | 2 | 批量添加 POST 挂起时菜单收起、toolbar 仍有进度、按钮禁用；任务结束恢复；手动刷新轮询从 1/4→3/4→完成 |
| library 后台任务 | 3 | 刷新库运行/完成；补齐启动后菜单不关闭、停止按钮可点、收起时圆点存在且正常状态轮询不覆盖进度、取消 POST 恰好一次、完成后恢复；刷新页面可恢复后台任务 |
| 月份选择器 | 4 | 双页面 × 280/1440；12 月份格、计数、空月禁用、跨年导航（未选择时）、ARIA、键盘打开/Escape/焦点、选择/未知/清除、URL 和实际列表过滤 |
| 深浅色 | 4 | 双页面 × 280/1440；系统主题切换后 computed style 实际变化、正文/卡片文字对比度 ≥ 4.5:1、深色下菜单与布局仍正常 |
| 搜索、选中、海报开关 | 2 | 搜索实际服务端模拟过滤、批量选择（全选 / 清本页 / 反选）、底部抓取按钮显示与状态；海报模糊开关跨导航/重载 localStorage 持久化 |
| wanted 选择范围 | 1 | 预置跨页选中：「已选 本页 X / 全部 Y」与作用范围提示、「清本页」只清当前页、「清全部 (N)」清空集合且 N=0 禁用、localStorage 同步 |
| wanted 抓取任务 | 2 | `outcome=no_work`（无 job_id）不提示已提交、不轮询、按钮复位并可立即再提交；`running → saving → done+save_failed`：saving 仍禁用、汇总行常驻、醒目提示、重试保存只发一次 POST、「重试失败项」计数不含 local_skip |
| wanted 刷新轮询容错 | 1 | `/api/wanted/refresh-status` 连续失败显示「状态未知，重连中…」、恢复后继续；连续 10 次后停止并复位「手动刷新」 |
| wanted 整理预览确认与执行前复核 | 2 | 徽章为可聚焦按钮；点击先 `dry_run`，确认框聚焦「取消」、Esc 取消不执行且焦点回徽章；确认后先复核（再预演一次），计划一致才发一次真实请求，卡片变「已整理」；复核发现计划有变化则不执行、展示最新计划并要求重新确认 |
| wanted 删除确认框 | 1 | 点 🗑️ 先取只读预演（`delete-preview`）；「同时删除素材目录」默认不勾选：不勾选时请求不带 `remove_assets`，勾选后带 `remove_assets=true`；取消 / Esc 不发请求且焦点回按钮；不能删素材时显示原因、没有勾选项 |
| wanted NAS 提示 / 仅资料 | 1 | `nas_status=unavailable` 常驻提示（≥40px 关闭按钮、可关闭、下次 load 重判）；`local_meta_only` 显示「📄 仅资料」，有正片时不显示 |
| **浏览器合计** | **51** | 每个用例使用独立浏览器 context，失败生成 trace |
| fixture 契约 | 7 | 真实临时目录/扫描索引、月份及列表契约、静态文件来源、NAS 禁用/未知 URL 拒绝、批量请求释放、取消状态机；`/api/wanted.nas_status`、`/api/scrape`（含 no_work）、`/api/job/*` 快照队列与重试保存、organize dry_run 分流与应答队列、删除预演 / 删除端点（`confirm` 与 `remove_assets`）、刷新状态 5xx 注入 |

宽度 <600px 的矩阵用例带触控/移动设备仿真，280/320 高度 640px，
其余窄屏高度 844px，宽屏高度 900px；折叠屏用例另含 1440 宽触控情况。
这里验证 CSS viewport 和粗指针，不模拟物理铰链、双屏 viewport segments、
真实系统安全区/键盘或 Safari/iOS WebKit；需要真机时另做补充。

## 模拟策略

- 直接复用 `tests/integration/test_gallery_server_library.py` 中的
  `build_jav_fixture` 和 `write_movies_json`，运行真实
  `scan_library`、`save_index`。203 个轻量合成目录中的 20 个作为浏览数据；
  增加固定月份（2024-12×7、2025-01×7、unknown×6），避免依赖当前日期。
- 每个用例新建浏览器 context 和独立 API 状态。从 **当前 checkout** 读取原始
  `static/index.html`、CSS 和 JS；通过 Playwright route 在合成 origin
  `http://gallery.test` 上响应原文件。不是复制 DOM，也不修改生产 JavaScript。
- 以当前 server routes 的字段为准，模拟列表、月份、NAS 状态和任务端点；
  批量添加使用显式 pending → resolve，补齐/刷新由测试控制每次轮询的状态，
  不用固定 sleep，不调用真实任务。
- wanted 任务相关端点默认不配置即拒绝（fail-closed），测试按需设置：
  `mock.scrape_response`、`mock.job_snapshots`（按顺序弹出，最后一个重复）、
  `mock.save_response`、`mock.organize={"dry":…,"apply":…}`、`mock.organize_dry_queue`
  （dry_run 请求先弹出队列里的应答，用完回退到 `organize["dry"]`，用来模拟复核时计划变了）、
  `mock.delete_preview` / `mock.delete_result`（删除预演与删除回执）、`mock.nas_codes` /
  `mock.zspace_status` / `mock.nas_status` 覆盖、`mock.refresh_failures` 注入连续 5xx。
- organize 的样例响应集中在 `organize_sample.py`。这里只装 playwright，跑不了真实的
  `organize_movie()`，所以由 `tests/unit/test_review_hardening.py` 按同一磁盘场景跑真实的
  预演与执行，断言样例里的 `videos_moved` / `files_copied` 等与后端一致——否则前端断言的
  「预计移动 1 个正片」会与真实接口脱节。改后端的返回口径时要同步改样例。
- API 白名单以 method + path 匹配，所有未知 HTTP/外部地址拒绝并使测试失败；
  禁用 service worker，拦截 WebSocket，不使用 route.continue_ / route.fetch。
  NAS 状态始终 configured=false，图片为内嵌无内容占位图。
- 范围为前端回归；没有启动真实 FastAPI，因此不覆盖生产页路由的 hash/importmap、
  真实后端协议执行、网络请求和 NAS 读写。后端逻辑仍由原有 unit/integration 测试负责。

## CI

新增 `.github/workflows/playwright-gallery.yml`，在 PR、main push 和手动触发时独立运行。
只有 contents: read，checkout 不持久化 token，不使用运行时 secrets、不推镜像，
不影响 `docker-image.yml`。首次安装 Python/Playwright/Chromium/字体需要网络；
测试阶段只调用模拟响应。失败时保留 results.log、截图及 trace 7 天。

## 本补丁验证记录

- 已从 GitHub 读取 main 文件和 PR #43；核对了 83 个相关源码/配置的 Git blob SHA。
- Python 3.12 + Playwright 1.62.0 环境：6 个 fixture 契约测试全部通过；43 个浏览器用例
  可加载、发现；Python 编译及 workflow YAML 解析通过。
- 当前隔离环境没有匹配的 Chromium headless shell，系统 Chromium 的 launcher 缺少实际
  binary；尝试安装匹配浏览器时 CDN 返回 HTTP 403。因此完整浏览器命令在 setUpClass
  启动阶段失败，**尚无任何浏览器用例执行结果**。应先在具有配套 Chromium 的本机或
  GitHub Actions 完成首跑，再把本工作流设为必需检查。
- 源码静态检查发现：month-picker.js 在已选择具体年月时的 render() 会以所选年重置
  popupYear，可能影响带筛选跨年浏览；本补丁的跨年导航断言安排在未选择月份时。
  此问题需浏览器复现及单独修复后再新增对应回归断言，不在本次测试补丁内改生产文件。
- 交互改造批次（任务观察器 / 整理预览确认 / 选择范围 / NAS 提示）：fixture 契约 7 个用例
  全部通过；浏览器用例可加载、发现 49 个。本机沙箱内 Chromium 无法创建 message-only
  window（ACCESS_DENIED），浏览器用例需在宿主机或 CI 执行。前端接线另用 linkedom +
  假 API 做了离线冒烟（临时脚本，不入库）。
- 整理执行前复核 / 删除确认框批次（`confirm-dialog.js` 抽出两个确认框共用的管线）：fixture
  契约 7 个用例通过；浏览器用例可加载、发现 51 个。本机沙箱仍无法启动 Chromium，另用
  linkedom + 假 API 对 `confirm-dialog.js` / `organize-confirm.js` / `delete-confirm.js` 做了
  离线冒烟（取消与焦点还原、复核一致 / 有变化 / 已不需要、各类请求失败；删除的默认只标记、
  勾选清素材、不可删时的提示），临时脚本不入库。两个新增的浏览器用例尚无本机执行结果，
  需在宿主机或 CI 跑一次。
