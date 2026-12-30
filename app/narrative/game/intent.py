"""把玩家已经发送的行动映射到规则 ID。模型只能在本轮允许的菜单里选。"""

import json
import re

from app.core.exceptions import BadRequestError, LLMProviderError
from app.llm.schema import ChatMessage, ChatRequest
from . import core, planner

# 对话、询价、条件句以及否定不能仅凭提到地名或物品就结算。
_PASSIVE = re.compile(
    r"[?？]|(?:不去|不买|不卖|不想|不打|不走|不准备|不打算|不要|不用|不必|不急|不再|不攻击|"
    r"别|暂缓|先不|暂不|不能|不许|不会|并非|没打算|没有|取消|放弃|等会再|要不要|帮我问|假装|万一|如果|假如|假设|要是|能否|能不能|可否|"
    r"怎么|如何|多少钱|价格|报价|询价|打听|问问|问路|考虑|听说|想象|计划|看看再|先看看|路线|"
    r"是否|据说|准备好再|再决定|想一想|你去|让他|让她|他说|她说|告诉|听见|建议|再说)"
)
_PREFIX = re.compile(
    r"^(?:我(?:们)?|现在|马上|立刻|直接|决定|就|先|要|想|打算|请|帮我|给我|让我|准备|动身|出发)+"
)
_MOVE = re.compile(
    r"(?:前往|出发去|赶往|前去|赶去|赶到|走到|回到|动身去|去往|去|回|奔向|前进到|抵达|到|向着|直奔|飞往|前进至|奔赴|走向)"
)
_TRADE = re.compile(
    r"(买入|购买|买下|买|购入|来|卖出|出售|卖掉|卖)([零一二三四五六七八九十百两\d]*)(?:份|个|把|张|碗|壶|杯|包|件|颗|粒|片|束|卷|罐|根|捆|瓶|块|枚|组|斤|本|支|只|条|套|盒|袋)?(?:的)?(.+)"
)
_ATTACK = re.compile(
    r"攻击|出击|迎战|砍|挥刀|斩|刺向|突刺|打击|进攻|动手|扑向|出招|打倒|击杀|挑战|打狼|一剑|一刀"
)
_DIRECT = re.compile(
    r"合成|制作|打造|修理|修复|分拣|招募|雇用|雇佣|开设|装备|卸下|使用|饮用|交付|接受|接下|递交|寄出|放飞|送出|探索|前往|启程|启航|起身|换取|赶路|赶往|采购|购置|买|卖|沿着|沿路|出发|转身|赶紧|奔向|拔出|抽出|抬手|挥|绕到|迎上"
)
_UNITS = {"一": 1, "两": 2, "二": 2, "三": 3, "四": 4, "五": 5}


def compact(text):
    return re.sub(r"[\s·]", "", text).strip("，,。！!；;~～")


def passive(text):
    return bool(_PASSIVE.search(text) or re.search(r'[「」“”"『』]', text))


def visible(r, s):
    return {
        k: info
        for k, _, info in core.options(r, s)
        if not info["hidden"] and k != r.improvise
    }


def _route(r, s, key, text):
    if key == s["location"]:
        raise BadRequestError("已经在目的地，无须再次赶路")
    preference = "cheap" if re.search("省钱|便宜|省路费", text) else "fast"
    route = planner.plan_route(r, s, key, preference)
    return [step["id"] for step in route["steps"]]


def _trade(r, text):
    match = _TRADE.fullmatch(text)
    if not match:
        return None
    verb, number, name = match.groups()
    for key, item in r.items.items():
        if name.rstrip("吧了呀啊") != compact(item.name):
            continue
        count = (
            _UNITS.get(
                number, int(number) if number.isdecimal() and len(number) < 4 else 0
            )
            if number
            else 1
        )
        if not 1 <= count <= 5:
            raise BadRequestError("每次交易限一至五件，请确认数量")
        prefix = "sell:" if "卖" in verb or verb == "出售" else "buy:"
        return [prefix + key] * count
    return None


