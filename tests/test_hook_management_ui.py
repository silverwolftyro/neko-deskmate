"""Hook management has one write surface, honest status, and folded groups."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).parents[1]


def _section(text: str, start: str, end: str) -> str:
    return text.split(start, 1)[1].split(end, 1)[0]


def test_hook_tab_is_the_only_write_surface() -> None:
    text = (ROOT / "ui" / "panel.tsx").read_text(encoding="utf-8")
    status = _section(text, "  const statusTab = (", "  const hookItems:")
    hooks = _section(text, "  const hooksTab = (", "  const settingsTab = (")
    settings = _section(text, "  const settingsTab = (", "  const onAttentionAction =")

    assert text.count("onClick={onSaveHooks}") == 1
    assert "{codexCard}" in hooks
    assert "{codexCard}" not in status
    assert "claudeHooksCard" not in text
    assert 'props.api.call(\n        "codex_hook_install"' not in text
    assert 'props.api.call(\n        "codex_hook_uninstall"' not in text
    assert "panel.settings.claude_hooks" not in settings
    assert "panel.card.approval" not in status
    assert "panel.dsh.title" not in status
    assert 'dsh_observer_install' not in status
    assert 'dsh_observer_uninstall' not in status
    assert 'dsh_observer_install' in hooks
    assert 'dsh_observer_uninstall' in hooks


def test_hook_management_is_reachable_only_from_top_tab() -> None:
    text = (ROOT / "ui" / "panel.tsx").read_text(encoding="utf-8")
    status = _section(text, "  const statusTab = (", "  const hookItems:")
    attention = _section(text, "  const onAttentionAction =", "  // ── 日志页")

    assert 'setTab("hooks")' not in text
    assert 'panel.hook.manage"' not in text
    assert "打开 Hook 管理" not in text
    assert "打开 Hook 管理" not in status
    assert 'item.action === "hook_install"' not in attention
    assert 'item.action === "codex_hook_install"' not in attention
    assert "panel.tab.hooks" in text
    assert "<Tabs\n        key={tab}" not in text


def test_current_and_pending_hook_states_are_distinct() -> None:
    text = (ROOT / "ui" / "panel.tsx").read_text(encoding="utf-8")
    assert "const [installedClaudeHooks, setInstalledClaudeHooks]" in text
    assert "const [installedCodexHook, setInstalledCodexHook]" in text
    assert "setInstalledClaudeHooks(installedClaude)" in text
    assert "setInstalledCodexHook(installedCodex)" in text
    assert "selected !== installed" in text
    assert 'currentLabel + " · " + pendingLabel' in text
    assert "selectedCodexHook !== installedCodexHook" in text
    assert 'defaultValue: "待启用"' in text
    assert 'defaultValue: "待停用"' in text
    assert 'defaultValue: "已连接"' in text
    assert 'defaultValue: "未连接"' in text


def test_hook_groups_are_folded_and_copy_is_plain() -> None:
    text = (ROOT / "ui" / "panel.tsx").read_text(encoding="utf-8")
    assert 'id="deskmate-hooks-claude-core"' in text
    assert 'id="deskmate-hooks-claude-advanced"' in text
    assert 'id="deskmate-hooks-codex"' in text
    assert 'id="deskmate-hooks-dsh"' in text
    assert "按需启用连接。修改后点「保存并应用」" in text
    assert "Codex 审批请求（安装时自动授信）" not in text
    assert "当前连接状态" not in text
    assert "保存时停用" not in text


def test_hook_copy_exists_in_both_locales() -> None:
    required = {
        "panel.hook.manage_hint",
        "panel.hook.group.claude_core",
        "panel.hook.group.claude_advanced",
        "panel.hook.group.codex",
        "panel.hook.group.dsh",
        "panel.hook.checking",
        "panel.hook.pending_enable",
        "panel.hook.pending_disable",
        "panel.hook.installed",
        "panel.hook.not_installed",
        "panel.hook.event.codex",
        "panel.hook.event.codex_help",
        "panel.hook.event.permission_help",
        "panel.hook.manage_save",
        "panel.codex.needs_trust",
        "panel.dsh.connection",
    }
    for locale in ("zh-CN", "en"):
        data = json.loads((ROOT / "i18n" / f"{locale}.json").read_text(encoding="utf-8"))
        assert required <= data.keys()
        assert all(data[key].strip() for key in required)
