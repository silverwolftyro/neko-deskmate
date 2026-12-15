"""让 Yui 查问本机编码 Agent 的活动（0.6.27）。

## 这批测试盯的四件事

1. **脱敏。** ``tool_summary`` 里是**命令原文**——``export TOKEN=xxx``
   这种就在里面，而这份摘要是要送给模型的。密钥形状与用户目录路径
   两条都要挡住。
2. **没有活动时明确说"没有"。** 让 Yui 能直接答"没有"，而不是拿着一份
   空摘要编。用户点名的验收项：误报和漏报在这个工具上一样贵。
3. **只报类别，不报内容。** 和 boundary 通知同一套话——``Signal`` 没有
   能装内容的字段，那是隐私红线的结构性保证。
4. **几百字。** 再长模型会开始复述而不是概括，而用户等的是"一句话说清"。

## 一条不在这个文件里但同样重要的

``@llm_tool`` 的注册**不在** ``__neko_event_meta__`` 那套里（它挂
``__neko_llm_tool_meta__``，运行时存成 ``__llm_tool__{name}`` 动态入口）。
所以 test_smoke 那张入口集合表**不会**因为它变——那是对的，
文档原话：「带这个前缀的入口不会进入 Agent 的插件选择」。
"""

from __future__ import annotations

from types import SimpleNamespace

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.__init__ import _workspace_mode_of
from plugin.plugins.agent_deskmate.agentquery import (
    AUDIT_MAX,
    TOOL_DESCRIPTION,
    TOOL_NAME,
    TOOL_PARAMETERS,
    empty_answer,
    summarize,
)

NOW = 1_000.0
HOME = r"C:\Users\demo"


def _session(agent="claude-code", session="s1", light="running", age=10.0,
             kinds=None):
    return SimpleNamespace(
        agent=agent, session=session, light=light, last_event_at=NOW - age,
        round_kinds=dict(kinds or {"Bash": 3}), workspace=None,
    )


def _approval(rid="r1", session="s1", summary="Bash: rm -rf build/",
              state="pending", age=120.0, created=NOW):
    return {"request_id": rid, "agent": "claude-code", "session_id": session,
            "state": state, "created_at": created - age,
            "tool_name": "Bash", "tool_summary": summary,
            "working_directory": None}


def _run(sessions=(), approvals=(), notices=(), home=HOME,
         workspace_mode="dirname", audit=()):
    return summarize(sessions=list(sessions), approvals=list(approvals),
                     notices=list(notices), now=NOW, home=home,
                     workspace_mode=workspace_mode,
                     audit=list(audit))


def _decision(by="ai", decision="allow", severity="warn", rule="delete",
              reason="目标路径不存在，删除操作无实际影响，风险低",
              session="7a75d333-d30a", summary='Bash: export TOKEN=sk-abc123'):
    """一条审计行。**summary 是诱饵**——它绝不许出现在摘要里。"""
    return {"decided_by": by, "decision": decision, "severity": severity,
            "rule": rule, "reason": reason, "session_id": session,
            "tool_summary": summary, "review_risk": "low"}


# ── 1. 工具的自我描述（防误调的主杠杆）──────────────────────────────

