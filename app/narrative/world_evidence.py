"""从明确的现场描述或确已完成的行动中提取状态，不把原话公开给其他人。"""

from __future__ import annotations

import re
from typing import get_args

from . import story_memory
from .game.rules import LandmarkStatus

STATES = get_args(LandmarkStatus)
# 只有已经造成变化的动词允许覆盖先前的目击。裸形容词只构成一次观察。
_ACTIONS = {
    "损毁": r"(?:冲|炸|烧|撞|砸|震|摧|损|破)毁(?:了)?|冲垮|坍塌|倒塌|断裂了|被.{0,8}冲断|(?:吹|撞|砸|冲)坏了",
    "拆除": r"拆除|拆掉|拆毁|夷为平地",
    "完好": r"修好|修复(?:了|完毕|完成|如初|成功)|完成了?.{0,18}(?:抢修|修复|修缮)|修缮完毕|修葺一新|抢修完成|重建完成|重建了|建成|竣工|修通|落成|恢复通行|修完|补好",
    "在建": r"开始修建|动工|开工",
    "停业": r"停业了|关停|歇业了|关闭了|倒闭",
    "营业": r"重新开张|恢复营业|开业了|开张了|开办了|开设了",
    "封闭": r"封锁|封闭了|封路|封死|关闭通道",
    "开放": r"解封|开放了|重新开放|开通了",
    "有水": r"恢复供水|重新出水|引来了水",
    "干涸": r"干涸了|断流了|枯竭了",
    "点亮": r"重新点亮|点亮了|点燃了",
    "熄灭": r"熄灭了|熄了灯|吹灭了",
}
_LOOKS = {
    "损毁": "断桥|断了|断成|破败|损坏|残破|破损|塌了|毁坏|垮了|无法通行|不能通行|尚未修好|仍未修好|还是坏的",
    "完好": "完好|坚固|完整无损|可以通行|畅通|安然无恙|已修复|已修好|已建成",
    "在建": "施工中|正在修建|正在抢修|尚未完工",
    "停业": "歇业|关门大吉|停止营业|大门紧闭",
    "营业": "正常营业|开着门|照常营业",
    "封闭": "禁止通行|封着|已关闭",
    "开放": "通行无阻|对外开放",
    "有水": "水量充足|流水潺潺",
    "干涸": "枯竭|见底|断流",
    "点亮": "亮着|灯火通明",
    "熄灭": "熄着|已经熄灯",
}
_ACTIONS = {k: re.compile(v) for k, v in _ACTIONS.items()}
_LOOKS = {k: re.compile(v) for k, v in _LOOKS.items()}
_SKIP = re.compile(
    r"[<>？?]|听闻|流言|据传|猜想|据称|仿佛|好像|也许|似乎|相传|据悉|声称|谎称|梦里|幻觉|说是|假装|是否|"
    r"打算|希望|准备|计划|试图|试着|将要|将于|将会|即将|有望|想要|若能|预计|等到|明天|明日|下周|将来|"
    r"你想|想象|真想|要是|要去|决定|承诺|约定|委托|任务|暗号|秘密|口令|心想|私下|密信|"
    r"失败|未能|没能|不曾|不再|尚未完成|未完成|没修好|没有|并非|否认|打听|询问|回忆|曾经|过去曾|原本|原来|以前|从前|去年|昨日|昨天"
)
_PREFIX = re.compile(
    r"^(?:来到|前往|抵达|看到|看见|发现|原来|如今|现在|位于|走到|仍在|那座|这座|一座|当地|这里|两人|他们|她们|"
    r"眼前|面前|眼下|远处|近处|此时|此刻|放眼望去|只见|可见|只剩|前方|脚下|身后|原先|昔日|"
    r"合力|一起|共同|联手|亲手|成功|终于|彻底|修好了?|修复了?|建成了?|损毁了?|冲毁了?|重新|在|把|将|到|了|的|从|你|我|她|他)+"
)
# 仅用于没有结构化字段的短句。显式给出地点和对象时，不受这一词表限制。
_OBJECT = re.compile(
    r"栈桥|石桥|浮桥|吊桥|木桥|拱桥|便桥|大桥|码头|港口|渡口|渡船|灯塔|烽火台|信号塔|风车|水车|水渠|水井|古井|水库|堤坝|大坝|"
    r"驿站|车站|隧道|矿井|矿场|工坊|药铺|药房|药店|医馆|书院|学堂|客栈|旅店|商铺|酒馆|茶馆|集市|市场|城门|城墙|关隘|哨塔|防线|"
    r"航线|航道|山路|官道|道路|公路|铁路|电站|发电机|水厂|医院|学校|基地|阵法|法阵|传送门|结界|桥"
)
_SITE = re.compile(
    r"([\u4e00-\u9fff]{1,8}(?:湾|寨|镇|城|村|郡|州|岛|山|港|谷|原|营地|营|街|巷|区|洲|关|峰|岭|河|岸|湖|浦|庄|堡|站))"
)
_NAME = re.compile(r"[\w·-]{1,48}")


