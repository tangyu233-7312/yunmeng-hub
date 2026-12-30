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
    CARDS,
    engine,
    _cleanup_user,
)
from app.main import create_app
from app.db.mysql import session_scope
from app.db.models import CharacterCard, Message, NarrativeSession, PromptPreset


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
                assert not js("performance.getEntriesByType('resource').some(e=>/views\\/(cards|chat|books|presets|providers|storage)\\.js/.test(e.name))")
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
                # 快找只存资源编号。固定、跳转和旧的会话搜索可以共存。
                assert not js("performance.getEntriesByType('resource').some(e=>e.name.includes('/js/game.js?'))")
                click("#btn-find")
                wait("document.activeElement.matches('.lookup-input input')")
                js("let q=document.querySelector('.lookup-input input');q.value='故事1';q.dispatchEvent(new Event('input'))")
                wait("document.querySelector('.lookup-go strong')?.textContent==='故事1'")
                click(".finder [data-pin]")
                wait("document.querySelector('.home-pins span')?.textContent==='故事1'")
                click(".finder .x-btn")
                click(".home-pins button")
                title(1)
                click("#btn-home")
                wait("!!document.querySelector('.home-pins button')")
                click("#btn-reading")
                click('.modal [name=preview][value=hide]')
                wait("getComputedStyle(document.querySelector('.si-preview')).display==='none'")
                click('.modal [name=preview][value=show]')
                click(".modal .x-btn")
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
                assert js("document.querySelector('.found-msg mark').textContent==='早期消息_00'")
                assert js("document.querySelector('.modal-mask:last-child .modal-body').innerText.includes('早期消息_02')")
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
                js("""(()=>{const search=document.querySelector('.catalog-tools input');
                    search.value='必不匹配';search.dispatchEvent(new Event('input',{bubbles:true}))})()""")
                assert js("document.querySelector('[data-view=providers]').closest('.panel').hidden")
                js("""(()=>{const search=document.querySelector('.catalog-tools input');
                    search.value='';search.dispatchEvent(new Event('input',{bubbles:true}))})()""")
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
                js("window.openLogRow=document.querySelector('#reqlog-list .rl-body:not(.hidden)')")
                click("#btn-find")
                click(".finder [data-area=cards]")
                wait("!!document.querySelector('.finder [data-pin]')")
                assert js("window.openLogRow.isConnected && !window.openLogRow.classList.contains('hidden')")
                click(".finder .x-btn")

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
                key("F", "KeyF", 70, 10)
                in_reach(".lookup-input input")
                click('.finder [data-area="providers"]')
                wait("!!document.querySelector('.lookup-row [data-pin]')")
                assert js("document.querySelector('.finder').scrollWidth <= innerWidth")
                key("Enter", "Enter", 13)
                wait("!!document.querySelector('.modal-mask [name=api_key]')")
                click(".modal .x-btn")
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

                book = http.post("/api/v1/world-books", headers=u["headers"], json={
                    "name": "北线航路志",
                    "entries": [
                        {"keys": [f"航标{i}", "潮汐" if i in (0, 12) else f"索引{i}"],
                         "content": f"航线记录第{i}卷", "extensions": {"code": i}}
                        for i in range(14)
                    ],
                }).json()["data"]
                click("#btn-find")
                click(".finder [data-area=books]")
                wait("document.querySelector('.finder .lookup-go strong')?.textContent==='北线航路志'")
                click(".finder [data-open]")
                wait("document.querySelectorAll('#entries-box .panel').length===12")
                type_filter('#entries-box textarea[data-i="0"]', "甲")
                click("#entry-next")
                assert js("document.querySelectorAll('#entries-box .panel').length") == 2
                type_filter('#entries-box textarea[data-i="12"]', "乙")
                click('[data-remove="12"]')
                click("#undo-entry")
                js("""(()=>{const f=document.querySelector('#entry-filter');f.value='repeat';
                    f.dispatchEvent(new Event('change'))})()""")
                assert js("document.querySelectorAll('#entries-box .panel').length") == 2
                type_filter("#entry-search", "乙")
                wait("document.querySelectorAll('#entries-box .panel').length===1")
                click(".modal #btn-save")
                wait("!document.querySelector('#entries-box')")
                saved = http.get(f"/api/v1/world-books/{book['id']}", headers=u["headers"]).json()["data"]
                assert len(saved["entries"]) == 14
                assert saved["entries"][12]["extensions"]["code"] == 12
                assert "甲" in saved["entries"][0]["content"] and "乙" in saved["entries"][12]["content"]
                click('#nav [data-route="books"]')
                wait("!!document.querySelector('#f-q')")
                type_filter("#f-q", "雨夜")
                wait("document.querySelector('#library-results')?.innerText.includes('没有匹配')")
                assert js("document.activeElement.id === 'f-q'")

                click("#btn-find")
                click(".finder [data-area=presets]")
                wait("!!document.querySelector('.finder [data-pin]')")
                click(".finder [data-open]")
                wait("!!document.querySelector('#btn-add-block')")
                click("#btn-back")
                wait("!!document.querySelector('.catalog-tools input')")
                click('#nav [data-route="storage"]')
                wait("!!document.querySelector('.storage-form #btn-test')")
                assert js("document.documentElement.scrollWidth <= innerWidth")
                c.send("Page.reload")
                wait("!!document.querySelector('.session-item')")
                assert js("document.documentElement.dataset.paper === 'night'")
                assert js("document.documentElement.dataset.storyFont === 'serif'")
                # 本机夜读切换到账号主题，刷新后仍要生效。字号插件随之保留。
                click('#nav [data-route="plugins"]')
                wait("!!document.querySelector('#view [data-use-theme]')")
                nebula = js("document.querySelector('#view [data-use-theme]').dataset.useTheme")
                for catalog_key in ("big_text", "dark_theme"):
                    response = http.post(f"/api/v1/plugins/catalog/{catalog_key}", headers=u["headers"])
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
                # 开局、卡内预览、操作结算与窄屏存档共用真实浏览器，不启动额外服务。
                click('#nav [data-route="cards"]')
                wait("!!document.querySelector('#btn-game-example')")
                click("#btn-new")
                wait("!!document.querySelector('#game-starter')")
                assert not js("document.querySelector('#card-open-world').checked")
                click("#card-open-world")
                click("#game-check")
                wait("document.querySelector('.draft-game')?.innerText.includes('出发地')")
                click("#card-open-world")
                click("#game-starter")
                click("#game-check")
                wait("!!document.querySelector('.draft-game select')")
                js("""(()=>{const s=document.querySelector('.draft-game select');
                        s.value='signal';s.dispatchEvent(new Event('change',{bubbles:true}))})()""")
                wait("document.querySelector('.draft-game')?.innerText.includes('成功率')")
                click(".modal-foot [data-close]")
                click('#btn-game-example')
                wait("!!document.querySelector('#btn-json-import')")
                assert js("document.querySelector('[name=card_json]').value.includes('雾谷驿站')")
                click("#btn-json-import")
                wait("!!document.querySelector('[data-start-card][aria-label*=雾谷驿站]')")
                click("#f-game")
                wait("document.querySelectorAll('[data-start-card]').length===1")
                assert js("!!document.querySelector('[data-start-card][aria-label*=雾谷驿站]')")
                click('[data-start-card][aria-label*=雾谷驿站]')
                wait("!!document.querySelector('#btn-create')")
                click("#btn-create")
                wait("!!document.querySelector('.game-stage [data-free]')")
                assert js("document.querySelector('.game-stage').matches(':modal')")
                in_reach(".game-stage #composer-input")
                click('.game-stage [data-dialogue]')
                click('.game-stage [data-choice="survey"]')
                assert js("document.querySelector('#composer-input').value==='查探古道'")
                assert not js("!!document.querySelector('[data-run]')")
                click('.game-stage [data-rules]')
                js("document.querySelector('#composer-input').focus()")
                key("Enter", "Enter", 13)
                wait("!!document.querySelector('.game-stage [data-sequence]')")
                assert js("document.querySelector('.game-stage').open")
                click('.game-stage [data-back]')
                draft("")
                js("window.firstSky=document.querySelector('.gm-horizon')")
                click('.game-stage [data-tab="市集"]')
                click('.game-stage [data-choice="buy:herb"]')
                click('.game-stage [data-queue]')
                wait("!!document.querySelector('.game-stage [data-next]')")
                js("document.querySelector('[data-next]').value='craft:potion'")
                click(".game-stage [data-append]")
                wait("document.querySelectorAll('.game-stage .gm-content article').length===2")
                click(".game-stage [data-back]")
                click('.game-stage [data-tab="地图"]')
                click('.game-stage [data-route="ridge"]')
                wait("!!document.querySelector('.gm-route-info')")
                assert js("document.querySelector('.gm-route-info').innerText.includes('白帆渡口')")
                click(".game-stage [data-back]")
                click('.game-stage [data-tab="行动"]')
                assert js("window.firstSky===document.querySelector('.gm-horizon')")
                in_reach(".game-stage [data-close]")
                click(".game-stage [data-close]")
                wait("!!document.querySelector('#messages iframe')?.contentDocument?.querySelector('[data-game]')")
                frame = "document.querySelector('#messages iframe').contentDocument"
                js(frame + ".querySelector('[data-game]').click()")
                wait("!!document.querySelector('.game-stage [data-run]')")
                assert js("document.querySelector('.game-stage').innerText.includes('成功率')")
                click(".game-stage [data-back]")
                js("""(()=>{const el=document.querySelector('[data-free]');el.value='买入草药，然后合成药膏';
                    el.dispatchEvent(new Event('input',{bubbles:true}))})()""")
                click('.game-stage [data-plan=local]')
                wait("!!document.querySelector('[data-sequence]')")
                click('[data-sequence]')
                wait("document.querySelector('.gm-prose')?.textContent === '合成 药膏'")
                assert js(frame + ".querySelector('[data-game-bind]').textContent==='56'")
                resize(360, 760)
                click('.game-stage [data-tab="地图"]')
                wait("!!document.querySelector('.gm-map')")
                assert js("document.querySelector('.game-stage').scrollWidth <= innerWidth")
                click('.game-stage [data-tab="存档"]')
                click('.game-stage [data-load=auto]')
                click('.game-stage [data-confirm]')
                wait("document.querySelector('.gm-feedback')?.textContent==='已载入游戏进度'")
                assert js(frame + ".querySelector('[data-game-bind]').textContent==='60'")
                click('.game-stage [data-tab="地图"]')
                click('.game-stage [data-choice="go:port"]')
                click('.game-stage [data-run]')
                scene = "document.querySelector('.gm-html iframe')?.contentDocument"
                wait("!!"+scene+"?.querySelector('button[data-game]')")
                js(scene+".querySelector('button[data-game]').click()")
                wait("document.querySelector('.gm-current')?.textContent==='市集'")
                click(".game-stage [data-close]")
                resize(1280, 900)
                # 跨页显示、切换原文、查找结果，均使用真实接口与无脚本沙箱。
                click("#btn-reading")
                click(".modal [name=paper][value=ink]")
                click(".modal .x-btn")
                guide = make_card(http, u, name="迟舟", greeting="旧票上写着灯塔的坐标。")
                story = make_session(http, u, guide["id"], p["id"], title="雾港来信")
                with session_scope() as db:
                    target = db.get(NarrativeSession, story["id"])
                    rule = dict(placement=[2], findRegex="/灯塔/g", replaceString="<b>白帆灯塔</b>", markdownOnly=True)
                    preset = PromptPreset(user_id=target.user_id, name="海图",
                                          config={"raw_extensions":{"regex_scripts":[rule]}})
                    db.add(preset)
                    db.flush()
                    target.prompt_preset_id = preset.id
                    for i in range(21):
                        question, reply = (
                            ("港口为何停航？", "有人看见了海雾深处的那座灯塔。") if i == 18 else
                            ("沿旧路向南，去海边看看。", "木板桥尽头，系着一只没上锁的小船。") if i == 19 else
                            ("我把船推下水，等雾散开。", "灯塔的光从雾中扫过，照见水面上一条银白的小径。") if i == 20 else
                            (f"第 {i + 1} 天，继续航行。", "船头向南，初见岛屿。")
                        )
                        db.add(Message(session_id=target.id, role="user", content=question))
                        db.add(Message(session_id=target.id, role="assistant", content=reply))
                    target.message_count += 42
                click("#btn-home")
                wait("!!document.querySelector('.story-summary h2')")
                pick(story["id"])
                wait("document.querySelector('#chat-title')?.textContent==='雾港来信'")
                wait("document.querySelectorAll('.msg-body[data-regex-view]').length===2")
                click('[data-act="earlier"]')
                wait("document.querySelectorAll('.msg-body[data-regex-view]').length===3")
                first = ".msg.assistant [data-act=regex-view]"
                click(first)
                wait("document.querySelector('.msg.assistant .msg-body').textContent==='旧票上写着灯塔的坐标。'")
                click(first)
                wait("document.querySelector('.msg.assistant .msg-body iframe')?.contentDocument?.body?.innerText.includes('白帆灯塔')")
                draft("等潮水涨起来")
                click("[data-act=find]")
                type_filter(".story-find input", "灯塔")
                click(".story-find button")
                wait("document.querySelectorAll('.find-hit').length===3")
                click(".find-hit")
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('银白')")
                click("[data-older]")
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('海雾')")
                key("ArrowRight", "ArrowRight", 39)
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('旧票')")
                key("ArrowLeft", "ArrowLeft", 37)
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('海雾')")
                assert js("document.querySelectorAll('.found-msg').length===5")
                resize(390, 844)
                in_reach("[data-newer]")
                assert js("document.querySelector('.modal-mask:last-child .modal').scrollWidth <= innerWidth")
                click("[data-newer]")
                wait("document.querySelector('.found-msg[data-current]')?.innerText.includes('银白')")
                key("Escape", "Escape", 27)
                key("Escape", "Escape", 27)
                wait("!document.querySelector('.modal-mask')")
                assert js("document.querySelector('#composer-input').value==='等潮水涨起来'")
                resize(1280, 900)
                click('[data-act="memories"]')
                wait("!!document.querySelector('#btn-ms-run')")
                click("#btn-ms-anchor-add")
                type_filter("#ms-anchors input[data-anchor]", "潮退后再出海")
                js("""(()=>{const el=document.querySelector('[name=ms-mode]');el.value='copy';
                    el.dispatchEvent(new Event('input',{bubbles:true}))})()""")
                assert js("document.querySelector('#btn-ms-run').disabled")
                assert js("!document.querySelector('#ms-unsaved').hidden")
                assert js("document.querySelector('[name=ms-provider]').disabled")
                js("""(()=>{const el=document.querySelector('[name=ms-enabled]');if(!el.checked)el.click()})()""")
                click("#btn-ms-save")
                wait("document.querySelector('#btn-ms-run')?.disabled===false")
                assert js("document.querySelector('#ms-anchors input[data-anchor]').value==='潮退后再出海'")
                assert js("document.querySelector('#ms-estimate').textContent.includes('本地整理')")
                click("#btn-ms-run")
                wait("document.querySelector('[name=ms-content]')?.value.includes('灯塔')")
                assert js("document.querySelector('#ms-anchors input[data-anchor]').value==='潮退后再出海'")
                assert js("document.querySelector('#btn-ms-restore').disabled")
                click("[name=ms-remind]")
                click("#btn-ms-save")
                wait("document.querySelector('#btn-ms-run')?.disabled===false")
                assert js("document.querySelector('#btn-ms-restore').disabled")
                click(".modal .x-btn")
                # AI 冒险沿用真实对话，选择、改写与撤销都不能产生模型请求或本地结算。
                role_card = json.loads(
                    (Path(__file__).parents[1] / "examples" / "风邮志·第十三州-AI.json").read_text("utf8")
                )
                reply = "檀七把纸摊在窗前。透过水印，你看见一枚鲸落港的旧戳。"
                changed = "我不接这单，先请檀七把藏着落款的手拿开。"
                next_line = "我想去找盖戳的那个人。"
                result = http.post(CARDS + "/import", json={"card": role_card}, headers=u["headers"])
                assert result.is_success, result.status_code
                rp = make_session(http, u, result.json()["data"]["id"], p["id"], title="新风邮路")
                assert rp["game_enabled"] and rp["game_revision"]
                assert rp["state"]["体魄上限"] == rp["state"]["体魄"] == 26
                c.send("Page.reload")
                selector = f'.session-item[data-id="{rp["id"]}"]'
                wait(f"!!document.querySelector('{selector}')")
                click(selector)
                wait("document.querySelector('.rp-scene')?.naturalWidth > 0")
                wait("document.querySelectorAll('[data-suggestion]').length === 3")
                wait("!!document.querySelector('.game-stage[open] .gm-thread #messages')")
                assert js("document.querySelector('#messages').scrollTop===0")
                assert js("document.querySelectorAll('#composer-input').length===1")
                js("window.storyDraft=document.querySelector('#composer-input')")
                click('.game-stage [data-choice=放鸢]')
                assert js("window.storyDraft.value==='信鸢捎方'")
                click('.game-stage [data-close]')
                assert js("window.storyDraft===document.querySelector('#composer-input')")
                assert js("window.storyDraft.value==='信鸢捎方'")
                assert js("document.querySelector('.rp-return').textContent.includes('回到风邮路')")
                draft("")
                click(".rp-return")
                in_reach(".game-stage #composer-input")
                click('.game-stage [data-tab=人物]')
                click('.game-stage [data-thought]')
                assert js("window.storyDraft.value.includes('聊聊')")
                click('.rp-undo')
                click('.game-stage [data-tab=行动]')
                click('.gm-conversation-head [data-act=memories]')
                wait("!!document.querySelector('.modal #story-memory select:not(:disabled)')")
                assert js("document.querySelector('#story-memory select').value==='off'")
                js("""(()=>{const box=document.querySelector('#story-memory select');box.value='smart';box.dispatchEvent(new Event('change'))})()""")
                wait("document.querySelector('#story-memory [data-explain]')?.innerText.includes('人际变化')")
                assert http.get(f"{BASE}/{rp['id']}/story-memory",headers=u["headers"]).json()["data"]["mode"]=="smart"
                js("""(()=>{const box=document.querySelector('#story-memory select');box.value='off';box.dispatchEvent(new Event('change'))})()""")
                wait("document.querySelector('#story-memory [data-explain]')?.innerText.includes('关闭时')")
                click('#story-memory .npc-config summary')
                wait("!!document.querySelector('#story-memory [data-npc-save]:not(:disabled)')")
                click('#story-memory [data-isolate]')
                js("document.querySelector('#story-memory [data-life]').value='rules'")
                click('#story-memory [data-npc-save]')
                wait("document.querySelector('#story-memory [data-npc-status]')?.innerText.includes('独立视角 · 本地活动')")
                click('#story-memory [data-isolate]')
                js("document.querySelector('#story-memory [data-life]').value='off'")
                click('#story-memory [data-npc-save]')
                wait("document.querySelector('#story-memory [data-npc-status]')?.innerText.includes('共用视角 · 活动关闭')")
                click('.modal .x-btn')
                wait("!document.querySelector('dialog.modal-mask')")
                click('.gm-conversation-head [data-act=settings]')
                wait("!!document.querySelector('dialog.modal-mask[open] .modal')")
                click('.modal .x-btn')
                wait("!document.querySelector('dialog.modal-mask')")
                before = len(FakeAdapter.script.get("requests", []))
                in_reach("#composer-input")
                click('[data-suggestion="0"]')
                assert js("document.activeElement.id==='composer-input'")
                assert js("document.querySelector('#composer-input').value") == rp["state"]["行动建议"][0]
                click('[data-suggestion="1"]')
                assert js("document.querySelector('#composer-input').value") == rp["state"]["行动建议"][1]
                click(".rp-undo")
                assert not js("document.querySelector('#composer-input').value")
                draft("我还有一句话。")
                click('[data-suggestion="2"]')
                assert js("document.querySelector('#composer-input').value.startsWith('我还有一句话。')")
                click(".rp-undo")
                assert js("document.querySelector('#composer-input').value") == "我还有一句话。"
                click('.game-stage [data-close]')
                click('[data-panel="地图"]')
                wait("!!document.querySelector('.rp-atlas button')")
                click(".rp-atlas button")
                assert js("document.querySelector('#composer-input').value.includes('鸣沙城')")
                click(".rp-return")
                resize(375, 812)
                in_reach(".game-stage [data-tab=地图]")
                click(".game-stage [data-tab=地图]")
                wait("!!document.querySelector('.game-stage [data-route]')")
                click(".game-stage [data-route]")
                assert js("window.storyDraft.value.startsWith('我还有一句话。')")
                assert js("window.storyDraft.value.includes('我前往')")
                assert not js("document.querySelector('[data-rules]')?.getClientRects().length")
                in_reach(".game-stage #messages")
                assert js("document.querySelector('.game-stage').scrollWidth <= innerWidth")
                in_reach("#composer-input")
                in_reach("#btn-send")
                assert js("document.querySelector('#chat-main').scrollWidth <= innerWidth")
                draft(changed)
                assert len(FakeAdapter.script.get("requests", [])) == before
                assert http.get(f"{BASE}/{rp['id']}", headers=u["headers"]).json()["data"]["message_count"] == 1
                FakeAdapter.script["stream"] = [
                    reply, '<state>{"地点":"鲸落港","行动建议":["' + next_line + '"]}</state>'
                ]
                click("#btn-send")
                # 模型误报了目的地，玩家没有出行，地点必须保持在实际位置。
                wait("document.querySelector('.rp-list')?.textContent.includes('盖戳')")
                wait("document.querySelector('.rp-location b')?.textContent==='鸣沙城'")
                assert len(FakeAdapter.script["requests"]) == before + 1
                request = FakeAdapter.script["requests"][-1]
                assert changed in [m.content for m in request.messages if m.role == "user"]
                assert any("风邮志" in m.content for m in request.messages if m.role == "system")
                assert js("document.querySelector('.game-stage[open] #messages').innerText").count(reply) == 1
                assert js("document.querySelector('.gm-place h3').textContent==='鸣沙城'")
                assert http.get(f"{BASE}/{rp['id']}/game", headers=u["headers"]).json()["data"]["state"]["turn"] == 0
                click('.game-stage [data-close]')
                in_reach("#composer-input")
                assert js("document.querySelector('#messages').innerText").count(reply) == 1
                click(".rp-return")
                in_reach(".game-stage #btn-send")
                assert js("document.querySelectorAll('#messages').length===1")
                assert js("document.querySelectorAll('[data-suggestion]').length") == 1
                click('[data-suggestion="0"]')
                assert js("document.querySelector('#composer-input').value") == next_line
                FakeAdapter.script["stream"] = ["这次只回了一句，没有给出新选项。"]
                click("#btn-send")
                wait("document.querySelector('#messages').innerText.includes('没有给出新选项')")
                wait("!!document.querySelector('.rp-choices:not([hidden]) [data-available]') && !document.querySelector('[data-suggestion]')")
                in_reach("#composer-input")
                draft("我想读完这封信。")
                FakeAdapter.script["stream"] = [
                    '<div><button data-draft="我抬头看向檀七。" onclick="alert(1)">抬头</button></div>'
                ]
                click("#btn-send")
                button = "document.querySelector('#messages iframe')?.contentDocument?.querySelector('button[data-draft]')"
                wait("!!" + button + " && !document.querySelector('.msg.pending')")
                assert not js(button + ".hasAttribute('onclick')")
                requests = len(FakeAdapter.script["requests"])
                js(button + ".click()")
                assert js("document.querySelector('#composer-input').value") == "我抬头看向檀七。"
                assert len(FakeAdapter.script["requests"]) == requests
                draft("")
                click('.game-stage [data-tab=市集]')
                click('.game-stage [data-choice="buy:油纸"]')
                assert js("document.querySelector('#composer-input').value") == "买入 桐油纸"
                assert len(FakeAdapter.script["requests"]) == requests
                FakeAdapter.script["stream"] = [
                    '商人收下四铢，告诉你前往海市的小路。<state>{"风铢":9999,'
                    '"world":[{"kind":"place","name":"天外海市"},{"kind":"npc","name":"顾掌柜","at":"天外海市"}]}</state>'
                ]
                click("#btn-send")
                wait("document.querySelector('.game-stage .story-result')?.innerText.includes('风铢 -4')")
                wait("document.querySelector('.gm-hud').innerText.includes('32')")
                wait("document.querySelector('.story-found')?.innerText.includes('天外海市')")
                click(".game-stage [data-tab=探索]")
                wait("document.querySelectorAll('.ow-entry').length===2")
                click("[data-explore]")
                assert js("document.querySelector('#composer-input').value.includes('探索')")
                click(".rp-undo")
                click(".ow-entry[data-kind=place] button")
                assert js("document.querySelector('#composer-input').value==='我前往天外海市。'")
                click(".rp-undo")
                assert len(FakeAdapter.script["requests"]) == requests + 1
                click('.game-stage [data-tab=行囊]')
                wait("document.querySelector('.gm-content').innerText.includes('桐油纸 × 3')")
                click('.game-stage [data-tab=地图]')
                assert js("document.querySelector('.gm-map').innerText.includes('天外海市')")
                click('.game-stage [data-route=鲸港]')
                assert js("document.querySelector('#composer-input').value") == "我前往鲸落港。"
                FakeAdapter.script["stream"] = ['船到了。<state>{"地点":"鸣沙城"}</state>']
                click("#btn-send")
                wait("document.querySelector('.gm-place h3')?.textContent==='鲸落港'")
                wait("document.querySelector('.rp-location b')?.textContent==='鲸落港'")
                click('.game-stage [data-tab=地图]')
                wait("!!document.querySelector('.gm-here[data-marker=鲸港]')")
                click('.game-stage [data-tab=行动]')
                draft("我攻击铁蟹")
                FakeAdapter.script["stream"] = ['铁钳砸在木板上。']
                click("#btn-send")
                wait("document.querySelector('.game-stage .story-die')?.textContent.includes('D20')")
                wait("!!document.querySelector('.game-stage [data-available]')")
                click(".game-stage [data-available]")
                assert js("document.querySelector('#composer-input').value.length>0")
                assert js("document.querySelectorAll('.story-result').length") == 3
                assert len(FakeAdapter.script['requests']) == requests + 3
                click(".rp-undo")
                # 读档可以撤回战斗，探索条目留在当前存档中。
                click('.game-stage [data-tab="存档"]')
                click('.game-stage [data-load=auto]')
                # 同一帧点击，覆盖请求在途时切面板的竞态。等对话和存档一起更新后再验收。
                js("""(()=>{window.beforeLoad=document.querySelector('.game-stage');
                    window.beforeLoad.querySelector('[data-confirm]').click();
                    window.beforeLoad.querySelector('[data-tab=探索]').click()})()""")
                wait("!window.beforeLoad.isConnected && !!document.querySelector('.game-stage[open] .gm-thread #messages')")
                world = http.get(f"{BASE}/{rp['id']}/game",params={"resources":False},headers=u["headers"]).json()["data"]
                assert not world["state"]["fight"] and len(world["state"]["discoveries"])==2
                wait("document.querySelectorAll('.ow-entry').length===2")
                assert js("!!document.querySelector('.game-stage #composer-input')")
                assert len(FakeAdapter.script['requests']) == requests + 3
                # 长局翻页、全文检索、从当前地图之外选择旧地点。
                from tests.test_open_world import seed_archive

                seed_archive(rp["id"],[[{"kind":"lore","name":f"灯塔记录{i}_{j}"} for j in range(8)] for i in range(5)])
                c.send("Page.reload")
                wait(f"!!document.querySelector('{selector}')")
                click(selector)
                wait("!!document.querySelector('.game-stage[open] .gm-thread #messages')")
                click(".game-stage [data-tab=探索]")
                wait("!!document.querySelector('.ow-pages button[data-page=next]:not(:disabled)')")
                click(".ow-pages button[data-page=next]")
                wait("document.querySelectorAll('.ow-entry').length===10")
                assert js("document.querySelector('.ow-archive').innerText.includes('天外海市')")
                click(".ow-pages button[data-page=prev]")
                wait("document.querySelectorAll('.ow-entry').length===32")
                js("""(()=>{const input=document.querySelector('[data-lookup]');
                    input.value='天外';input.dispatchEvent(new Event('input',{bubbles:true}));
                    const sel=document.querySelector('[data-ow-type]');sel.value='place';
                    sel.dispatchEvent(new Event('change',{bubbles:true}))})()""")
                wait("document.querySelectorAll('.ow-entry').length===1 && !!document.querySelector('.ow-entry[data-kind=place] button')")
                click('.ow-entry[data-kind=place] button')
                assert js("document.querySelector('#composer-input').value==='我前往天外海市。'")
                assert len(FakeAdapter.script['requests']) == requests + 3
                # 从旧的完整回复提取，查看原话，检索并单独忘记。
                FakeAdapter.script["content"] = json.dumps({"facts":[{"who":"檀七","kind":"线索",
                    "text":"檀七认出鲸落港旧戳","quote":"你看见一枚鲸落港的旧戳","status":"有效"}]}, ensure_ascii=False)
                js("window.storyBefore=document.querySelector('.game-stage')")
                click('.game-stage [data-act=remember-story]')
                click('.modal-mask [data-ok]')
                wait("!window.storyBefore.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]')")
                click('.gm-conversation-head [data-act=memories]')
                wait("document.querySelector('.sf-note p')?.innerText.includes('鲸落港旧戳')")
                js("document.querySelector('#story-memory input[type=search]').value='檀七'")
                click('#story-memory [data-search]')
                wait("!!document.querySelector('.sf-note summary')")
                click('.sf-note summary')
                assert js("document.querySelector('.sf-note blockquote').innerText.includes('你看见一枚鲸落港的旧戳')")
                resize(390,844)
                assert js("document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1")
                click('#story-memory [data-forget]')
                click('.modal-mask [data-ok]')
                wait("document.querySelector('#story-memory [data-records]')?.innerText.includes('没有匹配')")
                click('.modal .x-btn')
                assert len(FakeAdapter.script['requests'])==requests+4
                # 直接在对话里讲一个秘密，选择对象拟写转告，不替玩家发送。
                resize(1280, 900)
                assert http.put(
                    f"{BASE}/{rp['id']}/npc",
                    headers=u["headers"],
                    json={"isolate": True, "life": "rules", "interval": 1},
                ).is_success
                draft("我只告诉檀七一个秘密：暗号是沉钟三响。")
                FakeAdapter.script["stream"] = ["檀七听完，把护目镜拉了下来。"]
                js("window.storyBefore=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.storyBefore.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('檀七听完') && !document.querySelector('.msg.pending')"
                )
                click(".gm-conversation-head [data-act=memories]")
                wait("!!document.querySelector('.npc-share:not([hidden]) select')")
                click(".npc-config summary")
                wait("document.querySelectorAll('[data-npc-log] article').length>0")
                resize(390, 844)
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                js("document.querySelector('.npc-share select').value='白蓑'")
                click(".npc-share button")
                wait(
                    "document.querySelector('#composer-input')?.value.includes('转告给白蓑')"
                )
                assert js(
                    "!document.querySelector('#composer-input').value.includes('沉钟三响')"
                )
                assert len(FakeAdapter.script["requests"]) == requests + 5
                # 自主行动在幕后留下两种视角，接收者看不到发信者的意图。
                social = {
                    "isolate": True,
                    "life": "ai",
                    "interval": 1,
                    "autonomy": True,
                    "links": [{"actor": "檀七", "other": "白蓑", "trust": 55}],
                }
                assert http.put(
                    f"{BASE}/{rp['id']}/npc", headers=u["headers"], json=social
                ).is_success
                FakeAdapter.script["content"] = json.dumps(
                    {
                        "other": "白蓑",
                        "action": "误导",
                        "reason": "保住邮路",
                        "message": "沿着西街走",
                    },
                    ensure_ascii=False,
                )
                FakeAdapter.script["stream"] = ["你独自在巷子里听见风铃。"]
                draft("我独自走进小巷。")
                js("window.storyBefore=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.storyBefore.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('听见风铃') && !document.querySelector('.msg.pending')"
                )
                click(".gm-conversation-head [data-act=memories]")
                wait("!!document.querySelector('.nn-ledger summary')")
                click(".npc-config summary")
                assert js(
                    "document.querySelector('[data-network] [data-autonomy]').checked"
                )
                click(".nn-ledger summary")
                wait(
                    "document.querySelector('.nn-ledger')?.innerText.includes('保住邮路')"
                )
                assert js("document.querySelectorAll('.nn-edge').length>=2")
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                js(
                    "(()=>{const el=document.querySelector('.nn-ledger select');el.value='白蓑';el.dispatchEvent(new Event('change'))})()"
                )
                wait(
                    "document.querySelector('.nn-diary')?.innerText.includes('白蓑 对 檀七')"
                )
                assert not js(
                    "document.querySelector('.nn-ledger').innerText.includes('保住邮路')"
                )
                # 从游戏内开启时间调度。快捷操作须保留玩家的最终发送权。
                click("#story-memory [data-clock]")
                assert js("document.querySelector('#story-memory [data-contact]').checked")
                # 保留原有全员并行验收，再单独切回按需模式验证。
                click("#story-memory [data-contact]")
                js("document.querySelector('#story-memory [data-life]').value='rules'")
                click("#story-memory [data-npc-save]")
                wait("document.querySelectorAll('.nn-plans progress').length>=2")
                assert js(
                    "document.querySelector('#story-memory [data-rounds]').hidden"
                )
                count_before = len(FakeAdapter.script["requests"])
                click("#story-memory [data-rest]")
                wait(
                    "document.querySelector('#composer-input')?.value==='我睡了一觉。'"
                )
                assert len(FakeAdapter.script["requests"]) == count_before
                FakeAdapter.script["stream"] = ["醒来时，屋外已有渔船回港。"]
                js("window.storyBefore=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.storyBefore.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('渔船回港')"
                )
                click(".gm-conversation-head [data-act=memories]")
                wait(
                    "document.querySelector('.nn-elapsed')?.textContent.includes('8小时')"
                )
                click("#story-memory .npc-config summary")
                assert js("document.querySelector('.nn-plans progress').value>0")
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                assert len(FakeAdapter.script["requests"]) == count_before + 1
                # 开启自主规划，现实浏览器里检查决策动机折叠以及多年的结果。
                click("#story-memory [data-adaptive]")
                assert js(
                    "document.querySelector('#story-memory [data-long-reviews]').value==='1'"
                )
                js("document.querySelector('#story-memory [data-life]').value='ai'")
                click("#story-memory [data-npc-save]")
                wait("!!document.querySelector('#story-memory .nn-goal')")
                click(".modal .x-btn")
                FakeAdapter.script["content"] = json.dumps(
                    {
                        "action": "制定",
                        "why": "用旧船救助迷航者",
                        "plan": {
                            "goal": "创办巡海队",
                            "hours": 36,
                            "stages": ["招募领航员", "组建岸防船队"],
                        },
                    },
                    ensure_ascii=False,
                )
                FakeAdapter.script["stream"] = ["出关那天，岸边已经换了新的旗帜。"]
                draft("我闭关三年。")
                js("window.storyBefore=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.storyBefore.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('新的旗帜')"
                )
                click(".gm-conversation-head [data-act=memories]")
                wait("!!document.querySelector('#story-memory .nn-reviews')")
                click("#story-memory .npc-config summary")
                assert js(
                    "document.querySelector('.nn-plans').innerText.includes('创办巡海队')"
                )
                assert not js("document.querySelector('.nn-reviews').open")
                assert not js(
                    "document.querySelector('[data-npc-log]').innerText.includes('用旧船救助迷航者')"
                )
                click("#story-memory .nn-reviews summary")
                assert js(
                    "document.querySelector('.nn-reviews').innerText.includes('用旧船救助迷航者')"
                )
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                assert len(FakeAdapter.script["requests"]) == count_before + 3
                click("#story-memory [data-contact]")
                click("#story-memory [data-npc-save]")
                wait(
                    "document.querySelector('.nn-time')?.innerText.includes('随剧情出场')"
                )
                assert js("document.querySelectorAll('.nn-seen').length>=2")
                click("#story-memory [data-rest]")
                wait(
                    "document.querySelector('#composer-input')?.value==='我睡了一觉。'"
                )
                FakeAdapter.script["stream"] = ["清晨下起了细雨。"]
                js("window.oldStage=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.oldStage.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('清晨下起了细雨')"
                )
                assert len(FakeAdapter.script["requests"]) == count_before + 4
                draft("我问檀七，最近还好吗？")
                place_name = js("document.querySelector('.gm-place h3').textContent")
                FakeAdapter.script["stream"] = ["檀七刚修完风帆。"]
                FakeAdapter.script["content"] = json.dumps(
                    {
                        "action": "坚持",
                        "why": "按自己的节奏来",
                        "life": "檀七修完了昨夜破损的风帆。",
                        "shared": [
                            {
                                "with": ["白蓑"],
                                "hours_ago": 2,
                                "event": "在海堤共同救治了受伤的信鸢",
                            },
                            {
                                "with": ["白蓑"],
                                "hours_ago": 3,
                                "event": f"在{place_name}合力点亮了灯塔",
                            }
                        ],
                    },
                    ensure_ascii=False,
                )
                js("window.oldStage=document.querySelector('.game-stage')")
                click("#btn-send")
                wait(
                    "!window.oldStage.isConnected && !!document.querySelector('.gm-conversation-head [data-act=memories]') && document.querySelector('#messages')?.innerText.includes('檀七刚修完风帆')"
                )
                click(".gm-conversation-head [data-act=memories]")
                wait(
                    "document.querySelector('.nn-elapsed')?.textContent.includes('檀七')"
                )
                click("#story-memory .npc-config summary")
                assert js(
                    "Array.from(document.querySelectorAll('.nn-seen')).filter(e=>e.innerText.includes('上次出场')).length===1"
                )
                assert js(
                    "document.querySelector('.nn-elapsed').innerText.includes('8小时')"
                )
                assert js(
                    "document.querySelector('[data-npc-log]').innerText.includes('昨夜破损的风帆')"
                )
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                # 两个观察者共用同一天的亲历事实。查看其他视角不触发出场。
                click("#story-memory .nn-ledger summary")
                for person in ("檀七", "白蓑"):
                    js(
                        f"(()=>{{const el=document.querySelector('.nn-ledger select');el.value='{person}';el.dispatchEvent(new Event('change'))}})()"
                    )
                    wait(
                        "document.querySelector('.nn-shared')?.innerText.includes('共同救治了受伤的信鸢')"
                    )
                    assert js(
                        "document.querySelector('.nn-shared small + strong').innerText.includes('白蓑')"
                    )
                    assert not js(
                        "document.querySelector('.nn-shared').innerText.includes('按自己的节奏来')"
                    )
                assert js(
                    "Array.from(document.querySelectorAll('.nn-seen')).filter(e=>e.innerText.includes('上次出场')).length===1"
                )
                assert js(
                    "document.querySelector('#story-memory').scrollWidth<=document.querySelector('#story-memory').clientWidth+1"
                )
                click("#story-memory .nn-history summary")
                assert js("document.querySelector('.nn-history').innerText.includes('灯塔')")
                assert js("document.querySelector('.nn-history').innerText.includes('点亮')")
                assert len(FakeAdapter.script["requests"]) == count_before + 6
                click(".modal .x-btn")
                click(".game-stage [data-tab=地图]")
                wait("document.querySelector('.gm-local')?.innerText.includes('灯塔')")
                assert js("document.querySelector('.gm-local').innerText.includes('点亮')")
                assert js("document.querySelector('.gm-local').scrollWidth<=document.querySelector('.gm-local').clientWidth+1")
                click(".game-stage [data-close]")
                resize(1280, 900)
                # 普通卡可以直接编辑独立人物和反向关系，再次进入时数据完整。
                click('#nav [data-route="cards"]')
                wait("!!document.querySelector('#btn-new')")
                if js("document.querySelector('#f-game').checked"):
                    click("#f-game")
                click("#btn-new")
                wait("!!document.querySelector('#card-network [data-autonomy]')")
                js("document.querySelector('.modal [name=name]').value='港湾群像'")
                click("#card-network [data-adaptive]")
                assert js(
                    "document.querySelector('#card-network [data-clock]').checked && document.querySelector('#card-network [data-autonomy]').checked"
                )
                click("#card-network .nn-sheet > summary")

                def network_row(kind, **fields):
                    click(f"#card-network [data-add={kind}]")
                    for key, value in fields.items():
                        sel = f"#card-network [data-row={kind}]:last-child [data-field={key}]"
                        js(
                            f"(()=>{{const el=document.querySelector('{sel}');el.value='{value}';el.dispatchEvent(new Event('input',{{bubbles:true}}))}})()"
                        )

                network_row("profile", name="沈禾", goal="救妹妹", honesty=39)
                network_row("profile", name="陆砚", role="巡港员")
                network_row("link", actor="沈禾", other="陆砚", label="旧友", trust=-44)
                js(
                    "document.querySelector('#card-network [data-stages]').value='修复灯具\\n公开时间表'"
                )
                js(
                    "document.querySelector('#card-network [data-policy]').value='finish'"
                )
                click("#card-network [data-reverse]")
                assert js(
                    "document.querySelector('#card-network [data-row=link]:last-child [data-field=actor]').value==='陆砚'"
                )
                click(".modal #btn-save")
                wait("!!document.querySelector('.shelf-name[title=港湾群像]')")
                click(".shelf-item:has([title=港湾群像]) [data-act=edit]")
                wait("document.querySelector('#card-network [data-autonomy]')?.checked")
                assert js(
                    "document.querySelector('#card-network [data-field=goal]').value==='救妹妹'"
                )
                assert js(
                    "Array.from(document.querySelectorAll('#card-network [data-field=trust]'),el=>el.value).join(',')==='-44,0'"
                )
                assert not js("document.querySelector('#card-open-world').checked")
                click("#card-network .nn-sheet > summary")
                c.send(
                    "Browser.setDownloadBehavior",
                    behavior="allow",
                    downloadPath=str(tmp_path),
                )
                click("#card-network [data-export-network]")
                downloaded = tmp_path / "人物设定.json"
                for _ in range(60):
                    if downloaded.exists():
                        break
                    time.sleep(0.1)
                exported = json.loads(downloaded.read_bytes())
                assert set(exported) == {"autonomy", "profiles", "links"}
                assert exported["profiles"][0]["honesty"] == 39
                assert exported["profiles"][0]["goal_policy"] == "finish"
                assert js("document.querySelector('#card-network [data-contact]').checked")
                assert js(
                    "document.querySelector('#card-network [data-adaptive]').checked"
                )
                assert js(
                    "document.querySelector('#card-network [data-clock]').checked"
                )
                assert exported["profiles"][0]["project"]["stages"] == [
                    "修复灯具",
                    "公开时间表",
                ]
                assert [e["trust"] for e in exported["links"]] == [-44, 0]
                js(
                    "document.querySelector('#card-network [data-field=goal]').value='保留编辑内容'"
                )
                dom = c.send("DOM.getDocument")["root"]["nodeId"]
                field = c.send(
                    "DOM.querySelector",
                    nodeId=dom,
                    selector="#card-network [data-file]",
                )["nodeId"]
                for button, expected in (("cancel", "保留编辑内容"), ("ok", "救妹妹")):
                    c.send(
                        "DOM.setFileInputFiles", nodeId=field, files=[str(downloaded)]
                    )
                    wait("!!document.querySelector('.modal-mask [data-ok]')")
                    click(f".modal-mask [data-{button}]")
                    wait(
                        f"document.querySelector('#card-network [data-field=goal]').value==='{expected}'"
                    )
                click(".modal-foot [data-close]")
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
