"""可移植的角色动机和有向关系初值。普通卡与游戏卡共用。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, min_length=1, max_length=48, pattern=r"^[\w· -]+$"
    ),
]
Description = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=140, pattern=r"^[^<>\p{Cc}]*$"),
]
Percent = Annotated[int, Field(ge=0, le=100)]
Score = Annotated[int, Field(ge=-100, le=100)]


class Project(BaseModel):
    """公开计划。只保存可从外界观察的结果，不把人物心事写进公告。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    hours: int = Field(4, ge=1, le=876000)
    stages: list[
        Annotated[
            str,
            StringConstraints(
                strip_whitespace=True,
                min_length=1,
                max_length=60,
                pattern=r"^[^<>\p{Cc}]*$",
            ),
        ]
    ] = Field(min_length=1, max_length=6)
    after: Name | None = None


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: Name
    role: Description = ""
    place: Description = ""
    personality: Description = ""
    interests: Description = ""
    goal: Description = ""
    secret: Description = ""
    discretion: Percent = 65
    honesty: Percent = 65
    loyalty: Percent = 55
    project: Project | None = None
    goal_policy: Literal["free", "finish", "fixed"] | None = None


class Link(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    actor: Name
    other: Name
    label: Description = ""
    affinity: Score = 0
    trust: Score = 0


class Network(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    autonomy: bool = False
    profiles: list[Profile] = Field(default_factory=list, max_length=128)
    links: list[Link] = Field(default_factory=list, max_length=512)

    @model_validator(mode="after")
    def validate_graph(self):
        names = [p.name for p in self.profiles]
        edges = [(r.actor, r.other) for r in self.links]
        if len(names) != len(set(names)):
            raise ValueError("人物档案中的姓名不能重复")
        deps = {
            p.name: p.project.after
            for p in self.profiles
            if p.project and p.project.after
        }
        for actor in deps:
            seen = set()
            while actor in deps:
                if actor in seen:
                    raise ValueError("人物计划不能互相等待或等待自己")
                seen.add(actor)
                actor = deps[actor]
        for a, b in edges:
            if a == b:
                raise ValueError("关系双方应为不同人物")
        if len(set(edges)) != len(edges):
            raise ValueError("同方向的关系只能设置一次")
        for name in names + [n for pair in edges for n in pair]:
            if name in {"-", "剧情", "玩家", "__proto__", "constructor", "prototype"}:
                raise ValueError("请使用具体人物姓名")
        return self
