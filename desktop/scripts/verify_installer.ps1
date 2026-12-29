<#
.SYNOPSIS
  验收"装出来的那一份"：装 → 首启向导 → 控制台 → 卸载后用户数据还在。

.DESCRIPTION
  验收真实安装目录下的应用、后端与配置隔离。在未安装云梦枢的 Windows 环境中执行。

    1. 前置检查（安装包在不在、后端没在跑、端口没被占）
    2. 静默装到**临时目录**（绝不动你机器上真实的 %APPDATA%）
    3. 核对安装目录：有 resources\backend\backend.exe、**没有 .env**、asar 里只有壳的代码
    4. 用**全新空配置**启动，看它是不是进了"首次设置"页（不是控制台、不是报错页）
    5. 用 CDP 操作向导并核对版本。默认 SQLite 还会注册临时账号、开局及读档。
    6. 核对配置落在临时 profile、后端自检通过
    7. 关闭 → 静默卸载 → 核对**用户数据仍在**（红线：卸载不删数据）

.NOTES
  使用新的验收目录，默认保留。不会读取仓库的 .env。仅在没有安装云梦枢的电脑上运行。

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\verify_installer.ps1
#>
[CmdletBinding()]
param(
  # 待验收的安装包；不传就用仓库 release\ 里最新的那个
  [string]$Installer,
  # 只在显式指定时读取独立 MySQL 测试配置。默认测试 SQLite。
  [string]$EnvFile,
  [string]$Python,
  # 临时 profile / 安装目录的父目录
  [string]$WorkRoot,
  # 保留临时目录（默认保留，方便你自己看；加 -Clean 才删）
  [switch]$Clean,
  # ★ 模拟"用户机器上早就有一份配置"（而不是全新安装后过向导）。
  #   用途：复现并验证"旧配置里没有 HNE_DB_BACKEND"这条最危险的升级路径
  #   配套的 `-EnvFile` 提供那份配置的内容；本开关会把它复制到临时 profile 的
  #   `config\.env`，并**刻意删掉 HNE_DB_BACKEND 那一行**。
  [switch]$SeedUserConfig
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
$env:ELECTRON_RUN_AS_NODE = $null

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DesktopDir = Split-Path -Parent $ScriptDir
$RepoRoot = Split-Path -Parent $DesktopDir
$ReleaseDir = Join-Path $RepoRoot 'release'

if (-not $Python) { $Python = Join-Path $RepoRoot '.venv\Scripts\python.exe' }
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw '找不到验收用 Python，请传 -Python 指定开发虚拟环境的解释器' }
# 安装器会注册应用并生成快捷方式。拒绝覆盖当前电脑正在使用的安装。
function Get-YunMengInstall {
  Get-ChildItem -LiteralPath 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall','HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall' -ErrorAction SilentlyContinue |
    Get-ItemProperty | Where-Object { $_.PSObject.Properties['DisplayName'] -and $_.DisplayName -match '^云梦枢(?:\s|$)' }
}
$existing = Get-YunMengInstall
if ($existing) { throw '已有云梦枢安装，请在没有安装记录的独立 Windows 环境中运行安装及卸载验收' }