def test_the_tool_registers_with_the_right_shape() -> None:
    """窄描述 + 只收一句 question。**这条是防误调最强的杠杆**——
    ``query_tasks`` 已经在答"在办什么"，两条工具挨得太近就会互相误调。"""
    meta = getattr(AgentDeskmatePlugin.ask_coding_agents,
                   "__neko_llm_tool_meta__", None)
    assert meta is not None, "@llm_tool 没挂上元数据"
    assert meta.name == TOOL_NAME
    # 名字要能直接拼进 callback URL 路径段
    import re
    assert re.fullmatch(r"[A-Za-z0-9_.\-]{1,64}", meta.name)
    # 描述里必须把边界说死：不抢 query_tasks 的活，也别说自己全能
    assert "闲聊不调" in TOOL_DESCRIPTION
    assert "只看得到 Claude Code" in TOOL_DESCRIPTION
    assert "query_tasks" in TOOL_DESCRIPTION
    # **还得拦住 dispatch_task，并且点名数据源**。
    # 2026-11-27 真机三轮：问「刚才」用这个工具；问「在干嘛」派任务
    # （0.6.29 加了「不要为此派任务」，没用）；再问「刚才都在干什么」
    # 又派任务，而派的活是读 ~/.claude/projects——**正是这个工具的数据源**。
    # 所以她不是更信任 dispatch_task，是不知道这工具背后已经读了什么。
    # 描述必须把数据源点名，她才知道那够不够。
    assert "不要派任务" in TOOL_DESCRIPTION
    assert ".claude" in TOOL_DESCRIPTION, "没点名数据源"
    # **必须点出"已决定的审批"这一格**（2026-11-29 真机补）。
    # 装机后问「刚才那条怎么就让它跑了」，她去了 query_tasks，答
    # "没有在办的任务啦"——3b 的能力加了、描述没改，她不知道这工具
    # 也管已经放行/拒掉的那条。0.6.27 那条教训的反面：写窄能防误调，
    # 但加了能力不补描述等于没加。
    assert "放过/拒掉" in TOOL_DESCRIPTION or "为什么被放过" in TOOL_DESCRIPTION
    assert "已决定" in TOOL_DESCRIPTION
    # 只收一句话，不收 id——主对话会话几轮就换一次，给它 id 它记不住
    assert set(TOOL_PARAMETERS["properties"]) == {"question"}
    assert TOOL_PARAMETERS["properties"]["question"]["type"] == "string"
    # question 是可选的：留空返回最近在跑的概况
    assert "required" not in TOOL_PARAMETERS


def test_role_is_none_so_surviving_a_character_switch() -> None:
    """``role=None`` = 对所有猫娘可见。换角色不该让这个工具消失。"""
    meta = getattr(AgentDeskmatePlugin.ask_coding_agents,
                   "__neko_llm_tool_meta__", None)
    assert meta.role is None


def test_the_tool_is_not_in_the_plugin_entry_set() -> None:
    """它**不该**进 ``__neko_event_meta__`` 那套。

    文档原话：「带这个前缀的入口不会进入 Agent 的插件选择，也不会提供给
    task agent，两套 API 不会混在一起」。所以 test_smoke 那张入口集合表
    不因为它变——那是设计，不是漏了什么。
    """
    meta = getattr(AgentDeskmatePlugin.ask_coding_agents,
                   "__neko_event_meta__", None)
    assert meta is None


# ── 2. 脱敏 ───────────────────────────────────────────────────────────

def test_key_shapes_in_a_command_are_redacted() -> None:
    """``tool_summary`` 里是命令原文。这份摘要送给模型，
    所以 ``export TOKEN=xxx`` 必须被打掉。"""
    text = _run(approvals=[_approval(summary="Bash: export TOKEN=sk-live-abc123")])
    assert "sk-live-abc123" not in text


def test_bearer_tokens_are_redacted() -> None:
    text = _run(approvals=[_approval(
        summary="Bash: curl -H 'Authorization: Bearer eyJhbGciOiJIUzI1'")])
    assert "eyJhbGciOiJIUzI1" not in text


def test_the_home_directory_is_replaced() -> None:
    """用户目录路径不该出现在送给模型的文本里——
    它又长又占字数，替换后摘要能多说一件事。"""
    text = _run(approvals=[_approval(
        summary=f"Bash: rm -rf {HOME}/proj/build")])
    assert HOME not in text
    assert "~" in text


def test_the_home_directory_is_replaced_in_both_slash_styles() -> None:
    text = _run(approvals=[_approval(
        summary=f"Bash: rm -rf {HOME.replace(chr(92), '/')}/proj/build")])
    assert HOME.replace("\\", "/") not in text


def test_notice_lines_are_scrubbed_too() -> None:
    """流水一样过脱敏——它是通知原文，也可能带命令。"""
    text = _run(sessions=[_session()],
                notices=["跑完了：rm -rf " + HOME + "/x",
                         "export API_KEY=sk-live-zzz"])
    assert HOME not in text
    assert "sk-live-zzz" not in text


