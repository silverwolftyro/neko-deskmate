"""AgentHUD 任务卡（0.6.26）——照着使魔任务 HUD 的形状，按会话分组。

## 这批测试盯的是什么

第一版把待决审批**平铺成一列**，只回答"有几件在等我"。用户在 2026-11-27
拿了官方使魔任务 HUD 的截图（那才是真正的原本），结构是**任务才是单位、
提问挂在任务下面**——同时回答"谁在跑、在跑什么、跑了多久"。
这一版照那个形状重做，所以测试重点从"列表对不对"变成"分组对不对"：

1. **按 (agent, session) 分组**，两边的会话都进来（tracker 知道谁在跑，
   快照知道谁在等）。只显示有待决的会把这个面板退化回待办清单——
   那正是第一版的问题。
2. **每个按钮的 id 带上 request_id。** ``actions`` 是字典，两条审批共用
   "allow_once" 会互相覆盖，屏幕上只有一个能点。
3. **闲着又久没动静的会话不占版面**，但在跑的、在等的、出事的都留。
4. **没有输入框**——官方那个「补一句」是原生 React 组件的能力，
   我们的 html_card 是禁脚本 iframe + 固定 JSON args。
"""

from __future__ import annotations

import re
from dataclasses import replace
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate.tracker import RecentAction
from plugin.plugins.agent_deskmate.waiting_view import (
    IDLE_AFTER_SECONDS,
    MAX_SESSIONS,
    TITLE,
    WAITING_CSS,
    WaitingState,
    _card_action_id,
    _elapsed,
    _session_html,
    build_waiting_actions,
    build_waiting_html,
    build_waiting_summary,
    format_tool_names,
    normalize_hub_detail_options,
    normalize_hub_intent_mode,
    normalize_hub_tool_name_mode,
    session_cards,
)

NOW = 1_000.0


def _session(agent="claude-code", session="s1", light="running",
             age=10.0, kinds=None, workspace=r"D:\work\proj",
             open_actions=None, rounds=1, session_title="",
             intent_user_task="", intent_agent_lead="", recent_actions=None,
             stage_task="", expected_task="", stage_kind=""):
    return SimpleNamespace(
        agent=agent, session=session, light=light,
        last_event_at=NOW - age,
        round_kinds=dict(kinds or {"Bash": 3}),
        workspace=workspace,
        session_title=session_title,
        intent_user_task=intent_user_task,
        intent_agent_lead=intent_agent_lead,
        stage_task=stage_task,
        expected_task=expected_task,
        stage_kind=stage_kind,
        # 这两个字段驱动人话活动与完成状态。
        # 默认给 rounds=1（真跑完过一轮），不然新测试会掉进"从没跑过"那一支。
        open_actions=dict(open_actions or {}),
        recent_actions=list(recent_actions or []),
        rounds=rounds,
    )


def _approval(request_id="r1", agent="claude-code", session="s1",
              summary="Bash: rm -rf build/", working=r"D:\work\proj",
              state="pending", age=60.0, risk="notice", command_length=20,
              action_class="recoverable", tool_name="Bash", plan=""):
    return {
        "request_id": request_id, "agent": agent, "session_id": session,
        "state": state, "created_at": NOW - age,
        "tool_name": tool_name, "tool_summary": summary, "plan": plan,
        "working_directory": working,
        # 真实快照一直带这三个（``PendingApproval.as_dict``）。老夹具漏了它们，
        # 于是"面板上看不见风险"这件事在测试里全绿。
        "risk": risk, "command_length": command_length,
        "action_class": action_class,
    }


def _cards(approvals=(), sessions=(), now=NOW, intent_mode="stage",
           tool_name_mode="original", detail_options=None,
           show_recent_behavior=False):
    return session_cards(
        approvals=list(approvals), sessions=list(sessions), now=now,
        intent_mode=intent_mode, tool_name_mode=tool_name_mode,
        detail_options=detail_options,
        show_recent_behavior=show_recent_behavior)


def _state(cards, notices=()):
    return WaitingState(cards=tuple(cards), notices=notices)


# ── 1. 分组 ────────────────────────────────────────────────────────────

def test_pending_approvals_group_by_session() -> None:
    cards = _cards(
        approvals=[_approval("r1", session="s1"),
                   _approval("r2", session="s1"),
                   _approval("r3", session="s2")],
        sessions=[_session(session="s1"), _session(session="s2")],
    )
    assert len(cards) == 2
    by_session = {c.session: c for c in cards}
    assert len(by_session["s1"].approvals) == 2
    assert len(by_session["s2"].approvals) == 1


def test_a_running_session_with_nothing_pending_still_shows() -> None:
    """在跑但没待决的是大多数。只显示有待决的就把面板退化回待办清单——
    那正是第一版的问题，也是官方那张图不是那样的原因。"""
    cards = _cards(sessions=[_session(session="s1", light="running")])
    assert len(cards) == 1
    assert cards[0].approvals == ()
    assert cards[0].status == "running"


def test_a_session_only_in_the_snapshot_still_shows() -> None:
    """tracker 没见过但它在等：仍要显示，状态按"在等"算，不假装知道更多。"""
    cards = _cards(approvals=[_approval("r1", session="ghost")], sessions=[])
    assert len(cards) == 1
    assert cards[0].session == "ghost"
    assert cards[0].status == "waiting"
    assert len(cards[0].approvals) == 1
    assert cards[0].workspace == r"D:\work\proj"
    markup = build_waiting_html(WaitingState(
        cards=tuple(cards), notices=(),
        open_cards=(("claude-code", "ghost", False),)))
    assert 'class="dmh-name">Claude Code</span>' in markup
    assert 'class="dmh-goal"' in markup and "proj" in markup
    assert "会话 ghost" not in markup  # 折叠态不显示 session id
    expanded = build_waiting_html(WaitingState(
        cards=tuple(cards), notices=(),
        open_cards=(("claude-code", "ghost", True),)))
    assert "会话 ghost" in expanded
    assert r"在目录 D:\work\proj" in expanded


def test_idle_and_stale_sessions_drop_off() -> None:
    """闲着又久没动静的会话不占版面。"""
    fresh = _session(session="fresh", light="idle", age=10, rounds=0)
    stale = _session(session="stale", light="idle",
                     age=IDLE_AFTER_SECONDS + 60, rounds=0)
    cards = _cards(sessions=[fresh, stale])
    assert [c.session for c in cards] == ["fresh"]