# NSIS 自解压需要可写的本地临时目录。某些测试环境会重定向 TEMP。
if (-not $WorkRoot) {
  $tempBase = Join-Path ([Environment]::GetFolderPath('LocalApplicationData')) 'Temp'
  if (-not (Test-Path $tempBase)) { $tempBase = [IO.Path]::GetTempPath() }
  $WorkRoot = Join-Path $tempBase ('yunmeng-installer-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
}
$WorkRoot = [IO.Path]::GetFullPath($WorkRoot)
if (Test-Path -LiteralPath $WorkRoot) { throw '验收需要全新的工作目录，已存在的目录不会被清空' }
$ProfileDir = Join-Path $WorkRoot 'profile'
$InstallDir = Join-Path $WorkRoot 'app'

$script:Failures = New-Object System.Collections.Generic.List[string]
$script:Checks = New-Object System.Collections.Generic.List[object]

function Step([string]$Text) {
  Write-Host ''
  Write-Host "── $Text" -ForegroundColor Cyan
}
function Ok([string]$Text) {
  Write-Host "  [√] $Text" -ForegroundColor Green
  $script:Checks.Add([pscustomobject]@{ ok = $true; text = $Text })
}
function Bad([string]$Text) {
  Write-Host "  [×] $Text" -ForegroundColor Red
  $script:Checks.Add([pscustomobject]@{ ok = $false; text = $Text })
  $script:Failures.Add($Text)
}
function Info([string]$Text) { Write-Host "  [i] $Text" -ForegroundColor DarkGray }

# ---------------------------------------------------------------- 1
Step '1/7 前置检查'

if (-not $Installer) {
  if (-not (Test-Path $ReleaseDir)) { throw "没有 $ReleaseDir —— 先跑 build_installer.ps1" }
  $Installer = (Get-ChildItem $ReleaseDir -Filter '*Setup*.exe' -File |
    Sort-Object LastWriteTime -Descending | Select-Object -First 1).FullName
}
if (-not $Installer -or -not (Test-Path $Installer)) { throw "找不到安装包：$Installer" }
Info ("安装包：{0}（{1:N1} MB）" -f $Installer, ((Get-Item $Installer).Length / 1MB))

# 默认使用全新的 SQLite 数据。仅显式传入 -EnvFile 时读取指定的测试配置。
$ZeroConfig = [string]::IsNullOrWhiteSpace($EnvFile)
if (-not $ZeroConfig -and -not (Test-Path -LiteralPath $EnvFile -PathType Leaf)) {
  throw '找不到指定的测试配置文件'
}
if ($ZeroConfig) {
  Info '验收模式：零配置（默认形态 · SQLite）—— 一个字段都不填'
  Info '（想验 MySQL 那条路：powershell -File desktop\scripts\verify_installer.ps1 -EnvFile .env）'
} elseif ($SeedUserConfig) {
  Info "验收模式：**预置用户配置**（模拟老用户升级，模板 $EnvFile）"
} else {
  Info "验收模式：MySQL 可选形态，配置模板 $EnvFile（只在脚本内部读取）"
}

# 后端 exe 在跑的话，装出来的那份会连到"已有后端"上去，测的就不是它自己起的后端了
$running = Get-Process -Name 'backend' -ErrorAction SilentlyContinue
if ($running) { throw "有 backend.exe 正在运行（PID $(($running.Id) -join ','))，先关掉再验收" }
Info '没有正在运行的 backend.exe'

New-Item -ItemType Directory -Path $WorkRoot | Out-Null
New-Item -ItemType Directory -Path $ProfileDir -Force | Out-Null
New-Item -ItemType Directory -Path $InstallDir -Force | Out-Null
Info "临时工作目录：$WorkRoot"

# ★★ 预置"老用户的配置"：**刻意不含 HNE_DB_BACKEND**（老版只有 MySQL 一种后端）。
#   这条路径正是真实事故（§34.1）的现场：如果后端只看字段默认值，
#   它就会去连一份空的 SQLite 库，用户拿原账号登录得到"用户名或密码错误"。
$seededConfigFile = Join-Path $ProfileDir 'config\.env'
if ($SeedUserConfig) {
  if ($ZeroConfig) { throw '-SeedUserConfig 需要同时给 -EnvFile（要有一份真实配置可复制）' }
  New-Item -ItemType Directory -Path (Split-Path -Parent $seededConfigFile) -Force | Out-Null
  @(Get-Content -LiteralPath $EnvFile -Encoding UTF8 |
    Where-Object { $_ -notmatch '^\s*HNE_DB_BACKEND\s*=' }) |
    Set-Content -LiteralPath $seededConfigFile -Encoding UTF8
  $seededCount = @(Get-Content -LiteralPath $seededConfigFile -Encoding UTF8 |
    Where-Object { $_ -match '^\s*HNE_[A-Z_]+\s*=' }).Count
  Info "已预置配置：$seededCount 个键，**故意删掉了 HNE_DB_BACKEND**（复现老配置）"
}

# ---------------------------------------------------------------- 2
Step '2/7 静默装到临时目录'

# 在工作目录使用安装包副本，校验内容一致，避免受仓库所在路径的执行策略影响。
$installerHash = (Get-FileHash -LiteralPath $Installer -Algorithm SHA256).Hash
$runnerPath = Join-Path $WorkRoot 'setup-under-test.exe'
Copy-Item -LiteralPath $Installer -Destination $runnerPath -Force
$copiedHash = (Get-FileHash -LiteralPath $runnerPath -Algorithm SHA256).Hash
if ($installerHash -ne $copiedHash) {
  throw '安装包复制后哈希不一致（磁盘/杀软改动了文件），拒绝继续'
}

# NSIS 会启动子进程。等待父进程并核对实际落盘结果，避免只凭退出码判定成功。
$psi = New-Object System.Diagnostics.ProcessStartInfo
$psi.FileName = $runnerPath
# NSIS：/S 是静默，/D=… 必须是参数**最后一项**且不加引号
$psi.Arguments = "/S /D=$InstallDir"
$psi.UseShellExecute = $false
$psi.WorkingDirectory = $WorkRoot
$instProc = [System.Diagnostics.Process]::Start($psi)
if (-not $instProc.WaitForExit(15 * 60 * 1000)) {
  try { $instProc.Kill() } catch {}
  throw '安装超过 15 分钟仍未结束，已强制结束'
}
$instProc.WaitForExit()
if ($instProc.ExitCode -ne 0) { throw "安装失败（退出码 $($instProc.ExitCode)）" }

# ★ 退出码 0 不等于装好了：上面那个"0 但空目录"的情况就是反例。
#   所以这里再核一次目录，把"假成功"挡在 2/7。
$probeExe = Get-ChildItem $InstallDir -Filter '*.exe' -File -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -notmatch '^(Uninstall|elevate)' } | Select-Object -First 1
if (-not $probeExe) {
  throw ("安装器报告退出码 0，但 $InstallDir 里没有应用 exe " +
    '（静默安装没有真正落盘 —— 通常是安装包所在位置/临时目录被策略限制）')
}
Ok "安装完成（退出码 0，已核对落盘）"

