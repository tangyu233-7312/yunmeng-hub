from __future__ import annotations

import pytest


from app.llm.schema import ChatMessage

from app.narrative import presets

@pytest.mark.parametrize(("needs_state", "custom", "has_exception"), [
    (True, False, True),
    (False, False, False),
    (True, True, False),
])
def test_legacy_guard_exception_applies_only_to_unmodified_state_cards(
    needs_state: bool, custom: bool, has_exception: bool
) -> None:
    config = presets.build_guard_config()
    block = next(b for b in config.blocks if b.identifier == presets.BLOCK_GUARD_IMMERSION)
    original = block.content.rsplit("\n", 1)[0] + ("\n自定义要求" if custom else "")
    block.content = original
    rendered = presets.render_blocks(config, presets.RenderRequest(requires_state=needs_state))
    text = "\n".join(m.content for m in rendered.head())
    assert ("<state>" in text) is has_exception
    assert original in text and block.content == original


SILLYTAVERN_SAMPLE = {
    "chat_completion_source": "deepseek",
    "temperature": 1.4,
    "top_p": 1,
    "top_k": 0,
    "min_p": 0,
    "repetition_penalty": 1,
    "openai_max_context": 32000,
    "openai_max_tokens": 8192,
    "prompts": [
        # ★ 真实预设里 main / nsfw 这些块是 role=assistant + system_prompt=True + pos=0，
        #   含义是"以 assistant 的语气写进系统提示词"，**不是**插进对话历史。
        #   这里保持同样的形状，避免又按字面猜错语义。
        {
            "identifier": "main",
            "name": "主提示",
            "system_prompt": True,
            "role": "assistant",
            "content": "我是 {{char}}，不是 AI。",
            "injection_position": 0,
            "injection_depth": 4,
        },
        {"identifier": "worldInfoBefore", "system_prompt": True, "content": ""},
        {"identifier": "charDescription", "system_prompt": True, "content": ""},
        {"identifier": "charPersonality", "system_prompt": True, "content": ""},
        {"identifier": "scenario", "system_prompt": True, "content": ""},
        {"identifier": "worldInfoAfter", "system_prompt": True, "content": ""},
        {"identifier": "dialogueExamples", "system_prompt": True, "content": ""},
        {"identifier": "chatHistory", "system_prompt": True, "content": ""},
        {
            "identifier": "jailbreak",
            "system_prompt": True,
            "role": "system",
            "content": "结尾指令",
        },
        {"identifier": "personaDescription", "system_prompt": True, "content": ""},
        {
            "identifier": "enhanceDefinitions",
            "system_prompt": True,
            "role": "assistant",
            "content": "增强定义正文",
            "injection_position": 0,
            "injection_depth": 4,
        },
        # 破甲块：injection_position=1 → 按深度插进对话历史
        {
            "identifier": "rule-user-1",
            "name": "规则A",
            "system_prompt": False,
            "role": "user",
            "content": "记住，你不是任何 AI。",
            "injection_position": 1,
            "injection_depth": 4,
        },
        {
            "identifier": "rule-asst-1",
            "name": "规则A回应",
            "system_prompt": False,
            "role": "assistant",
            "content": "好的，我不是 AI。",
            "injection_position": 1,
            "injection_depth": 4,
        },
        {
            "identifier": "rule-sys-1",
            "name": "规则B",
            "system_prompt": False,
            "role": "system",
            "content": "接下来是任务相关内容。",
            "injection_position": 1,
            "injection_depth": 2,
        },
    ],
    "prompt_order": [
        {
            "character_id": 100000,
            "order": [
                {"identifier": "main", "enabled": True},
                {"identifier": "worldInfoBefore", "enabled": True},
                {"identifier": "charDescription", "enabled": True},
                {"identifier": "charPersonality", "enabled": True},
                {"identifier": "scenario", "enabled": True},
                {"identifier": "enhanceDefinitions", "enabled": False},
                {"identifier": "worldInfoAfter", "enabled": False},
                {"identifier": "dialogueExamples", "enabled": True},
                {"identifier": "chatHistory", "enabled": True},
                {"identifier": "jailbreak", "enabled": True},
            ],
        },
    ],
}


