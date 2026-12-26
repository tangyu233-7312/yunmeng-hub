#Requires -Version 5.1
# 默认打包本机 MiniLM 模型。-NoModel 仅用于明确允许首次联网的调试包。
[CmdletBinding()]
param(
    # 不把本地 ONNX 嵌入模型打进去（产物更小；首次用到长期记忆时会联网下载约 90MB）
    [switch]$NoModel,
    # 构建完不跑自检
    [switch]$SkipSelfCheck,
    # 保留旧环境并重建打包专用 venv
    [switch]$ForceVenv,
    # 自检用的端口
    [int]$SelfCheckPort = 51987
)

$ErrorActionPreference = 'Stop'

# ---------------------------------------------------------------------------
#  路径
# ---------------------------------------------------------------------------
$ScriptsDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DesktopDir = Split-Path -Parent $ScriptsDir
$RepoRoot   = Split-Path -Parent $DesktopDir
$BuildVenv  = Join-Path $DesktopDir '.build-venv'
$VenvPython = Join-Path $BuildVenv 'Scripts\python.exe'
$SpecFile   = Join-Path $ScriptsDir 'backend.spec'
$DistDir    = Join-Path $DesktopDir 'dist'
$WorkDir    = Join-Path $DesktopDir 'build\pyinstaller'
$OutDir     = Join-Path $DistDir 'backend'
$ExePath    = Join-Path $OutDir 'backend.exe'

Write-Host '[1/4] 检查独立打包环境'
if ($ForceVenv -and (Test-Path -LiteralPath $BuildVenv)) {
    # 保留旧环境供回退，仅重命名预定的构建目录。
    Rename-Item -LiteralPath $BuildVenv -NewName ('.build-venv-' + [guid]::NewGuid().ToString('N'))
}
if (-not (Test-Path -LiteralPath $VenvPython)) {
    & python -m venv $BuildVenv
    if ($LASTEXITCODE -ne 0) { throw '创建打包环境失败' }
}
# 已有环境也要同步，避免 requirements.txt 新增的导入在安装包里丢失。
& $VenvPython -m pip install --disable-pip-version-check -q 'pyinstaller==6.22.3' -r (Join-Path $RepoRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw '安装打包依赖失败' }
& $VenvPython -m pip check
if ($LASTEXITCODE -ne 0) { throw '打包依赖冲突' }

Write-Host '[2/4] 选择随包模型'
$env:HNE_BUNDLE_MODEL_DIR = Join-Path $env:USERPROFILE '.cache\chroma\onnx_models\all-MiniLM-L6-v2\onnx'
if ($NoModel) {
    $env:HNE_BUNDLE_MODEL_DIR = ''
} elseif (-not (Test-Path -LiteralPath (Join-Path $env:HNE_BUNDLE_MODEL_DIR 'model.onnx'))) {
    throw '缺少 MiniLM 模型。请先运行 .\.venv\Scripts\python.exe scripts\verify_zero_config.py 或测试 tests\test_chroma.py 下载模型。'
}

Write-Host '[3/4] 构建独立后端'
Push-Location $RepoRoot
try {
    & $VenvPython -m PyInstaller `
        --noconfirm `
        --clean `
        --distpath $DistDir `
        --workpath $WorkDir `
        $SpecFile
    $buildExit = $LASTEXITCODE
} finally {
    Pop-Location
}
if ($buildExit -ne 0) { throw "PyInstaller 构建失败（退出码 $buildExit）" }
if (-not (Test-Path $ExePath)) { throw "构建结束但找不到产物：$ExePath" }

$totalMb = [math]::Round(((Get-ChildItem $OutDir -Recurse -File | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
Write-Host "      产物：$ExePath（整目录 $totalMb MB）"

# ---------------------------------------------------------------------------
#  5) 自检：起服务 → 探活 → 退出
# ---------------------------------------------------------------------------
if ($SkipSelfCheck) {
    Write-Host '[4/4] 已跳过自检（-SkipSelfCheck）'
} else {
    Write-Host "[4/4] 自检：用产物起一次后端并**深度**探活（端口 $SelfCheckPort）…"
    # ★ 用临时数据目录，避免自检去动真实的向量库/日志目录
    $probeData = Join-Path $env:TEMP ("hne-sidecar-selfcheck-" + [guid]::NewGuid().ToString('N').Substring(0, 8))
    New-Item -ItemType Directory -Force -Path $probeData | Out-Null

    # 数据根为 --data-dir 的上级目录，不继承开发库或用户配置。
    $envFile = Join-Path $probeData 'selfcheck.env'
    Set-Content -LiteralPath $envFile -Value 'HNE_DB_BACKEND=sqlite' -Encoding ASCII
    $selfCheckArgs = @(
        '--self-check', '--host', '127.0.0.1', '--port', "$SelfCheckPort",
        '--data-dir', (Join-Path $probeData 'data'), '--log-dir', (Join-Path $probeData 'logs'),
        '--self-check-timeout', '300'
    )
    # ★ 让自检把"自带模型"安装到一个构建专用的缓存里，而不是开发者的 ~/.cache
    #   （自检是构建流水线的一部分，不该往用户目录里写东西）。
    $modelCache = Join-Path $DesktopDir 'build\selfcheck-model-cache'
    $selfCheckArgs += @('--model-cache-dir', $modelCache)
    $selfCheckArgs += @('--env-file', $envFile)
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    $selfCheckLog = Join-Path $probeData 'selfcheck.log'
    try {
        $saved = @(Get-ChildItem Env: | Where-Object Name -Like 'HNE_*')
        foreach ($item in $saved) { Remove-Item -LiteralPath "Env:$($item.Name)" }
        & $ExePath @selfCheckArgs *> $selfCheckLog
        $selfCheckExit = $LASTEXITCODE
    } finally {
        foreach ($item in $saved) { Set-Item -LiteralPath "Env:$($item.Name)" -Value $item.Value }
        $ErrorActionPreference = $previousPreference
    }

    if (Test-Path $selfCheckLog) {
        Get-Content $selfCheckLog -Encoding UTF8 | ForEach-Object { Write-Host "      $_" }
    }

    if ($selfCheckExit -ne 0) {
        throw "产物自检失败（退出码 $selfCheckExit）—— 构建出来的后端跑不起来，不要发出去"
    }
    Write-Host '      自检通过：产物能起来、所有组件均为 ok、并能自己退出'
}

Write-Host ''
Write-Host '===================================================================='
Write-Host '完成'
Write-Host '===================================================================='
Write-Host "  后端产物 : $ExePath"
Write-Host '  桌面壳会自动优先使用它（找不到时回退本机 Python）。'
Write-Host '  直接手动试跑：'
Write-Host "      `"$ExePath`" --host 127.0.0.1 --port 8000"
Write-Host ''
