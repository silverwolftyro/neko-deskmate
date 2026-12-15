"""新手体验前三项：执行内容预览、未知命令中性文案、状态页测试卡。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin, _rule_conclusion
from plugin.plugins.agent_deskmate.approval import (
    build_card_html,
    build_explain_html,
    explain_request,
)
from plugin.plugins.agent_deskmate.commands import COMMAND_DISPLAY_MAX
from plugin.sdk.plugin import CardSubmissionError


class ListLogger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _log(self, level: str, message: str, *args: object) -> None:
        rendered = str(message).format(*args) if args else str(message)
        self.lines.append((level, rendered))

    def info(self, message: str, *args: object) -> None:
        self._log("info", message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log("warning", message, *args)


class FakeApproval:
    def __init__(self, running: bool = True) -> None:
        self._running = running

    def running(self) -> bool:
        return self._running

    def snapshot(self):
        raise AssertionError("测试卡不应读取审批快照")

    def stats(self):
        raise AssertionError("测试卡不应读取审批统计")


class FakeCtx:
    def __init__(self, *, create_error: Exception | None = None) -> None:
        self.cards: list[dict] = []
        self._create_error = create_error

    async def create_card(self, **fields):
        if self._create_error is not None:
            raise self._create_error
        self.cards.append(fields)
        return SimpleNamespace(id=f"card-{len(self.cards)}")


def _plugin(ctx: FakeCtx, *, running: bool = True) -> AgentDeskmatePlugin:
    plugin = object.__new__(AgentDeskmatePlugin)
    plugin.ctx = ctx
    plugin.logger = ListLogger()
    plugin._approval = FakeApproval(running)
    return plugin


def _card(command: str, **overrides) -> str:
    args = dict(
        subject="claude-code", tool_summary=f"Bash: {command}",
        session_id="s", working_directory=None, command=command,
        risk="notice",
    )
    args.update(overrides)
    return build_card_html(**args)


def _explain(command: str) -> str:
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: {command}",
        working_directory=None, rule="", severity="notice",
        command=command,
    )
    return build_explain_html(explanation)


def test_short_command_is_visible_on_both_cards() -> None:
    assert "npm test" in _card("npm test")
    assert "npm test" in _explain("npm test")


def test_preview_respects_the_display_boundary() -> None:
    at_limit = "x" * COMMAND_DISPLAY_MAX
    over_limit = "x" * (COMMAND_DISPLAY_MAX + 1)
    assert at_limit in _card(at_limit)
    assert "还有未显示部分" not in _card(at_limit)
    assert over_limit not in _card(over_limit)
    assert "x" * (COMMAND_DISPLAY_MAX - 1) + "…" in _card(over_limit)
    assert "还有未显示部分" in _card(over_limit)
    assert over_limit in _explain(over_limit)


def test_main_preview_flattens_whitespace_but_explain_keeps_short_newlines() -> None:
    command = "echo one\necho two"
    assert "echo one echo two" in _card(command)
    assert "echo one\necho two" in _explain(command)


def test_preview_escapes_html() -> None:
    command = 'echo "<script>alert(1)</script>"'
    for rendered in (_card(command), _explain(command)):
        assert "<script>" not in rendered
        assert "&lt;script&gt;" in rendered


def test_unknown_copy_is_neutral_and_never_says_continue() -> None:
    command = "totally-unknown-tool --flag value"
    for rendered in (_card(command), _explain(command)):
        assert "本插件不认识" not in rendered
        assert "不确定就拒绝" not in rendered
        assert "看不出这条命令会动什么东西" not in rendered
    assert "暂未识别出具体动作" in _card(command)
    assert _rule_conclusion("", "notice", "recoverable", unknown=True) == "需你确认"
    assert _rule_conclusion("", "notice", "recoverable", uncertain=True) == "需你确认"
    assert _rule_conclusion("delete", "critical", "irreversible", unknown=True) == "建议拒绝"


def test_non_interactive_card_has_disabled_buttons_and_no_actions() -> None:
    rendered = _card("npm test", interactive=False)
    assert "data-neko-action" not in rendered
    assert rendered.count("disabled") == 3


def test_onboarding_entry_is_registered() -> None:
    meta = getattr(AgentDeskmatePlugin.onboarding_test_card, "__neko_event_meta__", None)
    assert meta is not None
    assert meta.id == "onboarding_test_card"
    assert meta.event_type == "plugin_entry"


def test_test_card_creates_only_a_chat_card() -> None:
    ctx = FakeCtx()
    result = asyncio.run(_plugin(ctx).onboarding_test_card())
    assert result.is_ok(), result
    assert len(ctx.cards) == 1
    fields = ctx.cards[0]
    assert fields["summary"] == "同桌猫 · 测试卡"
    assert fields.get("actions", {}) == {}
    assert "测试卡" in fields["html"]
    assert "npm test" in fields["html"]
    assert "data-neko-action" not in fields["html"]


def test_test_card_failure_is_an_err() -> None:
    ctx = FakeCtx(create_error=CardSubmissionError("本地队列拒了"))
    result = asyncio.run(_plugin(ctx).onboarding_test_card())
    assert result.is_err()
    assert "测试卡没提交成功" in str(result.err())


def test_test_card_requires_a_running_plugin() -> None:
    ctx = FakeCtx()
    result = asyncio.run(_plugin(ctx, running=False).onboarding_test_card())
    assert result.is_err()
    assert ctx.cards == []


def test_both_panels_render_test_button_in_hook_management() -> None:
    root = Path(__file__).parents[1] / "ui"
    for name in ("panel.tsx", "panel.en.tsx"):
        text = (root / name).read_text(encoding="utf-8")
        assert "panel.onboarding.title" not in text
        assert 'id="deskmate-hooks-claude-core"' in text
        assert 'hasAction("onboarding_test_card")' in text
        assert 'props.api.call("onboarding_test_card"' in text
        assert "panel.onboarding.test_note" in text
