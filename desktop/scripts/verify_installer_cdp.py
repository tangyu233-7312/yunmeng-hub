"""在真实安装版中检查设置、健康状态与控制台。

由 verify_installer.ps1 提供隔离目录及本机调试端口。默认使用 SQLite。
MySQL 测试仅从指定文件读取连接配置，旧配置路径直接检查启动后的控制台。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import urllib.request

import websockets

# Windows 管道可能默认使用 GBK。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


def load_env_file(path: str) -> dict:
    """极简 .env 解析（只认 KEY=VALUE，去掉引号；与后端读法保持一致）。"""
    values: dict[str, str] = {}
    with open(path, "r", encoding="utf-8-sig") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if key:
                values[key] = value
    return values


def find_page(port: int) -> dict | None:
    """在调试端口上找那个"有 yunmengSetup 的"页面。"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=3) as resp:
            targets = json.load(resp)
    except Exception:
        return None
    for target in targets:
        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
            return target
    return None


class Cdp:
    """够用就好的 CDP 客户端：只要 evaluate 与几个页面查询。"""

    def __init__(self, ws) -> None:
        self._ws = ws
        self._id = 0

    async def call(self, method: str, params: dict | None = None):
        self._id += 1
        msg_id = self._id
        await self._ws.send(json.dumps({"id": msg_id, "method": method, "params": params or {}}))
        while True:
            raw = await asyncio.wait_for(self._ws.recv(), timeout=300)
            message = json.loads(raw)
            if message.get("id") == msg_id:
                if "error" in message:
                    raise RuntimeError(f"{method} 失败：{message['error']}")
                return message.get("result")

    async def eval(self, expression: str, await_promise: bool = False):
        result = await self.call(
            "Runtime.evaluate",
            {"expression": expression, "awaitPromise": await_promise, "returnByValue": True},
        )
        if result.get("exceptionDetails"):
            detail = result["exceptionDetails"]
            raise RuntimeError(f"页面里执行出错：{detail.get('text')} {detail.get('exception', {}).get('description', '')}")
        return result.get("result", {}).get("value")


