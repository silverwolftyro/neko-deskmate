"""Waiting-view risk helper regressions."""
from __future__ import annotations

from plugin.plugins.agent_deskmate.waiting_view import (
    ApprovalRow,
    SessionCard,
    _has_high_risk,
    _has_irreversible,
    _is_high_risk,
    _is_irreversible,
)


def _row(**changes: object) -> ApprovalRow:
    values: dict[str, object] = {
        "request_id": "r1",
        "text": "demo",
        "working_directory": "",
    }
    values.update(changes)
    return ApprovalRow(**values)  # type: ignore[arg-type]


def _card(*rows: ApprovalRow) -> SessionCard:
    return SessionCard(
        agent="claude-code", session="s1", status="waiting",
        elapsed=0, summary="", approvals=rows,
    )


def test_dry_run_and_missing_target_suppress_risk_helpers() -> None:
    for row in (
        _row(risk="critical", action_class="irreversible", dry_run=True),
        _row(risk="critical", action_class="irreversible", target_missing=True),
    ):
        assert not _is_irreversible(row)
        assert not _is_high_risk(row)
        assert not _has_irreversible(_card(row))
        assert not _has_high_risk(_card(row))


def test_irreversible_and_discard_are_high_risk_without_severity() -> None:
    for row in (
        _row(action_class="irreversible"),
        _row(rule="discard"),
    ):
        assert _is_irreversible(row)
        assert _is_high_risk(row)
        assert _has_irreversible(_card(row))
        assert _has_high_risk(_card(row))


def test_high_severity_is_not_necessarily_irreversible() -> None:
    row = _row(risk="high")
    assert not _is_irreversible(row)
    assert _is_high_risk(row)
    assert not _has_irreversible(_card(row))
    assert _has_high_risk(_card(row))
