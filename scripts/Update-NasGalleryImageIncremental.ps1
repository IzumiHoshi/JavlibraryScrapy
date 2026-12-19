<#
.SYNOPSIS
    在 NAS 上通过 SSH 构建并切换画廊“增量镜像”。

.DESCRIPTION
    不重新从 GHCR 拉取完整镜像：以当前画廊容器正在使用的镜像（或用 -BaseImage 指定
    的本地镜像）为基础，把当前 git ref（默认 HEAD）里的 pyproject.toml / uv.lock /
    README.md / src / scripts 叠一层到镜像里，然后重建画廊容器、探活 /api/movies。
    切换失败会自动回滚旧容器。

    限制：只覆盖代码，不执行 uv sync、不安装新的 Python / 浏览器依赖。若新提交改了
    pyproject.toml / uv.lock 里的依赖，需要先把依赖放进基镜像；脚本会做一次导入校验。

    依赖 paramiko（dependency-group deploy），本脚本内部用
    `uv run --group deploy` 启动。需要 SSH 登录 + sudo 权限；凭据优先读
    .env 的 NAS_SSH_USER / NAS_SSH_PASSWORD，否则读凭据文件
    （默认 ~/scripts/nas_ssh_pass.txt，第一行用户名、第二行密码，
    可用 NAS_SSH_PASSWORD_FILE 指定）。NAS_SSH_HOST 默认取 ZSPACE_HOST
    （再回退 192.168.0.47），NAS_SSH_PORT 默认 18188。

    脚本开始时和切换容器前，会通过极空间 Docker 接口确认 NAS 上没有该镜像进行中的
    「更新镜像」任务（Update-NasGalleryImage.ps1 或 Docker 界面触发）：那种任务在下载
    完成后会重建容器，与增量切换同时进行会把刚切换好的容器删除。发现有任务未结束、
    或无法查询时脚本中止；确认没有后可用 -SkipPullTaskCheck 跳过。查询需要 .env 的
    ZSPACE_HOST / ZSPACE_USER / ZSPACE_PASSWORD。

.PARAMETER Ref
    要打包的 git ref，默认 HEAD。未提交改动不会进入镜像。

.PARAMETER Container
    画廊容器名，默认 javlibraryscrapy-gallery。

.PARAMETER Image
    目标镜像 tag，默认 ghcr.io/izumihoshi/javlibraryscrapy:latest。

.PARAMETER BaseImage
    自定义基镜像（必须是 NAS 本地已有的 tag）。默认使用当前容器镜像。

.PARAMETER Port
    覆盖宿主发布端口；默认从当前容器的端口映射推断。

.PARAMETER HealthTimeout
    等 /api/movies 返回 200 的秒数，默认 90。

.PARAMETER Force
    即使当前镜像已经是目标提交，也强制重新构建并切换。

.PARAMETER BuildOnly
    只构建并校验新镜像，不切换容器。

.PARAMETER SkipHealthCheck
    跳过 HTTP 探活（仍检查容器运行状态和镜像 ID）。

.PARAMETER SkipPullTaskCheck
    不检查极空间侧是否有进行中的镜像更新任务（默认检查，有则中止）。

.EXAMPLE
    pwsh scripts/Update-NasGalleryImageIncremental.ps1

.EXAMPLE
    pwsh scripts/Update-NasGalleryImageIncremental.ps1 -BuildOnly

.EXAMPLE
    pwsh scripts/Update-NasGalleryImageIncremental.ps1 -Force -HealthTimeout 120

.EXAMPLE
    pwsh scripts/Update-NasGalleryImageIncremental.ps1 -BaseImage ghcr.io/izumihoshi/javlibraryscrapy:rollback-20261218-7b015c6
#>

param(
    [Parameter(Mandatory = $false)]
    [string]$Ref = 'HEAD',

    [Parameter(Mandatory = $false)]
    [string]$Container = '',

    [Parameter(Mandatory = $false)]
    [string]$Image = '',

    [Parameter(Mandatory = $false)]
    [string]$BaseImage = '',

    [Parameter(Mandatory = $false)]
    [int]$Port = 0,

    [Parameter(Mandatory = $false)]
    [int]$HealthTimeout = 90,

    [Parameter(Mandatory = $false)]
    [switch]$Force,

    [Parameter(Mandatory = $false)]
    [switch]$BuildOnly,

    [Parameter(Mandatory = $false)]
    [switch]$SkipHealthCheck,

    [Parameter(Mandatory = $false)]
    [switch]$SkipPullTaskCheck
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot

if ($Port -lt 0) { throw '-Port 不能为负数' }
if ($HealthTimeout -le 0) { throw '-HealthTimeout 必须大于 0' }

$pyArgs = @(
    '-m', 'javlibraryscrapy.cli.update_nas_image_incremental',
    '--ref', $Ref,
    '--health-timeout', "$HealthTimeout"
)
if ($Container) { $pyArgs += @('--container', $Container) }
if ($Image) { $pyArgs += @('--image', $Image) }
if ($BaseImage) { $pyArgs += @('--base-image', $BaseImage) }
if ($Port -gt 0) { $pyArgs += @('--port', "$Port") }
if ($Force) { $pyArgs += '--force' }
if ($BuildOnly) { $pyArgs += '--build-only' }
if ($SkipHealthCheck) { $pyArgs += '--skip-health-check' }
if ($SkipPullTaskCheck) { $pyArgs += '--skip-pull-task-check' }

Push-Location $ProjectRoot
$oldPyIoEncoding = $env:PYTHONIOENCODING
try {
    # 让 Python 输出编码跟当前 PowerShell 控制台一致，避免中文进度乱码。
    if (-not $oldPyIoEncoding) {
        $env:PYTHONIOENCODING = [Console]::OutputEncoding.WebName
    }
    & uv run --group deploy python @pyArgs
    $exitCode = $LASTEXITCODE
}
finally {
    if ($null -eq $oldPyIoEncoding) {
        Remove-Item Env:PYTHONIOENCODING -ErrorAction SilentlyContinue
    }
    else {
        $env:PYTHONIOENCODING = $oldPyIoEncoding
    }
    Pop-Location
}
exit $exitCode