async def check_console(
    cdp: Cdp, version: str, *, exercise: bool = False, expected_backend: str = "sqlite"
) -> None:
    """对安装版和解压版执行相同检查。仅在专用临时 SQLite 中创建测试账号。"""
    async def wait_for(expression: str, label: str) -> None:
        end = asyncio.get_running_loop().time() + 45
        while asyncio.get_running_loop().time() < end:
            try:
                if await cdp.eval(expression):
                    return
            except RuntimeError:
                # 登录成功时会重载页面，旧上下文会在导航时消失。
                pass
            await asyncio.sleep(0.2)
        raise RuntimeError(f"验收未通过：{label}")

    async def click(selector: str) -> None:
        element = f"document.querySelector({json.dumps(selector)})"
        await wait_for(f"Boolean({element} && !{element}.disabled)", selector)
        await cdp.eval(f"{element}.click()")

    await wait_for("location.hostname==='127.0.0.1' && location.pathname.startsWith('/console/')", "回环控制台")
    await wait_for("!!document.querySelector('#form-login')", "登录表单")
    health = await cdp.eval("fetch('/health').then(r => r.json())", True)
    if health.get("status") != "ok" or health.get("version") != version:
        raise RuntimeError("后端版本不符或组件状态异常")
    backend = health["components"]["database"]["detail"]["backend"]
    if backend != expected_backend:
        raise RuntimeError(f"数据库类型不符，预期 {expected_backend}，实际 {backend}")
    print(f"  实际服务 v{version}，{backend} 及组件正常，登录页可用")
    if not exercise:
        return
    await click('[data-tab="register"]')
    await cdp.eval("""(() => {
        const form = document.querySelector('#form-register');
        const name = 'trial' + crypto.randomUUID().slice(0, 8);
        form.elements.username.value = name;
        form.elements.email.value = name + '@example.com';
        form.elements.password.value = 'A1' + crypto.randomUUID();
        form.requestSubmit();
    })()""")
    await wait_for("!!document.querySelector('.story-home')", "临时账号自动登录")
    await click('#nav [data-route="cards"]')
    await click('#btn-game-example')
    await wait_for("document.querySelector('[name=card_json]')?.value.includes('雾谷驿站')", "示例资源")
    await click('#btn-json-import')
    await click('[data-start-card][aria-label*=雾谷驿站]')
    await click('#btn-create')
    await wait_for("!!document.querySelector('.game-stage [data-free]')", "游戏舞台")
    await cdp.eval("""(() => {
        const el = document.querySelector('.game-stage [data-free]');
        el.value='买入草药，然后合成药膏';
        el.dispatchEvent(new Event('input', {bubbles:true}));
    })()""")
    await click('.game-stage [data-plan=local]')
    await click('[data-sequence]')
    await wait_for("document.querySelector('.gm-prose')?.textContent==='合成 药膏'", "组合行动")
    await click('.game-stage [data-tab="存档"]')
    await click('.game-stage [data-load=auto]')
    await click('.game-stage [data-confirm]')
    await wait_for("document.querySelector('.gm-feedback')?.textContent==='已载入游戏进度'", "自动存档恢复")
    print("  临时注册、自动登录、示例导入、开局、买药合成、读档均通过")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--env-file", default="", help="MySQL 模式的 .env；不传 = 零配置（SQLite）模式")
    parser.add_argument("--userdata", default="", help="userData 目录（用来核对 SQLite 文件真的建在这）")
    parser.add_argument("--existing-mysql", action="store_true", help="验证已配置的旧 MySQL 用户直接进入控制台")
    parser.add_argument("--expect-version", help="检查实际运行的后端版本")
    parser.add_argument("--exercise", action="store_true", help="仅供隔离 SQLite 验收，注册临时账号并操作游戏")
    args = parser.parse_args()

    if args.existing_mysql and (args.env_file or args.exercise or not args.expect_version):
        parser.error("旧配置验收需要 --expect-version，不能填写新配置或创建账号")
    if args.exercise and (args.env_file or not args.userdata or not args.expect_version):
        parser.error("开局验收仅限带 --userdata 和 --expect-version 的临时 SQLite")
    mysql_mode = bool(args.env_file)
    env_values = load_env_file(args.env_file) if mysql_mode else {}
    if mysql_mode and not env_values.get("HNE_MYSQL_PASSWORD"):
        print("× 给定的 .env 里没有 HNE_MYSQL_PASSWORD，没法拿它做 MySQL 模式的验收")
        return 2
    mode = "旧 MySQL 配置" if args.existing_mysql else ("MySQL" if mysql_mode else "SQLite")
    print(f"  验收模式：{mode}")

    deadline = asyncio.get_event_loop().time() + 60
    target = None
    while asyncio.get_event_loop().time() < deadline:
        target = find_page(args.port)
        if target:
            break
        await asyncio.sleep(0.5)
    if not target:
        print("× 连不上 Electron 的调试端口（应用可能没起来）")
        return 3

    async with websockets.connect(target["webSocketDebuggerUrl"], max_size=32 * 1024 * 1024) as ws:
        cdp = Cdp(ws)
        await cdp.call("Runtime.enable")

        if args.existing_mysql:
            await check_console(cdp, args.expect_version, expected_backend="mysql")
            await cdp.call("Page.close")
            return 0

        # 首次设置页的 preload 必须已就绪。
        ready = False
        deadline = asyncio.get_event_loop().time() + 60
        while asyncio.get_event_loop().time() < deadline:
            try:
                ready = bool(await cdp.eval("Boolean(window.yunmengSetup && window.yunmengSetup.getFields)"))
            except RuntimeError:
                ready = False
            if ready:
                break
            await asyncio.sleep(0.5)
        if not ready:
            print(f"× 页面里没有 yunmengSetup（当前 URL：{await cdp.eval('location.href')}）")
            return 4

        url_before = await cdp.eval("location.href")
        print(f"  页面：{url_before}")
        if "setup.html" not in str(url_before):
            print(f"× 全新配置下没有进首次设置页，而是：{url_before}")
            return 5

        fields = await cdp.eval("window.yunmengSetup.getFields().then(r => JSON.stringify(r.fields))", True)
        field_defs = json.loads(fields)

        # ★★ 必须在**真页面里**确认「随机生成」按钮真的画出来了（本轮真 bug 的墓碑）。
        #   之前这里只有下面那句"直接调 generate()"的填值 —— 它**绕过了按钮**，
        #   于是"按钮从来没被创建"这件事验收完全看不见（用户打开一看：按钮不在）。
        #   教训：验收要**走用户看到的那条路**，不能替用户把活干了。
        generatable = [f["key"] for f in field_defs if f.get("generatable")]
        buttons = await cdp.eval(
            "[...document.querySelectorAll('button')]"
            ".filter(b => b.textContent.trim() === '随机生成').length"
        )
        if not generatable:
            print("× 字段里没有任何「可生成」的项（generatable 全为假）—— 按钮就没理由存在")
            return 10
        if buttons != len(generatable):
            print(f"× 「随机生成」按钮数量不对：页面里 {buttons} 个，可生成字段 {len(generatable)} 个"
                  f"（页面若一个都没有，用户就找不到向导提示里说的那个按钮）")
            return 11
        print(f"  「随机生成」按钮 {buttons} 个，与可生成字段 {len(generatable)} 个一一对应 —— 不再有「有文案没按钮」")

        # ------------------------------------------------------------------
        #  ★ 存储方式：默认必须是「本机文件（SQLite）」，且 MySQL 字段整组隐藏
        # ------------------------------------------------------------------
        storage_tag = await cdp.eval("document.querySelector('#f-HNE_DB_BACKEND')?.tagName || ''")
        if storage_tag != "SELECT":
            print(f"× 「存储方式」不是下拉框，实际是 {storage_tag!r} —— 用户得靠猜能填什么")
            return 12
        backend_value = await cdp.eval("document.querySelector('#f-HNE_DB_BACKEND').value")
        total_mysql = int(await cdp.eval("document.querySelectorAll('#mysql-grid [data-db-only]').length") or 0)
        if total_mysql < 5:
            print(f"× MySQL 字段只有 {total_mysql} 个，页面结构不对")
            return 13

        if mysql_mode:
            await cdp.eval("""
              (() => {
                const sel = document.querySelector('#f-HNE_DB_BACKEND');
                sel.value = 'mysql';
                sel.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
              })()
            """)
            await asyncio.sleep(0.3)
            if str(await cdp.eval("document.querySelector('#f-HNE_DB_BACKEND').value")) != "mysql":
                print("× 切不到 MySQL 模式")
                return 14
            hidden_after = await cdp.eval(
                "[...document.querySelectorAll('#mysql-grid [data-db-only]')]"
                ".filter(b => b.style.display === 'none').length"
            )
            if int(hidden_after or 0) != 0:
                print(f"× 切到 MySQL 后仍有 {hidden_after} 个字段隐藏着")
                return 15
            print(f"  已切到 MySQL：{total_mysql} 个连接字段全部可见")
        else:
            if str(backend_value) != "sqlite":
                print(f"× 全新安装的默认存储方式不是 sqlite，而是 {backend_value!r}（零配置就假了）")
                return 12
            hidden_now = await cdp.eval(
                "[...document.querySelectorAll('#mysql-grid [data-db-only]')]"
                ".filter(b => b.style.display === 'none').length"
            )
            disabled_now = await cdp.eval(
                "[...document.querySelectorAll('#mysql-grid input')].filter(i => i.disabled).length"
            )
            if int(hidden_now or 0) != total_mysql or int(disabled_now or 0) != total_mysql:
                print(f"× 选本机文件时 MySQL 字段没有全部隐藏/禁用："
                      f"隐藏 {hidden_now}/{total_mysql}、禁用 {disabled_now}/{total_mysql}")
                return 13
            print(f"  默认「本机文件（SQLite）」：{total_mysql} 个 MySQL 字段已隐藏并禁用 —— 一格都不用填")

        if mysql_mode:
            # 仅给 MySQL 测试填值。SQLite 必须使用用户首次看到的原始表单。
            values = {f["key"]: env_values.get(f["key"]) or f.get("default") or "" for f in field_defs}
            values["HNE_DB_BACKEND"] = "mysql"
            for field in field_defs:
                key = field["key"]
                if field.get("generatable") and not str(values[key]).strip():
                    values[key] = await cdp.eval(f"window.yunmengSetup.generate({json.dumps(key)})", True)
            await cdp.eval("""(values => {
                for (const [key, value] of Object.entries(values)) {
                    const el = document.getElementById('f-' + key);
                    if (!el) continue;
                    el.value = value;
                    el.dispatchEvent(new Event('input', {bubbles:true}));
                    el.dispatchEvent(new Event('change', {bubbles:true}));
                }
            })(%s)""" % json.dumps(values))

        clicked = await cdp.eval("""(() => {
            const button = document.getElementById('btn-save');
            if (!button || button.disabled) return false;
            button.click();
            return true;
        })()""")
        if not clicked:
            print("× 找不到可用的「保存并开始」按钮")
            return 16
        print("  已点击「保存并开始」")

        # 按钮那条路是"发射后不管"，但结论与导航都能从页面上观察到：
        # 保存失败时按钮会被重新启用并显示红字，成功时页面会导航走。
        deadline = asyncio.get_event_loop().time() + 240
        url_after = ""
        while asyncio.get_event_loop().time() < deadline:
            try:
                url_after = str(await cdp.eval("location.href"))
            except RuntimeError:
                url_after = ""
            if "/console/" in url_after:
                break
            await asyncio.sleep(1)
        if "/console/" not in url_after:
            status = await cdp.eval("document.getElementById('status')?.textContent")
            print(f"× 点「保存并开始」后没能进控制台，当前 URL：{url_after}")
            print(f"  页面提示：{str(status)[:300]}")
            return 8
        print(f"  已进入控制台：{url_after}")

        # ------------------------------------------------------------------
        #  ★ 零配置模式特有：数据必须真的落在 userData 下的 SQLite 文件里
        # ------------------------------------------------------------------
        if not mysql_mode:
            if not args.userdata:
                print("× 零配置模式必须传 --userdata，否则无法核对数据落在哪")
                return 17
            db_file = os.path.join(args.userdata, "data", "app.sqlite3")
            if not os.path.isfile(db_file):
                print(f"× 自动建库失败：没有在 {db_file} 建出 SQLite 文件")
                return 18
            head = b""
            with open(db_file, "rb") as fh:
                head = fh.read(15)
            if head != b"SQLite format 3":
                print(f"× {db_file} 不是 SQLite 库（头 15 字节：{head!r}）")
                return 19
            size = os.path.getsize(db_file)
            print(f"  ★ 自动建库成功：{db_file}（{size} 字节，头 15 字节是 SQLite 魔数）")

            secrets_file = os.path.join(args.userdata, "config", ".secrets.env")
            if not os.path.isfile(secrets_file):
                print(f"× 后端没有自动生成密钥：{secrets_file} 不存在")
                return 20
            with open(secrets_file, "r", encoding="utf-8") as fh:
                secrets_text = fh.read()
            for key in ("HNE_SECRET_KEY", "HNE_API_KEY_ENCRYPTION_KEY"):
                if f"{key}=" not in secrets_text:
                    print(f"× 自动生成的密钥文件里缺 {key}")
                    return 21
            print("  ★ 自动生成密钥成功：.secrets.env 里两个键都在（值不打印）")

        if args.expect_version:
            await check_console(
                cdp, args.expect_version, exercise=args.exercise, expected_backend="mysql" if mysql_mode else "sqlite"
            )

        # 控制台得真的渲染出来（拿标题当证据，别只信 URL）
        title = await cdp.eval("document.title")
        has_app = await cdp.eval("Boolean(document.querySelector('main, #app, .app-shell'))")
        if not has_app:
            print(f"× 控制台页面没有渲染出内容（title={title!r}）")
            return 9
        print(f"  控制台已渲染（title={title!r}）")
        if args.expect_version:
            # 隐藏窗口没有可供 CloseMainWindow 查找的可见句柄，让 Chromium 正常关窗。
            await cdp.call("Page.close")

    print("  [√] CDP 验收通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