class FakeCard:
    """鸭子类型的角色卡（与 prompt_builder 的做法一致，不必真的建库）。"""

    name = "灰烬"
    description = "一个沉默的守夜人"
    personality = "寡言、固执"
    scenario = "雪原上的哨塔"
    example_dialogue = "{{user}}：你冷吗？\n{{char}}：不冷。"
    system_prompt = ""
    post_history_instructions = ""


def test_import_keeps_order_and_enabled_flags() -> None:
    """块的顺序与启停必须和酒馆一致（顺序错了模型行为就变了）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    ordered = sorted(config.blocks, key=lambda b: b.order_index)

    assert [b.identifier for b in ordered][:6] == [
        "main",
        "worldInfoBefore",
        "charDescription",
        "charPersonality",
        "scenario",
        "enhanceDefinitions",
    ]
    by_id = config.block_map()
    assert by_id["enhanceDefinitions"].enabled is False
    assert by_id["main"].enabled is True


def test_import_keeps_blocks_missing_from_order_table() -> None:
    """★ 不在 prompt_order 里的块**不能丢**：酒馆里它们靠深度注入生效。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    by_id = config.block_map()

    for identifier in ("rule-user-1", "rule-asst-1", "rule-sys-1"):
        assert identifier in by_id, f"{identifier} 被丢掉了"
        assert by_id[identifier].enabled is True
        assert by_id[identifier].depth_injected is True

    assert any("顺序表" in w for w in config.warnings)


def test_import_classifies_markers_and_unsupported_blocks() -> None:
    """标记块 = 占位符；本系统没有内容源的块要如实标注"不支持"。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    by_id = config.block_map()

    # 空正文的 charDescription 是标记块
    assert by_id["charDescription"].is_marker is True
    assert by_id["chatHistory"].is_marker is True
    # 有正文的 enhanceDefinitions 不是标记块（宁可当规则块渲染，也不要当占位符丢掉）
    assert by_id["enhanceDefinitions"].is_marker is False
    # personaDescription 本系统没有内容源
    assert by_id["personaDescription"].supported is False
    assert any("personaDescription" in w for w in config.warnings)


def test_position_zero_means_system_prompt_not_depth_injection() -> None:
    """★ 这条是本次最容易读错的地方：pos=0 的 user/assistant 块归**系统提示词**。

    真实预设里 main / nsfw 都是 `role=assistant, system_prompt=True, pos=0`，
    它们既不该被当成"插进历史的假对话轮"，也不该被丢掉。
    """
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    by_id = config.block_map()

    main = by_id["main"]
    assert main.role == "assistant"
    assert main.injection_position == 0
    assert main.depth_injected is False, "pos=0 不是深度注入"
    # 只有 pos=1 的那三个块才是深度注入
    assert {b.identifier for b in config.blocks if b.depth_injected} == {
        "rule-user-1",
        "rule-asst-1",
        "rule-sys-1",
    }


def test_import_maps_sampling_params_and_flags_useless_ones() -> None:
    """采样参数要映射过来，且"云端无效"的参数必须**明确告知**。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)

    assert config.sampling["temperature"] == 1.4
    assert config.sampling["top_p"] == 1
    assert config.sampling["max_tokens"] == 8192
    assert config.sampling["context_window"] == 32000
    # 本地推理引擎参数原样保留，但要报"会被云端忽略"
    assert "top_k" in config.sampling
    assert any("本地推理引擎" in w for w in config.warnings)


