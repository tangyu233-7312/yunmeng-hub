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

构建脚本不签名，不自动对外发布。新包需核验 SHA256、版本、前端资源和数据目录隔离。若要实测完整安装与卸载，在独立的 Windows 测试机上运行 `desktop/scripts/verify_installer.ps1`。默认验证 SQLite，只有显式传入 `-EnvFile` 才读取指定配置。


## 更新发布文档

发布新版本时先对照标签、源码版本和发行附件的文件名。确认两版 SHA256 后再更新 [README](../README.md) 和 [安装指南](../docs/桌面版安装.md) 的直链、版本与大小。下载按钮在 [docs/images](../docs/images) 中，按钮文字和替代文本也要同步。

截图使用对应标签的界面和虚构内容，放在 `docs/images/v<版本>/`。检查深浅主题、窄屏、直接下载和页面内跳转。安装包和个人数据留在版本库外。
