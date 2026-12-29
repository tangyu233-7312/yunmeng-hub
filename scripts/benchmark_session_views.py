"""会话显示层基准。使用独立内存 SQLite，测量真实路由函数，不含网络及登录。"""

from __future__ import annotations

import argparse
import gc
import statistics
import sys
import time
import tracemalloc
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import create_engine, event, insert
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api.v1.narrative import regex_view_session
from app.db.base import Base
from app.db.models import Message, NarrativeSession, PromptPreset, User


def database(count, rules):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    scripts = [
        {
            "scriptName": f"显示{i}",
            "placement": [2],
            "markdownOnly": True,
            "findRegex": f"/符号{i}号/g",
            "replaceString": f"<b>航标{i}</b>",
        }
        for i in range(rules)
    ]
    with Session(engine) as db:
        db.add(
            User(
                id=1,
                username="bench",
                email="bench@example.invalid",
                password_hash="unused",
            )
        )
        db.add(
            PromptPreset(
                id=1,
                user_id=1,
                name="航线",
                is_active=True,
                config={"raw_extensions": {"regex_scripts": scripts}},
            )
        )
        db.flush()
        db.add(NarrativeSession(id=1, user_id=1, title="航海日志", message_count=count))
        db.flush()
        db.execute(
            insert(Message),
            [
                {
                    "id": i + 1,
                    "session_id": 1,
                    "role": "user" if i % 2 == 0 else "assistant",
                    "content": f"沿着符号0号继续，观察第{i}座灯塔。" * 4,
                    "token_count": 60,
                }
                for i in range(count)
            ],
        )
        db.commit()
    return engine


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=9)
    parser.add_argument("--messages", type=int, default=2000)
    parser.add_argument("--rules", type=int, default=12)
    args = parser.parse_args()
    if min(args.repeat, args.rules, args.messages) < 1:
        parser.error("各项参数应为正整数")
    engine = database(args.messages, args.rules)
    queries = 0

    @event.listens_for(engine, "before_cursor_execute")
    def count_queries(*_args):
        nonlocal queries
        queries += 1

    def run():
        nonlocal queries
        queries = 0
        with Session(engine) as db:
            return regex_view_session(1, db, SimpleNamespace(id=1)).model_dump_json()

    expected = run()
    print(
        f"消息 {args.messages} 条，规则 {args.rules} 条，响应 {len(expected.encode())} 字节"
    )
    elapsed = []
    for _ in range(args.repeat):
        start = time.perf_counter()
        actual = run()
        elapsed.append(1000 * (time.perf_counter() - start))
        assert expected == actual
    gc.collect()
    tracemalloc.start()
    assert expected == run()
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    print(
        f"SQL {queries} 次，中位 {statistics.median(elapsed):.3f} ms，Python 峰值 {peak} 字节"
    )
    engine.dispose()


if __name__ == "__main__":
    main()
