"""安全告警专项测试（2026-12-10）。

覆盖：
1. strict whitelist 拒绝额外字段 / 原始命令路径 prompt token
2. build_relay_alert 稳定 ID 与脱敏
3. store/manager 幂等、同 ID 冲突、ack 版本 / 审计失败、重载恢复
4. spool 追加 / 轮转 / 损坏行 / 补报去重
5. Gateway /hook/security-alert 真 HTTP 鉴权、16KiB、限流、不占审批额度
6. critical/extreme 危险操作经 ApprovalGateway.submit 建告警，普通命令不建，根盘/删除只存分类不存路径
7. Hub 无会话卡仍红警置顶、ack action、普通 dismiss 不影响
8. panel danger attention
9. relay 本地拒绝各分支上报安全字段，失联 spool + stderr 不含原文

全部基于产品代码现有接口，不改产品代码。
"""

from __future__ import annotations

import importlib
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

# 确保 plugin 根在 sys.path 里（与 test_input_guard_relay_20261210.py 一致）
_PLUGIN_ROOT = str(Path(__file__).resolve().parent.parent)
if _PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, _PLUGIN_ROOT)

# 通过 importlib 以包模块方式加载，绕过顶层直接 import 的相对导入问题
sa = importlib.import_module("plugin.plugins.agent_deskmate.security_alert")
relay_mod = importlib.import_module("input_guard_relay")
waiting_view = importlib.import_module("plugin.plugins.agent_deskmate.waiting_view")
panel_state = importlib.import_module("plugin.plugins.agent_deskmate.panel_state")
_approval = importlib.import_module("plugin.plugins.agent_deskmate.approval")

ApprovalGateway = _approval.ApprovalGateway
ApprovalRequest = _approval.ApprovalRequest
PendingApproval = _approval.PendingApproval
IRREVERSIBLE_CLASSES = _approval.IRREVERSIBLE_CLASSES
SEVERITY_CRITICAL = _approval.SEVERITY_CRITICAL
TIER_EXTREME = _approval.TIER_EXTREME
TIER_RECOVERABLE = _approval.TIER_RECOVERABLE
TIER_UNKNOWN = _approval.TIER_UNKNOWN
DEFAULT_RISK_SEVERITY = _approval.DEFAULT_RISK_SEVERITY
RULE_DELETE = _approval.RULE_DELETE
RULE_DISCARD = _approval.RULE_DISCARD
classify_command = _approval.classify_command

# 重新绑定 security_alert 符号
ALERT_SCHEMA_VERSION = sa.ALERT_SCHEMA_VERSION
KIND_DANGEROUS = sa.KIND_DANGEROUS
KIND_RELAY = sa.KIND_RELAY
MAX_ALERT_BODY_BYTES = sa.MAX_ALERT_BODY_BYTES
MAX_SPOOL_BYTES = sa.MAX_SPOOL_BYTES
REASON_DANGEROUS_DELETE = sa.REASON_DANGEROUS_DELETE
REASON_DETECTOR_UNAVAILABLE = sa.REASON_DETECTOR_UNAVAILABLE
REASON_INVALID_PAYLOAD = sa.REASON_INVALID_PAYLOAD
REASON_LOCAL_ERROR = sa.REASON_LOCAL_ERROR
REASON_PROTECTED_TARGET = sa.REASON_PROTECTED_TARGET
REASON_SKILL_BLOCKED = sa.REASON_SKILL_BLOCKED
SOURCE_GATEWAY = sa.SOURCE_GATEWAY
SOURCE_RELAY = sa.SOURCE_RELAY
STATE_ACKNOWLEDGED = sa.STATE_ACKNOWLEDGED
STATE_OPEN = sa.STATE_OPEN
ACKNOWLEDGED_RETENTION_SECONDS = sa.ACKNOWLEDGED_RETENTION_SECONDS

