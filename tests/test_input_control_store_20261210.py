"""A2619 InputControlStore 持久化单测。

覆盖：加载/保存/原子写、损坏文件兜底、upsert/update/get/snapshot/prune、
审计不存原文（当前 store 不过滤 tool_input，见生产代码疑点）。

全部 mock：不发送网络、不访问真实用户配置目录（用 tmp_path）。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.input_control_store import InputControlStore

# ── helpers ─────────────────────────────────────────────────────────────

def _real_store(tmp_path: Path, name: str = "incidents.json") -> InputControlStore:
    return InputControlStore(tmp_path / name)


def _incident(incident_id: str = "inc-1", **overrides) -> dict:
    now = time.time()
    base = {
        "incident_id": incident_id,
        "operation_id": f"op-{incident_id}",
        "agent": "claude-code",
        "session_id": "s1",
        "tool_use_id": "tu-1",
        "tool_name": "Bash",
        "input_digest": "abcd" * 16,
        "rule": "send_keys",
        "summary": "检测到键鼠注入命令",
        "action": "键盘 / 鼠标输入注入",
        "target": "当前桌面 / 活动窗口",
        "state": "pending",
        "decision": "",
        "created_at": now,
        "updated_at": now,
        "expires_at": now + 120,
        "active_started_at": 0.0,
        "active_expires_at": 0.0,
        "revocation_epoch": 0,
        "cancel_result": "",
    }
    base.update(overrides)
    return base


# ── 1. 空文件 / 首次创建 ────────────────────────────────────────────────

class TestEmptyAndFirstWrite:
    def test_new_file_is_created_on_upsert(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.upsert(_incident())
        assert (tmp_path / "incidents.json").exists()

    def test_empty_snapshot_for_new_file(self, tmp_path: Path):
        store = _real_store(tmp_path)
        assert store.snapshot() == []

    def test_get_returns_none_for_missing(self, tmp_path: Path):
        store = _real_store(tmp_path)
        assert store.get("missing") is None


# ── 2. 加载与恢复 ───────────────────────────────────────────────────────

class TestLoadAndRestore:
    def test_roundtrip_preserves_all_fields(self, tmp_path: Path):
        store = _real_store(tmp_path)
        inc = _incident("r1", rule="pyautogui", session_id="s42")
        store.upsert(inc)

        store2 = _real_store(tmp_path)
        loaded = store2.get("r1")
        assert loaded is not None
        assert loaded["rule"] == "pyautogui"
        assert loaded["session_id"] == "s42"
        assert loaded["tool_name"] == "Bash"
        rows = store2.snapshot()
        assert len(rows) == 1
        assert rows[0]["incident_id"] == "r1"

    def test_upsert_overwrites_existing(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.upsert(_incident("r1", state="pending"))
        store.upsert(_incident("r1", state="active", decision="allow"))

        store2 = _real_store(tmp_path)
        row = store2.get("r1")
        assert row["state"] == "active"
        assert row["decision"] == "allow"

    def test_update_changes_single_field(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.upsert(_incident("r1"))
        updated = store.update("r1", state="active")
        assert updated is not None
        assert updated["state"] == "active"

    def test_update_returns_none_for_missing(self, tmp_path: Path):
        store = _real_store(tmp_path)
        assert store.update("missing", state="x") is None

    def test_load_error_is_set_for_garbage(self, tmp_path: Path):
        p = tmp_path / "incidents.json"
        p.write_text("not json at all {{{", encoding="utf-8")
        store = _real_store(tmp_path)
        assert store.load_error != ""
        assert store.snapshot() == []

    def test_load_error_for_non_dict_incidents(self, tmp_path: Path):
        p = tmp_path / "incidents.json"
        p.write_text('{"incidents": [1, 2, 3]}', encoding="utf-8")
        store = _real_store(tmp_path)
        assert store.load_error != ""

    def test_load_error_for_non_dict_keys_in_incidents(self, tmp_path: Path):
        p = tmp_path / "incidents.json"
        p.write_text('{"incidents": {123: "x"}}', encoding="utf-8")
        store = _real_store(tmp_path)
        assert store.load_error != ""


# ── 3. 原子写与损坏恢复 ─────────────────────────────────────────────────

class TestAtomicWriteAndCorruptionRecovery:
    def test_corrupt_file_is_backed_up(self, tmp_path: Path):
        p = tmp_path / "incidents.json"
        p.write_text("not valid json {{{", encoding="utf-8")

        store = _real_store(tmp_path)
        assert store.load_error != ""  # confirm load detected the corruption
        store.upsert(_incident("r1"))

        # After writing new data, the old corrupt file should be backed up
        backups = list(tmp_path.glob("incidents.json.corrupt-*"))
        assert len(backups) == 1, f"expected 1 backup, found {backups}"

    def test_new_file_after_corrupt_backup(self, tmp_path: Path):
        p = tmp_path / "incidents.json"
        p.write_text("not valid json {{{", encoding="utf-8")

        store = _real_store(tmp_path)
        store.upsert(_incident("r1"))
        assert p.exists()

        # Reload and verify the new data is clean
        store2 = _real_store(tmp_path)
        assert store2.load_error == ""
        assert len(store2.snapshot()) == 1


# ── 4. snapshot 排序 ────────────────────────────────────────────────────

class TestSnapshotOrdering:
    def test_snapshot_sorted_by_created_at_desc(self, tmp_path: Path):
        store = _real_store(tmp_path)
        now = time.time()
        store.upsert(_incident("old", created_at=now - 10, updated_at=now - 10))
        store.upsert(_incident("new", created_at=now, updated_at=now))

        rows = store.snapshot()
        assert rows[0]["incident_id"] == "new"
        assert rows[1]["incident_id"] == "old"

    def test_get_returns_copy_not_reference(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.upsert(_incident("r1"))
        row = store.get("r1")
        assert row is not None
        original_state = row["state"]
        row["state"] = "tampered"
        # Original should be unchanged
        assert store.get("r1")["state"] == original_state


# ── 5. prune 裁剪 ──────────────────────────────────────────────────────

class TestPrune:
    def test_old_resolved_incidents_are_pruned(self, tmp_path: Path):
        store = _real_store(tmp_path)
        now = time.time()
        old = now - 8 * 86400  # 8 days ago
        store.upsert(_incident("old", state="ended", created_at=old, updated_at=old))
        store.upsert(_incident("new", state="pending", created_at=now))

        store.prune(keep=256, max_age_seconds=7 * 86400)
        ids = {r["incident_id"] for r in store.snapshot()}
        assert "old" not in ids
        assert "new" in ids

    def test_unresolved_incidents_are_never_pruned(self, tmp_path: Path):
        store = _real_store(tmp_path)
        now = time.time()
        very_old = now - 30 * 86400
        store.upsert(_incident("stale_pending", state="pending",
                               created_at=very_old, updated_at=very_old))
        store.upsert(_incident("stale_active", state="active",
                               created_at=very_old, updated_at=very_old))
        store.upsert(_incident("stale_unconfirmed", state="unconfirmed",
                               created_at=very_old, updated_at=very_old))

        store.prune(keep=10, max_age_seconds=7 * 86400)
        ids = {r["incident_id"] for r in store.snapshot()}
        assert "stale_pending" in ids
        assert "stale_active" in ids
        assert "stale_unconfirmed" in ids

    def test_revoked_not_started_is_pruned_when_old(self, tmp_path: Path):
        store = _real_store(tmp_path)
        now = time.time()
        very_old = now - 30 * 86400
        store.upsert(_incident("revoked_old", state="revoked",
                               cancel_result="not_started",
                               created_at=very_old, updated_at=very_old))

        store.prune(keep=10, max_age_seconds=7 * 86400)
        ids = {r["incident_id"] for r in store.snapshot()}
        assert "revoked_old" not in ids

    def test_revoked_with_cancel_result_is_not_pruned(self, tmp_path: Path):
        store = _real_store(tmp_path)
        now = time.time()
        very_old = now - 30 * 86400
        store.upsert(_incident("revoked_confirmed", state="revoked",
                               cancel_result="confirmed_by_post_tool",
                               created_at=very_old, updated_at=very_old))

        store.prune(keep=10, max_age_seconds=7 * 86400)
        ids = {r["incident_id"] for r in store.snapshot()}
        assert "revoked_confirmed" in ids


# ── 6. 审计不存原文 ─────────────────────────────────────────────────────

class TestAuditDoesNotStoreRawInput:
    """生产代码 note: store.upsert 直接写 incident dict，tool_input 会被持久化。
    这是生产代码的一个已知盲区（见报告）。测试记录当前行为。
    """

    def test_store_persists_whatever_is_in_incident_dict(self, tmp_path: Path):
        """当前 store 不做字段过滤——tool_input 会写入磁盘。"""
        store = _real_store(tmp_path)
        sensitive_input = {"command": "xdotool key --clearmodifiers ctrl+v"}
        inc = _incident("s1")
        inc["tool_input"] = sensitive_input
        store.upsert(inc)

        raw = (tmp_path / "incidents.json").read_text(encoding="utf-8")
        # 当前行为：tool_input 被原样写入（生产代码已知盲区）
        assert "xdotool" in raw

    def test_store_safe_metadata_fields_present(self, tmp_path: Path):
        """digest、rule、summary 等安全元数据始终存在。"""
        store = _real_store(tmp_path)
        inc = _incident("s2")
        store.upsert(inc)

        raw = (tmp_path / "incidents.json").read_text(encoding="utf-8")
        data = json.loads(raw)
        persisted = data["incidents"]["s2"]
        assert "input_digest" in persisted
        assert len(persisted["input_digest"]) == 64
        assert persisted["rule"] == "send_keys"
        assert persisted["summary"] == "检测到键鼠注入命令"


# ── 7. get 返回副本 ─────────────────────────────────────────────────────

class TestGetReturnsCopy:
    def test_modifying_returned_dict_does_not_affect_store(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.upsert(_incident("r1"))
        row = store.get("r1")
        assert row is not None
        original_state = row["state"]
        row["state"] = "tampered"
        # Store still has the original
        assert store.get("r1")["state"] == original_state


# ── 8. 线程安全（基础验证） ─────────────────────────────────────────────

class TestThreadSafety:
    def test_parallel_upserts_do_not_crash(self, tmp_path: Path):
        store = _real_store(tmp_path)
        errors: list[Exception] = []

        def writer(i: int):
            try:
                for j in range(10):
                    store.upsert(_incident(f"t{i}_{j}"))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert not errors, f"thread errors: {errors}"
        # All writes succeeded
        ids = {r["incident_id"] for r in store.snapshot()}
        assert len(ids) == 40


# ── 9. 边界：incident_id 为空 ──────────────────────────────────────────

class TestEmptyIncidentId:
    def test_upsert_with_empty_id_raises(self, tmp_path: Path):
        store = _real_store(tmp_path)
        with pytest.raises(ValueError, match="incident_id"):
            store.upsert({"incident_id": ""})


# ── 10. 每小时 prune 可调用 ────────────────────────────────────────────

class TestPruneDoesNotCrash:
    def test_prune_on_empty_store(self, tmp_path: Path):
        store = _real_store(tmp_path)
        store.prune()  # should not crash

    def test_prune_keeps_recent_entries(self, tmp_path: Path):
        """prune 保留 keep 个最近条目，多余的旧条目被裁剪。

        注意：unresolved 条目永远不被 prune，所以要用已结束条目测试裁剪。
        """
        store = _real_store(tmp_path)
        now = time.time()
        # 20 个已结束条目（非 unresolved）：10 个最新保留，10 个旧条目被裁剪
        for i in range(20):
            store.upsert(_incident(f"k{i}", state="ended",
                                   created_at=now - i * 3600,
                                   updated_at=now - i * 3600))
        store.prune(keep=10, max_age_seconds=12 * 36000)
        # 只保留 10 个最新的（k0..k9），k10..k19 太旧被裁剪
        ids = {r["incident_id"] for r in store.snapshot()}
        assert len(ids) <= 10
        assert "k0" in ids  # 最新的保留
        assert "k19" not in ids  # 最旧的被裁剪