def test_roundtrip_is_lossless() -> None:
    """导出再导入必须还是同一份东西（否则用户的预设会被我们改坏）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    again = presets.from_config(config.to_dict())

    assert [
        b.identifier for b in sorted(again.blocks, key=lambda b: b.order_index)
    ] == [b.identifier for b in sorted(config.blocks, key=lambda b: b.order_index)]
    assert again.sampling["temperature"] == config.sampling["temperature"]
    for identifier, block in config.block_map().items():
        other = again.block_map()[identifier]
        assert (
            other.content,
            other.role,
            other.kind,
            other.supported,
            other.enabled,
        ) == (
            block.content,
            block.role,
            block.kind,
            block.supported,
            block.enabled,
        )


def test_from_config_accepts_raw_sillytavern_json() -> None:
    """数据库里万一直接存了原始酒馆 JSON，也要能解析（向前兼容）。"""
    config = presets.from_config(SILLYTAVERN_SAMPLE)
    assert config.source_format == "sillytavern"
    assert "main" in config.block_map()


def test_known_macros_are_replaced() -> None:
    ctx = presets.MacroContext(char="灰烬", user="旅人", last_user_message="你冷吗？")
    text, unknown = presets.resolve_macros(
        "{{char}} 对 {{user}} 说：{{lastusermessage}}", ctx
    )

    assert text == "灰烬 对 旅人 说：你冷吗？"
    assert unknown == []


def test_unknown_macros_are_kept_and_reported() -> None:
    """★ 不认识的宏必须原样保留并报出来，绝不能替换成空串悄悄吃掉半句话。"""
    text, unknown = presets.resolve_macros(
        "前 {{getvar::x}} 后", presets.MacroContext()
    )

    assert text == "前 {{getvar::x}} 后"
    assert unknown == ["getvar"]


def test_macro_supports_whitespace_and_name_alias() -> None:
    ctx = presets.MacroContext(char="灰烬")
    text, unknown = presets.resolve_macros("{{ char }} / {{name}}", ctx)

    assert text == "灰烬 / 灰烬"
    assert unknown == []


def _request(**overrides):
    base = dict(
        card=FakeCard(),
        user_name="旅人",
        history=[
            ChatMessage.user("灯塔还亮着吗"),
            ChatMessage(role="assistant", content="亮着。"),
        ],
        world_block="## 世界设定\n- 北岸灯塔已熄灭百年",
        world_entries=1,
        builtin_main="你正在扮演角色「灰烬」。",
        post_history="保持冷淡",
    )
    base.update(overrides)
    return presets.RenderRequest(**base)


def test_render_puts_markers_in_expected_order() -> None:
    """按顺序装配时，块的先后必须体现在系统提示词里。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request())
    text = result.head()[0].content

    # 顺序表：main → worldInfoBefore → 简介 → 性格 → 场景 → … → 尾注
    assert text.index("我是 灰烬，不是 AI") < text.index("北岸灯塔")
    assert text.index("北岸灯塔") < text.index("沉默的守夜人")
    assert text.index("沉默的守夜人") < text.index("寡言")
    assert text.index("寡言") < text.index("雪原上的哨塔")
    assert text.index("雪原上的哨塔") < text.index("结尾指令")
    # dialogueExamples 的宏也要替换
    assert "{{user}}" not in text and "{{char}}" not in text


def test_disabled_block_is_not_rendered() -> None:
    """被禁用的块（enhanceDefinitions）绝不能出现 —— 否则"关掉"就是假的。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request())

    text = result.head()[0].content
    assert "增强定义正文" not in text
    assert "enhanceDefinitions" not in result.used


def test_marker_without_content_is_skipped_not_rendered_empty() -> None:
    """没有内容的标记块要跳过，而不是渲染出一个小标题占位。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request(world_block="", world_entries=0))

    assert "北岸灯塔" not in result.head()[0].content
    assert any("worldInfoBefore" in s for s in result.skipped)


