# 把画廊部署到极空间 NAS（Docker）

本文说明如何用 GitHub Actions 构建镜像、再在极空间 NAS 的 Docker 应用里跑起来。
容器只跑 **FastAPI 画廊**（含 Scrapling/chromium，所以刷新、抓磁力也能在容器里做）。
仓库里原来的 `docker-compose.yml` 是 **Windows 宿主机** 版，NAS 用 `deploy/nas/` 下的那份。

```
GitHub Actions ──build linux/amd64──▶ GHCR（ghcr.io/izumihoshi/javlibraryscrapy）
                                           │ docker pull
                                           ▼
极空间 NAS：Docker 容器 ──挂载──▶ /data/JAV（只读）
                              ──挂载──▶ /data/MostWanted（读写，JSON + 影片目录）
                              ──挂载──▶ /data/UnScraper（读写，下载目录）
                              端口 8000 ──▶ 浏览器 http://192.168.0.47:8000
```

## 前置条件

- NAS 是 **x86 机型**（Z4 Pro / Z423 等），应用中心已装「Docker」。
- NAS 能访问 `ghcr.io`（拉镜像）。不能直连时，先在 Docker 应用里配镜像仓库/代理。
- 你已知 NAS 上三个目录的真实路径（在 Docker 应用「添加文件夹」里能看到）：
  - 影片库：Windows 上映射成 `Z:/Private/JAV` 的那个目录
  - MostWanted 数据目录（`javlibrary_movies.json`、`<CODE> <title>/` 所在）
  - NAS 下载目录（`UnScraper`，整理功能会枚举 / 移动这里的文件）
- **停掉 Windows 上正在跑的画廊**（`pwsh scripts/Start-GalleryServer.ps1 -Action Stop`）：
  两个实例同时写同一份 `javlibrary_movies.json` / `magnets.json` 会互相覆盖。

## 1. 构建镜像（CI）

工作流：[`.github/workflows/docker-image.yml`](../.github/workflows/docker-image.yml)

| 触发 | 产物标签 |
| --- | --- |
| push 到 `main` | `latest`、`sha-<短哈希>` |
| push 到 `ci/**` 分支 | `ci-<分支名>`、`sha-<短哈希>` |
| push 标签 `v*` | `v0.1.2` 等 |

- 镜像名统一为 `ghcr.io/izumihoshi/javlibraryscrapy`（GHCR 要求全小写，工作流已转换）。
- 第一次构建后，GitHub → 个人头像 → **Packages** → 选中该包 → **Package settings**
  → 把可见性改成 **Public**（否则 NAS 匿名拉取会 401）。不想公开的话，在 NAS 的镜像仓库
  配置里加 `ghcr.io`，用户名填 GitHub 用户名、密码填一个只有 `read:packages` 权限的 PAT。
- 首次构建约 5–10 分钟（装 chromium 和系统库）；之后有 buildx 缓存会快很多。

## 2. 在 NAS 上部署

### 方式 A：极空间 Docker 支持「项目 / Compose」时

把 `deploy/nas/` 整个目录拷到 NAS，复制 `.env.example` 为 `.env` 并按实际情况改路径/密码，
然后在 Docker 应用里导入 `docker-compose.yml`。Compose 会用 `.env` 做两件事：
替换 `${LIBRARY_HOST_PATH}` 这类变量，并把同一份 `.env` 作为容器环境变量（`env_file`）。

### 方式 B：手动建容器（Docker 界面不支持 Compose 时）

1. **镜像**：正式版拉 `ghcr.io/izumihoshi/javlibraryscrapy:latest`；**合并前试跑请显式改成
   `ghcr.io/izumihoshi/javlibraryscrapy:ci-docker-ghcr-nas`（或对应 `sha-` 标签）**，
   否则 `.env.example` 里的 `:latest` 会拿到旧 main 镜像。私有包需配仓库凭据。
2. **端口**：容器 `8000` → 宿主 `8000`。
3. **文件夹映射**（容器内路径写死，别改）：

   | NAS 路径 | 容器内路径 | 权限 |
   | --- | --- | --- |
   | `…/Private/JAV` | `/data/JAV` | 读写（整理会把元数据/视频写进 `<LIBRARY_ROOT>/<YYYY-MM>/`） |
   | `…/Private/MostWanted` | `/data/MostWanted` | 读写 |
   | `…/Private/UnScraper` | `/data/UnScraper` | 读写 |

4. **环境变量**：把 `deploy/nas/.env.example` 里除下面这 6 行之外的全部填进去：

   ```
   LIBRARY_HOST_PATH / MOSTWANTED_HOST_PATH / DOWNLOAD_HOST_PATH   # 仅 Compose 插值用
   GALLERY_PORT / GALLERY_IMAGE                                    # 仅 Compose 用
   ```

   重点核对：`LIBRARY_ROOT=/data/JAV`、`MOSTWANTED_INDEX=/data/MostWanted/javlibrary_movies.json`、
   `MAGNETS_INDEX=/data/MostWanted/magnets.json`、`LOCAL_DOWNLOAD_PATH=/data/UnScraper`、
   `ZSPACE_HOST=192.168.0.47` 与 `ZSPACE_DOWNLOAD_PATH`（NAS 文件系统视角的下载目录）。
