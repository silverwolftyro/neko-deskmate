"""A2607 抽取契约：唯一实现、旧路径兼容、叶子依赖不倒灌。"""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path
from types import SimpleNamespace

from plugin.plugins.agent_deskmate import (
    approval,
    approval_authorize_runtime,
    approval_card_runtime,
    approval_cards,
    approval_decide_runtime,
    approval_explanation,
    approval_http,
    approval_policy,
    approval_record,
    approval_request,
    approval_store,
    approval_wiring,
    broadcast,
    broadcast_review_settings,
    broadcast_speak_settings,
    card_advice,
    codex_hook_install,
    codex_hook_status_runtime,
    commands,
    completion_store,
    configuration,
    delivery,
    dump_events_runtime,
    explain_context_settings,
    explanation_card_runtime,
    guard_actions,
    hook_install_runtime,
    hook_uninstall_runtime,
    hub_actions,
    hub_card_settings,
    mine_roots_settings,
    model_connection_settings,
    model_test_runtime,
    notification_settings,
    observation_pipeline,
    observation_wiring,
    onboarding_card_runtime,
    panel_context_runtime,
    redact,
    speak_test_runtime,
    startup_checks,
    status_runtime,
    view_probe_runtime,
    voice_settings,
    waiting_view,
    waiting_view_runtime,
    watch_state,
)