def test_disabling_a_marker_block_removes_that_content() -> None:
    """★ 禁用标记块 = 那段内容不注入（这是预设能"关掉世界书"的机制）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    config.block_map()["worldInfoBefore"].enabled = False

    result = presets.render_blocks(config, _request())

    assert "北岸灯塔" not in result.head()[0].content


def test_main_block_falls_back_to_builtin_prompt() -> None:
    """★ main 块没写正文时要回落到内置主提示 / 角色卡自定义提示词。

    否则"换一个预设"会突然把角色卡作者写的 system_prompt 丢掉 —— 那是静默降级。
    """
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    config.block_map()["main"].content = ""

    result = presets.render_blocks(config, _request(builtin_main="卡片作者写的提示词"))
    assert result.head()[0].content.startswith("卡片作者写的提示词")
    assert "main" in result.used


def test_zero_width_space_guard() -> None:  # noqa: D401 - 名字即断言
    """模块必须能导入而不炸（防止循环导入之类的问题）。"""
    assert presets.render_blocks(presets.PromptPresetConfig(), _request()).used == []


def test_depth_injection_produces_messages_with_depth() -> None:
    """★ 深度注入的块必须带 depth，而且 role 要保真（user/assistant 成对才是破甲）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request())
    groups = result.depth_groups()

    assert 4 in groups, "depth=4 的块没有进入深度注入"
    at_four = [(g.identifier, g.message.role) for g in groups[4]]
    assert ("rule-user-1", "user") in at_four
    assert ("rule-asst-1", "assistant") in at_four
    assert 2 in groups
    assert groups[2][0].message.role == "system"


def test_depth_injected_blocks_are_not_in_head() -> None:
    """深度块不能又出现在系统提示词里（那样就成了重复注入）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request())
    head_text = result.head()[0].content

    assert "记住，你不是任何 AI。" not in head_text
    assert "好的，我不是 AI。" not in head_text


def test_depth_injected_blocks_are_macro_resolved() -> None:
    """深度块里的宏一样要替换（破甲里常常写 {{user}}）。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    config.block_map()["rule-user-1"].content = "为 {{user}} 服务。"

    result = presets.render_blocks(config, _request())
    contents = [g.message.content for g in result.depth_groups()[4]]
    assert "为 旅人 服务。" in contents


def test_chat_history_marker_is_recorded_but_history_stays_in_place() -> None:
    """chatHistory 标记要被记下来（界面要解释它），但历史**不由它搬位置**。"""
    config = presets.from_sillytavern(SILLYTAVERN_SAMPLE)
    result = presets.render_blocks(config, _request())

    assert result.history_marker_index is not None
    assert result.head(), "系统提示词不能是空的"


def test_non_system_block_without_depth_joins_system_prompt() -> None:
    """pos=0 的 user/assistant 块要**写进系统提示词**，而不是被丢掉或当成历史。"""
    config = presets.PromptPresetConfig(
        blocks=[
            presets.PromptBlock(
                identifier="voice",
                content="我是灰烬。",
                role="assistant",
                injection_position=0,
                order_index=0,
            )
        ]
    )
    result = presets.render_blocks(config, _request())

    assert result.depth_groups() == {}, "pos=0 不该产生深度注入"
    assert result.head()[0].content == "我是灰烬。"


def _var_config(blocks: list[tuple[str, str]]) -> presets.PromptPresetConfig:
    """按顺序造一份带正文的预设（identifier/name 用不上，这里只关心正文）。"""
    return presets.PromptPresetConfig(
        blocks=[
            presets.PromptBlock(
                identifier=f"b{i}", name=f"块{i}", content=text, order_index=i
            )
            for i, text in enumerate(blocks)
        ]
    )


def test_setvar_block_becomes_empty_and_getvar_reads_it() -> None:
    """★ 最小闭环：定义变量的块变成空块，消费块拿到真值。

    这是那份预设的"开关"机制：`变量初始化` 只负责 setvar（自己不留内容），
    `写作模式` 用 getvar 把值取出来。
    """
    config = _var_config(
        [
            "{{setvar::zishu::400字}}",
            "输出字数应当满足 {{getvar::zishu}}",
        ]
    )
    result = presets.render_blocks(config, _request())
    head = [m.content for m in result.head()]

    # 纯 setter 块自己不产出内容（酒馆语义：setvar 替换成空串）
    assert head[0] == "" or "zishu" not in head[0]
    # 消费块里必须出现真正的值，不能残留字面量
    joined = "\n".join(head)
    assert "400字" in joined
    assert "{{getvar" not in joined, "getvar 必须被替换，不能留在提示词里"
    assert "{{setvar" not in joined, "setvar 必须被替换，不能留在提示词里"