# ── 3. 没有活动时明确说"没有" ─────────────────────────────────────────

def test_nothing_at_all_says_so_plainly() -> None:
    """让 Yui 能直接答"没有"，而不是拿着一份空摘要编。"""
    text = _run()
    assert "没有在跑" in text


def test_empty_answer_says_what_it_cannot_see() -> None:
    """空答案必须自带范围。

    2026-11-27 真机：用户问「有没有在等我」，工具答"没有"，
    而当时屏幕上排着 6 个**喵能力**的审批卡——那些走 NekoPower 委托系统，
    我们的网关看不见。答案是"限定范围内正确、作为一般回答是误导的"。

    所以空答案得说清"我看不见什么"，Yui 才不会过度泛化。
    """
    answer = empty_answer()
    assert "没有" in answer
    assert "看不见" in answer
    assert "喵能力" in answer


def test_empty_answer_stays_short() -> None:
    assert len(empty_answer()) < 80, "空答案也要短——它是要被念出来的"


def test_only_settled_approvals_counts_as_nothing() -> None:
    """已了结的不算"在等"。"""
    text = _run(approvals=[_approval(state="settled")])
    assert "没有在跑" in text
    assert "在等你" not in text


# ── 4. 内容：只报类别，不报内容 ───────────────────────────────────────

def test_sessions_carry_a_short_id_so_two_are_tellable_apart() -> None:
    """两个 claude-code 分会话，不带短 id 就读不出谁是谁。

    披露级别和 AgentHUD 卡片一样（那儿也显示 8 位），不是新泄。
    """
    text = _run(sessions=[_session(session="aaaaaaaa-aaaa"),
                          _session(session="6d62979e-bbbb")])
    assert "aaaaaaaa" in text
    assert "6d62979e" in text
    # 只要前 8 位：全串没有辨认价值，还占字数
    assert "aaaaaaaa-aaaa" not in text


def test_sessions_report_categories_only() -> None:
    text = _run(sessions=[_session(kinds={"Bash": 7, "Edit": 4})])
    assert "Claude Code 会话有活动" in text
    assert "Bash 7 次" in text
    assert "Edit 4 次" in text
    # 不该出现命令原文
    assert "rm -rf" not in text


def test_a_waiting_session_says_it_is_waiting() -> None:
    text = _run(sessions=[_session(light="waiting")])
    assert "在等人" in text


def test_an_error_session_says_so() -> None:
    text = _run(sessions=[_session(light="error")])
    assert "出事了" in text


def test_transport_failure_does_not_expose_synthetic_session_id() -> None:
    text = _run(sessions=[_session(
        agent="claude-desktop", session="__transport__:claude-desktop",
        light="error")])
    assert "claude-desktop" in text
    assert "__transport__" not in text


def test_the_light_enum_is_accepted_as_well_as_a_string() -> None:
    """真 tracker 给的是 ``Light`` 枚举，测试里给裸串——两种都要认。"""
    from plugin.plugins.agent_deskmate.progress import Light

    text = _run(sessions=[SimpleNamespace(
        agent="claude-code", session="s1", light=Light.RUNNING,
        last_event_at=NOW - 10, round_kinds={"Bash": 1}, workspace=None)])
    assert "在跑" in text


def test_idle_and_stale_sessions_are_not_listed() -> None:
    """闲着又久没动静的不列——全列出来就是浪费字数。"""
    text = _run(sessions=[_session(light="idle", age=9999)])
    assert "没有在跑" in text


def test_an_idle_but_recent_session_is_still_listed() -> None:
    """刚闲下来不久的要列——用户问"刚才在干嘛"时它正是答案。"""
    text = _run(sessions=[_session(light="idle", age=30)])
    assert "闲着" in text