def test_an_idle_session_with_a_pending_approval_stays() -> None:
    """灯是 IDLE 但有东西在等：等是更硬的事实，覆盖灯。"""
    cards = _cards(
        approvals=[_approval("r1", session="s1")],
        sessions=[_session(session="s1", light="idle", age=10)],
    )
    assert len(cards) == 1
    assert cards[0].status == "waiting"


def test_settled_approvals_are_not_counted() -> None:
    cards = _cards(
        approvals=[_approval("r1", state="settled"),
                   _approval("r2", state="pending")],
        sessions=[_session()],
    )
    assert sum(len(c.approvals) for c in cards) == 1


def test_waiting_sessions_sort_first() -> None:
    """这个面板首先要回答"要不要现在去点"，所以有待决的排前面。"""
    cards = _cards(
        approvals=[_approval("r1", session="waiting")],
        sessions=[_session(session="waiting", light="running"),
                  _session(session="busy", light="running")],
    )
    assert cards[0].session == "waiting"


def test_sessions_are_capped() -> None:
    """同时开十几个会话的人需要的是另一个工具，这个面板只回答"现在什么情况"。"""
    sessions = [_session(session=f"s{i}") for i in range(MAX_SESSIONS + 4)]
    assert len(_cards(sessions=sessions)) == MAX_SESSIONS


# ── 2. 按钮：每个都带自己的 request_id ─────────────────────────────────

def test_every_button_id_carries_its_own_request_id() -> None:
    """``actions`` 是字典——两条审批共用 "allow_once" 会互相覆盖，
    屏幕上只有一个能点。所以 id 必须前缀 request_id。"""
    cards = _cards(
        approvals=[_approval("r1", session="s1"),
                   _approval("r2", session="s1")],
        sessions=[_session(session="s1")],
    )
    actions = build_waiting_actions(_state(cards))
    assert set(actions) == {
        "once_r1", "deny_r1", "explain_r1",
        "once_r2", "deny_r2", "explain_r2",
        _card_action_id(cards[0], "toggle"),
    }, sorted(actions)


def test_button_args_point_at_the_right_request_and_scope() -> None:
    cards = _cards(approvals=[_approval("r9")], sessions=[_session()])
    actions = build_waiting_actions(_state(cards))
    # 2026-12-01：hub 不再给宽授权按钮。
    assert actions["once_r9"]["args"] == {
        "request_id": "r9", "decision": "allow", "scope": "once"}
    assert actions["deny_r9"]["args"] == {
        "request_id": "r9", "decision": "deny"}
    # 决定类的全部指向同一个入口——不是第二个写入方。
    # 「这是什么」指向 approval_explain，那是**只读**的（另发一条说明卡，
    # 不碰审批状态），所以它在这儿不算第二个写入方。
    assert {a["entry"] for a in actions.values()} == {
        "approval_decide", "approval_explain", "hub_toggle_card"}


def test_html_buttons_match_the_actions_dict() -> None:
    """HTML 里的 ``data-neko-action`` 与 actions 的键一一对应。
    少一个 = 有个按钮点了没反应；多一个 = 有个映射永远用不上。"""
    cards = _cards(
        approvals=[_approval("r1", session="s1"),
                   _approval("r2", session="s1")],
        sessions=[_session(session="s1")],
    )
    html_text = build_waiting_html(_state(cards))
    in_html = set(re.findall(r'data-neko-action="([^"]+)"', html_text))
    assert in_html == set(build_waiting_actions(_state(cards)))


def test_the_hub_button_labels_are_the_safe_subset() -> None:
    """hub 按钮：允许这一次 / 拒绝 / 这是什么。

    2026-12-01：始终允许 / 这件事里都允许撤出 hub——这里只显示前 80 字，
    用户没看全命令，不能在这儿给宽授权。
    """
    cards = _cards(approvals=[_approval("r1")], sessions=[_session()])
    html_text = build_waiting_html(_state(cards))
    for label in ("允许这一次", "拒绝", "这是什么"):
        assert label in html_text
    assert "始终允许" not in html_text
    assert "这件事里都允许" not in html_text


# ── 3. 没有输入框（官方那个我们够不到）──────────────────────────────

def test_no_input_and_no_script_in_any_html() -> None:
    """没有 ``<input>`` / ``<textarea>``：官方那个「补一句」是原生 React
    组件的能力，我们的 html_card 是禁脚本 iframe + 固定 JSON args。
    文档原话：「不提供通用表单、数据绑定或 JavaScript 运行时」。

    写了的后果不是报错，是**静默不工作**——然后所有人去查入口配置，白查一圈。
    """
    cards = _cards(approvals=[_approval("r1")], sessions=[_session()])
    html_text = build_waiting_html(_state(cards, notices=("出事了",)))
    lowered = html_text.lower()
    for banned in ("<input", "<textarea", "<form", "<script",
                   "javascript:", "onclick"):
        assert banned not in lowered, f"出现了 {banned!r}"


def test_everything_dynamic_is_escaped() -> None:
    hostile = "<img src=x onerror=alert(1)>"
    cards = _cards(
        approvals=[_approval("r1", summary=hostile, working=hostile)],
        sessions=[_session()],
    )
    html_text = build_waiting_html(_state(cards, notices=(hostile,)))
    assert "<img" not in html_text
    assert "&lt;img" in html_text


# ── 4. 状态与计时 ─────────────────────────────────────────────────────

@pytest.mark.parametrize("light,expected", [
    ("running", "运行中"), ("waiting", "等你回话"), ("error", "卡住了"),
    # 跑完过又安静 → 「已停下来」，
    # 只有从没跑过东西的会话才配「尚未开始」。所以这里显式传 rounds=0 才落到 idle；
    # rounds>0 的那条由 ``test_a_finished_round_is_labelled_done_not_idle`` 钉。
    ("idle", "尚未开始"),
])
def test_status_wording_comes_from_the_light(light, expected) -> None:
    cards = _cards(sessions=[_session(light=light, rounds=0)])
    assert cards[0].status == light
    assert expected in build_waiting_html(_state(cards))


