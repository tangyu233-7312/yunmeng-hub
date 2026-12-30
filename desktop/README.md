# Windows 桌面端与打包

[用户安装说明](../docs/桌面版安装.md) · [测试与验证](../docs/测试与验证.md) · [仓库首页](../README.md)

Electron 管理窗口、首启向导、存储配置和本地后端进程。控制台来自同一份 `web/`。[backend_entry.py](backend_entry.py) 处理数据根、模型缓存与自检，[src/main.js](src/main.js) 是桌面壳入口。Web 包通过 [start.ps1](scripts/web-bundle/start.ps1) 启动同一份后端。

## 选择运行方式

| 目标 | 使用入口 | 注意事项 |
| --- | --- | --- |
| 安装成品或升级 | [Windows 发行包](../docs/桌面版安装.md) | 两版共用默认数据目录 |
| 修改控制台、接口或主题 | [源码启动](../docs/快速开始.md) | 直接访问开发服务，避免旧打包后端覆盖改动 |
| 调试桌面窗口或启动向导 | 下方开发命令 | 独立的测试配置可通过 `HNE_DESKTOP_PROFILE` 指定 |
| 完整重建 EXE 和 ZIP | [发行步骤](#重建两个发行包) | 先构建一次后端，两个包复用同一份产物 |

## 开发

使用 Windows x64、Python 3.13 和 Node.js 24 或更新版本。以下 PowerShell 命令从仓库根目录执行。先按[接手指南](../AGENTS.md)建好开发环境。

```powershell
npm.cmd --prefix desktop ci --ignore-scripts
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\ensure_electron.ps1
npm.cmd --prefix desktop test
npm.cmd --prefix desktop start
```

部分 npm 环境会跳过安装脚本，即使安装成功也可能只有 Electron 的 JavaScript 文件。`ensure_electron.ps1` 会优先复用已安装的运行时，缺失时核对锁定版本和随包 SHA256，优先从本机缓存提取。没有缓存时下载对应的官方 Windows x64 压缩包。安装包脚本也会调用这项检查。

开发时桌面壳会优先使用 `desktop/dist/backend` 中的已打包后端。调试源码前先确认实际启动路径，避免读到上一次的界面。Web 改动也可以直接用 uvicorn 验证。

## 重建两个发行包

1. 使用干净副本。同步 `app/core/config.py` 的 `APP_VERSION`、`desktop/package.json` 和 `desktop/package-lock.json` 中根包版本。完成默认回归。
2. 在开发机预热模型缓存，确认 `%USERPROFILE%\.cache\chroma\onnx_models\all-MiniLM-L6-v2\onnx\model.onnx` 已存在。首次下载需要网络。
3. 安装桌面依赖后按下面的顺序运行。每一步成功后再进行下一步。

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_chroma.py
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\build_backend.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\build_installer.ps1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\build_web_bundle.ps1 -Verify
```

| 步骤 | 验收标准 |
|---|---|
| 后端 | 在 `desktop/.build-venv` 同步依赖，用 PyInstaller 构建 `desktop/dist/backend/backend.exe`，带入前端与 MiniLM 推理文件，临时 SQLite 自检通过 |
| 安装包 | 版本一致，`release/win-unpacked/resources/backend` 和 `app.asar` 可用，生成 `release/YunMengHub-Setup-<版本>.exe` |
| Web 包 | 复用刚构建的后端。`-Verify` 解压到临时目录并检查 `/health` 和 `/console/`。产物为 `release/YunMengHub-Web-<版本>.zip` |

只打 Web 版也可给最后一条命令加 `-Rebuild`。正式发行使用默认的含模型构建和自检。第一次构建需要获取 npm、Python 依赖和 NSIS 工具。打包出错时从失败步骤的日志开始排查，避免复用版本不明的旧产物。

## 验收发行包

请在没有安装云梦枢、没有运行 `backend.exe` 的 Windows 测试环境中执行。安装器会注册应用、创建快捷方式，验证结束后卸载本次安装。脚本默认保留临时目录，便于检查日志。先按上文安装桌面依赖，使用开发虚拟环境中的 Python。

```powershell
$version = (Get-Content desktop\package.json -Raw -Encoding UTF8 | ConvertFrom-Json).version
$setup = ".\release\YunMengHub-Setup-$version.exe"
$zip = ".\release\YunMengHub-Web-$version.zip"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File desktop\scripts\verify_installer.ps1 -Installer $setup
Get-FileHash -Algorithm SHA256 -LiteralPath $setup,$zip
```

安装验收核对安装包副本、后端、asar 与配置隔离，在 Electron 操作首启向导，读取实际服务版本。默认在临时 SQLite 注册账号，导入游戏卡、开局、合成并读档。关窗后验证后端退出、卸载完成且临时存档仍在。使用其他开发解释器时传 `-Python`。只有显式传 `-EnvFile` 才读取指定的 MySQL 测试配置，旧配置兼容另加 `-SeedUserConfig`。勿使用正式库。

Web 构建的 `-Verify` 负责解压、运行包内后端并检查健康状态、版本和控制台入口。另用全新目录实测 ZIP 启动器。下面的命令会打开浏览器，由窗口提示实际端口。

```powershell
$trial = Join-Path $env:TEMP ("yunmeng-web-" + [guid]::NewGuid())
Expand-Archive -LiteralPath $zip -DestinationPath $trial
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$trial\云梦枢 Web $version\start.ps1" -DataDir "$trial\profile"
```

按[试玩流程](../docs/交接指南.md#不用真实凭据验证一局)核对游戏和存档，退出后检查 `profile\data\app.sqlite3`。确认两版使用同一套前端与后端，未夹带开发配置、日志、用户数据或私钥。构建脚本不签名、不自动发布。

## 打包示例与校验

示例包从本次构建的同一份源码取 `examples/` 下 5 份 JSON。文件放在 ZIP 根目录。附一份简短说明，指明人物设定单独导入，并链接到本版本的[风邮志指南](../examples/风邮志.md)。解压后比对原始字节，在成品中实际导入。只归档公开示例，不能直接压缩本地 `release/` 或整份源码目录。

确认两个程序和示例都已生成，再从仓库根目录计算 SHA256。下面命令会在发布目录生成一份清单。

```powershell
$version = (Get-Content desktop/package.json -Raw -Encoding UTF8 | ConvertFrom-Json).version
$files = @("YunMengHub-Setup-$version.exe", "YunMengHub-Web-$version.zip", "YunMengHub-Examples-$version.zip")
$checks = foreach ($file in $files) {
    $hash = Get-FileHash -LiteralPath (Join-Path release $file) -Algorithm SHA256 -ErrorAction Stop
    "$($hash.Hash.ToLowerInvariant())  $file"
}
$checks | Set-Content -LiteralPath "release/YunMengHub-$version-SHA256.txt" -Encoding ASCII
```

## 更新发布文档

发布新版本时先对照标签、源码版本和发行附件的文件名。确认两版 SHA256 后再更新 [README](../README.md) 和 [安装指南](../docs/桌面版安装.md) 的直链、版本与大小。下载按钮在 [docs/images](../docs/images) 中，按钮文字和替代文本也要同步。

截图使用对应版本的界面和虚构内容，按功能命名放在 `docs/images/`。检查窄屏、直接下载和页面内跳转。更新截图时复查所有引用，旧图可从旧标签回看。安装包仅挂到 Releases，校验文件中每行写 SHA256、两个空格和文件名。
