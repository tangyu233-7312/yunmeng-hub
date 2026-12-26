"""真实页面冒烟测试，独立进程、临时浏览器目录、本地模拟模型。"""

import asyncio
import json
import socket
import subprocess
import threading
import time
import uuid
from pathlib import Path

import httpx
import pytest
import uvicorn
from websockets.sync.client import connect

from tests.browser_cdp import EDGE_CANDIDATES, Cdp
from tests.test_narrative import (
    FakeAdapter,
    make_card,
    make_session,
    make_provider,
    BASE,
    engine,
    _cleanup_user,
)
from app.main import create_app
from app.db.mysql import session_scope
from app.db.models import CharacterCard, Message, NarrativeSession


@pytest.mark.acceptance
def test_chat_browser(monkeypatch, tmp_path):
    exe = next((path for path in EDGE_CANDIDATES if Path(path).is_file()), None)
    if not exe:
        pytest.skip("需要 Windows Edge 或 Chrome")
    app = create_app()
    monkeypatch.setattr(FakeAdapter, "script", {})
    monkeypatch.setattr(engine, "build_adapter", lambda row: FakeAdapter(row))
    monkeypatch.setattr(engine.memory_mod, "remember_turn", lambda **_: None)
    delay = {"path": None}

    @app.middleware("http")
    async def delayed(req, call_next):
        r = await call_next(req)
        if req.url.path == delay["path"]:
            await asyncio.sleep(0.85)
        return r

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    origin = "http://127.0.0.1:" + str(sock.getsockname()[1])
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    thread = threading.Thread(
        target=server.run, kwargs={"sockets": [sock]}, daemon=True
    )
    thread.start()
    browser = None
    username = None
    try:
        for _ in range(150):
            if server.started:
                break
            time.sleep(0.1)
        assert server.started
        with httpx.Client(base_url=origin, trust_env=False, timeout=10) as http:
            username = "uitest" + uuid.uuid4().hex[:8]
            fakepass = "Demo-StoryTest123!"
            body = dict(username=username, password=fakepass)
            assert http.post(
                "/api/v1/auth/register",
                json=dict(**body, email=username + "@example.com"),
            ).is_success
            token = http.post("/api/v1/auth/login", json=body).json()["data"][
                "access_token"
            ]
            u = dict(headers={"Authorization": "Bearer " + token})
            card = make_card(http, u)
            make_card(http, u, name="另一张卡", tags=["奇遇"])
            p = make_provider(http, u)
            sessions = [
                make_session(http, u, card["id"], p["id"], title=f"故事{i}")["id"]
                for i in range(1, 52)
            ]
            A, B = sessions[-1], sessions[-2]
            urlA, urlB = BASE + "/" + str(A), BASE + "/" + str(B)
            with session_scope() as db:
                for i in range(44):
                    db.add(
                        Message(
                            session_id=A,
                            role="user" if i % 2 == 0 else "assistant",
                            content=f"早期消息_{i:02d}",
                        )
                    )
                db.get(NarrativeSession, A).message_count += 44
            profile = tmp_path / "profile"
            profile.mkdir()
            args = [
                exe,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-background-networking",
                "--disable-sync",
                "--disable-extensions",
                "--window-size=1360,1000",
                "--remote-debugging-port=0",
                f"--user-data-dir={profile}",
                origin + "/console/",
            ]
            browser = subprocess.Popen(
                args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            url = None
            for _ in range(100):
                time.sleep(0.15)
                f = profile / "DevToolsActivePort"
                if f.exists():
                    port = int(f.read_text().splitlines()[0])
                    tabs = http.get(
                        "http://127.0.0.1:" + str(port) + "/json/list"
                    ).json()
                    pages = [
                        t
                        for t in tabs
                        if t.get("type") == "page" and t["url"].startswith(origin)
                    ]
                    if pages:
                        url = pages[0]["webSocketDebuggerUrl"]
                        break
            assert url is not None
            with connect(url, max_size=10 * 1024 * 1024, proxy=None) as ws:
                c = Cdp(ws)

                def js(expr):
                    raw = c.eval(expr)
                    if isinstance(raw, dict) and "__error__" in raw:
                        raise RuntimeError(raw["__error__"][:200])
                    return raw

                def wait(expr):
                    assert c.wait_for(expr, seconds=6), expr

                def click(sel):
                    js("document.querySelector(" + json.dumps(sel) + ").click()")

                def pick(i):
                    click(f'.session-item[data-id="{i}"]')

                def title(t):
                    wait(
                        "document.querySelector('#chat-title')?.textContent === '故事"
                        + str(t)
                        + "'"
                    )

                def draft(text):
                    js(
                        "(()=>{let x=document.querySelector('#composer-input');x.value='"
                        + text
                        + "';x.dispatchEvent(new Event('input',{bubbles:true}))})()"
                    )

                wait("!!document.querySelector('#form-login')")
                js(
                    "(()=>{let f=document.querySelector('#form-login');f.elements['username'].value='"
                    + username
                    + "';f.elements['password'].value='"
                    + fakepass
                    + "';f.requestSubmit()})()"
                )
                time.sleep(0.6)
                wait("!!document.querySelector('.session-item')")
                assert js("document.querySelectorAll('.session-item').length") == 50
                assert js("document.querySelector('#session-list').innerText.includes('刚刚')")
                click("#chat-main [data-act=resume]")
                title(51)
                click("[data-more-sessions]")
                wait("document.querySelectorAll('.session-item').length===51")
                pick(sessions[0])
                title(1)

                def search(text):
                    js(
                        "(()=>{let x=document.querySelector('#session-search');x.value='"
                        + text
                        + "';x.dispatchEvent(new Event('input',{bubbles:true}))})()"
                    )

                search("故事51")
                wait("document.querySelectorAll('.session-item').length===1")
                pick(A)
                title(51)
                assert not js(
                    "document.querySelector('#messages').innerText.includes('早期消息_00')"
                )
                draft("查找时保留")
                pos = js("document.querySelector('#messages').scrollTop")
                click("[data-act=find]")
                js("document.querySelector('.story-find input').value='早期消息_00'")
                click(".story-find button")
                wait("!!document.querySelector('.find-hit')")
                click(".find-hit")
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('早期消息_00')")
                click(".modal-mask:last-child .modal-foot [data-close]")
                assert js("!!document.querySelector('.find-hit')")
                click(".modal-foot [data-close]")
                assert js("document.querySelector('#composer-input').value") == "查找时保留"
                assert js("document.querySelector('#messages').scrollTop") == pos
                # 在临时页面接住 Blob，不向用户的下载目录写入文件。
                js("""HTMLAnchorElement.prototype.click = function(){
                    fetch(this.href).then(r=>r.text()).then(t=>window.storyExport=t)
                }; true""")
                for fmt in ("json", "md"):
                    js("window.storyExport = null")
                    click("[data-act=export-story]")
                    click(f".modal-mask [data-format={fmt}]")
                    wait("!!window.storyExport")
                    story = js("window.storyExport")
                    assert "早期消息_00" in story and "早期消息_43" in story
                    if fmt == "json":
                        result = json.loads(story)
                        assert len(result["messages"]) == 45
                        assert set(result["messages"][0]) == {
                            "role",
                            "content",
                            "created_at",
                        }
                click("[data-act=earlier]")
                wait(
                    "document.querySelector('#messages').innerText.includes('早期消息_00')"
                )
                click("[data-act=prompt]")
                wait("!!document.querySelector('.modal-mask')")
                click(".modal-mask [data-close]")
                search("")
                wait("document.querySelectorAll('.session-item').length===50")
                draft("还没写完")
                pick(B)
                title(50)
                pick(A)
                title(51)
                assert js(
                    "document.querySelector('#composer-input').value==='还没写完'"
                )

                delay["path"] = urlA
                pick(A)
                time.sleep(0.08)
                pick(B)
                title(50)
                time.sleep(1.15)
                delay["path"] = None
                assert (
                    js("document.querySelector('#chat-title').textContent") == "故事50"
                )
                draft("下一步去哪里")
                click("#btn-send")
                wait("!!document.querySelector('#messages [data-act=edit-msg]')")
                for lab, path in [("故事51", urlA), ("故事50", urlB)]:
                    data = http.get(path, headers=u["headers"]).json()["data"]
                    assert any(
                        m["content"] == "下一步去哪里" for m in data["messages"]
                    ) == (lab == "故事50")

                click("#messages [data-act=edit-msg]")
                js(
                    "document.querySelector('.modal-mask [name=content]').value='出发之前'"
                )
                click("#btn-save-edit")
                wait(
                    "document.querySelector('#messages').innerText.includes('出发之前')"
                )
                after = http.get(urlB, headers=u["headers"]).json()["data"]
                assert [m["content"] for m in after["messages"][1:]] == [
                    "出发之前",
                    "你好呀",
                ]
                click('#nav [data-route="providers"]')
                wait("!!document.querySelector('#view [data-act=edit]')")
                click("#view [data-act=edit]")
                wait("!!document.querySelector('.modal-mask [name=api_key]')")
                js(
                    "document.querySelector('.modal-mask [name=api_key]').value='ui-fake-marker-004'"
                )
                click(".modal-mask #btn-save")
                wait("!document.querySelector('.modal-mask #btn-save')")
                click("#btn-reqlog")
                wait(
                    "!!Array.from(document.querySelectorAll('#reqlog-list .rl')).find(x=>x.querySelector('.rl-method')?.textContent==='PATCH')"
                )
                js(
                    "Array.from(document.querySelectorAll('#reqlog-list .rl')).find(x=>x.querySelector('.rl-method')?.textContent==='PATCH').click()"
                )
                assert not js(
                    "document.querySelector('#reqlog-list').innerText.includes('ui-fake-marker-004')"
                )

                click("#reqlog-close")

                def key(value, code, win_key, modifiers=0):
                    for event in ("keyDown", "keyUp"):
                        c.send(
                            "Input.dispatchKeyEvent",
                            type=event, key=value, code=code,
                            windowsVirtualKeyCode=win_key, modifiers=modifiers,
                        )

                def resize(w, h):
                    c.send(
                        "Emulation.setDeviceMetricsOverride",
                        width=w, height=h, deviceScaleFactor=1, mobile=False,
                    )

                def in_reach(selector):
                    wait("""(() => {
                        const el = document.querySelector(%s);
                        if (!el) return false;
                        const b = el.getBoundingClientRect();
                        return b.width > 0 && b.height > 0 &&
                            el.contains(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2));
                    })()""" % json.dumps(selector))

                # 窄屏从其他页面定位会话，回到阅读后仍能操作输入区。
                resize(390, 844)
                key("k", "KeyK", 75, 2)
                wait("document.activeElement?.id === 'session-search'")
                in_reach("#shelf-close")
                key("Escape", "Escape", 27)
                in_reach("#composer-input")
                in_reach("#session-toggle")
                click("#session-toggle")
                in_reach("#session-search")
                assert js("document.activeElement.id !== 'session-search'")
                click("#shelf-close")
                assert js("document.querySelector('#messages').clientHeight > 160")
                assert js("document.documentElement.scrollWidth <= innerWidth")
                click("[data-act=reading]")
                click('[name=paper][value=night] + span')
                click('[name=type][value=serif] + span')
                click(".modal-foot [data-close]")
                assert js("document.documentElement.dataset.paper === 'night'")
                click("[data-act=focus]")
                wait("!document.querySelector('#topbar').getClientRects().length")
                in_reach("[data-act=focus]")
                in_reach("[data-act=find]")
                assert js("!document.querySelector('#messages .msg-actions').getClientRects().length")
                assert js("!document.querySelector('[data-act=settings]').getClientRects().length")
                key("Escape", "Escape", 27)
                wait("document.querySelector('[data-act=focus]').getAttribute('aria-pressed')==='false'")
                in_reach("#rail-toggle")
                click("#rail-toggle")
                in_reach('#nav [data-route="cards"]')
                click('#nav [data-route="cards"]')
                start = f'[data-start-card="{card["id"]}"]'
                wait("!!document.querySelector('[data-start-card]')")
                assert js("document.documentElement.scrollWidth <= innerWidth")
                def type_filter(selector, text):
                    js("document.querySelector(" + json.dumps(selector) + ").focus()")
                    c.send("Input.insertText", text=text)

                type_filter("#f-q", "另一")
                type_filter("#f-tag", "奇遇")
                wait("document.querySelectorAll('[data-start-card]').length === 1")
                assert js("document.activeElement.id === 'f-tag'")
                assert js("document.querySelector('#library-results').innerText.includes('另一')")
                type_filter("#f-tag", "未匹配")
                wait("document.querySelector('#library-results')?.innerText.includes('没有匹配')")
                assert js("document.activeElement.id === 'f-tag'")
                click("#btn-reset")
                wait("document.querySelectorAll('[data-start-card]').length === 2")
                # 从卡库点击时，所选角色可能已排在会话弹窗的前 100 张之外。
                with session_scope() as db:
                    owner = db.get(CharacterCard, card["id"]).user_id
                    db.add_all(CharacterCard(user_id=owner, name=f"新角色{i}") for i in range(101))
                click(start)
                wait("!!document.querySelector('#sel-card')")
                assert js("document.querySelector('#sel-card').value") == str(card["id"])
                in_reach("#btn-create")
                click(".modal-foot [data-close]")
                assert js("document.body.dataset.page==='cards'")
                click(start)
                wait("!!document.querySelector('#sel-card')")
                assert js("!!document.querySelector('select[name=prompt_preset_id]')")
                js("document.querySelector('.modal-mask [name=title]').value='从卡库开聊'")
                click("#btn-create")
                wait("document.querySelector('#chat-title')?.textContent==='从卡库开聊'")
                in_reach("#composer-input")
                assert js("document.querySelector('.session-item').classList.contains('active')")
                resize(1280, 900)
                click("[data-act=settings]")
                wait("!!document.querySelector('#btn-save-settings')")
                assert js("document.querySelector('select[name=character_card_id]').value") == str(card["id"])
                click(".modal-foot [data-close]")
                in_reach("#btn-pure-chat")
                click("#btn-pure-chat")
                wait("!!document.querySelector('#btn-create-pure')")
                js("document.querySelector('.modal-mask [name=title]').value='纯聊天验证'")
                click("#btn-create-pure")
                wait("document.querySelector('#chat-title')?.textContent==='纯聊天验证'")
                click("[data-act=settings]")
                wait("!!document.querySelector('#btn-save-settings')")
                assert not js("document.querySelector('select[name=character_card_id]')!==null")
                click("#btn-save-settings")
                wait("!document.querySelector('#btn-save-settings')")
                in_reach("#composer-input")
                assert js("document.querySelector('#chat-sub').innerText.includes('纯聊天')")

                click('#nav [data-route="books"]')
                wait("!!document.querySelector('#f-q')")
                type_filter("#f-q", "雨夜")
                wait("document.querySelector('#library-results')?.innerText.includes('没有匹配')")
                assert js("document.activeElement.id === 'f-q'")

                c.send("Page.reload")
                wait("!!document.querySelector('.session-item')")
                assert js("document.documentElement.dataset.paper === 'night'")
                assert js("document.documentElement.dataset.storyFont === 'serif'")
                # 本机夜读切换到账号主题，刷新后仍要生效。字号插件随之保留。
                click('#nav [data-route="plugins"]')
                wait("!!document.querySelector('#view [data-use-theme]')")
                nebula = js("document.querySelector('#view [data-use-theme]').dataset.useTheme")
                for key in ("big_text", "dark_theme"):
                    response = http.post(f"/api/v1/plugins/catalog/{key}", headers=u["headers"])
                    assert response.status_code == 201, response.text
                dark = response.json()["data"]["id"]
                click("#btn-reading")
                selector = f'.modal [data-use-theme="{dark}"]'
                wait("!!document.querySelector(" + json.dumps(selector) + ")")
                click(selector)
                bg = "getComputedStyle(document.documentElement).getPropertyValue('--bg').trim()"
                wait(bg + " === '#12161c'")
                assert js("document.documentElement.dataset.paper === 'plugin'")
                assert js("getComputedStyle(document.querySelector('.read-preview')).fontSize") == "18px"
                click(".modal-foot [data-close]")
                c.send("Page.reload")
                wait(bg + " === '#12161c'")
                wait("getComputedStyle(document.querySelector('.topbar')).backgroundColor === 'rgb(26, 32, 41)'")
                wait("!!document.querySelector('[data-act=resume]')")
                click("[data-act=resume]")
                wait("!!document.querySelector('#composer-input')")
                click("#btn-home")
                wait("!!document.querySelector('[data-act=resume]')")
                click('#nav [data-route="plugins"]')
                selector = f'#view [data-use-theme="{nebula}"]'
                wait("!!document.querySelector(" + json.dumps(selector) + ")")
                click(selector)
                wait(bg + " === '#0b0f19'")
                wait("getComputedStyle(document.body).backgroundImage.includes('radial-gradient')")
                wait("!!document.querySelector('#view [data-use-theme][aria-pressed=true]')")
                click("#btn-logout")
                wait("!!document.querySelector('#form-login')")
                assert not js("!!document.querySelector('#hne-plugin-theme')")
                c.send("Browser.close")
    finally:
        if browser:
            try:
                browser.wait(timeout=4)
            except subprocess.TimeoutExpired:
                browser.terminate()
                browser.wait(timeout=5)
        server.should_exit = True
        thread.join(timeout=8)
        sock.close()
        if username:
            _cleanup_user(username)