def test_scrollbar_and_badge_layout_cannot_feed_back_into_each_other() -> None:
    """根层不预留滚动条空位；徽标不许被挤换行，避免布局死循环。"""
    assert "overflow-y: auto" in WAITING_CSS
    root_rule = re.search(r"html,\s*body\s*\{([^}]*)\}", WAITING_CSS)
    assert root_rule is not None
    assert "margin: 0" in root_rule.group(1)
    assert "padding: 0" in root_rule.group(1)
    assert "scrollbar-gutter: auto" in root_rule.group(1)
    assert "scrollbar-gutter: stable" not in root_rule.group(1)
    badge_rule = re.search(r"\.badge\s*\{([^}]*)\}", WAITING_CSS)
    assert badge_rule is not None
    assert "white-space: nowrap" in badge_rule.group(1)
    assert "flex-shrink: 0" in badge_rule.group(1)


def test_capsule_title_has_long_string_layout_defense() -> None:
    rule = re.search(r"\.capsule > \.who, \.session > \.who\s*\{([^}]*)\}", WAITING_CSS)
    assert rule is not None
    body = rule.group(1)
    assert "min-width: 0" in body
    assert "max-width: 100%" in body
    assert "overflow-wrap: anywhere" in body
    assert "word-break: break-word" in body


def test_elapsed_wording() -> None:
    assert _elapsed(0) == "不到 1 分钟"
    assert _elapsed(59) == "不到 1 分钟"
    assert _elapsed(60) == "1 分钟"
    assert _elapsed(3600) == "1 小时 0 分钟"
    assert _elapsed(3780) == "1 小时 3 分钟"


def test_running_summary_ignores_tool_names_and_counts() -> None:
    cards = _cards(sessions=[_session(kinds={"Bash": 7, "Edit": 4})])
    assert cards[0].summary == ""
    html = build_waiting_html(_state(cards))
    assert "Bash" not in html
    assert "7 次" not in html


def test_count_and_oldest_age_span_all_cards() -> None:
    state = _state(_cards(
        approvals=[_approval("r1", session="s1", age=30),
                   _approval("r2", session="s2", age=300)],
        sessions=[_session(session="s1"), _session(session="s2")],
    ))
    assert state.count == 2
    assert state.oldest_age == 300


# ── 5. 节流：什么算真变了 ─────────────────────────────────────────────

def test_a_new_notice_line_updates_but_does_not_rebuild() -> None:
    """加了条流水：**该 update，不该重建**。

    这是两件事，故意分开：
    - signature 包含流水 → 变了就走一次 update，日志刷新；
    - 但重建只看计数（``_sync_waiting_view`` 比的是 ``signature()[0]``）——
      每分钟重建一次就是每分钟亮一次圆点，那是另一种打扰。

    官方那个 HUD 也是这么分的：任务状态天天在变，但不会每分钟重新弹一遍。
    """
    cards = _cards(approvals=[_approval("r1")], sessions=[_session()])
    before = _state(cards)
    after = _state(cards, notices=("出事了",))
    # 签名变 → 会 update
    assert before.signature() != after.signature()
    # 但计数没变 → 不重建
    assert before.signature()[0] == after.signature()[0]


def test_signature_changes_when_the_approval_set_changes() -> None:
    """待决集合变了才重建：那才是"有新的要你点"的真事件。"""
    before = _state(_cards(approvals=[_approval("r1")], sessions=[_session()]))
    after = _state(_cards(approvals=[_approval("r1"), _approval("r2")],
                          sessions=[_session()]))
    assert before.signature() != after.signature()


def test_signature_changes_when_a_session_appears() -> None:
    before = _state(_cards(sessions=[_session(session="s1")]))
    after = _state(_cards(sessions=[_session(session="s1"),
                                    _session(session="s2")]))
    assert before.signature() != after.signature()


# ── 6. 空与汇总 ───────────────────────────────────────────────────────

def test_empty_state_renders_a_plain_line() -> None:
    html_text = build_waiting_html(_state([]))
    assert "没有在跑" in html_text
    assert "data-neko-action" not in html_text


def test_summary_wording() -> None:
    waiting = _state(_cards(approvals=[_approval("r1", age=120)],
                            sessions=[_session()]))
    assert build_waiting_summary(waiting) == "1 个审批在等你 · 最久的已等 2 分钟"
    running = _state(_cards(sessions=[_session(session="s1"),
                                      _session(session="s2")]))
    assert build_waiting_summary(running) == "2 个会话在跑"
    assert build_waiting_summary(_state([])) == "没有在跑的会话"


def test_title_is_stable() -> None:
    """标签页用的是标题，测试钉住它别被随手改——用户已经认得了。"""
    assert TITLE == "同桌猫 · 任务卡"


def test_plan_review_hub_options_match_claude() -> None:
    session = _session(light="waiting")
    session.waiting_kind = "plan_review"
    cards = _cards(
        approvals=[_approval("r-plan", summary="ExitPlanMode: 计划",
                             tool_name="ExitPlanMode", plan="计划正文")],
        sessions=[session],
    )
    state = _state(cards)
    actions = build_waiting_actions(state)
    assert actions["plan_accept_r-plan"]["args"]["option"] == "accept_edits"
    assert actions["plan_manual_r-plan"]["args"]["option"] == "manual"
    assert actions["plan_deny_r-plan"]["args"]["option"] == "deny"

    html_text = build_waiting_html(state)
    assert "批准并自动接受编辑" in html_text
    assert "批准并手动确认编辑" in html_text
    assert "拒绝并继续规划" in html_text
    assert "请选择计划审核选项" in html_text
    assert "请回到 Claude Code 审阅计划" not in html_text



# ── 7. B 条：一键放行面必须带风险信息（2026-11-28）────────────────────
#
# 深审 B 条原文：「HUD 任务卡是一键放行面，却缺少卡片上的风险信息…
# 每行只显示 tool_summary（先截 120 字，HUD 再截 80 字）。
# 没有风险徽标，也没有『命令共 N 字，已截断』，却带四个按钮。
# 尾巴上的 && rm -rf ~ 看不到，这正是上次 #1 的老问题。」
#
# 上次 #1 修的是审批卡（``commands.command_display_note``）；这个面板
# 照着做了摘要，却没做那行提示。同一件事换了位置复发。