def test_pending_approvals_are_listed_with_how_long() -> None:
    text = _run(sessions=[_session()],
                approvals=[_approval(summary="Bash: rm -rf build/", age=180)])
    # 带范围限定：用户问"有没有在等我"时，答案要说清是哪边的审批
    assert "1 个 Claude Code 的审批在等你" in text
    assert "3 分钟" in text


def test_the_most_recent_session_comes_first() -> None:
    """最近的在上面——用户问"刚才在干嘛"时它正是答案。

    摘要**不含会话 id**（那是给眼睛的，不是给模型的，而且占字数），
    所以按年龄串的先后断言。
    """
    text = _run(sessions=[_session(session="old", age=600),
                          _session(session="new", age=5)])
    lines = [ln for ln in text.splitlines() if ln.startswith("- claude-code")]
    assert len(lines) == 2
    assert "不到 1 分钟" in lines[0], lines[0]      # 新的在前
    assert "10 分钟" in lines[1], lines[1]


def test_the_summary_stays_short() -> None:
    """几百字。再长模型会开始复述而不是概括。"""
    from plugin.plugins.agent_deskmate.agentquery import SUMMARY_MAX

    text = _run(sessions=[_session(session=f"s{i}") for i in range(20)],
                approvals=[_approval(rid=f"r{i}", session=f"s{i}")
                           for i in range(20)],
                notices=[f"notice {i}" for i in range(50)])
    assert len(text) <= SUMMARY_MAX


# ── 5. 入口：读内存，不碰 jsonl ───────────────────────────────────────

def _plugin(*, approval=None, tracker=None, notices=(), workspace_mode=""):
    from collections import deque

    plugin = object.__new__(AgentDeskmatePlugin)
    plugin._approval = approval
    plugin._tracker = tracker
    plugin._recent_notices = deque(notices, maxlen=5)
    # 「项目名怎么给模型」那一档。空串 = 用配置默认（dirname）。
    plugin._last_config = ({"progress": {"workspace_mode": workspace_mode}}
                           if workspace_mode else {})
    return plugin


def test_the_entry_returns_an_answer_without_either_service() -> None:
    """审批和 tracker 都没起来也要答话——不能让人看到一个错。"""
    import asyncio

    plugin = _plugin()
    result = asyncio.run(plugin.ask_coding_agents(question="在干嘛"))
    assert result.is_ok()
    assert "没有" in result.value["answer"]


def test_the_entry_reports_what_the_tracker_knows() -> None:
    import asyncio

    plugin = _plugin(tracker=SimpleNamespace(
        sessions=lambda: [_session(kinds={"Bash": 2})]))
    result = asyncio.run(plugin.ask_coding_agents(question=""))
    assert result.is_ok()
    assert "Bash 2 次" in result.value["answer"]


def test_the_entry_ignores_the_question_text() -> None:
    """``question`` 收下来但不解析——那是模型的事。

    在这儿做意图判断就等于再造一个路由器，而误判的代价是 Yui 答非所问。
    """
    import asyncio

    plugin = _plugin(tracker=SimpleNamespace(
        sessions=lambda: [_session(kinds={"Bash": 2})]))
    a = asyncio.run(plugin.ask_coding_agents(question="我的 CC 刚才在干嘛"))
    b = asyncio.run(plugin.ask_coding_agents(question="喵能力在办什么"))
    assert a.value["answer"] == b.value["answer"]


def test_the_entry_accepts_no_arguments_at_all() -> None:
    """``question`` 是可选的：模型可能直接调一个空参。"""
    import asyncio

    plugin = _plugin(tracker=SimpleNamespace(sessions=lambda: []))
    result = asyncio.run(plugin.ask_coding_agents())
    assert result.is_ok()
    assert "没有" in result.value["answer"]


# ── K 条：「在等你」必须活着走出摘要（2026-11-28）─────────────────────
#
# 深审 K 条原文：「摘要顺序是会话、待审批、最近发生，总长上限 400 字。
# 有 4–5 个会话时，用户最想知道的『有没有在等我』会被 text[:399] 截掉。」
#
# 而"有没有在等我"恰恰是这个工具存在的理由——用户点它就是问这个。