$appExe = Get-ChildItem $InstallDir -Filter '*.exe' -File |
  Where-Object { $_.Name -notmatch '^(Uninstall|elevate)' } | Select-Object -First 1
if (-not $appExe) { throw "$InstallDir 里没有找到应用 exe" }
Ok "应用：$($appExe.FullName)"

# ---------------------------------------------------------------- 3
Step '3/7 核对安装目录的内容'

$backendExe = Join-Path $InstallDir 'resources\backend\backend.exe'
if (Test-Path $backendExe) {
  $mb = (Get-ChildItem (Split-Path $backendExe) -Recurse -File | Measure-Object Length -Sum).Sum / 1MB
  Ok ("resources\backend\backend.exe 在（整个后端 {0:N1} MB）" -f $mb)
} else {
  Bad 'resources\backend\backend.exe 不在 —— 装出来的版本没有后端可跑'
}

# ★★ 红线：安装目录里绝不能有 .env（那等于把某个人的口令发给所有用户）
$stray = @(Get-ChildItem $InstallDir -Recurse -File -Force -ErrorAction SilentlyContinue |
  Where-Object { $_.Name -eq '.env' })
if ($stray.Count -eq 0) { Ok '安装目录里没有 .env（红线）' }
else { Bad ("安装目录里有 .env：`n      " + (($stray | ForEach-Object { $_.FullName }) -join "`n      ")) }

