# 云梦枢 · YunMengHub

自配模型服务的交互式叙事应用。选一张角色卡，导入世界书，沿着同一段剧情尝试不同分支。支持流式回复、翻译、记忆、立绘、插件主题和存档迁移。模型接口支持 OpenAI 兼容协议及 Anthropic 协议。

## 直接使用

从 [GitHub Releases](https://github.com/tangyu233-7312/yunmeng-hub/releases) 选 Windows x64 版本。仓库中的源码可能领先于已发布的安装包。

| 版本 | 文件 | 启动方式 |
|---|---|---|
| 桌面版 | `YunMengHub-Setup-<版本>.exe` | 安装后从开始菜单打开 |
| Web 版 | `YunMengHub-Web-<版本>.zip` | 完整解压，双击「启动云梦枢.cmd」 |

两种发行包共用后端和控制台，默认使用 SQLite。首次打开注册本地账号，在「模型配置」填入服务地址、API Key 和模型名。新建会话即可开始。模型服务会收到本轮请求中的对话和上下文，费用由所选服务商决定。

从顶栏「外观与阅读」或会话中的「Aa」调整字体和主题。「跟随插件」会应用已启用的专属主题。「插件配色」可直接切换已安装的整套配色，保留独立样式。

[安装与数据位置](docs/桌面版安装.md) · [控制台操作](docs/可视化控制台.md) · [备份与恢复](docs/备份与恢复.md)

## 从源码启动

以下命令在仓库根目录的 PowerShell 中执行，使用 Python 3.13。Web 前端无需 npm 构建。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 [控制台](http://127.0.0.1:8000/console/) 或 [健康检查](http://127.0.0.1:8000/health)。首次使用本地向量模型可能需要联网下载。默认无需创建 `.env` 或单独建表。可选配置见 [.env.example](.env.example)。

## 参与维护

先看 [接手指南](AGENTS.md)。其中有从干净副本验证启动的最短流程、常见任务入口和测试选择。

| 任务 | 文档 |
|---|---|
| 配置、启动和排障 | [快速开始](docs/快速开始.md) · [常见问题](docs/pitfalls.md) |
| 代码和数据结构 | [项目结构](docs/项目结构.md) · [账号与模型配置](docs/账号与模型配置.md) |
| 模型接入 | [大模型适配](docs/大模型适配.md) · [生成参数](docs/generation-params.md) |
| 调整故事体验 | [角色卡与世界书](docs/角色卡与世界书.md) · [提示词预设](docs/提示词预设.md) · [扩展功能](docs/扩展功能.md) |
| 对话引擎 | [对话与流式](docs/对话与流式.md) · [记忆与检索](docs/记忆与检索.md) |
| 检查与发布 | [测试与验证](docs/测试与验证.md) · [Windows 构建](desktop/README.md) |

## 数据与许可

源码版默认将数据库、向量索引和媒体写到 `data/`，自动生成的密钥保存在 `config/.secrets.env`。迁移时一并备份密钥和手工配置，否则已保存的模型 API Key 可能无法解密。请勿上传这些文件、真实对话和备份。

本项目源码可见并保留权利。允许阅读、克隆和本地修改，未经授权不得分发衍生版本或用于商业用途。完整条款见 [LICENSE](LICENSE)。
