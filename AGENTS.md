# 云梦枢接手指南

先执行 `git status -sb`，检查已有改动。入口是 [README](README.md)，更细的路径见 [项目结构](docs/项目结构.md)。面向用户的界面、说明和提交信息默认用中文。

## 快速定位

- 只改文档或预览图时，从 [README](README.md)、[安装指南](docs/桌面版安装.md) 和[验证清单](docs/测试与验证.md)开始。检查相对路径、大小写、图片可读性、版本号和下载目标。
- 运行应用时，先确认当前使用的是源码服务、桌面打包后端还是 Web 发行包。三者的数据位置见[快速开始](docs/快速开始.md#配置与数据位置)。
- 修改功能时，先在隔离目录完成下面的首次验证，再按表格选择回归范围。

## 第一次接手

在干净的 Windows 副本中，从仓库根目录执行。使用 Python 3.13 和 Node.js 24 或更高版本。只运行 Web 应用时可跳过 Node。首次验证可能需要下载 MiniLM。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe scripts\verify_zero_config.py
.\.venv\Scripts\python.exe -m pytest -q tests/test_console.py tests/test_chat_browser.py
```

零配置检查应在临时目录建库、生成密钥并完成向量写入与检索。浏览器测试使用本机 Edge 或 Chrome，缺少浏览器时会跳过。需要手工打开界面时按 [快速开始](docs/快速开始.md) 启动，确认 `/health` 的组件和 `/console/` 页面可用。

## 按任务定位

| 任务 | 从这里开始 | 优先验证 |
|---|---|---|
| 网页导航、阅读、样式 | `web/index.html`、`web/js/app.js`、`web/js/folio.js`、`web/css/edition.css` | `tests/test_console.py`、`tests/test_chat_browser.py` |
| 专属主题、CSS 插件 | `web/js/views/plugins.js`、`app/services/plugin_service.py`、`app/api/v1/plugins.py` | `tests/test_plugins.py` 和浏览器测试 |
| 会话、流式、分支 | `app/api/v1/narrative.py`、`app/narrative/engine.py`、`app/narrative/timeline.py`、`web/js/views/chat.js` | `tests/test_narrative.py`、`tests/test_branch.py`、`tests/test_story_integrity.py`、桌面测试 |
| 记忆与上下文 | `app/narrative/` 的 `memory.py`、`retrieval.py`、`summary.py`、`context_manager.py` | `tests/test_memory.py`、`tests/test_retrieval.py`、`tests/test_summary.py` |
| 模型协议与服务商 | `app/llm/`、`web/js/views/providers.js` | `tests/test_llm.py`、`tests/test_providers.py` |
| 数据库和存档 | `app/db/models/`、`app/db/schema_upgrade.py`、`scripts/story_backup.py` | `tests/test_schema_upgrade.py`、`tests/test_story_backup.py`、`scripts/init_db.py --check-sql` |
| 安装、启动、打包 | `desktop/src/main.js`、`desktop/backend_entry.py`、`desktop/scripts/` | [桌面构建说明](desktop/README.md)、`npm.cmd --prefix desktop test` |

## 修改和交付

- 保留 `HNE_` 配置前缀和已有存档。实验使用隔离目录，默认测试不调用真实模型。不要将日常使用的数据目录交给测试或构建脚本。
- 前端采用原生 ES 模块。新模块加到 `web/index.html` 的 import map，跨模块使用 `hne/` 名称。基础样式留在 `@layer console`，换主题时检查插件覆盖和亮暗对比。
- 数据库结构以 ORM 为准。变更后检查升级路径并用 `scripts/init_db.py --dump-sql` 更新参考 SQL。
- 只改一处时按上表跑相关用例。涉及公共契约或发行前，按 [测试与验证](docs/测试与验证.md) 完成默认回归。新增用例以公开行为和失败场景为准。
- 本机配置、数据库、密钥、聊天记录、备份及 `release/` 产物留在本地。提交前运行 `.\.venv\Scripts\python.exe scripts\prepublish_check.py --staged`，复核警告和 `git diff --cached --stat`。
