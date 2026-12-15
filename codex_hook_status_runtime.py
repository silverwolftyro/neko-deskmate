"""Codex hook read-only status runtime.

The plugin entry point keeps UI/plugin decorators and resolves status helpers per
call.  This function only checks approval service presence and invokes the
read-only status probe in a thread; it never repairs hooks, writes trust records,
or reads observation data.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class CodexHookStatusDeps:
    """Entry-point globals resolved once per Codex hook status request."""

    codex_hook_status_of: Callable[..., Any]
    codex_hooks_path: Callable[[], Any]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def codex_hook_status(host: Any, deps: CodexHookStatusDeps):
    """只读体检。面板是消费者，修的事归 `codex_hook_install`。"""
    if host._approval is None:
        return deps.err(deps.sdk_error("审批服务未运行"))
    result = await deps.asyncio.to_thread(
        deps.codex_hook_status_of,
        config_path=deps.codex_hooks_path(),
        data_dir=host.data_path(),
        plugin_dir=host.plugin_dir,
    )
    return deps.ok(result)
