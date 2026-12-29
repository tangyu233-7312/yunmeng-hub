<h1 align="center"><img src="web/img/logo-64.png" width="40" alt="" align="absmiddle"> 云梦枢 YunMengHub</h1>

<p align="center">让同一段开场长出不同的故事，也能把一张角色卡做成可探索、可存档的冒险。</p>

<p align="center">
  <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.6.0/YunMengHub-Setup-0.6.0.exe"><img src="docs/images/desktop.svg" width="216" alt="下载桌面安装版 EXE，237.3 MiB"></a>
  <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.6.0/YunMengHub-Web-0.6.0.zip"><img src="docs/images/web.svg" width="216" alt="下载 Web 免安装版 ZIP，167.7 MiB"></a>
</p>

<p align="center">
  Windows x64 · <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/tag/v0.6.0">v0.6.0</a> · <a href="docs/桌面版安装.md">安装与升级</a> · <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.6.0/YunMengHub-0.6.0-SHA256.txt">校验文件</a> · <a href="docs/可视化控制台.md">使用指南</a>
</p>

[![暮墨工作台，继续阅读与常用项目](docs/images/workspace.png)](docs/可视化控制台.md)

## 第一次打开

桌面版安装后从开始菜单打开。Web 版完整解压，双击「启动云梦枢.cmd」，在浏览器中使用，保留服务窗口。两版均内置本地向量模型，默认共用存档，请勿同时运行。

**升级前先退出程序并[备份存档和密钥](docs/备份与恢复.md)。** 安装程序未签名，Windows 可能显示「未知发布者」。请从本仓库下载并[核对 SHA256](docs/桌面版安装.md)。

注册本地账号后，选一种玩法开始。

- **玩一局冒险。** 在「角色卡 → 我的卡库 → 游戏示例」导入《雾谷驿站》，点「开局 → 创建会话」。不用配置模型就能探索地图、做检定、交易和读档。试着输入「买入草药，然后合成药膏」，先看推演，再确认执行。
- **写互动故事。** 在[模型配置](docs/账号与模型配置.md)添加 OpenAI 兼容或 Anthropic 服务。导入 PNG 或 JSON 角色卡，点「开聊」，或选择「纯聊天」。想看另一个结局，点回复下方的「分支」保留原来的世界线。

[![雾谷驿站的游戏舞台与行动选项](docs/images/game-mode.png)](docs/游戏模式.md)

## 让角色卡有自己的玩法

制卡时按需启用地图、任务、物品、角色关系和事件等规则。游戏进度随会话保存，普通卡仍能使用原来的阅读界面、状态栏、骰子和卡内 HTML。参阅[游戏模式与制卡指南](docs/游戏模式.md)、[示例卡 JSON](web/examples/game-travel.json)和[角色卡与世界书](docs/角色卡与世界书.md)。

| 我想要 | 从这里开始 |
| --- | --- |
| 找回某个项目 | 按 `Ctrl+Shift+F` [全局查找](docs/可视化控制台.md#全局查找与常用项目)，用图钉固定到首页。会话正文用对话内放大镜找 |
| 理清长篇上下文 | 在[记忆面板](docs/记忆与检索.md)固定重要事实，用[预设](docs/提示词预设.md)调整叙述口吻 |
| 调整字号或主题 | 从「Aa」打开[外观与阅读](docs/可视化控制台.md#外观与阅读)，在暮墨、星轨、晨雾、夜读或插件配色中切换 |
| 给故事配图、加立绘或翻译 | 在[扩展功能](docs/扩展功能.md)查看插件设置和服务要求 |
| 带走一段故事 | [导出当前世界线](docs/备份与恢复.md)为 Markdown 或 JSON。完整迁移另需备份数据库和密钥 |

<details>
<summary>窄屏预览 · 查找、游戏与剧情</summary>

<p align="center">
  <img src="docs/images/workspace-find.png" width="30%" alt="全局查找">
  <img src="docs/images/game-mobile.png" width="30%" alt="窄屏冒险舞台">
  <img src="docs/images/story-context-phone.png" width="30%" alt="窄屏故事界面">
</p>

</details>

## 从源码运行

Windows PowerShell，Python 3.13。在仓库根目录执行以下命令，前端无需额外构建。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开[本地控制台](http://127.0.0.1:8000/console/)。默认使用 SQLite，首次启动自动建表和生成密钥，首次使用向量模型可能需要联网下载。详见[快速开始](docs/快速开始.md)。

| 资料 | 入口 |
| --- | --- |
| 配置与排障 | [账号与模型](docs/账号与模型配置.md) · [生成参数](docs/generation-params.md) · [常见问题](docs/pitfalls.md) |
| 接口与实现 | [项目结构](docs/项目结构.md) · [协议适配](docs/大模型适配.md) · [对话与流式](docs/对话与流式.md) |
| 参与维护 | [交接指南](docs/交接指南.md) · [协作约定](AGENTS.md) · [测试与验证](docs/测试与验证.md) · [Windows 构建](desktop/README.md) |

**数据与隐私**　存档默认保存在本机。使用远程模型时，本轮对话和相关上下文会发送给所选服务商，费用由服务商决定。请妥善保存数据库和对应密钥，避免公开配置、日志和备份。

**许可**　源码可见，允许阅读、克隆和本地修改。未经授权不得分发衍生版本或用于商业用途。详见 [LICENSE](LICENSE)。