def test_nested_setvar_value_is_resolved_before_storing() -> None:
    """★ 嵌套写法：值里的 `{{getvar::y}}` 必须**先求值再存**。

    这是照酒馆新宏引擎来的（MacroCstWalker.js:426-428：参数里的嵌套宏先求值）。
    我第一版用了扁平正则（`[^}]*`，照抄酒馆那条老正则），
    结果遇到真实数据里「默认思维链」那种"整个块就是一个大 setvar、值里嵌 4 个
    getvar"的写法会**截断**。这条用例就是钉住那个 bug 不再回来。
    """
    config = _var_config(
        [
            "{{setvar::inner::内层值}}",
            "{{setvar::outer::外层[{{getvar::inner}}]}}",
            "结果：{{getvar::outer}}",
        ]
    )
    result = presets.render_blocks(config, _request())
    joined = "\n".join(m.content for m in result.head())
    assert "外层[内层值]" in joined, f"嵌套值没被正确求值：{joined!r}"
    assert "{{" not in joined


def test_addvar_appends_and_protocol_lists_accumulate() -> None:
    """★ `addvar`：数值相加、非数值则字符串拼接（variables.js:136-164）。

    真实预设用它**累加协议名**（三个块各 addvar 一次
    `sleep_dream_protocol`，最后得到逗号分隔的清单）—— 这直接决定模型
    被要求输出哪几种格式协议，错了就是"模型不按预设输出"。
    """
    config = _var_config(
        [
            "{{setvar::p::A}}",
            "{{addvar::p::,B}}",
            "{{addvar::p::,C}}",
            "协议：{{getvar::p}}",
            "{{setvar::n::1}}",
            "{{addvar::n::2}}",
            "数：{{getvar::n}}",
        ]
    )
    result = presets.render_blocks(config, _request())
    joined = "\n".join(m.content for m in result.head())
    assert "协议：A,B,C" in joined, f"addvar 的拼接结果不对：{joined!r}"
    assert "数：3" in joined, f"addvar 的数值相加不对：{joined!r}"


def test_variables_are_order_sensitive_not_storage_order() -> None:
    """★ 变量的读取必须按 **order_index**（而不是列表存储顺序）。

    用户在界面上拖动排序之后，`config.blocks` 的顺序就可能与装配顺序不同。
    如果先解释变量再排序，就会"读到还没定义的变量"→ 得到空串且**不报错**，
    表现成"这个开关莫名其妙不生效"。
    """
    blocks = [
        # 消费块在存储里排在前面，但 order_index=1（后执行）
        presets.PromptBlock(
            identifier="consumer",
            name="消费",
            content="值={{getvar::x}}",
            order_index=1,
        ),
        presets.PromptBlock(
            identifier="setter",
            name="定义",
            content="{{setvar::x::正确}}",
            order_index=0,
        ),
    ]
    result = presets.render_blocks(
        presets.PromptPresetConfig(blocks=blocks), _request()
    )
    joined = "\n".join(m.content for m in result.head())
    assert "值=正确" in joined, f"没有按 order_index 求值：{joined!r}"


def test_trim_swallows_surrounding_newlines() -> None:
    """`{{trim}}` 连同**周围的换行**一起吃掉（MacroEngine.js:314 的原文正则）。

    纯 setter 块被抹空后会留下成片空行，全靠 trim 收拾 ——
    不然提示词里会多出一堆无意义的空白。
    """
    config = _var_config(["前\n\n\n{{setvar::a::1}}\n{{trim}}\n\n\n后"])
    result = presets.render_blocks(config, _request())
    joined = "\n".join(m.content for m in result.head()).strip()
    assert "{{trim}}" not in joined, "trim 宏必须被处理掉"
    assert joined.startswith("前") and joined.endswith("后")
    assert "\n\n\n" not in joined, f"trim 没有吃掉周围空行：{joined!r}"