LONG_SUMMARY = "Bash: " + "x" * 90


def _many_sessions(n):
    return [_session(session=f"s{i}", kinds={"Bash": 3, "Edit": 2})
            for i in range(n)]


def test_pending_approvals_come_first() -> None:
    """待审批排最前。原顺序是会话 → 待审批 → 最近发生。"""
    text = _run(sessions=_many_sessions(5),
                approvals=[_approval(summary=LONG_SUMMARY)])
    assert text.index("在等你") < text.index("会话有活动")


def test_pending_survives_a_crowded_summary() -> None:
    """5 个会话 + 长摘要 + 流水，也不许把「在等你」顶出 400 字。"""
    text = _run(sessions=_many_sessions(5),
                approvals=[_approval(summary=LONG_SUMMARY),
                           _approval(summary=LONG_SUMMARY)],
                notices=["claude-code 这一轮跑完了"] * 5)
    assert "在等你" in text
    assert "已等" in text
    # 每个会话自己那一行也被行级截断，不许把别段挤出去
    for line in text.splitlines():
        assert len(line) <= 121, line[:60]


def test_a_single_long_section_cannot_starve_the_others() -> None:
    """只有会话、没有待审批时，会话段照样完整（不是被谁抢了）。"""
    text = _run(sessions=_many_sessions(5))
    assert "会话有活动" in text
    assert "Bash 3 次" in text


# ── 项目名披露：默认给末级目录名，更严的档只说「项目 A」───────────────
#
# 深审 K 条把这标成「可能」：家目录替换成 `~` 之后，**项目目录名照旧
# 原样送给云端模型**。用户 2026-11-28 定调：默认保留——没有目录名，
# Yui 根本说不出「你在弄哪个项目」，功能废一半；但要**写明会送**，
# 并且给一个更严的开关。

HOME = r"C:\Users\demo"


def _session_with_workspace(workspace, session="s1"):
    return SimpleNamespace(
        agent="claude-code", session=session, light="running",
        last_event_at=NOW - 10, round_kinds={"Bash": 3}, workspace=workspace,
    )


def test_the_project_name_reaches_the_model_by_default() -> None:
    """默认给末级目录名——用户问的就是"我在弄哪个项目"。"""
    text = _run(sessions=[_session_with_workspace(
        r"C:\Users\demo\work\agent_deskmate")], home=HOME)
    assert "agent_deskmate" in text


def test_only_the_last_level_is_sent() -> None:
    """只给最后一级。中间那几级（work / 用户名）对"哪个项目"没有信息量，
    却把盘布局一起送出去——深审点的正是这个。"""
    text = _run(sessions=[_session_with_workspace(
        r"C:\Users\demo\work\agent_deskmate")], home=HOME)
    assert "work" not in text.replace("agent_deskmate", "")
    assert HOME not in text


def test_the_strict_mode_says_project_a_instead() -> None:
    """label 档：一个字节的真实目录名都不给。"""
    text = _run(sessions=[_session_with_workspace(
        r"C:\Users\demo\work\agent_deskmate")], home=HOME,
        workspace_mode="label")
    assert "agent_deskmate" not in text
    assert "项目 A" in text


def test_the_strict_mode_keeps_one_label_per_project() -> None:
    """同一轮里同一个项目必须是同一个字母——模型要靠它归并。"""
    text = _run(sessions=[
        _session_with_workspace(r"C:\Users\demo\work\aaa", session="s1"),
        _session_with_workspace(r"C:\Users\demo\work\bbb", session="s2"),
        _session_with_workspace(r"C:\Users\demo\work\aaa", session="s3"),
    ], home=HOME, workspace_mode="label")
    assert "项目 A" in text and "项目 B" in text
    assert "项目 C" not in text
    assert "aaa" not in text and "bbb" not in text


def test_the_default_mode_is_dirname() -> None:
    """默认档的名字钉在这儿——改它等于改披露面。"""
    assert _workspace_mode_of(None) == "dirname"
    assert _workspace_mode_of({}) == "dirname"
    assert _workspace_mode_of({"progress": {}}) == "dirname"


