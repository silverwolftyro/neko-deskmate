"""2026-12-01 UI 改版：聊天审批卡 + Agent hub 的最终形状。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate.approval import (
    ACTION_APPROVE,
    ACTION_DENY,
    ACTION_EXPLAIN,
    build_card_html,
    build_explain_html,
    compact_path,
    explain_request,
    fact_line,
    local_facts_for,
)
from plugin.plugins.agent_deskmate.command_cards import scope_line, translate
from plugin.plugins.agent_deskmate.waiting_view import (
    WAITING_CSS,
    ApprovalRow,
    SessionCard,
    WaitingState,
    build_waiting_html,
    session_cards,
)


def _card(**overrides) -> str:
    base = dict(
        subject="你",
        tool_summary="Bash: rm -rf ./build",
        session_id="sess-12345678",
        working_directory=r"D:\demo\neko-deskmate",
        command="rm -rf ./build",
        risk="high",
        action_class="delete",
        agent="codex",
        timeout_seconds=570,
    )
    base.update(overrides)
    return build_card_html(**base)


def _row(rid: str = "r1", risk: str = "notice") -> ApprovalRow:
    return ApprovalRow(request_id=rid, text="Bash: echo ok",
                       working_directory=r"D:\work\proj", risk=risk,
                       command_length=12, wait_age=30.0)


def _waiting_card(agent: str, session: str, risk: str) -> SessionCard:
    return SessionCard(agent=agent, session=session, status="waiting",
                       elapsed=10.0, summary="", approvals=(_row(risk=risk),),
                       workspace=r"D:\work\proj")


# ── 聊天审批卡 ────────────────────────────────────────────────────────

def test_header_names_the_agent_and_has_a_status_badge() -> None:
    html = _card(agent="codex")
    assert "Codex 想执行" in html
    assert 'class="status-badge"' in html
    assert "待你决定" in html


def test_footer_says_expiry_not_auto_reject() -> None:
    html = _card(timeout_seconds=570)
    assert "9:30 后停止等待" in html
    assert "自动拒绝" not in html


def test_long_path_is_compacted_but_full_path_is_one_click_away() -> None:
    path = r"D:\demo\workspace\packages\application\frontend\src\features\agent-deskmate\plugin\plugins\agent_deskmate"
    html = _card(working_directory=path, command="echo ok")
    assert "看全部" in html
    assert "<details" in html
    assert path in html
    assert compact_path(path) != path
    assert "…" in compact_path(path)


def test_single_long_path_segment_still_gets_details() -> None:
    path = "D:\\" + ("a" * 180)
    html = _card(working_directory=path, command="echo ok")
    assert compact_path(path) != path
    assert "看全部" in html
    assert path in html


def test_risk_banner_is_above_the_summary() -> None:
    html = _card(risk="critical", action_class="delete")
    assert html.index('class="risk"') < html.index('class="fact"')


def test_decision_row_has_only_allow_and_deny() -> None:
    html = _card()
    row_start = html.index('display:flex;flex-wrap:wrap;gap:4px')
    row_end = html.index("</div>", row_start)
    row = html[row_start:row_end]
    assert ACTION_APPROVE in row and ACTION_DENY in row
    assert ACTION_EXPLAIN not in row
    assert html.index(ACTION_EXPLAIN) > row_end


# ── Agent hub ─────────────────────────────────────────────────────────

def test_hub_expands_only_one_waiting_card() -> None:
    state = WaitingState(cards=(
        _waiting_card("codex", "s1", "critical"),
        _waiting_card("claude-code", "s2", "notice"),
    ), notices=())
    html = build_waiting_html(state)
    assert html.count('class="session expanded') == 1
    assert html.count('class="session collapsed') == 1


def test_hub_sorts_the_highest_risk_first() -> None:
    now = 1000.0
    sessions = [
        SimpleNamespace(agent="codex", session="low", last_event_at=now - 5,
                        light="idle", rounds=0, workspace=r"D:\low",
                        open_actions={}),
        SimpleNamespace(agent="codex", session="high", last_event_at=now - 5,
                        light="idle", rounds=0, workspace=r"D:\high",
                        open_actions={}),
    ]
    approvals = [
        {"state": "pending", "agent": "codex", "session_id": "low",
         "tool_summary": "Bash: echo low", "working_directory": r"D:\low",
         "risk": "notice", "created_at": now - 10},
        {"state": "pending", "agent": "codex", "session_id": "high",
         "tool_summary": "Bash: rm -rf x", "working_directory": r"D:\high",
         "risk": "critical", "created_at": now - 10},
    ]
    cards = session_cards(approvals=approvals, sessions=sessions, now=now)
    assert cards[0].session == "high"


def test_hub_never_offers_wide_authorization() -> None:
    row = _row(risk="notice")
    assert set(row.buttons) == {"once_r1", "deny_r1", "explain_r1"}


def test_hub_high_risk_banner_gives_a_conclusion() -> None:
    row = ApprovalRow(request_id="r1", text="Bash: rm -rf x",
                      working_directory=r"D:\work\proj", risk="critical",
                      rule="delete", action_class="irreversible")
    card = SessionCard(agent="codex", session="s1", status="waiting",
                       elapsed=10.0, summary="", approvals=(row,),
                       workspace=r"D:\work\proj")
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "风险提示：建议先别执行" in markup
    assert "当前请求正在等你确认" not in markup


def test_hub_dry_run_uses_neutral_preview_banner() -> None:
    row = ApprovalRow(request_id="r1", text="git clean -ndX",
                      working_directory=r"D:\work\proj", risk="warn",
                      rule="discard", action_class="recoverable", dry_run=True)
    card = SessionCard(agent="codex", session="s1", status="waiting",
                       elapsed=10.0, summary="", approvals=(row,),
                       workspace=r"D:\work\proj")
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "只预览，不删除" in markup
    assert 'class="notice-banner"' in markup
    assert 'class="risk-banner"' not in markup


def test_hub_mixed_dry_run_and_real_delete_does_not_claim_preview() -> None:
    dry = ApprovalRow(request_id="r1", text="git clean -ndX",
                      working_directory=r"D:\work\proj", risk="warn",
                      rule="discard", action_class="recoverable", dry_run=True)
    real = ApprovalRow(request_id="r2", text="Bash: rm -rf file.txt",
                       working_directory=r"D:\work\proj", risk="warn",
                       rule="delete", action_class="recoverable")
    card = SessionCard(agent="codex", session="s1", status="waiting",
                       elapsed=10.0, summary="", approvals=(dry, real),
                       workspace=r"D:\work\proj")
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "只预览，不删除" not in markup
    assert "风险提示：请先确认" in markup


def test_hub_missing_target_says_snapshot_not_noop() -> None:
    row = ApprovalRow(request_id="r1", text="Bash: rm -rf D:/newdir",
                      working_directory=r"D:\work\proj", risk="critical",
                      rule="delete", action_class="irreversible", target_missing=True)
    card = SessionCard(agent="codex", session="s1", status="waiting",
                       elapsed=10.0, summary="", approvals=(row,),
                       workspace=r"D:\work\proj")
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert "提交时目标不存在" in markup
    assert "无需操作" not in markup


def test_hub_long_path_stays_inside_card() -> None:
    path = r"D:\demo\workspace\packages\application\frontend\src\features\agent-deskmate\plugin\plugins\agent_deskmate"
    row = ApprovalRow(request_id="r1", text="Bash: rm -rf x",
                      working_directory=path, risk="critical",
                      rule="delete", action_class="irreversible",
                      actions=(f"删除目录及其全部内容 {path}",))
    card = SessionCard(agent="codex", session="s1", status="waiting",
                       elapsed=10.0, summary="", approvals=(row,), workspace=path)
    markup = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert 'class="dir-text"' in markup
    assert "完整目录" in markup
    assert "<wbr>" in markup
    assert "max-width: 100%" in WAITING_CSS
    assert "overflow-x: hidden" in WAITING_CSS
    assert "word-break: break-all" in WAITING_CSS
    assert "-webkit-box" not in WAITING_CSS
    assert "width: 100%; min-width: 0; box-sizing: border-box;" in WAITING_CSS


def test_hub_collapsed_row_has_no_workspace_or_resume_dump() -> None:
    card = SessionCard(agent="claude-code", session="s1", status="running",
                       elapsed=10.0, summary="跑测试",
                       approvals=(), workspace=r"D:\very\long\workspace",
                       resume="claude --resume s1")
    html = build_waiting_html(WaitingState(cards=(card,), notices=()))
    assert 'class="session collapsed' in html
    assert "在目录" not in html
    assert "claude --resume" not in html


def test_hub_css_has_internal_height_limit_and_theme_vars() -> None:
    assert "max-height: 360px" in WAITING_CSS
    assert "overflow: auto" in WAITING_CSS
    assert "--neko-popup-error" in WAITING_CSS
    assert "--neko-popup-accent" in WAITING_CSS


def test_renamed_user_copy_replaces_legacy_wording(tmp_path: Path) -> None:
    """用户可见 HTML 与面板默认文案统一使用新措辞，旧措辞不得回归。"""
    inside = tmp_path / "inside.txt"
    outside = tmp_path.parent / "outside.txt"
    inside.write_text("keep", encoding="utf-8")
    outside.write_text("keep", encoding="utf-8")

    def hub(rule: str, action_class: str) -> str:
        row = ApprovalRow(request_id="r1", text="Bash: rm -rf x",
                          working_directory=str(tmp_path), risk="warn",
                          rule=rule, action_class=action_class)
        card = SessionCard(agent="codex", session="s1", status="waiting",
                           elapsed=10.0, summary="", approvals=(row,),
                           workspace=str(tmp_path))
        return build_waiting_html(WaitingState(cards=(card,), notices=()))

    consistent = explain_request(
        tool_name="Bash", tool_summary=f"Bash: rm -rf {inside}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=f"rm -rf {inside.as_posix()}")
    consistent.update({
        "rule_conclusion": "建议拒绝",
        "review_model_recommendation": "deny",
        "review_recommendation": "deny",
        "review_rule_reason": "删除后不可恢复",
    })
    conflict = dict(consistent, review_model_recommendation="allow",
                    review_recommendation="unsure")
    fallback = dict(consistent, review_state="fallback",
                    review_model_recommendation="", review_recommendation="",
                    review_rule_reason="", review_note="暂时无法分析这项任务")
    advice = explain_request(
        tool_name="Bash", tool_summary="Bash: rm -rf x",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command="rm -rf x", conclusion="建议拒绝", advice_state="ready")
    record = SimpleNamespace(request=SimpleNamespace(
        full_command=f"rm -rf {outside.as_posix()}", working_directory=str(tmp_path)))
    visible = "\n".join((
        _card(command=f"rm -rf {inside.as_posix()}", working_directory=str(tmp_path),
              risk="critical", rule="delete", action_class="irreversible",
              advice_state="ready"),
        _card(command="foobar x && baz y", advice_state="disabled"),
        _card(command=f"rm -rf {outside.as_posix()}", working_directory=str(tmp_path),
              rule="delete", action_class="irreversible"),
        hub("delete", "irreversible"), hub("delete", "recoverable"),
        build_explain_html(consistent), build_explain_html(conflict),
        build_explain_html(fallback), build_explain_html(advice),
        scope_line(translate("rm -f D:/other/x.txt"), r"D:\demo"),
        local_facts_for(record),
        fact_line(command="rm -f D:/other/x.txt",
                  working_directory=r"D:\demo"),
        fact_line(command="rm -f D:/demo/a.txt",
                  working_directory=r"D:\demo"),
        scope_line(translate("rm -rf D:/demo/build"), r"D:\demo"),
    ))
    for old, new in (
        ("本地规则：建议拒绝", "风险提示：建议先别执行"),
        ("本地规则：谨慎确认", "风险提示：请先确认"),
        ("规则判断 ·", "风险提示 ·"),
        ("已接模型", "已启用模型建议"),
        ("未接模型", "未启用模型建议"),
        ("9:30 后到期", "9:30 后停止等待"),
        ("模型的判断：", "模型建议："),
        ("建议拒绝：规则与模型一致", "建议先别执行：规则与模型意见一致"),
        ("需你确认：规则与模型冲突", "需要你确认：规则与模型意见不同"),
        ("工作目录之外", "当前目录之外"),
        ("工作目录外", "当前目录外"),
        ("本会话工作目录内", "当前目录内"),
        ("工作目录之内", "当前目录之内"),
        ("执行内容预览", "它准备执行"),
        ("请看执行内容预览和「这是什么」", "先看下面要执行的内容，再点「这是什么」"),
        ("<strong>补充</strong>", "<strong>任务说明</strong>"),
        ("复核说明", "任务说明"),
        ("本地规则", "判断依据"),
    ):
        assert old not in visible, f"旧文案仍可见：{old}"
        assert new in visible, f"新文案未出现：{new}"

    root = Path(__file__).parents[1]
    panel_copy = "\n".join((root / name).read_text(encoding="utf-8") for name in (
        "ui/panel.tsx", "ui/panel.en.tsx", "i18n/zh-CN.json", "i18n/en.json"))
    for old, new in (
        ("审批 Hook 已装配", "审批连接已就绪"),
        ("复核时附带任务上下文", "解释时参考任务上下文"),
        ("开启，附带任务上下文", "已开启，解释时参考任务上下文"),
        ("关闭，不读转录", "关闭，不读取对话记录"),
        ("Include task context in review", "Use task context in explanations"),
        ("Off, do not read transcripts", "Off, do not read conversation records"),
        ("On, include task context", "On, use task context in explanations"),
    ):
        assert old not in panel_copy, f"旧面板文案仍在：{old}"
        assert new in panel_copy, f"新面板文案未出现：{new}"

    plugin_source = (root / "__init__.py").read_text(encoding="utf-8")
    assert "复核上下文已开启，但当前调用无法定位任务；只展示本地事实。" not in plugin_source
    assert "任务上下文已开启，但暂时找不到对应任务；先显示命令和文件信息。" in plugin_source
    for old, new in (
        ('default="装配审批 hook"', 'default="连接 Claude Code"'),
        ('default="卸载审批 hook"', 'default="断开 Claude Code"'),
        ("或测试 Agent hook。", "或测试 Agent 审批连接。"),
    ):
        assert old not in plugin_source, f"旧入口文案仍在：{old}"
        assert new in plugin_source, f"新入口文案未出现：{new}"
