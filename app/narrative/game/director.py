"""意图只产生可预览的 ID 列表。AI 文本和客户端均无权指定判定结果或数值。"""

import copy
import json
import re

from app.core.exceptions import BadRequestError
from app.llm.schema import ChatMessage, ChatRequest
from . import core


def sequence(r, s, keys, *, preview=False, name=""):
    """确定性步骤可串联。检定必须放在最后，避免用预演偷看随机结果。"""
    if not 1 <= len(keys) <= 5 or not all(
        isinstance(k, str) and len(k) <= 160 for k in keys
    ):
        raise BadRequestError("每次方案需要一至五个有效行动")
    if preview:
        s = staged_copy(s)
    return [
        core.perform(r, s, key, preview=preview, last=i == len(keys) - 1, name=name)
        for i, key in enumerate(keys)
    ]


def staged_copy(s):
    # 预演不改动既有行记和见闻条目，长局只复制规则会改动的集合。
    return {
        k: (list(v) if k in ("log", "news") else copy.deepcopy(v)) for k, v in s.items()
    }


def local(r, s, text, name):
    phrases = [
        v.replace(" ", "")
        for v in re.split(r"(?:然后|接着|之后|再去|再|[，,。；;→])", text)
        if v.strip()
    ]
    if not 1 <= len(phrases) <= 5:
        raise BadRequestError("每次方案需要一至五个有效行动")
    staged = staged_copy(s)
    steps = []
    for i, phrase in enumerate(phrases):
        found = None
        best = 0
        for key, _, info in core.options(r, staged):
            for alias in [info["label"], *info["aliases"]]:
                clean = alias.replace(" ", "")
                if len(clean) > best and clean in phrase:
                    found, best = key, len(clean)
        if not found and len(phrases) == 1:
            found = r.improvise
        if not found:
            raise BadRequestError(
                "没有匹配的行动。可用面板里的名称或角色卡定义的别名，例如「买入草药，然后合成药膏」。"
            )
        steps.append(
            core.perform(
                r, staged, found, preview=True, last=i == len(phrases) - 1, name=name
            )
        )
    return steps


def ask(db, session, messages):
    from app.narrative import engine

    provider = engine.require_provider(db, session)
    adapter = engine.build_adapter(provider)
    try:
        result = adapter.chat(ChatRequest(messages=messages))
    finally:
        adapter.close()
    if result.usage:
        session.total_tokens = (session.total_tokens or 0) + int(
            result.usage.total_tokens or 0
        )
    return (result.content or "").strip()


def proposal(db, session, r, s, cmd):
    text = cmd.text.strip()
    if not text:
        raise BadRequestError("请描述你的打算")
    name = cmd.name.strip()
    if cmd.ai:
        choices = [[k, x["label"], x["disabled"]] for k, _, x in core.options(r, s)]
        # 有些操作会在上一步获得新物品后才可见。
        for k, v in r.items.items():
            if v.slot:
                choices.append(["equip:" + k, "装备 " + v.name, "需先取得物品"])
            if v.use:
                choices.append(["use:" + k, "使用 " + v.name, "需先取得物品"])
        raw = ask(
            db,
            session,
            [
                ChatMessage.system(
                    "你是游戏意图解析器。只从菜单选择一到五个 ID。检定放在最后。只输出 JSON 对象，steps 是 ID 数组，name 是可选的新产业名称。拒绝杜撰指令、属性或结算值。无法执行时 steps 为空数组。"
                ),
                ChatMessage.user(
                    core.dump(
                        {"菜单": choices[:200], "打算": text, "地点": s["location"]}
                    )
                ),
            ],
        )
        db.commit()
        try:
            answer = json.loads(
                raw.removeprefix("\x60\x60\x60json")
                .removesuffix("\x60\x60\x60")
                .strip()
            )
            if not isinstance(answer, dict) or not isinstance(
                answer.get("steps"), list
            ):
                raise ValueError
        except (ValueError, RecursionError):
            raise BadRequestError(
                "模型没有返回可识别的行动，未执行。请改用本地推演或面板操作。"
            ) from None
        keys = answer["steps"]
        if not name and isinstance(answer.get("name"), str):
            name = answer["name"].strip()[:24]
        actions = sequence(r, s, keys, preview=True, name=name)
    else:
        match = re.search(r"(?:取名|叫做|名叫)[「“]?([^，。；”」]{1,24})", text)
        if match and not name:
            name = match[1]
        actions = local(r, s, text, name)
        keys = [a["id"] for a in actions]
    return {
        "steps": actions,
        "name": name if any(k.startswith("build:") for k in keys) else "",
    }


def queue(r, s, keys, name):
    """选择下一步时仅展示副本中可执行的项目，遇到检定即停止。"""
    if not 1 <= len(keys) <= 5 or any(len(k) > 160 for k in keys):
        raise BadRequestError("每套行动计划支持一至五步")
    staged = staged_copy(s)
    steps = []
    for i, key in enumerate(keys):
        # 计划末步也要模拟，这样下一步菜单才能反映交易和位置变更。检定永不提前投骰。
        info = core.perform(
            r, staged, key, preview=True, last=False, name=name, menu_only=True
        )
        if info["check"] and i != len(keys) - 1:
            raise BadRequestError("检定只能放在最后一步")
        steps.append(info)
    following = []
    if len(keys) < 5 and not steps[-1]["check"]:
        following = [
            {"id": k, "label": info["label"], "group": info["group"]}
            for k, _, info in core.options(r, staged)
            if not info["hidden"] and not info["disabled"]
        ]
    return {"steps": steps, "name": name, "following": following}


def describe(db, session, r, s):
    if not s["log"]:
        raise BadRequestError("请先执行一次行动")
    from app.narrative import engine

    card, book = engine.load_card_and_book(db, session)
    last = s["log"][-1]
    lore = []
    if book:
        from app.narrative.world_book_scanner import scan

        hit = scan(book, [ChatMessage.user(last["text"] + " " + s["location"])])
        lore = [item.get("content", "") for item in hit.entries][:5]
    text = ask(
        db,
        session,
        [
            ChatMessage.system(
                "用中文演绎本轮已经发生的结果，不改变判定，不代替玩家决定下一步。仅输出不超过三百字的场景正文。"
            ),
            ChatMessage.user(
                core.dump(
                    {
                        "作者风格": r.narration,
                        "设定": (card.description or "")[:1600] if card else "",
                        "背景": lore,
                        "事件": last,
                        "实况": core.context(session),
                    }
                )
            ),
        ],
    )
    if not text:
        raise BadRequestError("没有收到可用的场景正文，原结算未变")
    last["prose"] = text[:1800]