LONG_SUMMARY = "Bash: " + "x" * 300 + " && rm -rf ~"


def test_a_long_command_says_so_on_the_hud() -> None:
    """超长命令不再在面板上摊"命令共 N 字"——但看全文的路还在。

    2026-11-30 改。用户原话：「你那个只显示前 80 字有用吗？
    这里只要展示简述」。那句说的是**我们的显示限制**，不是这次操作；
    撤掉它每条审批少一行，5 个会话时少 5 行，而那正是真机反馈
    "Agent hub 显示不了完全"的直接原因之一。

    **没有连"看全文的路"一起撤**：那句话原本还兼着指路
    （「全文在『这是什么』里」）。路现在由按钮自己承担——
    每条审批都带「这是什么」，解释卡给完整命令原文。
    指路的话可以不说，路不能没有。
    """
    cards = _cards(approvals=[_approval("r1", summary=LONG_SUMMARY,
                                        command_length=316)],
                   sessions=[_session()])
    html_text = build_waiting_html(_state(cards))
    assert "命令共" not in html_text
    assert "尾部未显示" not in html_text
    # 指路的那句没了，但「这是什么」按钮必须在——那是看全文唯一的口
    assert 'data-neko-action="explain_r1"' in html_text
    assert "这是什么" in html_text


def test_a_short_command_gets_no_note() -> None:
    cards = _cards(approvals=[_approval("r1", command_length=17)],
                   sessions=[_session()])
    assert "命令共" not in build_waiting_html(_state(cards))


def test_the_hud_shows_a_risk_badge_in_human_words() -> None:
    """徽标是人话。``critical`` / ``warn`` 在 ``BANNED_INTERNAL`` 里——
    那几个词泄露到界面上，用户不知道那是什么（C5 同类缺陷）。"""
    cards = _cards(approvals=[_approval("r1", risk="critical")],
                   sessions=[_session()])
    html_text = build_waiting_html(_state(cards))
    assert "【严重】" in html_text
    assert "critical" not in html_text


def test_no_risk_means_no_badge() -> None:
    """人人都有一个的时候，徽标只是噪音。"""
    cards = _cards(approvals=[_approval("r1", risk="")], sessions=[_session()])
    assert 'class="badge risk"' not in build_waiting_html(_state(cards))


def test_an_irreversible_warn_request_shows_the_banner() -> None:
    """动作类别独立于严重度：warn 但不可恢复，也必须显示高风险横幅。"""
    cards = _cards(
        approvals=[_approval("r1", risk="warn", action_class="irreversible")],
        sessions=[_session()],
    )
    assert cards[0].approvals[0].action_class == "irreversible"
    assert 'class="risk-banner"' in build_waiting_html(_state(cards))


def test_irreversible_warn_is_expanded_before_recoverable_critical() -> None:
    cards = _cards(
        approvals=[
            _approval("r1", session="a", risk="critical",
                      action_class="recoverable", age=10),
            _approval("r2", session="b", risk="warn",
                      action_class="irreversible", age=100),
        ],
        sessions=[_session(session="a"), _session(session="b")],
    )
    assert cards[0].session == "b"
    html = build_waiting_html(_state(cards))
    assert html.count('class="session dmh expanded') == 1
    assert "风险提示：建议先别执行" in html


def test_a_recoverable_notice_request_has_no_banner() -> None:
    cards = _cards(
        approvals=[_approval("r1", risk="notice", action_class="recoverable")],
        sessions=[_session()],
    )
    assert 'class="risk-banner"' not in build_waiting_html(_state(cards))


def test_the_signature_tracks_the_action_class() -> None:
    recoverable = _state(_cards(
        approvals=[_approval("r1", risk="warn", action_class="recoverable")],
        sessions=[_session()],
    ))
    irreversible = _state(_cards(
        approvals=[_approval("r1", risk="warn", action_class="irreversible")],
        sessions=[_session()],
    ))
    assert recoverable.signature() != irreversible.signature()


def test_the_signature_tracks_summary_and_approval_cwd() -> None:
    before = _state(_cards(
        approvals=[_approval("r1", working=r"D:\a")],
        sessions=[_session(kinds={"Bash": 1})],
    ))
    after = _state(_cards(
        approvals=[_approval("r1", working=r"D:\b")],
        sessions=[_session(kinds={"Read": 1})],
    ))
    assert before.signature() != after.signature()


def test_folded_cards_do_not_register_hidden_actions() -> None:
    state = _state(_cards(
        approvals=[_approval("r1", session="s1"),
                   _approval("r2", session="s2")],
        sessions=[_session(session="s1"), _session(session="s2")],
    ))
    first = state.cards[0].approvals[0].request_id
    second = state.cards[1].approvals[0].request_id
    actions = build_waiting_actions(state)
    approval_actions = {
        action_id for action_id in actions
        if action_id.startswith(("once_", "deny_", "explain_"))
    }
    assert all(first in action_id for action_id in approval_actions)
    assert all(second not in action_id for action_id in approval_actions)
    assert _card_action_id(state.cards[0], "toggle") in actions
    assert _card_action_id(state.cards[1], "toggle") in actions


def test_summary_is_escaped_once() -> None:
    card = replace(_cards(approvals=[_approval("r1")])[0],
                   intent_user_task="A&B", detail_options=())
    markup = _session_html(card, expanded=False)
    assert "A&amp;B" in markup
    assert "A&amp;amp;B" not in markup


@pytest.mark.parametrize("risk", ["warn", "critical"])
def test_a_risky_request_keeps_once_allow_and_explain(risk: str) -> None:
    """高风险也保留「允许这一次」：只放行当前条，不写规则、不扩大授权。"""
    cards = _cards(approvals=[_approval("r1", risk=risk)],
                   sessions=[_session()])
    actions = build_waiting_actions(_state(cards))
    assert set(actions) == {
        "once_r1", "deny_r1", "explain_r1", _card_action_id(cards[0], "toggle"),
    }, sorted(actions)
    html_text = build_waiting_html(_state(cards))
    assert "始终允许" not in html_text
    assert "这件事里都允许" not in html_text
    assert "这是什么" in html_text
    assert "允许这一次" in html_text and "拒绝" in html_text


