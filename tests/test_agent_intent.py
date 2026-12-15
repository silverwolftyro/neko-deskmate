"""Claude Code / Codex 任务上下文读取的隐私与轮次边界回归。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.agent_intent import (
    claude_record_intent,
    clean_intent_text,
    codex_record_intent,
    read_agent_intent,
)


def _write(path: Path, records: list[dict]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records),
                    encoding="utf-8")


def _response(role: str, text: str, kind: str = "message") -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": kind,
            "role": role,
            "content": [{"type": "input_text" if role == "user" else "output_text",
                         "text": text}],
        },
    }


def _call(call_id: str = "c1", name: str = "shell", command: str = "echo ok") -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "function_call",
            "call_id": call_id,
            "name": name,
            "arguments": json.dumps({"cmd": command}),
        },
    }


def _turn(turn_id: str, kind: str = "task_started") -> dict:
    return {"type": "event_msg", "payload": {"type": kind, "turn_id": turn_id}}


def test_codex_intent_uses_current_turn_and_pre_call_assistant(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [
        _turn("old"),
        _response("user", "旧任务"),
        _call("old-call", command="echo old"),
        _turn("old", "task_complete"),
        _response("user", "清理构建目录"),
        _turn("t1"),
        _response("assistant", "先删除 build，再重新编译。"),
        _call("c1", command="rm -rf build"),
    ])
    result = read_agent_intent(
        "codex", str(path), tool_name="shell", command="rm -rf build",
        turn_id="t1", codex_root=root,
    )
    assert result == {"user_task": "清理构建目录", "agent_lead": "先删除 build，再重新编译。"}


def test_codex_intent_does_not_borrow_previous_turn_call(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [
        _turn("old"),
        _response("user", "旧任务"),
        _call("old-call", command="rm -rf build"),
        _turn("old", "task_complete"),
        _response("user", "新任务"),
        _turn("t1"),
    ])
    assert read_agent_intent(
        "codex", str(path), tool_name="shell", command="rm -rf build",
        turn_id="t1", codex_root=root,
    ) is None


def test_codex_intent_requires_real_user_message(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [_turn("t1"), _response("assistant", "先删除 build"), _call()])
    assert read_agent_intent("codex", str(path), tool_name="shell", command="echo ok",
                             turn_id="t1", codex_root=root) is None


def test_codex_intent_ignores_reasoning_and_tool_output_poison(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    poison = "POISON-SECRET-CONTEXT"
    _write(path, [
        _turn("t1"),
        _response("user", "检查输出"),
        _call("c0", command="echo old"),
        {"type": "response_item", "payload": {"type": "function_call_output",
                                               "call_id": "c0", "output": poison}},
        {"type": "response_item", "payload": {"type": "reasoning", "content": poison}},
        _response("assistant", "先运行 echo。"),
        _call(command="echo ok"),
    ])
    result = read_agent_intent("codex", str(path), tool_name="shell", command="echo ok",
                               turn_id="t1", codex_root=root)
    assert result is not None
    assert poison not in json.dumps(result, ensure_ascii=False)


def test_codex_intent_rejects_paths_outside_root(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    outside = tmp_path / "outside.jsonl"
    _write(outside, [_turn("t1"), _response("user", "任务"), _call()])
    assert read_agent_intent("codex", str(outside), codex_root=root) is None
    assert read_agent_intent("codex", "relative.jsonl", codex_root=root) is None


def test_codex_intent_rejects_symlink_escape(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    outside = tmp_path / "outside.jsonl"
    _write(outside, [_turn("t1"), _response("user", "任务"), _call()])
    link = root / "link.jsonl"
    try:
        link.symlink_to(outside)
    except OSError:
        pytest.skip("symlink unavailable")
    assert read_agent_intent("codex", str(link), codex_root=root) is None


def test_codex_intent_supports_event_msg_fallback(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [
        _turn("t1"),
        {"type": "event_msg", "payload": {"type": "user_message", "message": "检查状态"}},
        {"type": "event_msg", "payload": {"type": "agent_message", "message": "先运行 git status"}},
        _call(name="shell", command="git status"),
    ])
    assert read_agent_intent("codex", str(path), tool_name="shell", command="git status",
                             turn_id="t1", codex_root=root) == {
        "user_task": "检查状态", "agent_lead": "先运行 git status",
    }


def test_unknown_agent_never_reads(tmp_path: Path) -> None:
    path = tmp_path / "transcript.jsonl"
    _write(path, [_turn("t1"), _response("user", "任务"), _call()])
    assert read_agent_intent("unknown", str(path), codex_root=tmp_path) is None


def test_codex_intent_tail_reader_ignores_oversized_prefix(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    path.write_text("x" * (300 * 1024) + "\n" + "\n".join(
        json.dumps(row, ensure_ascii=False) for row in [
            _turn("t1"), _response("user", "检查状态"), _call(command="git status"),
        ]
    ) + "\n", encoding="utf-8")
    assert read_agent_intent(
        "codex", str(path), tool_name="shell", command="git status",
        turn_id="t1", codex_root=root,
    ) == {"user_task": "检查状态", "agent_lead": ""}


def test_codex_intent_timeout_returns_none(tmp_path: Path, monkeypatch) -> None:
    import time

    import plugin.plugins.agent_deskmate.agent_intent as module

    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [_turn("t1"), _response("user", "检查状态"), _call()])

    def slow(_path):
        time.sleep(0.05)
        return []

    monkeypatch.setattr(module, "_tail_lines", slow)
    assert read_agent_intent(
        "codex", str(path), tool_name="shell", command="echo ok",
        turn_id="t1", codex_root=root, timeout=0.001,
    ) is None


def test_codex_intent_filters_environment_context_and_keeps_user_message(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    poisoned = (
        "<environment_context>POISON-ENV</environment_context>"
        "<system_reminder>POISON-SYSTEM</system_reminder>"
        "<user_message>检查构建目录</user_message>"
    )
    _write(path, [
        _turn("t1"),
        {"type": "response_item", "payload": {
            "type": "message", "role": "user",
            "content": [{"type": "input_text", "text": poisoned}],
        }},
        _call(command="git status"),
    ])
    result = read_agent_intent(
        "codex", str(path), tool_name="shell", command="git status",
        turn_id="t1", codex_root=root,
    )
    assert result == {"user_task": "检查构建目录", "agent_lead": ""}
    assert read_agent_intent(
        "codex", str(path), tool_name="shell", command="git status",
        turn_id="t1", codex_root=root,
    ) == result


def test_codex_user_text_removes_unwrapped_system_blocks() -> None:
    from plugin.plugins.agent_deskmate.agent_intent import _codex_user_text

    assert _codex_user_text(
        "<environment_context>POISON-ENV</environment_context>检查状态"
    ) == "检查状态"
    assert _codex_user_text("<system_reminder>POISON-SYSTEM</system_reminder>") == ""


def test_codex_intent_turn_context_after_user_does_not_hide_task(tmp_path: Path) -> None:
    root = tmp_path / ".codex"
    root.mkdir()
    path = root / "rollout.jsonl"
    _write(path, [
        _turn("t1"),
        _response("user", "检查状态"),
        _turn("t1", "turn_context"),
        _call(command="git status"),
    ])
    assert read_agent_intent(
        "codex", str(path), tool_name="shell", command="git status",
        turn_id="t1", codex_root=root,
    ) == {"user_task": "检查状态", "agent_lead": ""}


def test_claude_intent_ignores_task_notification_envelope() -> None:
    record = {
        "type": "user",
        "message": {"content": (
            "<task-notification><task-id>abc</task-id>"
            "<output-file>private</output-file></task-notification>"
        )},
    }
    assert claude_record_intent(record) == ("", "")


def test_claude_intent_strips_image_placeholders_from_title() -> None:
    record = {
        "type": "user",
        "message": {"content": (
            "[Image #213] 修复面板加载错误\n"
            "[Image: source: C:\\tmp\\screen.png]"
        )},
    }
    assert claude_record_intent(record) == ("修复面板加载错误", "")


def test_claude_intent_strips_self_closing_placeholder_content() -> None:
    record = {
        "type": "user",
        "message": {"content": (
            '检查一下 <placeholder_content id="7fd0aafb" />'
        )},
    }
    assert claude_record_intent(record) == ("检查一下", "")


def test_claude_intent_strips_pasted_content_envelope() -> None:
    record = {
        "type": "user",
        "message": {"content": (
            '检查一下 <pasted_content id="7fd7">private pasted body</pasted_content>'
        )},
    }
    assert claude_record_intent(record) == ("检查一下", "")
    unclosed = {
        "type": "user",
        "message": {"content": '检查一下 <pasted_content id="7fd7">private body'},
    }
    assert claude_record_intent(unclosed) == ("检查一下", "")


def test_claude_intent_keeps_real_text_beside_synthetic_envelopes() -> None:
    record = {
        "type": "user",
        "message": {"content": (
            "<system-reminder>ignore me</system-reminder>"
            "<task-notification>ignore me too</task-notification>"
            "检查插件状态"
        )},
    }
    assert claude_record_intent(record) == ("检查插件状态", "")


def test_codex_user_text_strips_image_placeholders() -> None:
    from plugin.plugins.agent_deskmate.agent_intent import _codex_user_text

    assert _codex_user_text("[Image #1] 检查状态 [Image: source: C:\\tmp\\x.png]") == "检查状态"


def test_intent_text_is_bounded_single_line_and_redacts_obvious_secrets() -> None:
    text = clean_intent_text("修复\n标题 token=super-secret " + "x" * 200)
    assert "\n" not in text
    assert "super-secret" not in text
    assert "[已隐藏]" in text
    assert len(text) <= 120


def test_claude_record_intent_uses_user_text_or_target_tool_preamble_only() -> None:
    user = {"type": "user", "message": {"content": "修复 Hub 标题"}}
    assert claude_record_intent(user) == ("修复 Hub 标题", "")
    assistant = {
        "type": "assistant",
        "message": {"content": [
            {"type": "text", "text": "先定位渲染分支。"},
            {"type": "tool_use", "id": "t1", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "Edit", "input": {}},
        ]},
    }
    assert claude_record_intent(assistant, "t2") == ("", "先定位渲染分支。")


def test_codex_record_intent_ignores_reasoning_and_tool_content() -> None:
    assert codex_record_intent(_response("user", "修复标题")) == ("修复标题", "")
    assert codex_record_intent(_response("assistant", "先读代码")) == ("", "先读代码")
    poisoned = {
        "type": "response_item",
        "payload": {"type": "reasoning", "summary": [{"text": "secret reasoning"}]},
    }
    assert codex_record_intent(poisoned) == ("", "")