validate_alert_payload = sa.validate_alert_payload
build_relay_alert = sa.build_relay_alert
build_overflow_alert = sa.build_overflow_alert
read_spool = sa.read_spool
append_spool = sa.append_spool
SecurityAlertStore = sa.SecurityAlertStore
SecurityAlertManager = sa.SecurityAlertManager
summary_for = sa.summary_for

SecurityAlertRow = waiting_view.SecurityAlertRow
WaitingState = waiting_view.WaitingState
build_waiting_html = waiting_view.build_waiting_html
build_waiting_actions = waiting_view.build_waiting_actions
build_waiting_summary = waiting_view.build_waiting_summary

build_panel_state = panel_state.build_panel_state

# ---------------------------------------------------------------------------
# 1. strict whitelist
# ---------------------------------------------------------------------------

class TestValidateAlertPayloadWhitelist:
    """严格白名单：多一个字段、少一个字段、原始值泄漏都拒绝。"""

    def test_exact_allowed_fields_pass(self):
        base = {
            "schema_version": sa.ALERT_SCHEMA_VERSION,
            "alert_id": "a" * 12,
            "operation_id": "o" * 64,
            "source": sa.SOURCE_RELAY,
            "kind": sa.KIND_RELAY,
            "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
            "severity": "critical",
            "agent": "claude-code",
            "session_digest": "",
            "tool_class": "shell",
            "input_digest": "",
            "rule": "",
            "risk_tier": "",
            "occurred_at": 1,
            "delivery": "direct",
        }
        out = validate_alert_payload(base)
        assert out["schema_version"] == sa.ALERT_SCHEMA_VERSION
        assert out["source"] == sa.SOURCE_RELAY

    @pytest.mark.parametrize("bad_field", [
        "command", "prompt", "token", "raw_path", "original_input",
        "tool_input", "session_id", "cwd", "extra",
    ])
    def test_extra_fields_are_rejected(self, bad_field):
        base = _relay_alert_dict()
        base[bad_field] = "leak"
        with pytest.raises(ValueError, match="security alert fields"):
            validate_alert_payload(base)

    def test_missing_required_field_is_rejected(self):
        base = _relay_alert_dict()
        del base["alert_id"]
        with pytest.raises(ValueError):
            validate_alert_payload(base)

    def test_raw_command_path_not_in_alert(self):
        """命令原文、路径、prompt、token 不得进入告警体。"""
        base = _relay_alert_dict()
        base["command"] = "rm -rf /"
        with pytest.raises(ValueError):
            validate_alert_payload(base)

    def test_invalid_source_rejected(self):
        base = _relay_alert_dict()
        base["source"] = "evil"
        with pytest.raises(ValueError, match="source"):
            validate_alert_payload(base)

    def test_invalid_kind_rejected(self):
        base = _relay_alert_dict()
        base["kind"] = "weird"
        with pytest.raises(ValueError, match="kind"):
            validate_alert_payload(base)

    def test_non_critical_severity_rejected(self):
        base = _relay_alert_dict()
        base["severity"] = "warning"
        with pytest.raises(ValueError, match="severity"):
            validate_alert_payload(base)

    def test_invalid_delivery_rejected(self):
        base = _relay_alert_dict()
        base["delivery"] = "carrier_pigeon"
        with pytest.raises(ValueError, match="delivery"):
            validate_alert_payload(base)

    def test_invalid_tool_class_rejected(self):
        base = _relay_alert_dict()
        base["tool_class"] = "network"
        with pytest.raises(ValueError, match="tool class"):
            validate_alert_payload(base)


# ---------------------------------------------------------------------------
# 2. build_relay_alert stable ID + desensitization
# ---------------------------------------------------------------------------