def test_a_broken_mode_falls_back_to_the_default() -> None:
    """坏值退回默认档。**刻意不退到更严的那档**：猜松了才是泄，
    而这一档是披露宽严，按最常用的走，让人自己在配置里看见它。"""
    assert _workspace_mode_of({"progress": {"workspace_mode": "nonsense"}}) == "dirname"
    assert _workspace_mode_of({"progress": {"workspace_mode": "LABEL"}}) == "label"


def test_the_mode_is_read_from_the_progress_section() -> None:
    assert _workspace_mode_of({"progress": {"workspace_mode": "label"}}) == "label"
    # 不在 debug 段——那是开发期开关，不是披露宽严
    assert _workspace_mode_of({"debug": {"workspace_mode": "label"}}) == "dirname"


def test_no_workspace_means_no_project_name() -> None:
    """拿不到工作目录就别提项目——不猜。"""
    text = _run(sessions=[_session_with_workspace("")], home=HOME)
    assert "· ·" not in text


# ── 方向三 3b：最近的放行/拒绝决定（2026-11-29） ────────────────────────
#
# 回答"刚才那条怎么就让它跑了"。在此之前这个工具只能答"在跑/在等/刚发生"，
# 事后追问没有入口。大小姐在群里补了两条约束，都在这儿钉着：
#   ① 只回「谁决定的 / 什么档 / 凭什么」，**不给原命令**
#   ② 主语必须是 decided_by——否则会把 AI/规则放行说成用户自己点的


def test_recent_decisions_show_up_in_the_summary() -> None:
    text = _run(audit=[_decision()])
    assert "最近的放行/拒绝决定" in text
    assert "自动审查档允许了" in text
    assert "warn/delete" in text


def test_the_command_summary_is_scrubbed_not_dropped() -> None:
    """命令摘要**给，但密钥形状必须被打掉**。

    这条测试**改过一次口径**，把缘故记在这儿免得再改错：

    2026-11-29 第一版断言"命令一个字都不许出现"，依据是大小姐那句
    「只回谁决定的/什么档/凭什么，命令摘要照走现有脱敏，不给原命令」——
    我把"不给原命令"读成了"不要命令"。

    但"照走现有脱敏"这句话只在**包含**摘要时才有意义，不然何必提脱敏。
    而且同一份摘要里「**待决**」那段从 0.6.27 起一直在给脱敏后的命令
    （走同一个 ``_scrub``）。已决这段不给并没减少真实泄露——同一个模型、
    同一套脱敏、同一份摘要——买到的只是不一致。用户当场撞到：
    问"刚才那条是什么"，Yui 答不出命令。

    所以现在钉的是：**命令在，密钥形状不在**。
    """
    text = _run(audit=[_decision(
        summary='Bash: export TOKEN=sk-abc123 && rm -rf build/')])
    assert "rm -rf build/" in text, "命令摘要没给"
    assert "sk-abc123" not in text, "密钥形状漏出去了"
    assert "***" in text, "脱敏标记没出现"


def test_the_decided_line_matches_the_pending_lines_scrubbing() -> None:
    """两段用同一套脱敏——别出现"待决给、已决不给"这种分裂。"""
    from plugin.plugins.agent_deskmate.agentquery import _scrub
    home = "C:\\Users\\demo"
    raw = 'Bash: export TOKEN=sk-abc123 && rm -rf build/'
    scrubbed = _scrub(raw, home)
    assert "sk-abc123" not in scrubbed
    assert "rm -rf build/" in scrubbed
    # 待决段与已决段调的是同一个函数，所以两者必然一致
    pending_text = _run(approvals=[_approval(summary=raw)], home=home)
    decided_text = _run(audit=[_decision(summary=raw)], home=home)
    assert "rm -rf build/" in pending_text
    assert "rm -rf build/" in decided_text
    assert "sk-abc123" not in pending_text and "sk-abc123" not in decided_text