@pytest.mark.parametrize("risk", ["notice", "info"])
def test_a_low_risk_request_keeps_all_four(risk: str) -> None:
    """低危四条 + 「这是什么」一条。函数名不改——它守的是
    "一键放行那两个不许在低危时消失"，不是"总共几个"。"""
    cards = _cards(approvals=[_approval("r1", risk=risk)],
                   sessions=[_session()])
    assert set(build_waiting_actions(_state(cards))) == {
        "once_r1", "deny_r1", "explain_r1", _card_action_id(cards[0], "toggle")}


def test_an_overlong_low_risk_request_keeps_hub_allow() -> None:
    cards = _cards(approvals=[_approval("r1", risk="notice", command_length=81)],
                   sessions=[_session()])
    assert set(build_waiting_actions(_state(cards))) == {
        "once_r1", "deny_r1", "explain_r1", _card_action_id(cards[0], "toggle")}


def test_html_and_actions_agree_when_buttons_are_hidden() -> None:
    """屏幕上有、映射里没有 = 点了没反应；反过来 = 有个映射永远用不上。

    B 条之后两边会不一致的次数变多了（按钮按风险增减），所以这条更要钉住。
    """
    cards = _cards(
        approvals=[_approval("r1", risk="notice"),
                   _approval("r2", risk="critical")],
        sessions=[_session()],
    )
    html_text = build_waiting_html(_state(cards))
    in_html = set(re.findall(r'data-neko-action="([^"]+)"', html_text))
    assert in_html == set(build_waiting_actions(_state(cards)))
    # 2026-12-01：hub 不再给宽授权按钮，所有风险档都只有
    # 允许这一次 / 拒绝 / 这是什么。
    assert "always_r1" not in in_html and "always_r2" not in in_html


def test_an_unknown_risk_still_keeps_once_allow() -> None:
    """未知风险也保留当前这一次的允许；不写规则、不扩大授权。"""
    cards = _cards(approvals=[_approval("r1", risk=" brand-new ")],
                   sessions=[_session()])
    assert set(build_waiting_actions(_state(cards))) == {
        "once_r1", "deny_r1", "explain_r1", _card_action_id(cards[0], "toggle")}


# ── 8. H 条漏掉的那半：年龄冻结（2026-11-28）─────────────────────────
#
# 深审 H 条说「签名先记后发，失败后不再重试」。核代码时发现它漏了更大的
# 一条：``WaitingState.signature`` 与 ``SessionCard.signature`` 都不含
# ``elapsed``，于是 ``_sync_waiting_view`` docstring 里那条
# 「只有分钟数变了 → update()」是死路——早退先 return，update 走不到。
# **面板上那个「等了 N 分钟」是冻结的。**

def test_the_signature_tracks_the_age_by_minute() -> None:
    before = _state(_cards(approvals=[_approval("r1", age=60)],
                           sessions=[_session(age=60)]))
    after = _state(_cards(approvals=[_approval("r1", age=60)],
                          sessions=[_session(age=60)], now=NOW + 61))
    assert before.signature() != after.signature()


def test_the_age_does_not_change_the_signature_every_second() -> None:
    """同一分钟内签名必须稳定——否则就是每秒一次投递。

    这个面板挂在审批 tick 上，而年龄每秒都在变。
    """
    before = _state(_cards(approvals=[_approval("r1", age=60)],
                           sessions=[_session(age=60)]))
    after = _state(_cards(approvals=[_approval("r1", age=60)],
                          sessions=[_session(age=60)], now=NOW + 20))
    assert before.signature() == after.signature()


def test_the_rendered_age_actually_moves() -> None:
    """端到端：分钟跳了，屏幕上那个数字要变。

    这条是 H 条那个漏项的回归——修之前它永远是第一次那个数。
    """
    first = build_waiting_html(_state(
        _cards(approvals=[_approval("r1", age=60)], sessions=[_session()])))
    second = build_waiting_html(_state(
        _cards(approvals=[_approval("r1", age=60)], sessions=[_session()],
               now=NOW + 300)))
    assert "已等 1 分钟" in first
    assert "已等 6 分钟" in second


# ── 方向二：卡上要有「谁在跑什么、在哪儿、怎么回去」（2026-11-29） ──────
#
# 原来的卡只有 agent 名 + 一串 8 位哈希 + "最近动静 N 分钟前"。
# 用户原话：那串哈希看不出这是谁、哪个会话在跑。所以补三样——
# 正在执行什么（open_actions 的类别）、在哪个目录（workspace）、
# 怎么回去（claude --resume <全 id>，印成可见文本，因为 SDK 没有剪贴板）。


def test_a_running_session_shows_what_it_is_doing() -> None:
    """只显示人话活动，同类并行调用合并且不报次数。"""
    state = _session(open_actions={"a1": ("Bash", NOW - 5),
                                   "a2": ("Bash", NOW - 4)})
    card = _cards(sessions=[state])[0]
    assert card.doing == "正在执行命令"
    markup = build_waiting_html(_state([card]))
    assert "正在执行命令" not in markup
    assert '<span class="dmh-act-text">执行命令 · Bash</span>' in markup
    assert "Bash" not in card.doing and "×2" not in card.doing


def test_parallel_tools_are_listed_as_human_activities() -> None:
    """Claude Code 会并行发多个工具调用，不能只显示最后一个。"""
    state = _session(open_actions={"a1": ("Bash", NOW - 5),
                                   "a2": ("Edit", NOW - 4),
                                   "a3": ("Read", NOW - 3)})
    card = _cards(sessions=[state])[0]
    assert card.doing == "正在修改文件、执行命令、查阅文件"


def test_running_without_open_actions_uses_honest_fallback() -> None:
    """没有未闭环调用时保留运行状态，不编造具体工具动作。"""
    card = _cards(sessions=[_session(open_actions={})])[0]
    assert card.doing == ""
    markup = build_waiting_html(_state([card]))
    assert "运行中" in markup
    assert "正在处理当前任务" in markup
    assert "等待新活动" not in markup
    assert "最近动静" not in markup


def test_waiting_without_open_actions_does_not_claim_running_work() -> None:
    card = _cards(sessions=[_session(light="waiting", open_actions={})])[0]
    assert card.doing == ""


