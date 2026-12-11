"""A2607 抽取契约：唯一实现、旧路径兼容、叶子依赖不倒灌。"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from plugin.plugins.agent_deskmate import (
    approval,
    approval_cards,
    approval_http,
    approval_policy,
    approval_store,
    broadcast,
    commands,
    redact,
    waiting_view,
)

MOVED_CALLABLES = (
    "WarningPolicy",
    "agent_display",
    "tool_action_summary",
    "tool_action_explanation",
    "build_tool_explain_html",
    "advice_text",
    "is_known_advice_state",
    "normalize_warning_mode",
    "describe_upstream",
    "compact_path",
    "build_card_html",
    "explain_request",
    "plan_review_explanation",
    "build_plan_explain_html",
    "build_explain_html",
    "build_card_actions",
    "build_authorize_actions",
    "build_authorize_html",
    "build_result_html",
)


def test_old_approval_imports_are_the_same_card_layer_objects() -> None:
    for name in MOVED_CALLABLES:
        assert getattr(approval, name) is getattr(approval_cards, name)


def test_redact_has_one_canonical_implementation() -> None:
    assert approval.redact is redact.redact
    assert broadcast.redact is redact.redact


def test_irreversible_classes_have_one_leaf_definition() -> None:
    assert commands.IRREVERSIBLE_CLASSES is approval.IRREVERSIBLE_CLASSES
    assert commands.IRREVERSIBLE_CLASSES is approval_cards.IRREVERSIBLE_CLASSES
    assert waiting_view.IRREVERSIBLE_CLASSES is commands.IRREVERSIBLE_CLASSES


def test_card_layer_does_not_import_stateful_modules() -> None:
    source = Path(approval_cards.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    forbidden = {"approval", "waiting_view", "broadcast"}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        assert (node.module or "").split(".")[0] not in forbidden


def test_moved_callables_are_not_redefined_in_approval() -> None:
    source = Path(approval.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert not defined.intersection(MOVED_CALLABLES)


MOVED_POLICY_CALLABLES = (
    "Classification",
    "classify_command",
    "classify_tool_input",
    "assess_risk",
    "assess_tier",
    "effective_max_severity",
    "auto_decide_gate",
    "auto_review_gate",
    "local_facts_for",
    "request_has_command",
    "safe_conclusion",
)
MOVED_STORE_CALLABLES = (
    "AuthorizationRecord",
    "AuditRecord",
    "load_authorization",
    "audit_row_for_disk",
)
MOVED_HTTP_CALLABLES = (
    "_HookHandler",
    "is_user_interaction_tool",
    "_agent_of",
    "hook_response",
    "no_decision_response",
)


def test_old_approval_imports_are_the_same_second_cut_objects() -> None:
    groups = (
        (approval_policy, MOVED_POLICY_CALLABLES),
        (approval_store, MOVED_STORE_CALLABLES),
        (approval_http, MOVED_HTTP_CALLABLES),
    )
    for module, names in groups:
        for name in names:
            assert getattr(approval, name) is getattr(module, name)


def test_second_cut_callable_signatures_stay_compatible() -> None:
    groups = (
        (approval_policy, MOVED_POLICY_CALLABLES),
        (approval_store, MOVED_STORE_CALLABLES),
        (approval_http, MOVED_HTTP_CALLABLES),
    )
    for module, names in groups:
        for name in names:
            assert inspect.signature(getattr(approval, name)) == inspect.signature(
                getattr(module, name)
            )


def test_second_cut_constants_keep_their_canonical_objects() -> None:
    assert approval.HOOK_PATH == approval_http.HOOK_PATH
    assert approval.MAX_INFLIGHT == approval_http.MAX_INFLIGHT
    assert approval.INPUT_MAX_BODY_BYTES == approval_http.INPUT_MAX_BODY_BYTES
    assert approval.AUDIT_FILE_MAX_BYTES == approval_store.AUDIT_FILE_MAX_BYTES
    assert approval.DECIDED_BY_EXPIRED == approval_store.DECIDED_BY_EXPIRED


def test_second_cut_leaf_modules_do_not_import_approval() -> None:
    for module in (approval_policy, approval_store, approval_http):
        tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.ImportFrom) or node.level != 1:
                continue
            assert (node.module or "").split(".")[0] not in {
                "approval", "waiting_view", "broadcast",
            }


def test_second_cut_definitions_are_not_duplicated_in_approval() -> None:
    tree = ast.parse(Path(approval.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    moved = set(MOVED_POLICY_CALLABLES + MOVED_STORE_CALLABLES + MOVED_HTTP_CALLABLES)
    assert not defined.intersection(moved)
