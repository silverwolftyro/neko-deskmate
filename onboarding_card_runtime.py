"""Onboarding test-card runtime.

The plugin entry point keeps UI/plugin decorators and resolves rendering helpers
per call.  This function only checks approval service state, builds a fixed test
banner, and creates a chat card; it never executes commands, creates pending
approvals, writes audit rows, or tests Agent connectivity.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class OnboardingCardDeps:
    """Entry-point globals resolved once per onboarding card request."""

    build_card_html: Callable[..., str]
    card_css: str
    card_submission_error: type[BaseException]
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def create_onboarding_card(host: Any, deps: OnboardingCardDeps):
    """发一张无副作用的展示卡；不进入审批状态机。"""
    if host._approval is None or not host._approval.running():
        return deps.err(deps.sdk_error("同桌猫没在运行，先启动插件再发测试卡。"))
    banner = (
        '<div style="margin-bottom:8px;padding:8px 10px;border-radius:8px;'
        'background:var(--neko-hud-subtle-bg,rgba(0,0,0,.06));'
        'border:1px solid var(--neko-popup-border-color,#e5e7eb);'
        'font-size:12px;line-height:1.5;overflow-wrap:anywhere">'
        '<strong>测试卡：不会执行命令，也不会创建待审批。</strong><br>'
        '只验证 N.E.K.O 卡片显示；下面的审批按钮不可用。'
        '</div>'
    )
    html = banner + deps.build_card_html(
        subject="测试", tool_summary="Bash: npm test",
        session_id="onboarding-preview", working_directory=None,
        command="npm test", risk="notice", interactive=False,
    )
    try:
        card = await host.ctx.create_card(
            html=html, css=deps.card_css, summary="同桌猫 · 测试卡",
        )
    except deps.card_submission_error as exc:
        host.logger.warning("测试卡提交失败（{}）：{}",
                            type(exc).__name__, exc)
        return deps.err(deps.sdk_error(f"测试卡没提交成功：{exc}"))
    host.logger.info("测试卡已弹出 {}", card.id)
    return deps.ok({"message": "测试卡已发送；不会执行命令或创建待审批。",
               "card_id": card.id})
