"""Codex 侧中继：壳 + 归因。

## 这份测试守什么

`codex_hook_relay.py` 自己只有一件事——在请求体里写上来源。真正跑的那几段
（探活 / 转发 / 形状校验 / 纯 ASCII 输出）全在 `hook_relay.py` 里，那边有自己的
测试。所以这里盯三件：

1. **来源真的写进去了**，而且字段名与 `approval.AGENT_FIELD` 对得上——
   两边各写一份字符串，对不上就是静默的错归因；
2. **来源 id 与 `adapters.codex.AGENT_CODEX` 同一个值**。不一样的后果是
   `ProgressTracker` 的 (agent, session) 桶把同一个会话劈成两半
   （2026-11-24 修过同一类事故）；
3. **端到端**：一个 Codex 形状的载荷从中继进去，插件建出来的请求
   `agent == "codex"`，卡片上写的是「Codex 请求执行」而不是
   「Claude Code 请求执行」——那正是接 Codex 的全部意义。
"""

from __future__ import annotations

import io
import json
import socket
import sys
import threading
import time

import pytest

from plugin.plugins.agent_deskmate import codex_hook_relay
from plugin.plugins.agent_deskmate.adapters.codex import AGENT_CODEX
from plugin.plugins.agent_deskmate.approval import (
    AGENT_FIELD,
    ApprovalGateway,
    build_request,
    explain_request,
)

#: 一个 Codex 形状的 PermissionRequest 载荷（字段名照上游 schema，
#: 见 `06-随手笔记/Codex适配-联网侦查-2026-11-29/审批与hooks.md` §4）。
CODEX_PAYLOAD = {
    "session_id": "01a2123f-a3db-7f52-b912-0be4b5b916d0",
    "turn_id": "turn-abc-123",
    "cwd": r"D:\demo\proj",
    "hook_event_name": "PermissionRequest",
    "model": "gpt-5-codex",
    "permission_mode": "default",
    "tool_name": "shell",
    "tool_input": {"command": ["rm", "-f", "D:/other/x.txt"]},
    "transcript_path": r"C:\Users\demo\.codex\sessions\rollout-x.jsonl",
    "agent_id": "codex",
    "agent_type": "codex",
}

TEST_TOKEN = "codex-test-token"


@pytest.fixture(autouse=True)
def _inject_relay_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DESKMATE_RELAY_TOKEN", TEST_TOKEN)