def verdict(text):
    if (
        not isinstance(text, str)
        or not 2 <= len(text) <= 180
        or _SKIP.search(text)
        or story_memory.UNSURE.search(text)
        or story_memory.INSTRUCTION.search(text)
    ):
        return None
    if re.search("尚未修好|仍未修好|尚未完工", text):
        return ("在建" if "完工" in text else "损毁", False)
    if re.search(
        r"(?:不|未|没|想|要|盼|能|可|拟|若|待|等|让|请|别|帮我|只要|应该|准备去).{0,3}(?:修|建|拆|完成|点亮|开张|关停|烧毁|炸毁)|未曾|尚未|未修|未建|正在维修|后再|的话",
        text,
    ):
        return None
    for table, active in ((_ACTIONS, True), (_LOOKS, False)):
        matched = {status for status, pattern in table.items() if pattern.search(text)}
        if len(matched) > 1:
            return None
        if matched:
            return matched.pop(), active
    for status in STATES:
        if status in text:
            return status, False
    return None


def identify(text, places, here, *, hint=None, objects=()):
    """明确的地点优先。地名与物名组成联合标识，避免把同名的两座设施合并。"""
    if hint is not None:
        if not isinstance(hint, dict) or set(hint) != {"at", "name", "state"}:
            return None
        place, name = hint["at"], hint["name"]
        if not all(isinstance(v, str) and _NAME.fullmatch(v) for v in (place, name)):
            return None
        if name not in text or place not in text and place != here:
            return None
        short = name.removeprefix(place).lstrip("的")
        return place, short or name
    place = next((p for p in places if p and p in text), "")
    known = [
        (site, name)
        for site, name in objects
        if name in text and site == (place or here)
    ]
    if known:
        return max(known, key=lambda it: len(it[1]))
    matches = list(_OBJECT.finditer(text))
    if len(matches) != 1:
        return None
    obj = matches[0]
    if not place:
        prefix = text[: obj.start()]
        for pattern in _ACTIONS.values():
            prefix = pattern.sub(" ", prefix)
        region = re.split(
            r"[，,、：:\s]|(?:来到|抵达|前往|看见|看到|发现|位于|在|把|将)",
            prefix,
        )
        for part in reversed(region):
            match = _SITE.search(part)
            if match:
                place = _PREFIX.sub("", match[1])
                if place:
                    break
    if not place:
        place = here
    if place and _NAME.fullmatch(place):
        return place, obj.group()
    return None


def extract(text, places, here="", *, hint=None, objects=()):
    state = verdict(text)
    if (
        not state
        or hint is not None
        and (not isinstance(hint, dict) or hint.get("state") != state[0])
    ):
        return None
    names = identify(text, places, here, hint=hint, objects=objects)
    if names:
        return (*names, *state)
    return None
