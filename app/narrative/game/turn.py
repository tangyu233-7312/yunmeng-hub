"""同一轮聊天的游戏结算。只在副本执行，完整回复和存档在同一个事务中生效。"""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, field
from types import SimpleNamespace

from app.core.exceptions import BadRequestError, ConflictError
from app.narrative import state
from . import core, director, intent, open_world, world, archive, timeflow


def fields(r, s):
    """固定数值、地点和物品由规则推导。约定、线索、对白及后续建议留给模型。"""
    result = {v.label: s["stats"][key] for key, v in r.stats.items()}
    if r.places:
        result["地点"] = world.location_name(r, s["location"])
        result["新路"] = [r.places[k].name for k in s["known"] if r.places[k].hidden]
    if r.items or r.open_world:
        result["行囊"] = [
            r.items[k].name + (f" ×{n}" if n > 1 else "") for k, n in s["bag"].items()
        ]
    if r.people or r.open_world:
        result["同行"] = [r.people[k].name for k in s["party"]]
    if r.health:
        hp = r.stats[r.health]
        if hp.max is not None:
            result[hp.label + "上限"] = hp.max
    day, minute = divmod(s["time"], 1440)
    hour, minute = divmod(minute, 60)
    result.update(
        时刻=f"第{day + 1}日 · {hour:02d}:{minute:02d}",
        天色="日" if 6 <= hour < 19 else "夜",
    )
    if r.weather:
        result["天气"] = r.weather[day % len(r.weather)]
    return result


def sync(session, r, s, *, reset_choices=False):
    if not r.dialogue_entry:
        return
    current = state.load_state(session)
    if not current:
        return
    current.update({k: v for k, v in fields(r, s).items() if k in current})
    if reset_choices and "行动建议" in current:
        current["行动建议"] = []
    state.save_state(session, current)


def describe(r, s, *, query="", budget=640):
    """给模型当前实际可选的行动，包括本地价格。只传必要文字。"""
    menu = intent.visible(r, s)
    offers = {}
    for key, item in menu.items():
        if key.startswith("buy:"):
            offers[item["label"]] = item["cost"]
    fight = s.get("fight")
    return core.dump(
        {
            **(
                {"本局发现": open_world.context(r, s, query, budget)}
                if r.open_world
                else {}
            ),
            "当前地点": world.location_name(r, s["location"]),
            **({} if r.open_world else {"账本": fields(r, s)}),
            "战斗": (
                {
                    "敌人": r.enemies[fight["enemy"]].name,
                    "剩余体力": fight["hp"],
                    "下一招": world.intent(r, s)[0],
                }
                if fight
                else None
            ),
            "已知地点": [
                r.places[k].name
                for k in s["known"]
                if k in r.places[s["location"]].routes or r.places[k].name in query
            ][-16:],
            "可买入": dict(list(offers.items())[:12]),
            "可选行动": [i["label"] for i in menu.values() if not i["disabled"]][:24],
            "近期行记": [[i["label"], i["text"][:180]] for i in s["log"][-3:]],
        }
    )


def receipt(r, before, after, entries):
    changes = []
    if before["location"] != after["location"]:
        changes.append("抵达 " + world.location_name(r, after["location"]))
    for key, v in r.stats.items():
        amount = after["stats"][key] - before["stats"][key]
        if amount:
            changes.append(f"{v.label} {amount:+d}")
    for key in dict.fromkeys([*before["bag"], *after["bag"]]):
        count = after["bag"].get(key, 0) - before["bag"].get(key, 0)
        if count:
            changes.append(f"{r.items[key].name} {count:+d}")
    if after["time"] > before["time"]:
        changes.append(f"耗时 {after['time'] - before['time']} 分钟")
    for key in after["known"]:
        if key not in before["known"]:
            changes.append("发现 " + r.places[key].name)
    return {
        "steps": [entry["label"] for entry in entries],
        "changes": changes[:18],
        "roll": entries[-1]["roll"],
        "outcome": entries[-1]["text"][:400],
    }


