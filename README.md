<h1 align="center"><img src="web/img/logo-64.png" width="40" alt="" align="absmiddle"> 云梦枢 YunMengHub</h1>

<p align="center">用自己的模型写互动故事，给同一个开场写出不同的结局。</p>

<p align="center">
  <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.5.0/YunMengHub-Setup-0.5.0.exe"><img src="docs/images/desktop.svg" width="216" alt="下载桌面安装版 EXE，236.4 MiB"></a>
  <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.5.0/YunMengHub-Web-0.5.0.zip"><img src="docs/images/web.svg" width="216" alt="下载 Web 免安装版 ZIP，166.3 MiB"></a>
</p>

<p align="center">
  Windows x64 · <a href="https://github.com/tangyu233-7312/yunmeng-hub/releases/tag/v0.5.0">v0.5.0</a> · <a href="docs/桌面版安装.md">安装</a> · <a href="docs/可视化控制台.md">使用指南</a>
</p>

![云梦枢 v0.5.0 云海夜车首页，左侧是会话列表，右侧可继续阅读《海雾尽头的钟声》](docs/images/v0.5.0/home.png)

## 开始第一段故事

1. **选一个版本。** [桌面版](https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.5.0/YunMengHub-Setup-0.5.0.exe) 安装后从开始菜单打开。[Web 版](https://github.com/tangyu233-7312/yunmeng-hub/releases/download/v0.5.0/YunMengHub-Web-0.5.0.zip) 完整解压，双击「启动云梦枢.cmd」，在浏览器里使用。两版默认共用存档，请勿同时运行。
2. **接入对话模型。** 注册本地账号，打开「模型配置」，填写服务地址、模型名和所需的 API Key。支持 OpenAI 兼容协议与 Anthropic 协议。两版已内置用于记忆检索的向量模型，对话模型由你选择。
3. **选一张角色卡。** 导入 PNG 或 JSON 后点「开聊」，也可以直接选「纯聊天」。下次打开首页，点「继续阅读」回到上次的故事。

> 从旧版升级前，先退出后台服务并[备份存档](docs/备份与恢复.md)。桌面安装程序未签名，Windows 可能提示「未知发布者」。下载文件的 SHA256 见[发布页](https://github.com/tangyu233-7312/yunmeng-hub/releases/tag/v0.5.0)。

## 专属主题 · 星云暗涌

打开「插件」添加或启用 **云梦枢 · 星云暗涌**，再到会话里的 **Aa → 跟随插件**。顶栏、星图、对话气泡一起换色，字号和行距仍可单独调整。

| 星云暗涌 · 专属主题 | 晨雾 · 本机浅色 |
| :---: | :---: |
| [![星云暗涌的深色对话、紫色高亮与星图头像](docs/images/v0.5.0/nebula.png)](docs/images/v0.5.0/nebula.png) | [![晨雾配色下的同一段灯塔故事](docs/images/v0.5.0/morning.png)](docs/images/v0.5.0/morning.png) |

只想在这台设备上换色，可以选「星轨」「晨雾」或「夜读」。要让同一账号的其他设备也跟着换，在「插件配色」点「切换」。[查看配色与阅读设置](docs/可视化控制台.md#外观与阅读)

## 一段故事，多条世界线

> 「这张图是从哪儿来的？我记得灯塔早就熄灭了。」<br>
> 「你看，它又亮了。」

想看沈砚对同一个问题给出另一种回答？点角色回复下的 **分支**。原来的灯火仍在，另一条世界线从你的提问重新出发。

| 想做什么 | 从哪里开始 |
| --- | --- |
| 接着写长篇 | 按标题找会话，用放大镜查原话，在[记忆面板](docs/记忆与检索.md)固定重要设定 |
| 让不同角色共享同一座城 | 把地点和人物关系写进[世界书](docs/角色卡与世界书.md)，关联到多张卡 |
| 调整叙述口吻 | 编辑[提示词预设](docs/提示词预设.md)，从「提示词」看实际参与装配的内容 |
| 给故事配图或翻译 | 查看[插件、立绘、翻译与分支](docs/扩展功能.md)，按需启用 |
| 留下可读的副本 | 在对话页[导出当前世界线](docs/备份与恢复.md)，选择 Markdown 或 JSON |

<details>
<summary><strong>窄屏预览</strong>　继续阅读、切换主题和专注模式</summary>

<p align="center">
  <img src="docs/images/v0.5.0/home-mobile.png" width="30%" alt="窄屏故事首页">
  <img src="docs/images/v0.5.0/controls.png" width="30%" alt="外观与阅读，当前使用星云暗涌">
  <img src="docs/images/v0.5.0/focus-mobile.png" width="30%" alt="专注阅读时隐藏侧栏，仍可继续输入">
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
| 参与维护 | [接手指南](AGENTS.md) · [测试与验证](docs/测试与验证.md) · [Windows 构建](desktop/README.md) |

**数据与隐私**　存档默认保存在本机。使用远程模型时，本轮对话和相关上下文会发送给所选服务商，费用由服务商决定。请妥善保存数据库和对应密钥，避免公开配置、日志和备份。

**许可**　源码可见，允许阅读、克隆和本地修改。未经授权不得分发衍生版本或用于商业用途。详见 [LICENSE](LICENSE)。