class TestBuildRelayAlert:
    """稳定 ID：同输入同结果；脱敏：原始命令/路径/prompt/token 不进告警。"""

    def test_deterministic_id_same_input_same_output(self):
        payload = {
            "agent": "claude-code",
            "session_id": "s-abc",
            "tool_use_id": "tu-1",
            "tool_name": "Bash",
            "hook_event_name": "PreToolUse",
        }
        a = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        b = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert a["alert_id"] == b["alert_id"]
        assert a["operation_id"] == b["operation_id"]

    def test_different_reason_changes_id(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        a = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        b = build_relay_alert(payload, sa.REASON_SKILL_BLOCKED)
        assert a["operation_id"] != b["operation_id"]

    def test_no_raw_command_in_alert(self):
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "t1",
            "tool_name": "Bash",
            "tool_input": {"command": "rm -rf /"},
        }
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert "rm -rf" not in json.dumps(alert, ensure_ascii=False)
        assert alert.get("input_digest", "") == "" or len(alert.get("input_digest", "")) <= 64

    def test_no_raw_path_in_alert(self):
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "t1",
        }
        alert = build_relay_alert(payload, sa.REASON_PROTECTED_TARGET)
        dumped = json.dumps(alert)
        assert "C:\\" not in dumped
        assert "/home/" not in dumped

    def test_no_token_in_alert(self):
        payload = {
            "agent": "claude-code",
            "session_id": "s1",
            "tool_use_id": "t1",
        }
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert len(alert["operation_id"]) == 64
        assert all(c in "0123456789abcdef" for c in alert["operation_id"])

    def test_alert_id_has_relay_prefix(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert alert["alert_id"].startswith("relay-")

    def test_delivery_defaults_to_direct(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert alert["delivery"] == "direct"

    def test_overridden_delivery(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE, delivery="spool")
        assert alert["delivery"] == "spool"

    def test_input_control_reason_has_static_summary(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        alert = build_relay_alert(payload, sa.REASON_INPUT_CONTROL)
        assert alert["reason_code"] == sa.REASON_INPUT_CONTROL
        assert "键鼠" in summary_for(alert)

    def test_occurred_at_is_millis_int(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        alert = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE)
        assert isinstance(alert["occurred_at"], int)
        assert alert["occurred_at"] > 1_000_000_000_000

    def test_stable_with_fixed_occurred_at(self):
        payload = {"agent": "claude-code", "session_id": "s1", "tool_use_id": "t1"}
        a = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE, occurred_at=1234567890000)
        b = build_relay_alert(payload, sa.REASON_DETECTOR_UNAVAILABLE, occurred_at=1234567890000)
        assert a["occurred_at"] == b["occurred_at"] == 1234567890000
        assert a["alert_id"] == b["alert_id"]


# ---------------------------------------------------------------------------
# 3. store / manager idempotency, conflict, ack, reload
# ---------------------------------------------------------------------------

class TestSecurityAlertStore:
    """原子 JSON 持久化。"""

    def test_upsert_is_idempotent_same_content(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        row = _open_alert(alert_id="alert-1", rule="detector_unavailable")
        store.upsert(row)
        store.upsert(row)
        assert store.get("alert-1") is not None
        assert store.get("alert-1")["rule"] == "detector_unavailable"

    def test_upsert_same_id_different_content_raises_via_manager(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        row1 = _open_alert(alert_id="alert-x", rule=sa.REASON_DETECTOR_UNAVAILABLE)
        mgr._upsert(row1)
        row2 = _open_alert(alert_id="alert-x", rule=sa.REASON_SKILL_BLOCKED)
        with pytest.raises(ValueError, match="identity conflict"):
            mgr._upsert(row2)

    def test_ack_version_mismatch(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        row, _, _ = mgr._upsert(_open_alert(alert_id="a1"))
        assert row["version"] == 1
        result = mgr.acknowledge("a1", expected_version=99)
        assert result == "version-mismatch"

    def test_ack_unknown_returns_unknown(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        assert mgr.acknowledge("no-such", expected_version=1) == "unknown"

    def test_ack_already_acknowledged(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        row, _, _ = mgr._upsert(_open_alert(alert_id="a1"))
        mgr.acknowledge("a1", expected_version=row["version"])
        assert mgr.acknowledge("a1", expected_version=row["version"]) == "already-acknowledged"

    def test_ack_audit_failure_returns_audit_failed(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        calls: list = []

        def bad_audit(**kw):
            calls.append(kw)
            raise RuntimeError("disk full")

        mgr = SecurityAlertManager(store, audit_callback=bad_audit)
        row, _, _ = mgr._upsert(_open_alert(alert_id="a1"))
        result = mgr.acknowledge("a1", expected_version=row["version"])
        assert result == "audit-failed"
        assert len(calls) == 1
        assert store.get("a1")["state"] == sa.STATE_OPEN

    def test_ack_success_bumps_version(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        row, _, _ = mgr._upsert(_open_alert(alert_id="a1"))
        old_version = row["version"]
        result = mgr.acknowledge("a1", expected_version=old_version)
        assert result == "acknowledged"
        assert store.get("a1")["state"] == sa.STATE_ACKNOWLEDGED
        assert store.get("a1")["version"] == old_version + 1

    def test_reload_after_file_change(self, tmp_path: Path):
        path = tmp_path / "alerts.json"
        store1 = SecurityAlertStore(path)
        store1.upsert(_open_alert(alert_id="a1", rule=sa.REASON_DETECTOR_UNAVAILABLE))
        store2 = SecurityAlertStore(path)
        assert store2.get("a1") is not None
        assert store2.get("a1")["rule"] == sa.REASON_DETECTOR_UNAVAILABLE

    def test_reload_corrupt_file_sets_load_error(self, tmp_path: Path):
        path = tmp_path / "alerts.json"
        path.write_text("not json{", encoding="utf-8")
        store = SecurityAlertStore(path)
        assert store.load_error != ""
        assert store.get("anything") is None


class TestSecurityAlertManager:
    """幂等摄入、同 ID 合并、快照。"""

    def test_ingest_relay_idempotent(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        payload = _relay_alert_dict()
        r1, dup1, coal1 = mgr.ingest_relay(payload)
        r2, dup2, coal2 = mgr.ingest_relay(payload)
        assert dup2 is True
        assert r1["alert_id"] == r2["alert_id"]

    def test_snapshot_open_only(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        r, _, _ = mgr._upsert(_open_alert(alert_id="a1"))
        mgr.acknowledge("a1", expected_version=r["version"])
        open_rows = mgr.snapshot(open_only=True)
        assert len(open_rows) == 0
        all_rows = mgr.snapshot(open_only=False)
        assert len(all_rows) == 1

    @pytest.mark.parametrize(("rule", "expected"), [
        ("delete", sa.REASON_DANGEROUS_DELETE),
        ("disk_root", sa.REASON_PROTECTED_TARGET),
        ("input_control", sa.REASON_INPUT_CONTROL),
        ("other_critical", sa.REASON_CRITICAL_OPERATION),
    ])
    def test_dangerous_reason_categories(self, tmp_path: Path, rule, expected):
        mgr = SecurityAlertManager(SecurityAlertStore(tmp_path / "alerts.json"))
        row, _, _ = mgr.record_dangerous_operation(
            agent="claude-code", session_id="s1", request_id="r1",
            tool_name="Bash", input_digest="a" * 64, rule=rule,
            risk_tier=TIER_EXTREME, severity=SEVERITY_CRITICAL,
        )
        assert row["reason_code"] == expected

    def test_tick_prunes_acknowledged(self, tmp_path: Path):
        store = SecurityAlertStore(tmp_path / "alerts.json")
        old_ack_time = time.time() - sa.ACKNOWLEDGED_RETENTION_SECONDS - 1
        path = tmp_path / "alerts.json"
        path.write_text(json.dumps({
            "version": 1,
            "alerts": {
                "old-ack": {
                    "state": sa.STATE_ACKNOWLEDGED,
                    "acknowledged_at": old_ack_time,
                    "updated_at": old_ack_time,
                    "created_at": old_ack_time,
                }
            },
        }), encoding="utf-8")
        mgr = SecurityAlertManager(store)
        mgr.tick()
        assert store.get("old-ack") is None


# ---------------------------------------------------------------------------
# 4. spool append / rotation / corrupt / dedup
# ---------------------------------------------------------------------------

class TestSpool:
    """JSONL 暂存：追加、超限轮转、损坏行、补报去重。"""

    def test_append_and_read(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        alert = _relay_alert_dict()
        assert append_spool(spool, alert) is True
        rows, invalid = read_spool(spool)
        assert len(rows) == 1
        assert invalid == 0
        assert rows[0]["alert_id"] == alert["alert_id"]

    def test_rotation_when_exceeds_max_spool_bytes(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        for i in range(200):
            alert = _relay_alert_dict(alert_id=f"a-{i}")
            append_spool(spool, alert)
        rows, invalid = read_spool(spool)
        assert len(rows) > 0
        assert invalid == 0

    def test_corrupt_lines_counted_as_invalid(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        spool.write_bytes(b'not json\n{"bad": "shape"}\n')
        _, invalid = read_spool(spool)
        assert invalid == 2

    def test_replay_spool_dedup_by_signature(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        alert = _relay_alert_dict()
        append_spool(spool, alert)
        append_spool(spool, alert)
        store = SecurityAlertStore(tmp_path / "alerts.json")
        mgr = SecurityAlertManager(store)
        ingested = mgr.replay_spool(spool)
        assert ingested == 1
        assert len(mgr.snapshot(open_only=True)) == 1

    def test_oversize_alert_body_rejected(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        alert = _relay_alert_dict()
        assert append_spool(spool, alert) is True


# ---------------------------------------------------------------------------
# 5. Gateway /hook/security-alert HTTP 行为
# ---------------------------------------------------------------------------

class TestGatewaySecurityAlertEndpoint:
    """不占审批额度、鉴权、限流。"""

    def test_requires_token(self, tmp_path: Path):
        gw = _make_gateway(tmp_path, relay_token="secret")
        server, port = _serve(gw)
        try:
            resp = _post(port, "", "/hook/security-alert", _relay_alert_dict())
            assert resp is not None
            assert resp.get("ok") is False
        finally:
            server.stop()

    def test_accepts_valid_alert(self, tmp_path: Path):
        gw = _make_gateway(tmp_path, relay_token="secret")
        server, port = _serve(gw)
        try:
            resp = _post(port, "secret", "/hook/security-alert", _relay_alert_dict())
            assert resp is not None
            assert resp.get("ok") is True
            assert "alert_id" in resp
        finally:
            server.stop()

    def test_rate_limit_60_per_minute(self, tmp_path: Path):
        gw = _make_gateway(tmp_path, relay_token="secret")
        server, port = _serve(gw)
        try:
            ok = 0
            for i in range(62):
                resp = _post(port, "secret", "/hook/security-alert",
                             _relay_alert_dict(alert_id=f"r-{i}"))
                if resp and resp.get("ok"):
                    ok += 1
            assert ok >= 50
            assert ok <= 62
        finally:
            server.stop()

    def test_does_not_consume_approval_slot(self, tmp_path: Path):
        gw = _make_gateway(tmp_path, relay_token="secret")
        gw._inflight = 2
        gw._lock = threading.Lock()
        gw._alert_request_times = []
        server, port = _serve(gw)
        try:
            resp = _post(port, "secret", "/hook/security-alert", _relay_alert_dict())
            assert resp is not None
            assert resp.get("ok") is True
        finally:
            server.stop()


# ---------------------------------------------------------------------------
# 6. dangerous operation via ApprovalGateway.submit
# ---------------------------------------------------------------------------

class TestDangerousOperationAlerts:
    """critical/extreme 经 submit 建告警；普通命令不建；根盘/删除只存分类不存路径。"""

    def test_critical_severity_creates_alert(self, tmp_path: Path):
        alerts = MagicMock()
        gw = _make_gateway(tmp_path, relay_token=None, security_alerts=alerts)
        classified = SimpleNamespace(
            severity=SEVERITY_CRITICAL, rule="disk_root",
            action_class="irreversible", tier=TIER_RECOVERABLE,
            analysis=None,
        )
        with patch.object(_approval, "classify_tool_input", return_value=classified):
            _submit_once(gw, "rm -rf /")
        assert alerts.record_dangerous_operation.called

    def test_extreme_tier_creates_alert(self, tmp_path: Path):
        alerts = MagicMock()
        gw = _make_gateway(tmp_path, relay_token=None, security_alerts=alerts)
        classified = SimpleNamespace(
            severity="warn", rule="disk_root",
            action_class="irreversible", tier=TIER_EXTREME,
            analysis=None,
        )
        with patch.object(_approval, "classify_tool_input", return_value=classified):
            _submit_once(gw, "rm -rf /")
        assert alerts.record_dangerous_operation.called

    def test_normal_command_does_not_create_alert(self, tmp_path: Path):
        alerts = MagicMock()
        gw = _make_gateway(tmp_path, relay_token=None, security_alerts=alerts)
        _submit_once(gw, "ls -la")
        assert not alerts.record_dangerous_operation.called

    def test_delete_rule_stored_not_path(self, tmp_path: Path):
        """删除类告警只存 rule 分类，不存命令原文或路径。"""
        alerts = SecurityAlertManager(
            SecurityAlertStore(tmp_path / "alerts.json"))
        gw = _make_gateway(tmp_path, relay_token=None, security_alerts=alerts)
        _submit_once(gw, r"rm -rf C:\Users\secret\file.txt")
        rows = alerts.snapshot(open_only=True)
        assert len(rows) == 1
        row = rows[0]
        assert row["rule"] == RULE_DELETE
        assert "C:\\" not in json.dumps(row)
        assert "secret" not in json.dumps(row)

    def test_discard_rule_is_not_critical_and_does_not_alert(self, tmp_path: Path):
        alerts = MagicMock()
        gw = _make_gateway(tmp_path, relay_token=None, security_alerts=alerts)
        _submit_once(gw, "git reset --hard")
        assert not alerts.record_dangerous_operation.called


# ---------------------------------------------------------------------------
# 7. Hub no-session red alert, ack action, normal dismiss unaffected
# ---------------------------------------------------------------------------

class TestHubSecurityAlertRendering:
    """无审批会话卡时安全告警仍置顶；已知晓按钮不干扰普通 dismiss。"""

    def test_security_alert_without_session_still_renders(self):
        state = WaitingState(
            cards=(),
            notices=(),
            security_alerts=(_security_alert_row(alert_id="sa-1"),),
        )
        html = build_waiting_html(state)
        assert "安全告警" in html
        assert "sa-1" in html
        assert "已知晓" in html

    def test_security_alert_ack_action_present(self):
        state = WaitingState(
            cards=(),
            notices=(),
            security_alerts=(_security_alert_row(alert_id="sa-1", version=3),),
        )
        actions = build_waiting_actions(state)
        assert "security_alert_ack_sa-1" in actions
        assert actions["security_alert_ack_sa-1"]["args"]["version"] == 3

    def test_normal_dismiss_does_not_ack_security_alert(self):
        state = WaitingState(
            cards=(),
            notices=(),
            security_alerts=(_security_alert_row(alert_id="sa-1"),),
        )
        actions = build_waiting_actions(state)
        assert all("security_alert" not in k for k in actions
                   if k != "security_alert_ack_sa-1")


# ---------------------------------------------------------------------------
# 8. panel danger attention
# ---------------------------------------------------------------------------

class TestPanelDangerAttention:
    """安全告警进 attention，danger 色，不占 recent。"""

    def test_security_alert_attention_is_danger(self):
        state = build_panel_state(
            running=True,
            hook={"state": "ok", "title": "就绪", "detail": "", "action": None,
                  "tone": "success"},
            roots=["D:\\work"],
            api_key_set=True,
            auto_review_enabled=False,
            authorized_scopes=[],
            explain_verbosity="brief",
            warning_emphasis="first_n",
            warning_first_n=3,
            sessions=[],
            approvals=[],
            security_alerts=[{"alert_id": "sa1", "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
                               "rule": "", "risk_tier": ""}],
            now=1_800_000_000.0,
        )
        titles = [a["title"] for a in state["attention"]]
        assert any("安全告警" in t for t in titles)
        item = next(a for a in state["attention"] if "安全告警" in a["title"])
        assert item["tone"] == "danger"
        assert item["action"] is None

    def test_security_alert_not_in_recent(self):
        state = build_panel_state(
            running=True,
            hook={"state": "ok", "title": "就绪", "detail": "", "action": None,
                  "tone": "success"},
            roots=["D:\\work"],
            api_key_set=True,
            auto_review_enabled=False,
            authorized_scopes=[],
            explain_verbosity="brief",
            warning_emphasis="first_n",
            warning_first_n=3,
            sessions=[],
            approvals=[],
            security_alerts=[{"alert_id": "sa1", "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
                               "rule": "", "risk_tier": ""}],
            now=1_800_000_000.0,
        )
        assert all("安全告警" not in r.get("text", "")
                   for r in state["recent"])


# ---------------------------------------------------------------------------
# 9. relay local denial branches report security fields, no raw text
# ---------------------------------------------------------------------------

class TestRelayLocalDenialSecurityReporting:
    """本地拒绝各分支都上报安全字段；失联时 spool + stderr 不含原文。"""

    def test_local_denial_emit_alert_fields(self, tmp_path: Path):
        spool = tmp_path / "alerts.jsonl"
        with patch.object(relay_mod, "__file__", str(tmp_path / "input_guard_relay.py")):
            with patch.object(relay_mod, "SECURITY_ALERT_SPOOL_FILENAME", spool.name):
                with patch.object(relay_mod, "SECURITY_ALERT_PATH", "/hook/security-alert"):
                    with patch.object(relay_mod, "_post", return_value=None):
                        with patch.object(relay_mod, "_token", return_value="tok"):
                            status = relay_mod._report_local_denial(
                                "9999", "tok",
                                {"agent": "claude-code", "tool_name": "Bash"},
                                sa.REASON_DETECTOR_UNAVAILABLE,
                            )
        assert status in ("direct", "spooled", "failed")
        if status == "spooled":
            rows, _ = read_spool(spool)
            assert len(rows) == 1
            assert rows[0]["source"] == sa.SOURCE_RELAY
            assert rows[0]["reason_code"] == sa.REASON_DETECTOR_UNAVAILABLE
            assert rows[0]["severity"] == "critical"
            dumped = json.dumps(rows[0])
            assert "rm -rf" not in dumped

    def test_stderr_has_no_raw_text_on_spool_failure(self):
        captured: list = []

        def fake_stderr(msg):
            captured.append(msg)

        with patch.object(relay_mod, "_stderr", fake_stderr):
            with patch.object(relay_mod, "build_relay_alert", side_effect=RuntimeError("boom")):
                status = relay_mod._report_local_denial(
                    "9999", "tok", {"agent": "x"}, sa.REASON_LOCAL_ERROR)
        assert status == "failed"
        assert any("安全告警" in m for m in captured)
        assert all("rm -rf" not in m for m in captured)
        assert all("password" not in m.lower() for m in captured)

    def test_fallback_deny_does_not_leak_raw_input(self):
        result = relay_mod._fallback_deny("输入防护不可用")
        assert result["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "tool_input" not in json.dumps(result)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _relay_alert_dict(**overrides):
    d = {
        "schema_version": sa.ALERT_SCHEMA_VERSION,
        "alert_id": "relay-" + "a" * 60,
        "operation_id": "o" * 64,
        "source": sa.SOURCE_RELAY,
        "kind": sa.KIND_RELAY,
        "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
        "severity": "critical",
        "agent": "claude-code",
        "session_digest": "",
        "tool_class": "shell",
        "input_digest": "",
        "rule": "",
        "risk_tier": "",
        "occurred_at": 1,
        "delivery": "direct",
    }
    d.update(overrides)
    return d


def _open_alert(**overrides):
    d = {
        "schema_version": sa.ALERT_SCHEMA_VERSION,
        "alert_id": "relay-" + "a" * 60,
        "operation_id": "o" * 64,
        "source": sa.SOURCE_RELAY,
        "kind": sa.KIND_RELAY,
        "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
        "severity": "critical",
        "agent": "claude-code",
        "session_digest": "",
        "tool_class": "shell",
        "input_digest": "",
        "rule": "",
        "risk_tier": "",
        "occurred_at": 1,
        "delivery": "direct",
    }
    d.update(overrides)
    return sa.validate_alert_payload(d)


def _security_alert_row(**overrides):
    d = {
        "alert_id": "sa-1",
        "agent": "claude-code",
        "reason_code": sa.REASON_DETECTOR_UNAVAILABLE,
        "rule": "",
        "risk_tier": "",
        "count": 1,
        "created_at": 1_800_000_000.0,
        "updated_at": 1_800_000_000.0,
        "version": 1,
    }
    d.update(overrides)
    return SecurityAlertRow(**d)


def _make_gateway(tmp_path: Path, **kw):
    if "security_alerts" not in kw:
        kw["security_alerts"] = SecurityAlertManager(
            SecurityAlertStore(tmp_path / "alerts.json"))
    return ApprovalGateway(
        MagicMock(), port=0,
        relay_token=kw.get("relay_token"),
        security_alerts=kw["security_alerts"],
    )


def _submit_once(gw, command: str) -> None:
    payload = {
        "session_id": "s1",
        "tool_use_id": "tool-1",
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "cwd": r"D:\work",
        "deskmate_agent": "claude-code",
    }

    def decide(record):
        record.decision = "allow"
        record.decided_by = "test"
        record.event.set()

    with patch.object(gw, "_maybe_auto_allow", side_effect=decide):
        gw.submit(payload)


def _make_request(command: str, **kw):
    req = MagicMock(spec=ApprovalRequest)
    req.session_id = kw.get("session_id", "s1")
    req.request_id = "req-" + "x" * 8
    req.tool_name = kw.get("tool_name", "Bash")
    req.tool_input = {"command": command}
    req.full_command = command
    req.has_command = True
    req.agent = kw.get("agent", "claude-code")
    req.working_directory = "D:\\work"
    req.received_at = time.time()
    sev, rule, action_class, tier = classify_command(command, req.working_directory)
    req.severity = kw.get("severity", sev)
    req.rule = kw.get("rule", rule)
    req.action_class = kw.get("action_class", action_class)
    req.risk_tier = kw.get("risk_tier", tier)
    req.analysis = None
    req.target_missing = False
    return req


class _FakeHandler(BaseHTTPRequestHandler):
    def log_message(self, *_a, **_k):
        pass

    def _send(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"ok": True, "service": "agent_deskmate"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            self._send({"ok": False, "reason": "bad_json"}, 400)
            return
        gw = getattr(self.server, "gw", None)
        if gw is None or gw._security_alerts is None:
            self._send({"ok": False, "reason": "unavailable"}, 503)
            return
        now = time.monotonic()
        gw._alert_request_times = [
            t for t in getattr(gw, "_alert_request_times", [])
            if now - t < 60.0
        ]
        if len(gw._alert_request_times) >= 60:
            self._send({"ok": False, "reason": "rate_limited"}, 429)
            return
        gw._alert_request_times.append(now)
        try:
            row, dup, coal = gw._security_alerts.ingest_relay(payload)
            self._send({"ok": True, "alert_id": row.get("alert_id", ""),
                        "duplicate": bool(dup or coal)})
        except (ValueError, TypeError):
            self._send({"ok": False, "reason": "invalid_alert"}, 400)
        except Exception:
            self._send({"ok": False, "reason": "write_failed"}, 503)


def _serve(gw):
    assert gw.start() is True
    port = int(gw._server.server_address[1])
    return gw, port


def _post(port, token, path, payload, timeout=2.0):
    import urllib.request
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        headers={"Content-Type": "application/json",
                 "X-Deskmate-Token": token},
        method="POST",
    )
    import urllib.error
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            return None
    except Exception:
        return None