@dataclass
class Turn:
    scene: SimpleNamespace
    before: dict
    after: dict
    keys: list[str]
    source: str
    storage: archive.Archive | None
    report: dict | None = None
    spent: int = 0
    selected: bool = False
    opened: list = field(default_factory=list)
    ending: list | None = None
    activity: dict | None = None
    wait: int = 0
    quiet_wait: bool = False
    scheduled: list | None = None
    reviews: list = field(default_factory=list)

    @property
    def dynamic(self):
        return core.base_rules(self.scene).open_world

    @property
    def changes_game(self):
        return bool(self.keys or self.opened or self.activity or self.wait)

    def prompt(self):
        if not self.report and not core.base_rules(self.scene).dialogue_entry:
            return ""
        return (
            "\n【本次行动反馈】游戏已按玩家本次输入核算，下列结果为唯一依据。"
            "据此写场景与人物回应，骰点、体力、道具、价格与地点绝不另算。"
            "没有执行时不要写成已经交易、移动或命中。可以对话、观察、交涉或提出可行替代方案。"
            "让行动建议结合当前可选行动，保留自由发挥空间。\n"
            + core.dump(
                {k: v for k, v in self.report.items() if k != "clock"}
                if self.report
                else {"说明": "本轮仅叙事，未发生规则行动"}
            )
            + (
                "\n本轮只在原地得到远方的情报。没有出发，没有抵达新地点。请通过传闻、路标或书信介绍异地人事，不得写成亲身经历或同异地人物当面交谈。"
                if self.opened and not self.keys
                else ""
            )
            + (
                "\n在末尾 <state> 的 JSON 里，除状态字段外额外写 world 字段。"
                + open_world.CONTRACT
                if self.dynamic and not self.quiet_wait
                else ""
            )
        )

    def discovered(self, entries):
        if not entries:
            return
        if self.report is None:
            self.report = {}
        self.report.setdefault("discoveries", []).extend(
            {"name": e["name"], "type": open_world.LABELS[e["kind"]], "at": e["at"]}
            for e in entries
        )

    def apply(self, session, player, proposals=None):
        """调用方负责提交。保存成功的决策，重写同一句话时复用原行动和骰点。"""
        from .service import snapshot

        if session.game_json != self.source:
            raise ConflictError("旅程已变化，请刷新后重试")
        if self.dynamic:
            # 新行动可预生成实体；正文里的额外发现也只在整轮成功后写入。
            batch = self.ending if self.ending is not None else proposals
            self.ending = []
            if batch is not None and batch != []:
                try:
                    _, self.ending = open_world.add(
                        core.base_rules(session),
                        self.after,
                        batch,
                        archive=self.storage,
                    )
                    self.discovered(self.ending)
                except BadRequestError as exc:
                    if self.report is None:
                        self.report = {}
                    self.report["notice"] = exc.message
        checkpoint = json.loads(player.checkpoint_json or "{}")
        saved_ref = None
        if self.changes_game or self.ending:
            slots = json.loads(session.game_slots_json or "{}")
            slots["auto"] = snapshot(
                json.loads(self.source),
                "本轮发言前",
                checkpoint.get("state") if self.dynamic else None,
            )
            session.game_slots_json = core.dump(slots)
            compact = (
                self.storage.store(
                    self.after, replay=checkpoint.get("action", {}).get("world_ref")
                )
                if self.storage
                else self.after
            )
            saved_ref = compact.get("world_ref")
            session.game_json = core.dump(compact)
            session.game_rev = core.token()
        if player.checkpoint_json:
            checkpoint["action"] = {
                **(
                    {
                        "world": self.opened,
                        "ending": self.ending,
                        "world_ref": saved_ref,
                    }
                    if self.dynamic
                    else {}
                ),
                **({"activity": self.activity} if self.activity else {}),
                "keys": self.keys,
                **({"wait":self.wait} if self.wait else {}),
                "face": ((self.report or {}).get("roll") or {}).get("face"),
                "selected": self.selected,
                "blocked": (self.report or {}).get("blocked"),
            }
            player.checkpoint_json = core.dump(checkpoint)
        if self.spent:
            session.total_tokens = (session.total_tokens or 0) + self.spent
            session.reported_tokens = (session.reported_tokens or 0) + self.spent


class _Replay:
    def __init__(self, face):
        self.face = face

    def randint(self, low, high):
        if type(self.face) is not int or not low <= self.face <= high:
            raise BadRequestError("原检定记录无效")
        return self.face


def _execute(turn, r, text, replay, adapter, seed):
    s = turn.after
    if len(text) > 500:
        return
    face = replay.get("face")
    rng = _Replay(face) if face else random.Random(seed)
    entries = []
    if replay.get("blocked"):
        raise BadRequestError(replay["blocked"])
    if "keys" in replay:
        turn.selected = replay.get("selected", False)
        phrases = [text]
    else:
        phrases = [text]
        if not any(
            intent.compact(i["label"]) == intent.compact(text)
            for i in intent.visible(r, s).values()
        ):
            phrases = [
                x for x in re.split(r"(?:然后|接着|随后|[；;→])", text) if x.strip()
            ]
    if len(phrases) > 1 and any(intent.passive(phrase) for phrase in phrases):
        return
    if len(phrases) > 5:
        raise BadRequestError("一次最多执行五步，请分开发送")
    for index, phrase in enumerate(phrases):
        keys = replay.get("keys") if "keys" in replay else intent.resolve(r, s, phrase)
        if keys is None:
            if len(phrases) > 1:
                raise BadRequestError("有步骤不明确，本次没有执行，请分开发送")
            keys, cost = intent.model_choice(adapter, r, s, phrase)
            turn.spent += cost
            if keys is None:
                raise BadRequestError("模型未选出有效行动，请用面板或更明确地描述")
            turn.selected = bool(keys)
        if not keys:
            if len(phrases) > 1:
                raise BadRequestError("有步骤未确认，整组行动未执行")
            return
        if not isinstance(keys, list) or len(keys) + len(entries) > 5:
            raise BadRequestError("每次最多五步，未执行")
        for i, key in enumerate(keys):
            if not isinstance(key, str) or key not in intent.visible(r, s):
                raise BadRequestError("当前行动不可用，请检查地点、库存和条件")
            last = index == len(phrases) - 1 and i == len(keys) - 1
            entries.append(core.perform(r, s, key, rng=rng, last=last, menu_only=True))
            turn.keys.append(key)
    if entries:
        turn.report = receipt(r, turn.before, s, entries)
        if turn.selected:
            turn.report["selected"] = True