5. **其它**：开启「自动重启」（`restart: unless-stopped` 对应项）；共享内存 `shm_size`
   设 **1 GB**（极空间界面若有「共享内存 / shm」选项就填 `1gb`，否则默认值可能让 chromium 崩）。

## 3. 首次验收

容器起来后：

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.0.47:8000/api/movies      # 期望 200
curl -s -o /dev/null -w '%{http_code}\n' 'http://192.168.0.47:8000/api/wanted?size=1'  # 期望 200
```

浏览器打开 `http://192.168.0.47:8000`：

- **wanted 页**能看到卡片、NAS 徽章（`/api/zspace/codes` 正常）。
- **library 页**第一次会自动扫描（索引在 `/data/MostWanted/library_index.json`，由 `LIBRARY_INDEX`
  指定 —— `/app/output` 只放日志/缓存/scratch；与 Windows 那份索引互不影响）；
  也可以点「刷新库」手动触发。扫描出的路径是容器内路径（`/data/JAV/...`），这是正常的。
- 点一部车的「抓磁力」能成功 → 说明容器里 chromium 正常。
- 若 wanted 页 500 / 日志里出现 `ModuleNotFoundError: …routes.services`，说明镜像不是最新代码
  （该问题在 PR #29 已修），重新拉 `:latest` 或对应 `sha-` 标签。

## 4. 代理与爬虫

- 查看、筛选、本地库扫描、整理、NAS 状态/提交磁力：**不需要容器出网**。
- 刷新 wanted、抓单个车牌的磁力：容器内 chromium 要能访问 JAVBus/JAVLibrary。
  大陆网络下通常需要代理，而容器里 **不能写 `127.0.0.1`**（那是容器自己）。
  代理跑在局域网某台机器上时，把 `PROXY` 写成 `http://<那台机器的内网IP>:10808`，
  并按需打开**两个**开关：`PROXY_JAVBUS_ENABLED=true`（JAVBus 详情/磁力/封面代理）
  和 `PROXY_JAVLIBRARY_ENABLED=true`（刷新流程第一步抓 JAVLibrary 列表）。
  只开 JAVBus 那个的话，刷新会从 JAVLibrary 直连开始，照样失败。
- 代理是否生效的探活（显式走 `PROXY`，别用裸 `urlopen` —— 它只测直连）：

  ```bash
  docker exec -e P=http://192.168.0.116:10808 javlibraryscrapy-gallery \
    python -c "import os,urllib.request as u; op=u.build_opener(u.ProxyHandler({'http':os.environ['P'],'https':os.environ['P']})); print(op.open('https://www.javbus.com', timeout=10).status)"
  ```

  不通就说明容器到代理或代理到外网有问题，先解决网络再点刷新。

## 5. 升级与回滚

- 升级：NAS 上重新 `pull` 新 `:latest`（或某个 `sha-` / `:v*` 标签）→ 重建容器（数据卷保留）。
- 回滚：用之前的 `sha-<短哈希>` 标签重建容器即可。
- `gallery-output` 卷只放临时数据（日志、封面缓存、magnet scratch）；索引在
  `/data/MostWanted/library_index.json`，业务数据都在 NAS 挂载目录，重建容器不会丢。

## 6. 安全（重要）

画廊**没有任何鉴权**（仓库里的 Windows 版也一样）。只要能访问 8000 端口，就能读元数据，
并调用 `/api/wanted/{carid}/delete?confirm=true`、`/organize`、`/api/zspace/submit`
来删除/移动 NAS 文件或往 NAS 下载器提交任务。

- 只放在可信内网：**不要**做端口转发、不要暴露到公网；远程访问用 Tailscale/ZeroTier 之类的组网，
  或在前面加一层带鉴权的反向代理。
- 能进一步收紧的话：在极空间 Docker 里把端口映射绑定到内网接口（界面支持时），
  或干脆不发布端口、只让同机服务访问。
- `/api/cover?url=` 会在服务端请求任意 URL 并回传内容，是既有功能自带的 SSRF 面；
  不要把 8000 端口开放给不可信终端。

## 7. 已知限制

- 容器以 root 运行（需要读 NAS 上属主复杂的文件）；Playwright 默认会加 `--no-sandbox`，
  所以 chromium 可用，但请遵守上一节的安全限制。
- wanted 的「整理 / 删除」会直接动 NAS 上的文件；建议只给可信网络访问（局域网 / Tailscale）。
- 镜像约 1.2–1.8 GB（含 chromium），极空间 Docker 存储池要留够空间。
- 极空间 Docker 界面版本不同，字段位置可能略有差异；以本文的「映射表 + 环境变量清单」为准。