class _ListLogger:
    def __init__(self) -> None:
        self.lines: list[tuple[str, str]] = []

    def _log(self, level: str, message: str, *args: object) -> None:
        try:
            rendered = str(message).format(*args) if args else str(message)
        except (IndexError, KeyError, ValueError):
            rendered = f"{message} | {args!r}"
        self.lines.append((level, rendered))

    def info(self, message: str, *args: object) -> None:
        self._log("info", message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log("warning", message, *args)

    def error(self, message: str, *args: object) -> None:
        self._log("error", message, *args)


class _Stdin:
    """假的 stdin：``hook_relay._read_stdin`` 只碰 ``.buffer.read()``。"""

    def __init__(self, payload: bytes) -> None:
        self.buffer = io.BytesIO(payload)


def _run_main(argv: list[str], stdin: bytes) -> str:
    """跑一次 main，把它写到 stdout 的东西取回来。

    中继往 ``sys.stdout`` 写、从 ``sys.stdin.buffer`` 读（两个脚本共用
    ``hook_relay`` 那两个函数），所以这里换的是真的 ``sys`` 那两个对象，
    跑完原样还回去。
    """
    out, original_out, original_in = io.StringIO(), sys.stdout, sys.stdin
    try:
        sys.stdout = out
        sys.stdin = _Stdin(stdin)  # type: ignore[assignment]
        codex_hook_relay.main(argv)
    finally:
        sys.stdout, sys.stdin = original_out, original_in
    return out.getvalue()


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _gateway(timeout: float = 5.0, **kwargs) -> tuple[ApprovalGateway, int]:
    """起一个网关，返回 (网关, 端口)。端口被别人抢了就换一个。

    ``_free_port()`` 只是"当时没人绑"，到真正 bind 之间有个窗口；
    上一个用例刚关的 socket 也可能让这个端口处于 TIME_WAIT。
    """
    for candidate in (_free_port() for _ in range(6)):
        gateway = ApprovalGateway(_ListLogger(), port=candidate,
                                  timeout_seconds=timeout,
                                  relay_token=TEST_TOKEN, **kwargs)
        if gateway.start():
            return gateway, candidate
    raise AssertionError("换了 6 个端口都绑不上")


def _wait_for_pending(gateway: ApprovalGateway, timeout: float = 15.0):
    """等 hook 请求真的挂上。带截止时间而不是固定次数——整套测试一起跑时
    机器有负载，固定次数的忙等会偶发超时（实测 flaky）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for row in gateway.snapshot():
            if row["state"] == "pending":
                return row
        time.sleep(0.005)
    raise AssertionError(f"审批请求在 {timeout}s 内没有挂上")


# ── 一致性（两份字符串，对不上就是静默的错归因） ─────────────────────────

def test_the_agent_field_matches_the_plugin() -> None:
    """字段名两边各写一份：中继不能 import 插件（hook 时 sys.path 里没有它）。"""
    assert codex_hook_relay.AGENT_FIELD == AGENT_FIELD


def test_the_agent_id_matches_the_rollout_adapter() -> None:
    """同一个会话从两条路进来，桶键必须一样。

    不一样的话 ``ProgressTracker`` 的 (agent, session) 桶会把一个会话
    劈成两半：轮次计数、失败链、「兜圈子」的连续次数全部作废
    （2026-11-24 在 app_type 上栽过同一跤）。
    """
    assert codex_hook_relay.AGENT_ID == AGENT_CODEX == "codex"


# ── _tag：只做一件事 ────────────────────────────────────────────────────

def test_the_tag_adds_the_source_and_keeps_everything_else() -> None:
    body = json.dumps(CODEX_PAYLOAD, ensure_ascii=False).encode("utf-8")
    tagged = json.loads(codex_hook_relay._tag(body).decode("utf-8"))
    assert tagged[AGENT_FIELD] == "codex"
    # 原字段一个不改：那是 Codex 的载荷，我们只许加自己的
    for key, value in CODEX_PAYLOAD.items():
        assert tagged[key] == value


def test_codex_decision_strips_claude_only_deny_fields() -> None:
    payload = {"hookSpecificOutput": {"hookEventName": "PermissionRequest",
        "decision": {"behavior": "deny", "message": "用户拒绝",
                     "updatedInput": {}, "updatedPermissions": [],
                     "interrupt": False}}}
    cleaned = codex_hook_relay._codex_decision(payload)
    assert cleaned["hookSpecificOutput"]["decision"] == {
        "behavior": "deny", "message": "用户拒绝"}


def test_a_body_that_is_not_json_is_forwarded_untouched() -> None:
    """写不进来源就原样转发——为了一个展示字段把审批请求搞坏是本末倒置。"""
    raw = b"\xff\xfe not json at all"
    assert codex_hook_relay._tag(raw) == raw


def test_a_json_body_that_is_not_an_object_is_forwarded_untouched() -> None:
    raw = json.dumps([1, 2, 3]).encode("utf-8")
    assert codex_hook_relay._tag(raw) == raw


# ── main 的失败语义：交还原生流程 ───────────────────────────────────────

def test_no_port_means_no_decision() -> None:
    """没给端口：交还原生流程，**不猜端口**。"""
    assert _run_main([], b"{}") == "{}"


def test_selfcheck_reports_the_agent() -> None:
    """装配时用它验证"这条 command 真的能跑"——顺带证明本体 import 得到。"""
    payload = json.loads(_run_main(["--selfcheck"], b""))
    assert payload["ok"] is True
    assert payload["agent"] == "codex"
    assert payload["relay"], "自检没报出中继本体的路径，装配时看不出少没少文件"


def test_an_empty_stdin_is_no_decision() -> None:
    assert _run_main([str(_free_port())], b"   \n") == "{}"


def test_a_dead_plugin_is_no_decision() -> None:
    """插件不在 → 空对象，Codex 回退到它自己的权限框。**不静默放行。**"""
    body = json.dumps(CODEX_PAYLOAD).encode("utf-8")
    assert _run_main([str(_free_port())], body) == "{}"


# ── 端到端：Codex 载荷 → 插件 → 卡片写「Codex」 ────────────────────────

def test_a_codex_payload_lands_as_a_codex_request() -> None:
    """接 Codex 的全部意义：卡片上那句「谁请求执行」必须是 Codex。

    写错的代价不是难看——用户按"这是 Claude Code 的那一步"去判断要不要放行。
    """
    gateway, port = _gateway(timeout=30.0)
    try:
        body = json.dumps(CODEX_PAYLOAD, ensure_ascii=False).encode("utf-8")
        done = threading.Event()
        outputs: list[str] = []

        def run_relay() -> None:
            outputs.append(_run_main([str(port)], body))
            done.set()

        thread = threading.Thread(target=run_relay, daemon=True)
        thread.start()
        row = _wait_for_pending(gateway)
        request_id = row["request_id"]
        record = gateway.find(request_id)
        assert record is not None
        # **先放行、再断言**：反过来的话任何一条断言失败都会让中继线程
        # 挂在 30s 超时上，真正的失败被"线程没结束"盖掉（本轮实测踩到）。
        try:
            gateway.resolve(request_id, "deny")
        finally:
            assert done.wait(timeout=20), "中继线程没在 20s 内结束"
            thread.join(timeout=20)

        assert record.request.agent == "codex"
        assert record.request.working_directory == r"D:\demo\proj"
        assert record.request.session_id == CODEX_PAYLOAD["session_id"]
        # Codex 的 tool_input.command 是**数组**，不是字符串。
        # 不认数组的后果不是"显示难看"：_primary_key 会整条跳过它，
        # 于是全文是空串 → 规则层看不到命令 → codex 的删除压根不进
        # 删除类、不弹卡。这是接 Codex 的前置条件，不是锦上添花。
        assert record.request.full_command == "rm -f D:/other/x.txt"
        assert "shell: rm -f" in record.request.tool_summary

        # A2356 后续真机修复：Codex 不接受 Claude deny 的这两个字段，
        # 出现即判 hook 失败并回退原生审批。必须在 stdout 边界裁掉。
        reply = json.loads(outputs[0])
        decision = reply["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "deny"
        assert "updatedInput" not in decision
        assert "updatedPermissions" not in decision
        assert "interrupt" not in decision

        explanation = explain_request(
            tool_name=record.request.tool_name,
            tool_summary=record.request.tool_summary,
            working_directory=record.request.working_directory,
            rule=record.rule, severity=record.severity,
            command=record.request.full_command,
            agent=record.request.agent)
        assert "Codex 请求执行" in explanation["what"]
        assert "Claude Code" not in explanation["what"]
        assert "交还给 Codex 原本的确认流程" in explanation["timeout"]
    finally:
        gateway.stop()


def test_build_request_defaults_to_claude_code_without_the_field() -> None:
    """CC 那条路一个字节都没变：没有来源字段就还是 claude-code。"""
    request = build_request({"tool_name": "Bash",
                             "tool_input": {"command": "ls"},
                             "session_id": "s1", "cwd": r"D:\demo"})
    assert request.agent == "claude-code"


def test_build_request_rejects_a_nonsense_agent() -> None:
    """形状不对就退回默认值——归因是用户做判断的依据，编一个比没有更危险。"""
    for bad in ("", "   ", "Claude Code", "a" * 40, "codex; rm -rf /", 7, None):
        request = build_request({"tool_name": "Bash", AGENT_FIELD: bad})
        assert request.agent == "claude-code", f"{bad!r} 被当成了来源"


def test_a_known_agent_survives_the_round_trip() -> None:
    for agent in ("codex", "opencode", "gemini-cli", "dsh.agent"):
        assert build_request({"tool_name": "Bash",
                              AGENT_FIELD: agent}).agent == agent