# asar 里应该只有壳自己的代码（src/** 与 package.json）
$asar = Join-Path $InstallDir 'resources\app.asar'
if (Test-Path $asar) {
  $listing = @(& node (Join-Path $DesktopDir 'node_modules\@electron\asar\bin\asar.js') list $asar 2>&1 |
    ForEach-Object { $_.Trim() } | Where-Object { $_ })
  # `asar list` 会同时列出**目录项**与文件项（`\src` 与 `\src\main.js`）。
  # 只拿文件项去判断 —— 第一版没这么做，于是把 `\src`、`\package.json` 全判成
  # "多余内容"，报了一个根本不存在的失败（自己把自己绊倒）。
  $files = @($listing | Where-Object { $_ -match '^[\\/].*\.[A-Za-z0-9]+$' })
  $unexpected = @($files | Where-Object { $_ -notmatch '^[\\/](src[\\/][^\\/]+|package\.json)$' })
  if ($listing.Count -eq 0) {
    Bad 'app.asar 列不出内容（asar 工具或归档本身有问题）'
  } elseif ($unexpected.Count -eq 0) {
    Ok "app.asar 里只有 src\ 下的文件与 package.json（列出 $($listing.Count) 项，其中文件 $($files.Count) 个）"
  } else {
    Bad ("app.asar 里有多余内容：`n      " + (($unexpected | Select-Object -First 20) -join "`n      "))
  }
} else {
  Bad 'resources\app.asar 不存在'
}

# ---------------------------------------------------------------- 4 & 5
Step '4/7 用全新空配置启动（应该进"首次设置"页）'

$listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, 0)
$listener.Start()
$debugPort = $listener.LocalEndpoint.Port
$listener.Stop()
Get-ChildItem Env: | Where-Object Name -Like 'HNE_*' | ForEach-Object { Remove-Item -LiteralPath "Env:$($_.Name)" }
$env:HNE_DESKTOP_PROFILE = $ProfileDir
$env:HNE_DESKTOP_DEBUG = '1'
# 保留打包环境自身的配置隔离逻辑，避免测试强制关闭仓库回退而掩盖问题。

$stdout = Join-Path $WorkRoot 'app-stdout.log'
$stderr = Join-Path $WorkRoot 'app-stderr.log'
$appProc = Start-Process -FilePath $appExe.FullName `
  -ArgumentList @("--remote-debugging-port=$debugPort") `
  -PassThru -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr
Info "应用已启动（PID $($appProc.Id)，调试端口 $debugPort）"

$desktopLog = Join-Path $ProfileDir 'logs\desktop.log'
# Windows PowerShell 5.1 读取含中文的应用日志时需显式指定 UTF-8。
$step = if ($SeedUserConfig) { 'console' } else { 'setup' }
$deadline = (Get-Date).AddSeconds(180)
$logText = ''
while ((Get-Date) -lt $deadline -and -not $appProc.HasExited) {
  if (Test-Path $desktopLog) { $logText = Get-Content -LiteralPath $desktopLog -Raw -Encoding UTF8 }
  if ($logText -match "\[state\][^\r\n]*\bstep=$step\b") { break }
  Start-Sleep -Milliseconds 400
}

if ($logText -match '\[state\][^\r\n]*packaged=true') {
  Ok '启动日志确认这次跑的是打包形态（[state] packaged=true）'
} else {
  Bad "启动日志里没有确认打包形态。日志：`n      $logText"
}

if ($logText -match '\[state\][^\r\n]*repoFallback=false') {
  Ok '打包态下"仓库根兜底"已关闭（[state] repoFallback=false —— 红线）'
} else {
  Bad '打包态下仍然允许读仓库根 .env —— 会拿别人的凭据连库'
}

if ($logText -match "\[state\][^\r\n]*\bstep=$step\b") {
  Ok "符合预期的首次启动步骤：$step"
} else {
  Bad "未进入预期的启动步骤 $step，请检查临时目录中的 desktop.log"
}