def test_an_ai_allow_is_not_attributed_to_the_user() -> None:
    """大小姐点名的那个坑：自动放行被写成「你」，Yui 就会照着答错。

    G 条（0.6.31）在面板侧修过这件事；这里复用同一套判据，不另写一份。
    """
    text = _run(audit=[_decision(by="ai", decision="allow")])
    assert "自动审查档允许了" in text
    assert "你允许了" not in text


def test_a_rule_allow_names_the_rule_not_the_user() -> None:
    """规则放行的主语是「你之前点的规则」——那也是用户点的，但不是这一次。"""
    text = _run(audit=[_decision(by="rule", decision="allow")])
    assert "你之前点的规则允许了" in text


def test_expiry_is_not_written_as_a_refusal() -> None:
    """规格 §2 硬规则 1：到期只标记，不发任何决定、**不记成拒绝**。"""
    text = _run(audit=[_decision(by="expired", decision=None,
                                 reason="到期无人决定；宿主已自行处理")])
    assert "到期未决定" in text
    assert "你拒绝" not in text
    assert "你未决定" not in text


def test_the_expiry_line_is_not_doubled_up() -> None:
    """**这条钉一个真机撞出来的病句。**

    ``_DECIDED_BY_OUTCOME`` 那句本身就是结论（「到期未决定」），再接一个
    动词会拼出「到期未决定没有决定了」。2026-11-29 拿真机审计数据跑一遍
    当场撞见——而规格 §2 硬规则 1「到期不记成拒绝」也会被这句病句搅浑。
    """
    text = _run(audit=[_decision(by="expired", decision=None)])
    assert "到期未决定没有决定" not in text
    assert "到期未决定（" in text      # 结论后面直接跟档位，不夹动词


def test_a_host_timeout_is_not_a_refusal_either() -> None:
    """回填断开同理：它没送出任何决定，不是用户拒的。"""
    text = _run(audit=[_decision(by="host_timeout", decision=None,
                                 reason="回填时连接断开")])
    assert "回填时连接断开，没送出去" in text
    assert "没有决定了" not in text


def test_a_deny_is_attributed_correctly() -> None:
    text = _run(audit=[_decision(by="user", decision="deny",
                                 reason="用户在 N.E.K.O 里点了按钮")])
    assert "你拒绝了" in text


def test_the_newest_decisions_are_the_ones_returned() -> None:
    """``audit`` 是**最新在前**（``audit_rows()`` 的顺序），取前几条。

    写成 ``[-N:]`` 会拿到最旧的 N 条——那正好是最不该看的。
    构造：正好 ``AUDIT_MAX`` 条新的 + 1 条旧的，旧的必须被截掉。
    """
    rows = [_decision(session=f"n{i}", reason=f"新{i}")
            for i in range(AUDIT_MAX)]
    rows.append(_decision(session="o0", reason="旧0"))
    text = _run(audit=rows)
    # 第 AUDIT_MAX 新的那条仍在（它是名单最后一位）
    assert f"新{AUDIT_MAX - 1}" in text
    # 再旧的那条被截掉
    assert "旧0" not in text


def test_the_reason_is_scrubbed_like_everything_else() -> None:
    """理由是模型生成的自由文本，可能带路径——照样过 ``_scrub``。

    家目录换成 ``~`` 之后**分隔符原样保留**（``_scrub`` 只换前缀，
    不改路径风格），所以这里是 ``~\\secret-project``。
    """
    text = _run(audit=[_decision(
        reason=rf"要删的东西在 {HOME}\secret-project 里")])
    assert r"~\secret-project" in text
    assert HOME not in text


def test_no_audit_means_no_section() -> None:
    """没有审计就不编一段——空摘要比假摘要好。"""
    text = _run()
    assert "最近的放行/拒绝决定" not in text


def test_rows_without_a_decider_are_skipped() -> None:
    """没有 decided_by 的行答不了"谁决定的"，跳掉而不是猜一个主语。"""
    text = _run(audit=[{"decision": "allow", "reason": "x"}])
    assert "最近的放行/拒绝决定" not in text
