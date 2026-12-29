"""无模型、无真实账户的微基准。输出同一进程预热后多次运行的中位耗时。"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.llm.params import compute_context_budget
from app.llm.schema import ChatMessage
from app.narrative import context_manager, retrieval, summary
from app.narrative.game import core, director, service


def workloads():
    demo = json.loads(
        (ROOT / "web/examples/game-travel.json").read_text(encoding="utf-8")
    )
    raw = demo["data"]["extensions"]["hne"]["game"]
    for i in range(120):
        name = f"物品{i}"
        raw["items"][name] = {"name": name, "price": i + 1, "weight": 1}
        raw["inventory"][name] = 1
        raw["places"]["station"]["shop"][name] = 2
        raw["events"][name] = {
            "title": name,
            "when": {"day": {"gte": 300}},
            "effect": {"text": name},
        }
        raw["quests"][name] = {"name": name, "complete": {"vars.end": True}}
    raw["capacity"] = 1000
    rules = core.parse(raw)
    state = core.initial(rules)
    state["quests"].update({f"物品{i}": "active" for i in range(120)})
    session = SimpleNamespace(
        game_rev="1" * 32,
        title="测量",
        game_rules_json=core.dump(raw),
        game_json=core.dump(state),
        game_slots_json=None,
    )
    choices = [
        retrieval.Candidate(
            key=str(i),
            text=f"第{i}座渡口的日记。" * 3,
            source="world_book",
            lexical_score=i % 71 / 71,
            semantic_score=i % 53 / 53,
        )
        for i in range(1200)
    ]
    history = [
        summary.SummaryRow(i, "user" if i % 2 else "assistant", 100)
        for i in range(1, 20001)
    ]

    def rank():
        retrieval.fuse(choices, mode=retrieval.MODE_WEIGHTED)
        retrieval.rerank(choices, "在渡口如何找到古代邮路" * 12)

    budget = compute_context_budget(context_window=8192, max_output_tokens=1024)
    system = [ChatMessage.system("驿站日志 mixed-Lang 一封旧信。\n" * 12000)]
    dialogue = [ChatMessage.user("灯亮了吗？") for _ in range(20000)]
    inject = [(20000 - i % 50, ChatMessage.system(f"补充{i}")) for i in range(1000)]
    return {
        "长设定裁剪与装配": lambda: context_manager.prepare_context(system, budget=budget),
        "深度注入合并": lambda: context_manager.inject_depth_messages(dialogue, inject),
        "生成大卡面板": lambda: service.view(session, resources=False),
        "预演三次等候": lambda: director.sequence(
            rules, state, ["wait:hour"] * 3, preview=True
        ),
        "检索融合及排序": rank,
        "取最后十轮": lambda: summary.block_messages(history, 9991, 10000),
    }


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--repeat", type=int, default=9)
    args = ap.parse_args()
    if args.repeat < 1:
        ap.error("至少运行一次")
    for name, run in workloads().items():
        run()
        times = []
        for _ in range(args.repeat):
            start = time.perf_counter()
            run()
            times.append((time.perf_counter() - start) * 1000)
        print(f"{name}  {statistics.median(times):.3f} ms")


if __name__ == "__main__":
    main()
