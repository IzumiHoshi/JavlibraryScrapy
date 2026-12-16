<#
.SYNOPSIS
    一键登录极空间 NAS，更新画廊镜像并重建容器。

.DESCRIPTION
    包装 ``uv run python -m javlibraryscrapy.cli.update_nas_image``：
      1. 用 .env 的 ZSPACE_* 登录 NAS；
      2. 触发 NAS 拉取 ghcr.io/izumihoshi/javlibraryscrapy:latest；
      3. 等待拉取完成、容器切换到新镜像；
      4. 探活 http://<NAS>:8000/api/movies。

    镜像约 2.4GB，首次/有新版本时下载可能需要十几到二十分钟；脚本默认最多
    等待 1 小时，期间会打印下载进度。可以随时 Ctrl+C（NAS 上的下载不会中断，
    稍后重跑会接着等）。

.PARAMETER Image
    要更新的镜像标签，默认 ghcr.io/izumihoshi/javlibraryscrapy:latest。

.PARAMETER Container
    容器名，默认按镜像名自动查找唯一使用该镜像的容器。

.PARAMETER Timeout
    总等待超时秒数，默认 3600。

.PARAMETER TaskWait
    触发更新后等待 NAS 创建新下载任务的秒数，默认 30。

.PARAMETER Port
    画廊在 NAS 上的端口；默认从容器端口映射推断，回退 8000。

.PARAMETER SkipHealthCheck
    跳过更新后的 /api/movies 探活。

.EXAMPLE
    pwsh scripts/Update-NasGalleryImage.ps1

.EXAMPLE
    pwsh scripts/Update-NasGalleryImage.ps1 -Timeout 7200

.EXAMPLE
    pwsh scripts/Update-NasGalleryImage.ps1 -Container javlibraryscrapy-gallery -Port 8000

.EXAMPLE
    pwsh scripts/Update-NasGalleryImage.ps1 -SkipHealthCheck
#>

param(
    [Parameter(Mandatory = $false)]
    [string]$Image = 'ghcr.io/izumihoshi/javlibraryscrapy:latest',

    [Parameter(Mandatory = $false)]
    [string]$Container = '',

    [Parameter(Mandatory = $false)]
    [int]$Timeout = 3600,

    [Parameter(Mandatory = $false)]
    [double]$TaskWait = 30,

    [Parameter(Mandatory = $false)]
    [int]$Port = 0,

    [Parameter(Mandatory = $false)]
    [switch]$SkipHealthCheck
)

$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot

$pyArgs = @(
    '-m', 'javlibraryscrapy.cli.update_nas_image',
    '--image', $Image,
    '--timeout', "$Timeout",
    '--task-wait', "$TaskWait"
)
if ($Container) {
    $pyArgs += @('--container', $Container)
}
if ($Port -gt 0) {
    $pyArgs += @('--port', "$Port")
}
if ($SkipHealthCheck) {
    $pyArgs += '--skip-health-check'
}

Push-Location $ProjectRoot
$oldPyIoEncoding = $env:PYTHONIOENCODING
try {
    # 让 Python 输出编码跟当前 PowerShell 控制台一致，避免中文进度乱码。
    if (-not $oldPyIoEncoding) {
        $env:PYTHONIOENCODING = [Console]::OutputEncoding.WebName
    }
    & uv run python @pyArgs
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