explanation_review_module = importlib.import_module(
    "plugin.plugins.agent_deskmate.explanation_review"
)
panel_hook_health_module = importlib.import_module(
    "plugin.plugins.agent_deskmate.panel_hook_health"
)
panel_agent_snapshot_module = importlib.import_module(
    "plugin.plugins.agent_deskmate.panel_agent_snapshot"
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


MOVED_DELIVERY_CALLABLES = (
    "_speak_notice",
    "_should_speak",
    "_prune_pending_jobs",
    "_PushJob",
    "_deliver_notice",
    "_NoticeJob",
)


def test_old_entry_point_imports_are_the_same_delivery_objects() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    for name in MOVED_DELIVERY_CALLABLES:
        assert getattr(entry_point, name) is getattr(delivery, name)
    assert entry_point.SOURCE is delivery.SOURCE
    assert entry_point.SPOKEN_ROLES is delivery.SPOKEN_ROLES
    assert entry_point.MAX_PENDING_PUSHES == delivery.MAX_PENDING_PUSHES
    assert entry_point.PUSH_JOB_TTL_SECONDS == delivery.PUSH_JOB_TTL_SECONDS


def test_delivery_callable_signatures_stay_compatible() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    for name in MOVED_DELIVERY_CALLABLES:
        assert inspect.signature(getattr(entry_point, name)) == inspect.signature(
            getattr(delivery, name)
        )


def test_delivery_definitions_are_not_duplicated_in_entry_point() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert not defined.intersection(MOVED_DELIVERY_CALLABLES)


def test_delivery_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(delivery.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)


def test_old_entry_point_exports_are_the_same_observation_objects() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    assert entry_point.ObservationDeps is observation_pipeline.ObservationDeps
    assert entry_point.run_observation_pipeline is observation_pipeline.run_observation_pipeline


def test_observation_pipeline_signature_stays_compatible() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    assert inspect.signature(entry_point.run_observation_pipeline) == inspect.signature(
        observation_pipeline.run_observation_pipeline
    )


def test_entry_point_poll_once_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    poll = next(node for node in cls.body
                if isinstance(node, ast.FunctionDef) and node.name == "_poll_once")
    assert len(poll.body) == 2  # docstring + return
    returned = poll.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "run_observation_pipeline"


def test_observation_pipeline_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(observation_pipeline.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)


def test_observation_deps_keep_runtime_patch_seams() -> None:
    fields = set(observation_pipeline.ObservationDeps.__dataclass_fields__)
    assert {
        "hits_for_event", "broadcast_reviewer", "resolve_model_config", "time",
        "event_order_max", "event_order_grace_seconds", "event_dedup_max",
        "event_state_fed", "event_state_done", "max_broadcast_per_tick",
        "max_pending_pushes",
    } <= fields


def test_subagent_boundaries_are_isolated_but_tool_actions_remain_visible() -> None:
    for event_name in ("turn_end", "waiting_input", "waiting"):
        assert observation_pipeline._is_subagent_boundary(SimpleNamespace(
            event=event_name, sidechain=True, subagent_id=""))
        assert observation_pipeline._is_subagent_boundary(SimpleNamespace(
            event=event_name, sidechain=False, subagent_id="child"))
    assert not observation_pipeline._is_subagent_boundary(SimpleNamespace(
        event="turn_end", sidechain=False, subagent_id=""))
    assert not observation_pipeline._is_subagent_boundary(SimpleNamespace(
        event="tool_use", sidechain=True, subagent_id="child"))


MOVED_CONFIGURATION_SCHEMAS = (
    "ExplainContextUpdate",
    "ModelConnectionUpdate",
    "NotificationSettingsUpdate",
    "HubCardSettingsUpdate",
    "StatusReply",
    "DumpEventsReply",
    "PendingListReply",
    "AuditListReply",
    "ScanNowReply",
)
MOVED_CONFIGURATION_CALLABLES = (
    "_expand",
    "_normalize_root",
    "_to_number",
    "_hub_card_retention",
    "_background_silence_seconds",
    "_input_guard_settings",
    "_to_bool",
    "_watch_section",
    "_approval_section",
    "_model_section",
    "_tracker_section",
    "_debug_section",
    "_workspace_mode_of",
    "_tracker_config",
    "_verbosity_of",
    "_explain_context_enabled",
    "resolve_model_config",
    "_advisor_from_config",
    "_has_model_key",
    "_reviewer_from_config",
    "_broadcast_reviewer",
    "_mine_roots",
)


def test_old_entry_point_imports_are_the_same_configuration_objects() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    for name in MOVED_CONFIGURATION_SCHEMAS + MOVED_CONFIGURATION_CALLABLES:
        assert getattr(entry_point, name) is getattr(configuration, name)
    assert entry_point.MINE_ROOTS_MAX == configuration.MINE_ROOTS_MAX
    assert entry_point.MINE_ROOT_MAX_CHARS == configuration.MINE_ROOT_MAX_CHARS
    assert entry_point.WORKSPACE_MODE_DIRNAME == configuration.WORKSPACE_MODE_DIRNAME
    assert entry_point.WORKSPACE_MODE_LABEL == configuration.WORKSPACE_MODE_LABEL
    assert entry_point._REVIEWER_GAP is configuration._REVIEWER_GAP


def test_configuration_callable_signatures_stay_compatible() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    for name in MOVED_CONFIGURATION_CALLABLES:
        assert inspect.signature(getattr(entry_point, name)) == inspect.signature(
            getattr(configuration, name)
        )


def test_configuration_definitions_are_not_duplicated_in_entry_point() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert not defined.intersection(
        MOVED_CONFIGURATION_SCHEMAS + MOVED_CONFIGURATION_CALLABLES
    )


def test_configuration_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(configuration.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

MOVED_REQUEST_CALLABLES = (
    "ApprovalRequest",
    "_field_text",
    "_tool_summary",
    "_primary_key",
    "_full_command",
    "build_request",
    "_clean_upstream",
)


def test_old_approval_imports_are_the_same_request_objects() -> None:
    for name in MOVED_REQUEST_CALLABLES:
        assert getattr(approval, name) is getattr(approval_request, name)


def test_request_callable_signatures_stay_compatible() -> None:
    for name in MOVED_REQUEST_CALLABLES:
        assert inspect.signature(getattr(approval, name)) == inspect.signature(
            getattr(approval_request, name)
        )


def test_request_definitions_are_not_duplicated_in_approval() -> None:
    tree = ast.parse(Path(approval.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert not defined.intersection(MOVED_REQUEST_CALLABLES)


def test_request_module_does_not_import_stateful_approval() -> None:
    tree = ast.parse(Path(approval_request.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        assert (node.module or "").split(".")[0] not in {
            "approval", "waiting_view", "broadcast",
        }


def test_request_runtime_patch_seams_stay_compatible() -> None:
    assert approval.ApprovalGateway.submit.__globals__["build_request"] is approval.build_request
    assert approval_request.uuid is approval.uuid
    assert approval_request.time is approval.time

MOVED_RECORD_CALLABLES = ("PendingApproval",)


def test_old_approval_imports_are_the_same_record_object() -> None:
    assert approval.PendingApproval is approval_record.PendingApproval


def test_record_signature_stays_compatible() -> None:
    assert inspect.signature(approval.PendingApproval) == inspect.signature(
        approval_record.PendingApproval
    )


def test_record_is_not_redefined_in_approval() -> None:
    tree = ast.parse(Path(approval.__file__).read_text(encoding="utf-8"))
    defined = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
    }
    assert "PendingApproval" not in defined


def test_record_module_does_not_import_stateful_approval() -> None:
    tree = ast.parse(Path(approval_record.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom) or node.level != 1:
            continue
        assert (node.module or "").split(".")[0] not in {
            "approval", "waiting_view", "broadcast",
        }


def test_record_runtime_patch_seams_stay_compatible() -> None:
    assert approval.ApprovalGateway.submit.__globals__["PendingApproval"] is approval.PendingApproval
    assert approval_record.threading is approval.threading
    assert approval_record._iso is approval._iso
    assert approval_record._target_is_opaque is approval._target_is_opaque
    assert approval_record._is_git_clean_dry_run is approval._is_git_clean_dry_run

def test_entry_point_ensure_watchers_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_ensure_watchers")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "ensure_watchers"


def test_watcher_deps_keep_runtime_patch_seams() -> None:
    fields = set(observation_wiring.WatcherDeps.__dataclass_fields__)
    assert {
        "watch_section", "expand", "observed_data_path", "to_number", "to_bool",
        "approval_section", "claude_code_adapter", "gateway_adapter",
        "gateway_read_error", "codex_adapter", "opencode_adapter",
        "opencode_read_error", "broadcaster", "coalescer", "source",
    } <= fields


def test_watcher_wiring_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(observation_wiring.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_start_approval_service_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_start_approval_service")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "start_approval_service"


def test_approval_service_deps_keep_runtime_patch_seams() -> None:
    fields = set(approval_wiring.ApprovalServiceDeps.__dataclass_fields__)
    assert {
        "thread_pool_executor", "advisor_from_config", "approval_section", "to_number",
        "hooks_default_port", "default_timeout_seconds", "default_retention_seconds",
        "auto_off", "auto_low_risk_only", "input_guard_settings", "input_control_store",
        "input_control_guard", "security_alert_store", "security_alert_manager",
        "approval_gateway", "ensure_relay_token", "to_bool", "counts_filename",
        "reviewer_gap", "reviewer_from_config", "hook_timeout_seconds", "time",
    } <= fields


def test_approval_wiring_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(approval_wiring.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_sync_waiting_view_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_sync_waiting_view")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Expr)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "sync_waiting_view"


def test_waiting_view_deps_keep_runtime_patch_seams() -> None:
    fields = set(waiting_view_runtime.WaitingViewDeps.__dataclass_fields__)
    assert {
        "hub_card_retention", "background_silence_seconds", "session_cards",
        "hub_dismissal_hides", "ignored_card", "input_guard_row",
        "security_alert_row", "waiting_state", "max_sessions",
        "waiting_retry_seconds", "build_waiting_html", "build_waiting_summary",
        "title", "waiting_css", "build_waiting_actions", "card_submission_error",
    } <= fields


def test_waiting_view_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(waiting_view_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_panel_context_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "panel_context")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "load_panel_context"


def test_panel_context_deps_keep_runtime_patch_seams() -> None:
    fields = set(panel_context_runtime.PanelContextDeps.__dataclass_fields__)
    assert {
        "hub_card_retention", "mine_roots", "has_model_key", "service_down",
        "asyncio", "build_panel_state", "to_bool", "final_reply_mode",
        "background_silence_seconds", "input_guard_settings",
        "explain_context_enabled", "time",
    } <= fields


def test_panel_context_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(panel_context_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_reset_watch_state_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_reset_watch_state")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "reset_watch_state"


def test_watch_state_deps_keep_runtime_patch_seams() -> None:
    fields = set(watch_state.WatchStateDeps.__dataclass_fields__)
    assert {
        "progress_tracker", "final_reply_manager", "notice_merger",
        "gated_failure_log", "queue_module", "ordered_dict_factory",
        "deque_factory", "notice_merge_seconds", "review_log_limit",
    } <= fields


def test_watch_state_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(watch_state.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_explanation_review_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_explanation_review")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "explanation_review"


def test_explanation_review_deps_keep_runtime_patch_seams() -> None:
    fields = set(explanation_review_module.ExplanationReviewDeps.__dataclass_fields__)
    assert {
        "explain_context_enabled", "heredoc_script_summary", "command_of",
        "state_ok", "state_disabled", "state_unauthorized", "state_no_key",
        "state_error", "asyncio", "read_agent_intent", "local_facts_for",
        "task_evidence_supported",
    } <= fields


def test_explanation_review_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(explanation_review_module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_advice_for_card_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_advice_for_card")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "advice_for_card"


def test_card_advice_deps_keep_runtime_patch_seams() -> None:
    fields = set(card_advice.CardAdviceDeps.__dataclass_fields__)
    assert {
        "advice_state_fallback", "command_of", "command_length",
        "command_display_max", "asyncio", "display_state_for_outcome",
        "conclusion_unsure", "safe_conclusion", "state_ok",
    } <= fields


def test_card_advice_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(card_advice.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_create_approval_card_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_create_approval_card")
    assert len(method.body) == 1
    returned = method.body[0]
    assert isinstance(returned, ast.Expr)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "create_approval_card"


def test_entry_point_settle_approval_card_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_settle_approval_card")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Expr)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "settle_approval_card"


def test_approval_card_deps_keep_runtime_patch_seams() -> None:
    fields = set(approval_card_runtime.ApprovalCardDeps.__dataclass_fields__)
    assert {
        "describe_actor", "advice_state_fallback", "conclusion_unsure",
        "request_has_command", "asyncio", "command_of", "tool_action_summary",
        "plan_review_tool", "build_card_html", "card_css", "build_card_actions",
        "card_submission_error", "decided_by_terminal", "decided_by_user",
        "decided_by_ai", "approve_allow", "auto_allow_notice", "build_result_html",
    } <= fields


def test_approval_card_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(approval_card_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_startup_checks_are_only_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "_check_installed_hook_port": "check_installed_hook_port",
        "_check_input_guard_hook": "check_input_guard_hook",
        "_check_codex_relay": "check_codex_relay",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.FunctionDef) and node.name == method_name)
        assert len(method.body) == 2
        returned = method.body[1]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Call)
        assert isinstance(returned.value.func, ast.Name)
        assert returned.value.func.id == function_name


def test_startup_check_deps_keep_runtime_patch_seams() -> None:
    assert {
        "settings_path", "installed_hook", "classify_hook", "refine_with_relay",
        "session_end_event_name", "classify_session_end_hook", "hookhealth",
        "stop_event_name", "source_relay_path", "sync_relay",
    } <= set(startup_checks.InstalledHookCheckDeps.__dataclass_fields__)
    assert {
        "settings_path", "installed_hook", "pre_tool_event_name", "pre_skill_event_name",
        "input_guard_script_name", "input_guard_policy_name", "security_alert_script_name",
        "relay_matches", "path_type", "classify_input_guard_hook",
        "input_guard_version_supported", "claude_code_version", "outdated",
        "script_missing", "sync_input_guard",
    } <= set(startup_checks.InputGuardCheckDeps.__dataclass_fields__)
    assert {
        "codex_hooks_path", "codex_relay_script", "codex_relay_script_name",
        "cc_relay_script_name", "relay_matches", "sync_relay",
    } <= set(startup_checks.CodexRelayCheckDeps.__dataclass_fields__)


def test_startup_checks_do_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(startup_checks.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_approval_explain_is_validation_and_submission_only() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "approval_explain")
    called = {
        node.func.id for node in ast.walk(method)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert "build_approval_explanation" in called
    assert "explain_request" not in called
    assert "safe_conclusion" not in called


def test_approval_explanation_deps_keep_runtime_patch_seams() -> None:
    fields = set(approval_explanation.ApprovalExplanationDeps.__dataclass_fields__)
    assert {
        "plan_review_tool", "plan_review_explanation", "request_has_command",
        "tool_action_explanation", "asyncio", "explain_request", "command_of",
        "advice_text", "advice_state_fallback", "advice_state_ready", "verbosity_of",
        "describe_actor", "safe_conclusion", "rule_conclusion",
    } <= fields


def test_approval_explanation_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(approval_explanation.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_notifications_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_notifications")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_notifications"


def test_notification_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(notification_settings.NotificationSettingsDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "final_reply_mode", "has_model_key",
        "tracker_section", "mode_info", "auth_scope_final_reply_cloud", "to_bool",
    } <= fields


def test_notification_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(notification_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_model_connection_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_model_connection")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_model_connection"


def test_model_connection_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(model_connection_settings.ModelConnectionSettingsDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "validate_http_url",
        "advisor_from_config", "reviewer_from_config",
    } <= fields


def test_model_connection_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(model_connection_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_roots_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_roots")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_roots"


def test_mine_roots_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(mine_roots_settings.MineRootsSettingsDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "mine_root_max_chars", "mine_roots_max",
        "path_type", "normalize_root",
    } <= fields


def test_mine_roots_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(mine_roots_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_speak_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_speak")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_speak"


def test_broadcast_speak_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(broadcast_speak_settings.BroadcastSpeakSettingsDeps.__dataclass_fields__)
    assert {"err", "ok", "sdk_error", "has_model_key"} <= fields


def test_broadcast_speak_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(broadcast_speak_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_voice_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_voice")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_voice"


def test_voice_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(voice_settings.VoiceSettingsDeps.__dataclass_fields__)
    assert {"err", "ok", "sdk_error", "has_model_key"} <= fields


def test_voice_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(voice_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_hub_cards_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_hub_cards")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_hub_cards"


def test_hub_card_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(hub_card_settings.HubCardSettingsDeps.__dataclass_fields__)
    assert {"err", "ok", "sdk_error", "input_guard_settings"} <= fields


def test_hub_card_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(hub_card_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_explain_context_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_explain_context")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_explain_context"


def test_explain_context_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(explain_context_settings.ExplainContextSettingsDeps.__dataclass_fields__)
    assert {
        "explain_context_update", "to_bool", "tr", "err", "ok", "sdk_error",
    } <= fields


def test_explain_context_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(explain_context_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_set_broadcast_review_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "settings_set_broadcast_review")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "set_broadcast_review"


def test_broadcast_review_settings_deps_keep_runtime_patch_seams() -> None:
    fields = set(broadcast_review_settings.BroadcastReviewSettingsDeps.__dataclass_fields__)
    assert {
        "resolve_model_config", "auto_reviewer", "err", "ok", "sdk_error",
    } <= fields


def test_broadcast_review_settings_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(broadcast_review_settings.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_install_codex_hook_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "codex_hook_install")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "install_codex_hook"


def test_codex_hook_install_deps_keep_runtime_patch_seams() -> None:
    fields = set(codex_hook_install.CodexHookInstallDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "installed_codex_relay_path",
        "codex_relay_script_name", "cc_relay_script_name", "sync_relay",
        "relay_selfcheck", "codex_hooks_path", "write_config", "build_config",
        "trust_state", "grant_trust", "asyncio",
    } <= fields


def test_codex_hook_install_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(codex_hook_install.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_speak_test_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "speak_test")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "run_speak_test"


def test_speak_test_deps_keep_runtime_patch_seams() -> None:
    fields = set(speak_test_runtime.SpeakTestDeps.__dataclass_fields__)
    assert {
        "speak", "source", "speak_test_max", "has_model_key", "err", "ok", "sdk_error",
    } <= fields


def test_speak_test_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(speak_test_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_install_claude_hook_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "hook_install")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "install_claude_hook"


def test_hook_install_deps_keep_runtime_patch_seams() -> None:
    fields = set(hook_install_runtime.HookInstallDeps.__dataclass_fields__)
    assert {
        "input_guard_version_supported", "claude_code_version", "asyncio",
        "install_hook", "settings_path", "err", "ok", "sdk_error",
    } <= fields


def test_hook_install_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(hook_install_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_completion_store_methods_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "_persist_pending_completions": "persist_pending_completions",
        "_restore_pending_completions": "restore_pending_completions",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.FunctionDef) and node.name == method_name)
        assert len(method.body) == 2
        returned = method.body[1]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Call)
        assert isinstance(returned.value.func, ast.Name)
        assert returned.value.func.id == function_name


def test_completion_store_deps_keep_runtime_patch_seams() -> None:
    fields = set(completion_store.CompletionStoreDeps.__dataclass_fields__)
    assert {
        "pending_completions_filename", "atomic_write_json", "json", "expand",
        "watch_section", "iter_transcript_files", "time",
    } <= fields


def test_completion_store_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(completion_store.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_explanation_card_methods_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "_show_explain_card": "show_explain_card",
        "_note_button_unavailable": "note_button_unavailable",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        assert len(method.body) == 2
        returned = method.body[1]
        assert isinstance(returned, ast.Expr)
        assert isinstance(returned.value, ast.Await)
        assert isinstance(returned.value.value, ast.Call)
        assert isinstance(returned.value.value.func, ast.Name)
        assert returned.value.value.func.id == function_name


def test_explanation_card_deps_keep_runtime_patch_seams() -> None:
    fields = set(explanation_card_runtime.ExplanationCardDeps.__dataclass_fields__)
    assert {"build_explain_html", "card_css", "build_result_html"} <= fields


def test_explanation_card_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(explanation_card_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_view_probe_methods_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "view_probe": "create_probe",
        "view_probe_decide": "decide_probe",
        "view_probe_close": "close_probe",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        assert len(method.body) == 2
        returned = method.body[1]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Await)
        assert isinstance(returned.value.value, ast.Call)
        assert isinstance(returned.value.value.func, ast.Name)
        assert returned.value.value.func.id == function_name


def test_view_probe_deps_keep_runtime_patch_seams() -> None:
    fields = set(view_probe_runtime.ViewProbeDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "new_probe_id", "build_view_html", "view_css",
        "build_view_actions", "build_probe_result_html", "build_closed_html",
        "card_submission_error",
    } <= fields


def test_view_probe_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(view_probe_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_hub_actions_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "hub_toggle_card": "toggle_card",
        "hub_dismiss_card": "dismiss_card",
        "hub_confirm_background_end": "confirm_background_end",
        "hub_restore_card": "restore_card",
        "hub_restore_cards": "restore_cards",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        assert len(method.body) == (1 if method_name in {"hub_toggle_card", "hub_restore_card", "hub_restore_cards"} else 2)
        returned = method.body[-1]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Await)
        assert isinstance(returned.value.value, ast.Call)
        assert isinstance(returned.value.value.func, ast.Name)
        assert returned.value.value.func.id == function_name


def test_hub_action_deps_keep_runtime_patch_seams() -> None:
    fields = set(hub_actions.HubActionDeps.__dataclass_fields__)
    assert {
        "err", "ok", "sdk_error", "session_cards", "hub_card_retention",
        "background_silence_seconds", "hub_dismissal", "hub_snooze_seconds",
        "time", "lanlan_of",
    } <= fields


def test_hub_actions_do_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(hub_actions.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_guard_actions_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "input_guard_decide": "decide_input",
        "input_guard_revoke": "revoke_input",
        "security_alert_ack": "ack_security_alert",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        assert len(method.body) == 1
        returned = method.body[0]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Await)
        assert isinstance(returned.value.value, ast.Call)
        assert isinstance(returned.value.value.func, ast.Name)
        assert returned.value.value.func.id == function_name


def test_guard_action_deps_keep_runtime_patch_seams() -> None:
    fields = set(guard_actions.GuardActionDeps.__dataclass_fields__)
    assert {"err", "ok", "sdk_error", "time", "lanlan_of"} <= fields


def test_guard_actions_do_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(guard_actions.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_decide_approval_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "approval_decide")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "decide_approval"


def test_approval_decide_deps_keep_runtime_patch_seams() -> None:
    fields = set(approval_decide_runtime.ApprovalDecideDeps.__dataclass_fields__)
    assert {"decided_by_user", "approve_allow", "err", "ok", "sdk_error"} <= fields


def test_approval_decide_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(approval_decide_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_authorize_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "approval_authorize")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "authorize"


def test_approval_authorize_deps_keep_runtime_patch_seams() -> None:
    fields = set(approval_authorize_runtime.ApprovalAuthorizeDeps.__dataclass_fields__)
    assert {
        "auth_scopes", "auth_scope_final_reply_cloud", "authorization_headline",
        "card_css", "build_authorize_html", "build_authorize_actions",
        "build_result_html", "card_submission_error", "asyncio", "err", "ok",
        "sdk_error",
    } <= fields


def test_approval_authorize_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(approval_authorize_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_build_status_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "status")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "build_status"


def test_status_deps_keep_runtime_patch_seams() -> None:
    fields = set(status_runtime.StatusDeps.__dataclass_fields__)
    assert {"time", "asyncio", "code_fingerprint", "source", "stage", "status_reply"} <= fields


def test_status_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(status_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_dump_events_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "dump_events")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "dump_events"


def test_dump_events_deps_keep_runtime_patch_seams() -> None:
    fields = set(dump_events_runtime.DumpEventsDeps.__dataclass_fields__)
    assert {"watch_section", "expand", "asyncio", "dump_events_reply"} <= fields


def test_dump_events_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(dump_events_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_test_model_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "model_test")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "test_model"


def test_model_test_deps_keep_runtime_patch_seams() -> None:
    fields = set(model_test_runtime.ModelTestDeps.__dataclass_fields__)
    assert {"advisor_from_config", "asyncio", "err", "ok", "sdk_error"} <= fields


def test_model_test_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(model_test_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_create_onboarding_card_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "onboarding_test_card")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "create_onboarding_card"


def test_onboarding_card_deps_keep_runtime_patch_seams() -> None:
    fields = set(onboarding_card_runtime.OnboardingCardDeps.__dataclass_fields__)
    assert {
        "build_card_html", "card_css", "card_submission_error", "err", "ok",
        "sdk_error",
    } <= fields


def test_onboarding_card_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(onboarding_card_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_hook_uninstall_methods_are_thin_delegates() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    expected = {
        "hook_uninstall": "uninstall_claude_hook",
        "codex_hook_uninstall": "uninstall_codex_hook",
    }
    for method_name, function_name in expected.items():
        method = next(node for node in cls.body
                      if isinstance(node, ast.AsyncFunctionDef) and node.name == method_name)
        assert len(method.body) == 2
        returned = method.body[1]
        assert isinstance(returned, ast.Return)
        assert isinstance(returned.value, ast.Await)
        assert isinstance(returned.value.value, ast.Call)
        assert isinstance(returned.value.value.func, ast.Name)
        assert returned.value.value.func.id == function_name


def test_hook_uninstall_deps_keep_runtime_patch_seams() -> None:
    fields = set(hook_uninstall_runtime.HookUninstallDeps.__dataclass_fields__)
    assert {
        "uninstall_hook", "settings_path", "uninstall_config", "codex_hooks_path",
        "asyncio", "err", "ok", "sdk_error",
    } <= fields


def test_hook_uninstall_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(hook_uninstall_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_codex_hook_status_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "codex_hook_status")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Await)
    assert isinstance(returned.value.value, ast.Call)
    assert isinstance(returned.value.value.func, ast.Name)
    assert returned.value.value.func.id == "run_codex_hook_status"


def test_codex_hook_status_deps_keep_runtime_patch_seams() -> None:
    fields = set(codex_hook_status_runtime.CodexHookStatusDeps.__dataclass_fields__)
    assert {
        "codex_hook_status_of", "codex_hooks_path", "asyncio", "err", "ok",
        "sdk_error",
    } <= fields


def test_codex_hook_status_runtime_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(codex_hook_status_runtime.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_panel_hook_health_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_panel_hook_health")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "panel_hook_health"


def test_panel_hook_health_deps_keep_runtime_patch_seams() -> None:
    fields = set(panel_hook_health_module.PanelHookHealthDeps.__dataclass_fields__)
    assert {
        "installed_hook", "settings_path", "classify_hook", "refine_with_relay",
        "session_end_event_name", "classify_session_end_hook", "stop_event_name",
        "hookhealth", "pre_tool_event_name", "pre_skill_event_name",
        "input_guard_script_name", "input_guard_policy_name",
        "security_alert_script_name", "relay_matches", "path_type",
        "classify_input_guard_hook", "input_guard_version_supported",
        "claude_code_version",
    } <= fields


def test_panel_hook_health_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(panel_hook_health_module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)

def test_entry_point_panel_agent_snapshot_is_only_a_thin_delegate() -> None:
    import plugin.plugins.agent_deskmate as entry_point

    tree = ast.parse(Path(entry_point.__file__).read_text(encoding="utf-8"))
    cls = next(node for node in tree.body
               if isinstance(node, ast.ClassDef) and node.name == "AgentDeskmatePlugin")
    method = next(node for node in cls.body
                  if isinstance(node, ast.FunctionDef) and node.name == "_panel_agent_snapshot")
    assert len(method.body) == 2
    returned = method.body[1]
    assert isinstance(returned, ast.Return)
    assert isinstance(returned.value, ast.Call)
    assert isinstance(returned.value.func, ast.Name)
    assert returned.value.func.id == "panel_agent_snapshot"


def test_panel_agent_snapshot_deps_keep_runtime_patch_seams() -> None:
    fields = set(panel_agent_snapshot_module.PanelAgentSnapshotDeps.__dataclass_fields__)
    assert {
        "path_type", "os", "watch_section", "expand", "gateway_app_types",
        "discover_agents", "glance_transcript_sessions", "glance_gateway_sessions",
    } <= fields


def test_panel_agent_snapshot_does_not_import_the_entry_point() -> None:
    tree = ast.parse(Path(panel_agent_snapshot_module.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.module not in {"__init__", "plugin.plugins.agent_deskmate"}
        elif isinstance(node, ast.Import):
            assert all(alias.name != "plugin.plugins.agent_deskmate" for alias in node.names)