def test_an_ordinary_card_keeps_identity_in_expanded_details() -> None:
    cards = _cards(sessions=[
        _session(workspace=r"D:\work\neko", session="sess-123456")])
    collapsed = build_waiting_html(_state(cards))
    assert 'class="dmh-name">Claude Code</span>' in collapsed
    assert 'class="dmh-goal"' in collapsed and "neko" in collapsed
    assert r"D:\work\neko" not in collapsed
    assert "会话 sess-123" not in collapsed
    expanded = build_waiting_html(WaitingState(
        cards=tuple(cards), notices=(),
        open_cards=(("claude-code", "sess-123456", True),)))
    assert "会话 sess-123456" in expanded
    assert r"在目录 D:\work\neko" in expanded


def test_card_title_still_names_agent_without_session() -> None:
    cards = _cards(sessions=[_session(workspace="", session="")])
    markup = build_waiting_html(_state(cards))
    assert 'class="dmh-name">Claude Code</span>' in markup
    assert "会话 无 session" not in markup
    assert "claude-code" not in markup


def test_same_workspace_sessions_have_distinct_expanded_identity_lines() -> None:
    cards = _cards(sessions=[
        _session(session="12345678-aaaa", workspace=r"D:\work\neko"),
        _session(session="87654321-bbbb", workspace=r"D:\work\neko"),
    ])
    markup = build_waiting_html(WaitingState(
        cards=tuple(cards), notices=(),
        open_cards=(("claude-code", "12345678-aaaa", True),
                    ("claude-code", "87654321-bbbb", True))))
    assert markup.count('class="dmh-name">Claude Code</span>') == 2
    assert "会话 12345678" in markup
    assert "会话 87654321" in markup
    assert "在目录" in markup


def test_official_session_title_replaces_opaque_session_header() -> None:
    cards = _cards(sessions=[
        _session(agent="dsh", session="session-abc123",
                 session_title="DSH 评审任务卡片标题建议",
                 workspace=r"D:\work\neko"),
    ])
    markup = build_waiting_html(_state(cards))
    assert 'class="dmh-goal"' in markup and "DSH 评审任务卡片标题建议" in markup
    assert "会话 session-" not in markup
    assert r"D:\work\neko" not in markup
    expanded = build_waiting_html(WaitingState(
        cards=tuple(cards), notices=(),
        open_cards=(("dsh", "session-abc123", True),)))
    assert "会话 session-" in expanded
    assert r"D:\work\neko" in expanded


def test_session_title_without_agent_prefix_keeps_agent_attribution() -> None:
    markup = build_waiting_html(_state(_cards(sessions=[
        _session(agent="dsh", session="session-abc123",
                 session_title="修复卡片标题", workspace=""),
    ])))
    assert 'class="dmh-goal"' in markup and "修复卡片标题" in markup


def test_unknown_agent_uses_session_header_and_workspace_identity() -> None:
    unknown = build_waiting_html(_state(_cards(sessions=[
        _session(agent="new-agent", session="abc12345-xyz", workspace=""),
    ])))
    assert 'class="dmh-name">new-agent</span>' in unknown
    assert "会话 abc12345" not in unknown
    expanded = build_waiting_html(_state(_cards(
        approvals=[_approval("r1", agent="new-agent", session="abc12345-xyz")],
        sessions=[_session(agent="new-agent", session="abc12345-xyz",
                           workspace="D:\\work\\neko\\")],
    )))
    assert "在目录 D:\\work\\neko\\" in expanded
    assert "会话 abc12345" in expanded
    assert 'class="dmh-name">new-agent</span>' in expanded


def test_an_expanded_card_keeps_full_path_and_diagnostic_session() -> None:
    card = _cards(approvals=[_approval("r1", session="sess-1")],
                  sessions=[_session(workspace=r"D:\work\neko",
                                     session="sess-1")])[0]
    html = build_waiting_html(_state([card]))
    assert r"在目录 D:\work\neko" in html
    assert 'class="dmh-name">Claude Code</span>' in html
    assert "会话 sess-1" in html


def test_the_card_carries_the_resume_command() -> None:
    """**全 id**，不是截断的那 8 位——截断的没法拿来 resume。

    印成可见文本而不是按钮：SDK 里没有剪贴板、也没有拉起外部程序的能力
    （11-27 树核过，只有 profile_activate 激活配置档与 activate_watcher
    适配器内部回调）。所以"点了跳前台"插件侧做不到，能做的是把命令摆出来。
    """
    card = _cards(sessions=[_session(session="7a75d333-d30a-47cb")])[0]
    assert card.resume == "claude --resume 7a75d333-d30a-47cb"
    # 2026-12-01：resume 命令从 hub 撤掉——长 UUID 会撑爆版面，
    # 用户要看原会话自己回 Agent 里看。数据字段保留，HTML 不再展示。
    assert "claude --resume 7a75d333-d30a-47cb" not in build_waiting_html(
        _state([card]))


def test_resume_is_only_offered_for_claude() -> None:
    """别的 Agent 的 resume 语法我们不知道——编一个比不给更糟。

    用户照着敲会报错，还以为是我们弄坏的。将来接 Codex 之类时在
    ``_resume_command`` 里按 agent 分岔，别在调用处写 if。
    """
    card = _cards(sessions=[_session(agent="codex", session="abc")])[0]
    assert card.resume == ""


def test_transport_failure_card_has_no_fake_resume_command() -> None:
    card = _cards(sessions=[_session(
        agent="claude-desktop", session="__transport__:claude-desktop")])[0]
    assert card.resume == ""


def test_a_finished_round_is_labelled_done_not_idle() -> None:
    """真跑完过 → 「已停下来」；从没跑过 → 「闲着」。

    2026-11-27 真机：用户还在跑，Yui 说「已经跑完闲着啦」——因为每一轮
    结束灯都置 IDLE。用户原话「不可能跑完一条你就死了，需要整体跑完才算结束」。
    """
    done = _cards(sessions=[_session(light="idle", rounds=3)])[0]
    assert done.status == "done"
    html = build_waiting_html(_state([done]))
    assert "办完了" in html
    assert "dmh-chip done" in html
    assert 'class="session dmh collapsed manage-menu done" data-tone="done"' in html

    never = _cards(sessions=[_session(light="idle", rounds=0)])[0]
    assert never.status == "idle"
    assert "尚未开始" in build_waiting_html(_state([never]))