Step '5/7 通过实际控制台核对版本、数据库与交互'
$cdp = Join-Path $ScriptDir 'verify_installer_cdp.py'
$expectedVersion = (Get-Content -LiteralPath (Join-Path $DesktopDir 'package.json') -Raw -Encoding UTF8 | ConvertFrom-Json).version
$cdpArgs = @($cdp, '--port', $debugPort, '--expect-version', $expectedVersion)
if ($SeedUserConfig) {
  # 旧配置缺少 HNE_DB_BACKEND，必须继续使用 MySQL。
  $cdpArgs += '--existing-mysql'
} elseif ($ZeroConfig) {
  $cdpArgs += @('--userdata', $ProfileDir, '--exercise')
} else {
  $cdpArgs += @('--env-file', $EnvFile)
}
& $python @cdpArgs
$cdpCode = $LASTEXITCODE
if ($cdpCode -eq 0) { Ok '数据库类型、服务版本与控制台检查通过' }
else { Bad "控制台验收失败（退出码 $cdpCode）" }

# ---------------------------------------------------------------- 6
Step '6/7 数据落在哪'

$userEnv = Join-Path $ProfileDir 'config\.env'
$userDb = Join-Path $ProfileDir 'data\app.sqlite3'

if ($ZeroConfig) {
  # ★ 零配置模式下**没有** config\.env 也是对的（用户什么都没填，
  #   而壳注入的 HNE_DATA_DIR 已经足够让后端把数据放到 profile 下）。
  if (Test-Path $userDb) {
    $size = (Get-Item $userDb).Length
    Ok "SQLite 库建在 profile 下（安装目录之外）：data\app.sqlite3，$size 字节"
  } else {
    Bad "没有在 $userDb 建出 SQLite 库 —— 零配置形态下这就是'装完不能用'"
  }
  if (Test-Path $userEnv) { Info '（config\.env 也存在 —— 用户在向导里也点了保存，属正常）' }
} else {
  if (Test-Path $userEnv) { Ok '配置在临时 profile 的 config\.env（安装目录之外）' }
  else { Bad "配置没写进 $userEnv" }
}

