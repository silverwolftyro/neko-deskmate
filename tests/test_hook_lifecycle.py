"""Hook lifecycle has one authority; legacy modules are removed in 0.6.252."""
from __future__ import annotations

from pathlib import Path

from plugin.plugins.agent_deskmate import hook_lifecycle


def test_legacy_hook_modules_are_removed() -> None:
    root = Path(hook_lifecycle.__file__).parent
    for name in (
        "hook_install_runtime",
        "hook_manage_runtime",
        "hook_uninstall_runtime",
        "codex_hook_install",
        "codex_hook_status_runtime",
    ):
        assert not (root / f"{name}.py").exists()


def test_claude_hook_event_selection_has_one_owner() -> None:
    assert len(hook_lifecycle.CLAUDE_HOOK_EVENTS) == len(set(hook_lifecycle.CLAUDE_HOOK_EVENTS))
