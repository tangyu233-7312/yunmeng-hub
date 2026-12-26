#Requires -Version 5.1
# Windows x64。仅处理已锁定的 Electron 运行时，不执行其他依赖的安装脚本。
$ErrorActionPreference = 'Stop'
$desktop = Split-Path -Parent $PSScriptRoot
$module = Join-Path $desktop 'node_modules\electron'
$dist = Join-Path $module 'dist'
$exe = Join-Path $dist 'electron.exe'
$version = (Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $desktop 'package.json') | ConvertFrom-Json).devDependencies.electron
$installed = (Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $module 'package.json') | ConvertFrom-Json).version
if ($version -ne $installed -or $version -notmatch '^\d+\.\d+\.\d+$') {
    throw 'Electron 的安装版本与 package.json 不匹配，请先按锁文件执行 npm ci'
}

function Test-ElectronRuntime {
    $tag = Join-Path $dist 'version'
    return (Test-Path -LiteralPath $exe -PathType Leaf) -and
        (Test-Path -LiteralPath $tag -PathType Leaf) -and
        (Get-Content -Raw -LiteralPath $tag).Trim().TrimStart('v') -eq $version
}

if (-not (Test-ElectronRuntime)) {
    $file = "electron-v$version-win32-x64.zip"
    $checksums = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $module 'checksums.json') | ConvertFrom-Json
    $sha = $checksums.$file
    if ($sha -notmatch '^[a-fA-F0-9]{64}$') { throw "缺少 $file 的 SHA256" }
    $cache = Join-Path $env:LOCALAPPDATA 'electron\Cache'
    $zip = Get-ChildItem -LiteralPath $cache -Filter $file -Recurse -File -ErrorAction SilentlyContinue |
        Where-Object { (Get-FileHash -LiteralPath $_.FullName -Algorithm SHA256).Hash -eq $sha } |
        Select-Object -First 1 -ExpandProperty FullName
    if (-not $zip) {
        $zip = Join-Path $module $file
        Write-Host "下载 Electron $version"
        Invoke-WebRequest -UseBasicParsing -Uri "https://github.com/electron/electron/releases/download/v$version/$file" -OutFile $zip
        if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne $sha) { throw 'Electron 校验失败' }
    }
    Write-Host "Electron $version 校验通过，正在解压"
    Expand-Archive -LiteralPath $zip -DestinationPath $dist -Force
    if (-not (Test-ElectronRuntime)) { throw 'Electron 运行文件缺失或版本不符' }
}
Set-Content -LiteralPath (Join-Path $module 'path.txt') -Encoding ASCII -NoNewline -Value 'electron.exe'
Write-Host "Electron $version 已就绪"
