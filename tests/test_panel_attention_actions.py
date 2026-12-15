"""面板遗留 bug：停止文案与 attention 授权动作。"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_panel_renders_attention_actions_and_never_signs_directly() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "action_scopes" in panel
    assert 'props.api.call(\n        "approval_authorize",\n        { scopes, confirm: false },' in panel
    assert "attentionActionButton(a)" in panel
    assert 'item.action === "approval_authorize"' in panel
    assert "{ scopes, confirm: true }" not in panel
    assert english.endswith(panel)


def test_stopped_copy_does_not_tell_user_to_install() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    locales = "\n".join(
        (ROOT / "i18n" / name).read_text(encoding="utf-8")
        for name in ("zh-CN.json", "en.json")
    )
    assert "去安装" not in panel
    assert "去安装" not in locales
    assert 'defaultValue: "已停止"' in panel
    assert "在插件管理器里启动它" in panel