def prepare(
    session, player, adapter, history=(), *, db=None, private=False, clock=False
):
    if not getattr(session, "game_rev", None):
        return None
    checkpoint = json.loads(player.checkpoint_json or "{}")
    replay = checkpoint.get("action", {})
    dialogue = core.base_rules(session).dialogue_entry
    if not dialogue and not (clock or replay.get("wait")):
        return None
    r, before, storage = archive.load(
        session, db=db, query=player.content, actions=replay.get("keys", [])
    )
    original_rules = r
    scene = SimpleNamespace(
        id=session.id,
        character_card_id=session.character_card_id,
        game_rev=session.game_rev,
        world_query=player.content,
        world_budget=min(720, max(128, adapter.budget.input_budget // 12)),
        game_rules_json=session.game_rules_json,
        game_json=session.game_json,
        _loaded_game=(session.game_rules_json, core.base_rules(session)),
        state_json=session.state_json,
        state_schema_json=session.state_schema_json,
    )
    turn = Turn(
        scene, before, director.staged_copy(before), [], session.game_json, storage
    )
    try:
        purpose = None
        elapsed = replay.get("wait", 0)
        if clock and not replay and not private:
            elapsed = timeflow.duration(player.content, before["time"])
            if elapsed and any(
                intent.compact(v.label) == intent.compact(player.content)
                for v in r.actions.values()
            ):
                elapsed = 0
        if elapsed:
            from .. import npc_clock

            jump = timeflow.Jump(r, turn.after, elapsed)
            final_clock, turn.scheduled = npc_clock.schedule_jump(
                db,
                session,
                r,
                turn.after,
                elapsed,
                player.id,
                adapter,
                replay or None,
                turn,
                jump,
            )
            entry = jump.finish(turn.scheduled)
            if final_clock is not None:
                turn.after["npc_clock"] = final_clock
            turn.wait = elapsed
            turn.quiet_wait = clock and final_clock is None
            turn.report = receipt(r, before, turn.after, [entry])
            turn.report["changes"] = [
                v for v in turn.report["changes"] if not v.startswith("耗时 ")
            ]
            turn.report["changes"].append("耗时 " + timeflow.span(elapsed))
        elif not dialogue:
            from .. import npc

            if clock and npc.settings(session).on_contact:
                scene._gameplay = (r, turn.after)
                return turn
            return None
        elif r.open_world:
            batch = replay.get("world")
            turn.ending = replay.get("ending")
            if not replay and not private:
                purpose = open_world.request_kind(r, before, player.content)
                if purpose:
                    batch, turn.spent = open_world.propose(
                        adapter, r, before, player.content, purpose, history
                    )
                    if not batch:
                        raise BadRequestError("本轮未生成可用的新发现，未执行相关操作")
            if batch:
                r, turn.opened = open_world.add(
                    core.base_rules(session), turn.after, batch, archive=storage
                )
        if purpose and purpose != "探索":
            # 模型只负责提供定义。新对象的首次结算须能从原话中精确匹配。
            if not turn.opened or not intent.resolve(r, turn.after, player.content):
                raise BadRequestError("新目标与本次行动不一致，本轮没有执行")
        if not elapsed and purpose != "探索" and (not private or replay):
            _execute(
                turn,
                r,
                player.content,
                replay,
                adapter,
                f"{session.game_rev}:{player.id}",
            )
        if storage and turn.after["location"] != before["location"]:
            r = storage.arrive(turn.after, r)
        turn.discovered(turn.opened)
        compact = (
            archive._split(core.base_rules(session), turn.after)[0]
            if storage
            else turn.after
        )
        if len(core.dump(compact).encode()) > 400_000:
            raise BadRequestError("旅程记录已满，本轮没有执行")
    except BadRequestError as exc:
        turn.wait = 0
        turn.after = before
        scene.game_json = session.game_json
        turn.keys.clear()
        turn.opened = []
        turn.ending = []
        r = original_rules
        turn.report = {"blocked": exc.message}
    scene._gameplay = (r, turn.after)
    sync(scene, r, turn.after)
    return turn