$backendLog = Join-Path $ProfileDir 'logs\backend.log'
# ★ 自检的结论在**桌面日志**里（壳起了那个自检子进程、读它的 stdout）：
#   "自检子进程结束：退出码=0，后端结论=ok"。打包后端日志文件里只会有跑起来之后的
#   访问日志，**不会**有 `[self-check] OK` —— 第一版跑去 backend.log 里找它，
#   于是把一个完全正常的自检判成了失败。
if (Test-Path $desktopLog) {
  $dl = Get-Content -LiteralPath $desktopLog -Raw -Encoding UTF8
  if ($dl -match '后端结论=ok' -and $dl -match '退出码=0') {
    Ok '壳里的"保存前验证"自检：退出码 0 且后端结论 ok'
  } elseif ($SeedUserConfig) {
    # ★ 预置配置模式下**不过向导**，所以不会有"保存前验证"这一步 ——
    #   这不是缺陷，而是那条路径本来就不该有它（已经把"用的是哪个后端"
    #   用 /health 单独验过了，见 4b）。如实说明，不判失败。
    Info '（预置配置模式不过向导，因此没有"保存前验证"这一步 —— 属预期；后端可用性已由 4b 的 /health 验过）'
  } else {
    Bad "桌面日志里没看到自检成功结论：`n      $(($dl -split "`r?`n" | Select-Object -Last 10) -join "`n      ")"
  }
}
if (Test-Path $backendLog) {
  $bl = Get-Content -LiteralPath $backendLog -Raw -Encoding UTF8
  if ($bl -match '\[self-check\] OK') { Ok '打包后端日志里也有 [self-check] OK（额外旁证）' }
  else { Info '（后端日志里没有 [self-check] OK —— 自检子进程的输出由壳接管，属正常）' }
} else {
  Info "（没有 $backendLog —— 不影响结论）"
}

# ---------------------------------------------------------------- 7
Step '7/7 关闭 → 卸载 → 用户数据必须还在'

$appProc.Refresh()
if (-not $appProc.HasExited) {
  if ($cdpCode -ne 0) {
    $null = $appProc.CloseMainWindow()
  }
  if (-not $appProc.WaitForExit(20000)) {
    Bad '关闭窗口后进程未退出，清理本次验收的进程树'
    & taskkill.exe /PID $appProc.Id /T /F | Out-Null
    $null = $appProc.WaitForExit(10000)
  }
}
$left = Get-Process -Name 'backend' -ErrorAction SilentlyContinue
if ($left) { Bad "应用退出后还有 backend.exe 残留（PID $(($left.Id) -join ','))" }
else { Ok '应用退出时把后端子进程一起带走了（没有残留）' }

$uninstaller = Join-Path $InstallDir 'Uninstall 云梦枢.exe'
if (-not (Test-Path $uninstaller)) {
  $uninstaller = (Get-ChildItem $InstallDir -Filter 'Uninstall*.exe' -File -ErrorAction SilentlyContinue |
    Select-Object -First 1).FullName
}
if (-not $uninstaller) {
  Bad '找不到卸载程序，跳过卸载验收'
} else {
  # NSIS 先将自己复制到临时目录，实际清理由子进程完成。
  $upsi = New-Object System.Diagnostics.ProcessStartInfo
  $upsi.FileName = $uninstaller
  $upsi.Arguments = '/S'
  $upsi.UseShellExecute = $false
  $upsi.WorkingDirectory = (Split-Path -Parent $uninstaller)
  $unProc = [System.Diagnostics.Process]::Start($upsi)
  if (-not $unProc.WaitForExit(5 * 60 * 1000)) {
    try { $unProc.Kill() } catch {}
    throw '卸载超过 5 分钟仍未结束，已强制结束'
  }
  $unProc.WaitForExit()
  $deadline = (Get-Date).AddSeconds(90)
  do {
    Start-Sleep -Milliseconds 500
    $pending = (Test-Path -LiteralPath $appExe.FullName) -or (Test-Path -LiteralPath $uninstaller) -or (Get-YunMengInstall)
  } while ($pending -and (Get-Date) -lt $deadline)
  if ($unProc.ExitCode -ne 0 -or $pending) {
    Bad "静默卸载未完成，退出码 $($unProc.ExitCode)"
  } else {
    Ok '静默卸载完成，应用和卸载登记已移除'
  }

  # ★ 卸载**绝不能**删用户数据。零配置形态下"用户数据"就是那个 SQLite 文件
  #   （会话 / 角色卡 / 世界书全在里面），所以两种模式各查各的落点。
  if ($ZeroConfig) {
    if (Test-Path $userDb) { Ok '卸载后用户数据仍在（data\app.sqlite3 还在 —— 红线守住）' }
    else { Bad '卸载把用户数据删了！会话 / 角色卡 / 世界书都在那个 SQLite 文件里 —— 这是红线级缺陷' }
  } else {
    if (Test-Path $userEnv) { Ok '卸载后用户数据仍在（config\.env 还在 —— 红线守住）' }
    else { Bad '卸载把用户数据删了！会话 / 角色卡 / 世界书都在那里 —— 这是红线级缺陷' }
  }

  if (Test-Path (Join-Path $ProfileDir 'logs')) { Ok '卸载后日志仍在（同样是用户数据）' }
  else { Info '（日志目录没了 —— 不算红线，但值得看一眼）' }
}

# ---------------------------------------------------------------- 汇总
Write-Host ''
Write-Host '════════════════ 汇总 ════════════════' -ForegroundColor Cyan
$pass = @($script:Checks | Where-Object ok).Count
$fail = @($script:Checks | Where-Object { -not $_.ok }).Count
Write-Host "  通过 $pass 项，失败 $fail 项"
if ($fail -gt 0) {
  Write-Host '  失败项：' -ForegroundColor Red
  $script:Failures | ForEach-Object { Write-Host "    · $_" -ForegroundColor Red }
}
Write-Host "  临时目录：$WorkRoot"
if ($Clean) {
  Remove-Item -LiteralPath $WorkRoot -Recurse -Force -ErrorAction SilentlyContinue
  Write-Host '  （已按 -Clean 清理）'
} else {
  Write-Host '  （保留着，方便你自己翻；确认没用后可以直接删掉这个目录）'
}
exit $fail