def test_a_done_card_remains_manageable_after_the_grace_window() -> None:
    """「已停下来」保留到用户手动关闭，不能在后端静默过期。"""
    fresh = _cards(sessions=[_session(light="idle", rounds=2,
                                      age=IDLE_AFTER_SECONDS - 1)])[0]
    assert fresh.status == "done"

    stale = _cards(sessions=[_session(light="idle", rounds=2,
                                      age=IDLE_AFTER_SECONDS + 1)])
    assert len(stale) == 1
    assert stale[0].status == "done"
    assert stale[0].manageable


def test_the_new_fields_participate_in_the_signature() -> None:
    """doing / resume / workspace 变了必须重画。

    不进签名的话，「正在执行命令」出现又消失，屏幕上还是老样子——
    和 0.6.31 修的「等了 N 分钟」冻结是同一类病。
    """
    quiet = _cards(sessions=[_session(open_actions={})])[0]
    busy = _cards(sessions=[_session(open_actions={"a": ("Bash", NOW)})])[0]
    assert quiet.signature() != busy.signature()

    moved = _cards(sessions=[_session(workspace=r"D:\other")])[0]
    assert _cards(sessions=[_session(workspace=r"D:\work\proj")])[0] \
        .signature() != moved.signature()


# ── 「这是什么」按钮（2026-11-29 补） ────────────────────────────────────
#
# 这张 HUD 卡是**一键放行面**，而它从来只有四个决定按钮。聊天审批卡早有
# 「这是什么」（approval.ACTION_EXPLAIN），这张没有——用户看着「critical」
# 不知道那是什么，想解释没有入口，只能在不理解的情况下点或者拒。


def test_every_row_carries_an_explain_button() -> None:
    """**每条都带，不分风险档**——高危时最需要的正是它。"""
    card = _cards(approvals=[_approval(risk="critical")])[0]
    assert f"explain_{card.approvals[0].request_id}" in card.approvals[0].buttons
    action = card.approvals[0].buttons[f"explain_{card.approvals[0].request_id}"]
    assert action["entry"] == "approval_explain"
    assert action["args"] == {"request_id": card.approvals[0].request_id}


def test_a_low_risk_row_also_has_the_explain_button() -> None:
    """低危也给：不是只有看不懂的才需要解释。"""
    card = _cards(approvals=[_approval(risk="notice")])[0]
    rid = card.approvals[0].request_id
    assert f"explain_{rid}" in card.approvals[0].buttons


def test_the_explain_button_shows_up_in_the_html() -> None:
    """屏幕上有、actions 里也要有——两边同源才不会"点了没反应"。"""
    cards = _cards(approvals=[_approval(risk="critical")])
    actions = build_waiting_actions(_state(cards))
    html = build_waiting_html(_state(cards))
    assert "这是什么" in html
    assert any(k.startswith("explain_") for k in actions), \
        "HTML 上有按钮但 actions 里没有，点了会没反应"


def test_a_high_risk_row_keeps_once_allow_and_explain() -> None:
    """高危不再只剩拒绝：当前这一次的允许与解释都必须可达。"""
    row = _approval(risk="critical")
    cards = _cards(approvals=[row])
    keys = cards[0].approvals[0].buttons
    assert not any(k.startswith(("always_", "session_")) for k in keys)
    assert "once_r1" in keys
    assert any(k.startswith("deny_") for k in keys)
    assert any(k.startswith("explain_") for k in keys)


def test_stopped_sessions_do_not_push_active_sessions_out_of_the_card() -> None:
    cards = session_cards(
        approvals=[],
        sessions=[_session(session="old", light="running", age=60),
                  _session(session="closed", light="stopped", age=1)],
        now=NOW,
        max_sessions=1,
    )
    assert [card.session for card in cards] == ["old"]


def test_folded_and_expanded_critical_risk_use_the_same_judgment() -> None:
    card = _cards(
        approvals=[_approval("r1", risk="critical", action_class="recoverable")],
        sessions=[_session()],
    )[0]
    folded = _session_html(card, expanded=False)
    expanded = _session_html(card, expanded=True)
    assert 'class="dmh-risk danger">建议拒绝' in folded
    assert "风险提示：建议先别执行" in expanded


# ── 3. 会话目标、直接工具与近期意图（2026-12-14） ──────────────────────


def test_user_goal_is_visible_without_leaking_stage_text():
    card = _cards(sessions=[_session(
        agent="codex", session="abc12345-xyz",
        intent_user_task="修复 Hub 卡片标题回归",
        stage_task="定位标题回退分支", stage_kind="locate",
        workspace="",
    )])[0]
    folded = build_waiting_html(_state([card]))
    assert 'class="dmh-name">Codex</span>' in folded
    assert 'class="dmh-goal"' in folded and "修复 Hub 卡片标题回归" in folded
    assert "阶段：正在定位标题回退分支" not in folded
    expanded_markup = _session_html(card, expanded=True)
    assert "用户目标：修复 Hub 卡片标题回归" in expanded_markup


def test_running_card_keeps_identity_action_and_goal_separate():
    card = _cards(sessions=[_session(
        open_actions={"a1": ("Bash", NOW - 45), "a2": ("Read", NOW - 10)},
        intent_user_task="修复 Hub 卡片标题回归",
        stage_task="定位标题回退分支", stage_kind="locate",
    )])[0]
    assert card.current_tool == "Bash、Read"
    assert card.continuous_seconds == 45
    markup = build_waiting_html(_state([card]))
    assert '<span class="dmh-act-text">执行命令、查阅文件</span>' in markup
    assert "持续 45 秒" not in markup
    assert "阶段：正在定位标题回退分支" not in markup
    assert 'class="dmh-goal"' in markup and "修复 Hub 卡片标题回归" in markup
    assert r"D:\work\proj" not in markup
    assert "会话 s1" not in markup