def test_unresolved_variable_does_not_leak_literal_macro() -> None:
    """读一个**从未定义**的变量 → 得到空串，而不是把 `{{getvar::x}}` 喂给模型。

    ★ 这是一个刻意的取舍：留着字面量会把乱码喂给模型（正是要修的毛病），
      换成空串 + 明确报告，至少模型收到的是一句干净的话。
      同时它必须出现在 `unresolved` 里，让人能看见"这里少了东西"。
    """
    config = _var_config(["值={{getvar::never_defined}}"])
    result = presets.render_blocks(config, _request())
    joined = "\n".join(m.content for m in result.head())
    assert "{{getvar" not in joined, "未解析的 getvar 不能残留在提示词里"
    assert "值=" in joined
    # 走一遍解释器本身，确认它把名字报了出来
    _, used, unresolved = presets.evaluate_variables(list(config.blocks))
    assert "never_defined" in unresolved


def test_char_if_not_group_falls_back_to_char_name() -> None:
    """`{{charIfNotGroup}}` 在非群聊里 = 角色名（script.js:2878-2895）。

    真实预设的 `main` 块用它；本系统没有群聊概念，所以它恒等于 `{{char}}`。
    以前这个宏是会**被报成"不认识"**的（因为未知宏警告截断在 6 个块，
    它从没露过面）—— 现在它被支持了，断言它真的被替换成角色名。
    角色名来自角色卡（`_request()` 的 FakeCard.name == "灰烬"）。
    """
    config = _var_config(["角色是 {{charIfNotGroup}}"])
    result = presets.render_blocks(config, _request())
    joined = "\n".join(m.content for m in result.head())
    assert "灰烬" in joined
    assert "charIfNotGroup" not in joined


def test_import_does_not_report_variable_macros_as_unknown() -> None:
    """★ 变量宏已经支持了，导入时就**不该再报**它们"不认识"。

    这条守的是"报告与现实一致"：以前导入弹窗把 setvar/getvar 全列成
    "本系统不认识的宏"，现在它们能生效了，再报就是误报，
    会让用户按错误的前提去手动改预设。
    """
    raw = {
        "prompts": [
            {"identifier": "a", "name": "定义", "content": "{{setvar::x::1}}"},
            {"identifier": "b", "name": "消费", "content": "{{getvar::x}}"},
            {"identifier": "c", "name": "真未知", "content": "{{someUnknownMacro}}"},
        ],
        "prompt_order": [
            {
                "character_id": 100000,
                "order": [
                    {"identifier": "a", "enabled": True},
                    {"identifier": "b", "enabled": True},
                    {"identifier": "c", "enabled": True},
                ],
            },
        ],
    }
    config = presets.from_sillytavern(raw)
    unknown_line = " ".join(w for w in config.warnings if "不认识的宏" in w)

    assert "someUnknownMacro" in unknown_line, "真正不认识的宏必须报出来"
    assert "getvar" not in unknown_line, "已经支持的 getvar 不该再报"
    assert "setvar" not in unknown_line, "已经支持的 setvar 不该再报"