def resolve(r, s, raw):
    """只对确定的口令直接执行。None 表示需要结合当前菜单再理解，空列表表示仅对话。"""
    text = compact(raw)
    if not text or len(text) > 500:
        return []
    options = visible(r, s)
    # 按钮标签可能包含「问路」等对话词或逗号，先按完整标签识别。
    for key, info in options.items():
        if text == compact(info["label"]):
            return [key]
    if passive(text):
        return []
    if r.open_world:
        for key, person in r.people.items():
            if text == "我想找" + compact(person.name) + "聊聊" and "talk:" + key in options:
                return ["talk:" + key]
    short = _PREFIX.sub("", text)
    trade = _trade(r, short)
    if trade:
        return trade
    if s["fight"]:
        target = s["fight"]["enemy"]
        if _ATTACK.match(short) and (
            target in short or r.enemies[target].name in short
        ):
            return ["fight:attack"]
        if re.fullmatch("防御|防守|招架|格挡|举盾|抵挡", short):
            return ["fight:block"]
        if re.fullmatch("撤退|逃跑|逃走|脱离战斗|逃离", short):
            return ["fight:escape"]
        if re.fullmatch(
            r"(?:普通|直接|发起)?(?:攻击|进攻|普攻|出击|砍它|砍一刀|攻击敌人)", short
        ):
            return ["fight:attack"]
    motion = _MOVE.match(short)
    if motion:
        target = short[motion.end() :].replace("，", "").replace(",", "")
        for key, place in sorted(r.places.items(), key=lambda kv: -len(kv[1].name)):
            name = compact(place.name)
            if target.startswith(name) and re.fullmatch(
                r"(?:吧|了|看看|走走|去|出发|出发吧|那边|附近|一趟|看看情况|转转|逛逛|赶路|探探路|看看沿途情况|找人|调查|探索|方向|前进|进发){0,3}",
                target[len(name) :],
            ):
                return _route(r, s, key, text)
    for key, info in options.items():
        if any(short == compact(word) for word in [info["label"], *info["aliases"]]):
            return [key]
    if not s["fight"] and _ATTACK.search(text):
        for key in options:
            action = r.actions.get(key)
            enemy = action.success.encounter if action else None
            if enemy and (enemy in text or r.enemies[enemy].name in text):
                return [key, "fight:attack"]
    return None


def _candidates(r, s, text):
    if passive(text) or not (
        _DIRECT.search(text)
        or _ATTACK.search(text)
        or (s["fight"] and re.search("防|挡|退|躲|逃|击|闪", text))
    ):
        return {}
    menu = {}
    for key, info in visible(r, s).items():
        if info["disabled"]:
            continue
        kind, _, ref = key.partition(":")
        # 物品与开销必须有明确对象；不让模型通过自由文本丢弃物品或处置资产。
        if kind in ("drop", "sell", "leave", "own", "build", "improve", "off"):
            continue
        if kind in ("buy", "equip", "use", "repair") and (
            r.items[ref].name not in text
            or (kind == "buy" and not re.search("买|购|来一", text))
        ):
            continue
        if kind == "go" and r.places[ref].name not in text:
            continue
        if info["cost"] and not any(
            x in text
            for x in ("买", "购", "开", "招", "雇", "修", "去", "前往", "赶往", "启程")
        ):
            continue
        if kind == "fight" and ref == "escape" and not re.search("退|逃|离开", text):
            continue
        menu[key] = info["label"]
        if len(menu) >= 80:
            break
    return menu


def choose(adapter, r, s, text):
    """不支持原生工具协议的本地模型也能通过受限的动作调用选择一步。"""
    menu = _candidates(r, s, text)
    if not menu:
        return [], 0
    prompt = [
        ChatMessage.system(
            '你是角色扮演游戏的行动选择器。只输出 JSON {"action":"菜单ID"}。'
            "限选一项明确要执行且效果匹配的行动。闲聊、询问、假设、拒绝、多个意图、"
            '目标不匹配或没有合适行动时输出 {"action":null}。不要补充行动，不要给出数值。'
        ),
        ChatMessage.user(core.dump({"当前行动": text, "菜单": menu})),
    ]
    result = adapter.chat(ChatRequest(messages=prompt, max_tokens=384, temperature=0.1))
    spent = result.usage.total_tokens if result.usage else 0
    try:
        data = json.loads(
            (result.content or "")
            .strip()
            .removeprefix("```json")
            .removesuffix("```")
            .strip()
        )
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict) or set(data) != {"action"}:
        return None, spent
    key = data["action"]
    if key is None:
        return [], spent
    if not isinstance(key, str) or key not in menu:
        return None, spent
    return [key], spent


def model_choice(adapter, r, s, text):
    try:
        return choose(adapter, r, s, text)
    except LLMProviderError:
        return None, 0