@pytest.mark.parametrize("mode", ["stage", "expected", "compare"])
def test_legacy_stage_modes_do_not_leak_into_compact_card(mode: str):
    card = _cards(sessions=[_session(
        open_actions={"a": ("Read", NOW)},
        stage_task="定位标题回退分支", stage_kind="locate",
        expected_task="补回归测试")], intent_mode=mode)[0]
    markup = build_waiting_html(_state([card]))
    assert "阶段：" not in markup
    assert "预期：" not in markup
    assert "当前：" not in markup
    assert '<span class="dmh-act-text">查阅文件</span>' in markup


def test_legacy_intent_modes_migrate_to_stage_semantics():
    assert normalize_hub_intent_mode("direction") == "stage"
    assert normalize_hub_intent_mode("goal") == "stage"
    assert normalize_hub_intent_mode("both") == "compare"
    assert normalize_hub_intent_mode("unknown") == "stage"
    assert normalize_hub_intent_mode(None) == "stage"


def test_continuity_uses_oldest_open_action_and_minute_signature_bucket():
    first = _cards(sessions=[_session(
        open_actions={"a": ("Bash", NOW - 45)})], now=NOW)[0]
    later = _cards(sessions=[_session(
        open_actions={"a": ("Bash", NOW - 45)})], now=NOW + 10)[0]
    next_minute = _cards(sessions=[_session(
        open_actions={"a": ("Bash", NOW - 45)})], now=NOW + 60)[0]
    assert first.continuous_seconds == 45
    assert later.continuous_seconds == 55
    assert first.activity_signature() == later.activity_signature()
    assert first.activity_signature() != next_minute.activity_signature()


@pytest.mark.parametrize("mode,expected", [
    ("original", "Bash、Read、UnknownTool"),
    ("zh", "终端、读取文件、UnknownTool"),
    ("both", "Bash（终端）、Read（读取文件）、UnknownTool"),
])
def test_hub_tool_name_mode_is_display_only(mode: str, expected: str) -> None:
    card = _cards(sessions=[_session(
        open_actions={"a": ("Bash", NOW), "b": ("Read", NOW),
                      "c": ("UnknownTool", NOW)})], tool_name_mode=mode)[0]
    assert card.current_tool == expected
    markup = build_waiting_html(_state([card]))
    assert expected not in markup
    assert "处理其他事务、执行命令、查阅文件" in markup


def test_unknown_tool_name_mode_falls_back_to_original() -> None:
    assert normalize_hub_tool_name_mode("unknown") == "original"
    assert format_tool_names("Bash", "unknown") == "Bash"


def test_compact_card_uses_actions_and_preserves_safety_facts():
    assert normalize_hub_detail_options(None) == ("natural", "stage")
    running = _cards(sessions=[_session(
        open_actions={"a": ("Read", NOW)},
        intent_agent_lead="先定位标题回退分支，再补回归测试。")])[0]
    markup = build_waiting_html(_state([running]))
    assert "阶段：" not in markup
    assert "定位标题回退分支，再补回归测试" in markup
    error = _cards(sessions=[_session(light="error")])[0]
    assert "上次操作失败，尚未恢复" in build_waiting_html(_state([error]))


def test_stage_options_do_not_change_compact_action_rendering():
    session = _session(open_actions={"a": ("Read", NOW)},
                       stage_task="定位标题回退分支", stage_kind="locate",
                       expected_task="补回归测试")
    for options in ((), ("concise", "stage")):
        card = _cards(sessions=[session], detail_options=options)[0]
        markup = build_waiting_html(_state([card]))
        assert "阶段：" not in markup
        assert "预期：" not in markup
        assert '<span class="dmh-act-text">查阅文件</span>' in markup


def test_hub_display_modes_and_stage_changes_participate_in_signature():
    session = _session(open_actions={"a": ("Bash", NOW)})
    original = _cards(sessions=[session], tool_name_mode="original")[0]
    chinese = _cards(sessions=[session], tool_name_mode="zh")[0]
    assert original.activity_signature() != chinese.activity_signature()
    locate = _cards(sessions=[_session(stage_task="定位问题", stage_kind="locate")])[0]
    modify = _cards(sessions=[_session(stage_task="修改问题", stage_kind="modify")])[0]
    assert locate.activity_signature() != modify.activity_signature()


def test_hub_display_modes_participate_in_signature() -> None:
    session = _session(open_actions={"a": ("Bash", NOW)})
    original = _cards(sessions=[session], tool_name_mode="original")[0]
    chinese = _cards(sessions=[session], tool_name_mode="zh")[0]
    assert original.activity_signature() != chinese.activity_signature()


# ── 第二行近期行为与第三行回退（2026-12-14） ──────────────────────────────


def test_recent_behavior_is_off_by_default() -> None:
    session = _session(recent_actions=[
        RecentAction("a", "Bash", NOW - 5, NOW - 4, True),
    ])
    card = _cards(sessions=[session])[0]
    assert card.recent_behavior == ""
    assert 'class="tool recent"' not in build_waiting_html(_state([card]))


def test_recent_behavior_is_bounded_localized_and_content_free() -> None:
    session = _session(recent_actions=[
        RecentAction("a", "Read", NOW - 30, NOW - 29, True),
        RecentAction("b", "Bash", NOW - 20, NOW - 19, False),
        RecentAction("c", "Edit", NOW - 10, NOW - 9, True),
        RecentAction("d", "Write", NOW - 5, NOW - 4, True),
        RecentAction("open", "Grep", NOW - 2, 0, None),
        RecentAction("old", "Glob", NOW - 122, NOW - 121, True),
    ])
    session.command = "secret-command-body"
    session.tool_output = "secret-tool-output"
    card = _cards(sessions=[session], tool_name_mode="zh",
                  show_recent_behavior=True)[0]
    assert card.recent_behavior == "近期：终端 ! → 编辑文件 ✓ → 写入文件 ✓"
    markup = build_waiting_html(_state([card]))
    assert card.recent_behavior not in markup
    assert "secret-command-body" not in markup
    assert "secret-tool-output" not in markup
    assert "Read" not in card.recent_behavior
    assert "Grep" not in card.recent_behavior


def test_recent_behavior_participates_in_signature() -> None:
    session = _session(recent_actions=[
        RecentAction("a", "Bash", NOW - 5, NOW - 4, True),
    ])
    hidden = _cards(sessions=[session])[0]
    shown = _cards(sessions=[session], show_recent_behavior=True)[0]
    assert hidden.activity_signature() != shown.activity_signature()