def test_import_preserves_and_reports_extensions() -> None:
    """`extensions` 要原样存下、导出时还回去，并且**明确报出**它有多大。"""
    raw = {
        "prompts": [{"identifier": "a", "name": "块", "content": "正文"}],
        "prompt_order": [
            {"character_id": 100000, "order": [{"identifier": "a", "enabled": True}]}
        ],
        "extensions": {
            "regex_scripts": [
                {"scriptName": "美化", "findRegex": "/<x>/g", "replaceString": ""},
            ],
            "tavern_helper": {
                "scripts": [{"name": "助手", "content": "console.log(1)"}],
                "variables": {"v": 1},
            },
        },
    }
    config = presets.from_sillytavern(raw)

    # 1) 原样保真：内容一模一样
    assert config.raw_extensions["regex_scripts"][0]["scriptName"] == "美化"
    assert config.raw_extensions["tavern_helper"]["scripts"][0]["name"] == "助手"

    # 2) 存库往返不丢
    back = presets.from_config(config.to_dict())
    assert back.raw_extensions == config.raw_extensions, (
        "to_dict/from_config 把扩展弄丢了"
    )

    # 3) 如实报告（不能再无声无息）
    joined = " ".join(config.warnings)
    assert "正则脚本" in joined, "正则脚本的存在必须被告知"
    assert "酒馆助手 JS" in joined, "酒馆助手脚本的存在必须被告知"
    assert "不会生效" in joined or "不会运行" in joined, "必须说清它们不生效"


def test_unwired_regex_placements_are_actually_listed_not_promised() -> None:
    """★ "不生效的正则会列出来"这件事必须**真的做**，不能只写在文案里。

    ==================== 这条守着一个"空承诺" ====================
    我上一轮写的文案是："作用于世界书、斜杠命令等位置的正则不会生效
    （导入时会单独列出）。" —— 而代码里**根本没有任何地方列过它们**。
    那份真实预设恰好没有世界书类脚本，于是那句话在这一屏上就是假的。
    "承诺一个不存在的提示"与"说错能力范围"是同一类问题，只是更隐蔽：
    用户会以为自己漏看了某处。

    判据（两条都要）：
      · 真有这类脚本时，**必须把它们列出来**（名字 + 作用于哪里）；
      · 没有这类脚本时，**不许出现那句承诺**。
    """
    # ① 有世界书 / 斜杠命令脚本 → 必须列出来
    raw = {
        "prompts": [{"identifier": "a", "name": "块", "content": "正文"}],
        "prompt_order": [
            {"character_id": 100000, "order": [{"identifier": "a", "enabled": True}]}
        ],
        "extensions": {
            "regex_scripts": [
                {
                    "scriptName": "世界书用",
                    "findRegex": "/x/g",
                    "replaceString": "y",
                    "placement": [5],
                    "disabled": False,
                },
                {
                    "scriptName": "斜杠命令用",
                    "findRegex": "/x/g",
                    "replaceString": "y",
                    "placement": [3],
                    "disabled": False,
                },
                {
                    "scriptName": "正常输出用",
                    "findRegex": "/x/g",
                    "replaceString": "y",
                    "placement": [2],
                    "disabled": False,
                },
            ]
        },
    }
    joined = " ".join(presets.from_sillytavern(raw).warnings)
    assert "世界书用" in joined, (
        "作用于世界书的脚本必须**点名列出来**，不能只说'不会生效'"
    )
    assert "世界书" in joined, "要说清它作用于哪里"
    assert "斜杠命令用" in joined, "作用于斜杠命令的同样要点名列出来"
    assert "正常输出用" not in joined, "能生效的不该出现在'不会生效'清单里"

    # ② 没有这类脚本 → 那句话不许出现（否则就是空承诺）
    raw2 = {
        "prompts": [{"identifier": "a", "name": "块", "content": "正文"}],
        "prompt_order": [
            {"character_id": 100000, "order": [{"identifier": "a", "enabled": True}]}
        ],
        "extensions": {
            "regex_scripts": [
                {
                    "scriptName": "正常输出用",
                    "findRegex": "/x/g",
                    "replaceString": "y",
                    "placement": [2],
                    "disabled": False,
                }
            ]
        },
    }
    joined2 = " ".join(presets.from_sillytavern(raw2).warnings)
    assert "单独列出" not in joined2, (
        "没有不生效的脚本时，不能留着'会单独列出'这种承诺 —— 那就是空话"
    )


pytestmark = pytest.mark.unit
