"""Approval transport constants have one authority."""
from __future__ import annotations

from plugin.plugins.agent_deskmate import approval, approval_cards, approval_contracts, approval_http


def test_approval_modules_reexport_contract_values() -> None:
    assert approval_http.HOOK_PATH == approval_contracts.HOOK_PATH
    assert approval_http.STOP_PATH == approval_contracts.STOP_PATH
    assert approval.HOOK_PATH == approval_contracts.HOOK_PATH
    assert approval.DEFAULT_TIMEOUT_SECONDS == approval_contracts.DEFAULT_TIMEOUT_SECONDS
    assert approval.DEFAULT_RETENTION_SECONDS == approval_contracts.DEFAULT_RETENTION_SECONDS
    assert approval_cards.DEFAULT_TIMEOUT_SECONDS == approval_contracts.DEFAULT_TIMEOUT_SECONDS
