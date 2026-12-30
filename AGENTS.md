# 云梦枢接手指南

先执行 `git status -sb`，检查已有改动。入口是 [README](README.md)，首次接手按[交接指南](docs/交接指南.md)验证，模块说明见[项目结构](docs/项目结构.md)。面向用户的界面、说明和提交信息默认用中文。

## 快速定位

- 只改文档或预览图时，从 [README](README.md)、[安装指南](docs/桌面版安装.md) 和[验证清单](docs/测试与验证.md)开始。检查相对路径、大小写、图片可读性、版本号和下载目标。
- 运行应用时，先确认当前使用的是源码服务、桌面打包后端还是 Web 发行包。三者的数据位置见[快速开始](docs/快速开始.md#配置与数据位置)。
- 修改功能时，先在隔离目录完成下面的首次验证，再按表格选择回归范围。

## 第一次接手

按[空白副本验证](docs/交接指南.md#从空白副本验证)安装依赖并实际运行零配置和浏览器检查。不要将现有配置、数据库或模型凭据复制进测试目录。只运行 Web 应用时可按[快速开始](docs/快速开始.md)操作。

## 按任务定位

| 任务 | 从这里开始 | 优先验证 |
|---|---|---|
| 网页导航、阅读、样式 | `web/index.html`、`web/js/app.js`、`web/js/folio.js`、`web/css/edition.css` | `tests/test_console.py`、`tests/test_chat_browser.py` |
| 游戏规则、存档与交互 | `app/narrative/game/`、`web/js/game.js`、`web/examples/game-travel.json` | `tests/test_game.py`、`tests/test_chat_browser.py` |
| 游戏内对话与开放世界 | `app/narrative/game/turn.py`、`open_world.py`、`archive.py`、`web/js/game-story.js` | `tests/test_game_dialogue.py`、`tests/test_open_world.py`、`tests/test_windpost.py` |
| 人物、视角和地点沿革 | `app/narrative/npc_presence.py`、`npc_shared.py`、`world_history.py`、`story_memory.py` | `tests/test_npc_presence.py`、`tests/test_npc_shared.py`、`tests/test_world_history.py`、`tests/test_story_memory.py` |
| 全局查找与固定 | `app/api/v1/workspace.py`、`web/js/workspace.js` | `tests/test_workspace.py`、`tests/test_chat_browser.py` |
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
