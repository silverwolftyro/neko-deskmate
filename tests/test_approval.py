"""approval.py 审批中继单测（M0-lite-5 / 5a 三层门控 + 显式授权）。

核心契约：**插件永不代替用户做判断，除非用户显式授权；而授权也换不来 auto-deny。**

- 用户点了 → 回填 allow/deny（decided_by=user）
- 到期没人点 → 只标 ``expired``，**不发任何 decision、不记成拒绝**
- 连接被宿主断开 → 记 ``host_timeout``，**不发任何 decision**
- L2 自动放行 → 只在事件发生那一刻，且必须已授权；**只可能 allow**
- 没授权 / 没 key / 没后端 / 后端说 deny / 后端异常 → 一律不自动决定

全部用真实 HTTP 客户端打真实 socket——用假 socket 验不了"连接断开"这类事。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate.agent_intent import tool_input_digest
from plugin.plugins.agent_deskmate.approval import (
    ACTION_APPROVE,
    ACTION_AUTH_CANCEL,
    ACTION_AUTH_CONFIRM,
    ACTION_CLASS_IRREVERSIBLE,
    ACTION_CLASS_RECOVERABLE,
    ACTION_DENY,
    ACTION_EXPLAIN,
    ACTION_PLAN_ACCEPT,
    ACTION_PLAN_DENY,
    ACTION_PLAN_MANUAL,
    ADVICE_STATE_FALLBACK,
    ADVICE_STATE_READY,
    ADVICE_TEXT,
    AGENT_FIELD,
    APPROVE_ALLOW,
    APPROVE_DENY,
    AUTH_SCOPE_ADVICE,
    AUTH_SCOPE_AUTO,
    AUTH_SCOPE_REVIEW,
    AUTH_SCOPES,
    AUTHORIZATION_HEADLINE,
    AUTO_LOW_RISK_ONLY,
    AUTO_OFF,
    CARD_CSS,
    DECIDED_BY_AI,
    DECIDED_BY_AUTHORIZATION,
    DECIDED_BY_EXPIRED,
    DECIDED_BY_HOST_TIMEOUT,
    DECIDED_BY_USER,
    DEFAULT_ACTION_CLASS,
    DEFAULT_RISK_SEVERITY,
    ENTRY_AUTHORIZE,
    ENTRY_DECIDE,
    ENTRY_EXPLAIN,
    HOOK_PATH,
    PLAN_OPTION_ACCEPT_EDITS,
    PLAN_OPTION_DENY,
    PLAN_OPTION_MANUAL,
    PLAN_REVIEW_TOOL,
    SESSION_END_PATH,
    STOP_PATH,
    TIER_EXTREME,
    TIER_UNKNOWN,
    WARNING_BANNER,
    ApprovalGateway,
    ApprovalRequest,
    AuditRecord,
    AuthorizationRecord,
    PendingApproval,
    _command_of,
    _command_text,
    advice_state,
    advice_text,
    assess_risk,
    assess_tier,
    audit_row_for_disk,
    auto_decide_gate,
    build_authorize_actions,
    build_authorize_html,
    build_card_actions,
    build_card_html,
    build_explain_html,
    build_request,
    build_result_html,
    classify_command,
    classify_tool_input,
    effective_max_severity,
    explain_request,
    hook_response,
    load_authorization,
    no_decision_response,
    safe_conclusion,
)
from plugin.plugins.agent_deskmate.commands import (
    BANNED_INTERNAL,
    BANNED_PHRASES,
    CONCLUSION_ALLOW,
    CONCLUSION_DENY,
    CONCLUSION_UNSURE,
    INVALID_COMMAND,
    parse_uncertainty,
)

PAYLOAD = {
    "hook_event_name": "PermissionRequest",
    "session_id": "sess-1",
    "tool_name": "Bash",
    "tool_input": {"command": "rm -rf build/"},
    "cwd": r"D:\demo\N.E.K.O",
    "permission_mode": "default",
}


class ListLogger:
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


class _Port:
    """可变端口号。

    ``_free_port()`` 只是"当时没人绑"，到真正 bind 之间有个窗口：上个用例刚关的
    socket 可能还占着这个号，OS 也可能把它分给别的连接。那种偶发失败跟被测代码
    无关（实测 CI seed 下会红），所以 ``_gateway`` 绑不上时换一个端口重试，
    并把这个对象的值一起改掉——调用方持有的是同一个对象，不用跟着动。
    """

    def __init__(self, value: int) -> None:
        self.value = int(value)

    def __int__(self) -> int:
        return self.value

    def __index__(self) -> int:
        return self.value

    def __repr__(self) -> str:
        return f"_Port({self.value})"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def port() -> _Port:
    """每个用例一个空闲端口（可能被 _gateway 换掉，以 gateway.port 为准）。"""
    return _Port(_free_port())


def _gateway(port, timeout: float = 5.0, **kwargs) -> ApprovalGateway:
    """起一个网关。端口被别人抢了就换一个再试，并同步改调用方那个 _Port。

    ``_free_port()`` 只是"当时没人绑"，到真正 bind 之间有个窗口；
    上一个用例刚关的 socket 也可能让这个端口处于 TIME_WAIT。
    那种偶发失败跟被测代码无关，重试比让它红更有意义。
    """
    last = None
    for candidate in (int(port), *(_free_port() for _ in range(4))):
        gateway = ApprovalGateway(ListLogger(), port=candidate,
                                  timeout_seconds=timeout, **kwargs)
        if gateway.start():
            if isinstance(port, _Port):
                port.value = candidate      # 换过端口：让调用方也拿到新的
            return gateway
        last = gateway
    raise AssertionError(f"换了 5 个端口都绑不上，最后一个：{last}")


def _wait_for_audit_file(path, expected_lines: int,
                        timeout: float = 10.0) -> str:
    """等审计 JSONL 真的落下来再读。

    落盘**刻意晚于投递**：``host_timeout`` 是投递失败才知道的，JSONL 是追加写的，
    只能写最终状态（见 submit 里的注释）。代价是客户端一收到回填，文件可能还没写。
    所以这里等，而不是假设它在——"收到响应 = 文件已写"是个假等式，
    实测会偶发 FileNotFoundError。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            written = path.read_text(encoding="utf-8")
        except OSError:
            written = ""
        if len([line for line in written.splitlines() if line.strip()]) >= expected_lines:
            return written
        time.sleep(0.005)
    raise AssertionError(
        f"审计文件在 {timeout}s 内没落够 {expected_lines} 行：{path}")


def _wait_for_pending(gateway: ApprovalGateway, timeout: float = 15.0) -> None:
    """等 hook 请求真的挂上再点按钮。

    带截止时间而不是固定次数：整套测试一起跑时机器有负载，
    固定次数的忙等会偶发超时（实测 flaky）。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if gateway.undecided_count():
            return
        time.sleep(0.005)
    raise AssertionError(f"审批请求在 {timeout}s 内没有挂上")


def _post(port, payload: dict, path: str = HOOK_PATH, timeout: float = 30.0):
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{path}", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.status, json.loads(response.read().decode("utf-8"))


def _post_status(port, payload: dict, timeout: float = 30.0) -> tuple[int, dict]:
    """发请求并原样拿回状态码——503 会抛 HTTPError，这里替调用方接住。"""
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        f"http://127.0.0.1:{int(port)}{HOOK_PATH}", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def _only_pending(gateway: ApprovalGateway) -> PendingApproval:
    """等挂起并取回唯一一条待建卡的审批。

    断言"恰好一条"：记录现在过期也不删，若同一 gateway 上有前一条没清，
    这里会默默点到错的请求上——那种错很难查。

    **P1 之后不再用 ``take_new``**：审查结果出来之前记录不建卡
    （``needs_card`` 在看 ``reviewing``），``take_new`` 会返回空。
    而这些用例验的是"用户点了算什么 / 到期算什么"，与建不建卡无关，
    所以只**找**不**取**——卡片照旧由 approval_tick 去建。
    """
    _wait_for_pending(gateway)
    rows = [row for row in gateway.snapshot() if row["state"] == "pending"]
    assert len(rows) == 1, f"期望恰好一条待建卡审批，实际 {len(rows)}"
    record = gateway.find(rows[0]["request_id"])
    assert record is not None
    return record


def _decide_later(gateway: ApprovalGateway, port: int, payload: dict,
                  decision: str, wait: float = 15.0) -> dict:
    """后台发请求，等它挂起后点按钮，返回回填体。"""
    result: dict = {}
    thread = threading.Thread(
        target=lambda: result.update(response=_post(port, payload)), daemon=True)
    thread.start()
    pending = _only_pending(gateway)
    gateway.resolve(pending.request.request_id, decision, decided_by=DECIDED_BY_USER)
    thread.join(timeout=wait)
    assert "response" in result, "客户端没在限定时间内收到回填"
    return result["response"][1]


# ── 请求构造 ────────────────────────────────────────────────────────────────

def test_build_request_generates_its_own_id() -> None:
    """request_id 由我们生成——Claude 的 tool_use_id 在父子代理间会重复。"""
    a = build_request(PAYLOAD)
    b = build_request(PAYLOAD)
    assert a.request_id != b.request_id
    assert a.session_id == "sess-1"
    assert a.tool_name == "Bash"
    assert "rm -rf build/" in a.tool_summary


def test_build_request_tolerates_missing_fields() -> None:
    request = build_request({"hook_event_name": "PermissionRequest"})
    assert request.session_id == ""
    assert request.tool_summary == "未知工具"
    assert (request.session_id, request.request_id)[0] == ""


def test_build_request_keeps_plan_and_input_digest_without_tool_use_id() -> None:
    plan = "1. 修复审批卡\n2. 跑测试"
    request = build_request({
        "session_id": "s1", "tool_name": PLAN_REVIEW_TOOL,
        "tool_input": {"plan": plan},
    })
    assert request.tool_use_id == ""
    assert request.plan == plan
    assert request.tool_summary.startswith("ExitPlanMode: 1. 修复审批卡")
    assert request.tool_input_digest == tool_input_digest({"plan": plan})


def test_build_request_tolerates_non_dict() -> None:
    assert build_request(None).tool_summary == "未知工具"
    assert build_request("字符串").session_id == ""


def test_tool_summary_never_dumps_the_whole_input() -> None:
    """只取一个字段：tool_input 可能含密钥或长文本，不能整份进卡片。"""
    request = build_request({"tool_name": "Bash",
                             "tool_input": {"command": "ls", "secret": "sk-live-1"}})
    assert "sk-live-1" not in request.tool_summary
    assert "ls" in request.tool_summary


# ── 风险判定（L0，不接模型） ────────────────────────────────────────────────

def test_assess_risk_marks_delete_as_critical() -> None:
    # 显式给工作目录：目标 `D:/other/x` 在它外面 → 极高危。
    # （不给工作目录时落「范围未知」档 = warn，见下面那条——
    #  B8 把"没有线索"和"确实在工作区外"分开了。）
    #
    # 2026-11-26：这里原来用 `/tmp/x`，而它现在按临时目录判 recoverable/notice
    # （第七条误报：删临时文件被顶【严重】）。旧例子把那个误报当成了正确行为，
    # 换成 `D:/other/x`——一个真正"在工作区外、又不是临时目录"的路径。
    severity, rule, action_class = assess_risk(
        "Bash", {"command": "rm -rf D:/other/x"}, r"D:\demo\proj")
    assert severity == "critical"
    assert rule == "delete"
    # 类别才是门控认的那一维；规则名会随规则库变，类别不会（规格 §16.3 C3）
    assert action_class == ACTION_CLASS_IRREVERSIBLE


# ── Codex 的 argv 数组：真机探针抓到的静默放行 ──────────────────────────
#
# 2026-11-29 夜，真机探针实录（audit.jsonl 第 99 行）：
#
#     rule="-"  severity="notice"  action_class="recoverable"
#     decided_by="ai"  decision="allow"
#     reason="目标文件不存在，删除操作无实际效果，不破坏任何对象"
#
# 一条 `rm -f D:\deskmate-probe\throwaway.txt` 被**模型**放行了，
# L0 规则层压根没参与。根因两处，都在下面钉着。

def test_an_argv_command_is_classified_like_a_string_command() -> None:
    """第一处漏：``_command_of`` 只认字符串。

    Codex 的 shell 工具入参是 ``{"command": ["rm","-f","x"]}``（argv 数组），
    老实现 ``isinstance(raw, str)`` 直接返回空串。
    """
    assert _command_of({"command": ["rm", "-rf", "D:/other/x"]}) == \
        "rm -rf D:/other/x"
    # 字符串那条路一个字节都没变
    assert _command_of({"command": "rm -rf D:/other/x"}) == "rm -rf D:/other/x"
    # 没有 command 键 → 空串（不猜）；非法 argv 形状 → 不确定哨兵
    assert _command_of({"file_path": "x"}) == ""
    assert _command_of({"command": ["ok", ["嵌套", "数组"]]}) == \
        INVALID_COMMAND
    assert "invalid_command" in parse_uncertainty(INVALID_COMMAND)
    assert _command_of(None) == ""


def test_argv_round_trip_preserves_argument_boundaries() -> None:
    argv = ["printf", "%s", "x; rm -rf ~", "", "a b", "quote'\"", "line1\nline2"]
    text = _command_of({"command": argv})
    assert text == shlex.join(argv)
    assert shlex.split(text) == argv
    # 分号在参数里，不能凭空变成一条删除命令
    assert assess_risk("Bash", {"command": argv}, r"D:\demo")[1] != "delete"


def test_windows_argv_display_and_classification_use_separate_representations() -> None:
    argv = [r"C:\Tools\rm.exe", "-rf", "D:\\other\\dir\\", "", 'a"b',
            "x; rm -rf ~"]
    windows_text = _command_text(argv, platform="nt")
    assert windows_text == subprocess.list2cmdline(argv)
    # 展示给 Windows 用户的文本不能反送 POSIX 分类器；分类必须消费原 argv。
    assert _command_of({"command": argv}) == shlex.join(argv)
    request = build_request({
        "tool_name": "shell",
        "tool_input": {"command": argv},
        "cwd": r"D:\demo\proj",
    })
    assert request.command_argv == tuple(argv)
    expected_display = (subprocess.list2cmdline(argv)
                        if os.name == "nt" else shlex.join(argv))
    assert request.full_command == expected_display
    classified = classify_command(
        request.full_command, request.working_directory, argv=request.command_argv)
    assert (classified.severity, classified.rule,
            classified.action_class) == (
                "critical", "delete", ACTION_CLASS_IRREVERSIBLE)


def test_invalid_argv_is_fail_closed_end_to_end() -> None:
    for argv in ([], ["rm", 1], ["rm", ["nested"]]):
        request = build_request({
            "tool_name": "shell",
            "tool_input": {"command": argv},
            "cwd": r"D:\demo\proj",
        })
        assert request.command_argv is None
        classified = classify_command(
            request.full_command, request.working_directory,
            argv=request.command_argv)
        assert (classified.severity, classified.rule,
                classified.action_class, classified.tier) == (
                    "warn", "unclear", ACTION_CLASS_RECOVERABLE, TIER_UNKNOWN)
        assert "invalid_command" in classified.analysis.reasons


def test_argv_bash_code_string_keeps_newlines_and_remains_a_delete() -> None:
    argv = ["bash", "-c", "echo x\n# comment\nrm -rf ~"]
    text = _command_of({"command": argv})
    assert "echo x\n# comment\nrm -rf ~" in text
    severity, rule, action_class = assess_risk(
        "Bash", {"command": argv}, r"D:\demo")
    assert (severity, rule, action_class) == \
        ("critical", "delete", ACTION_CLASS_IRREVERSIBLE)


def test_a_codex_shell_request_is_classified_as_a_delete() -> None:
    """第二处漏：门是 ``tool_name == "Bash"``，不是命令在不在。

    Codex 的 shell 工具叫 ``shell``（上游 ``HookToolName``，本机 0.162.1），
    于是整条请求退回 notice / 无规则 / recoverable。**而 notice 正是
    ``auto_decide`` 授权下会被自动放行的那一档**——用户以为自己给
    codex 装了审批，实际上 `rm -rf /` 一张卡都不弹。
    """
    for tool_name in ("shell", "Shell", "Bash", "execute", ""):
        severity, rule, action_class = assess_risk(
            tool_name, {"command": ["rm", "-rf", "D:/other/x"]},
            r"D:\demo\proj")
        assert severity == "critical", f"{tool_name!r} 没被判成 critical"
        assert rule == "delete", f"{tool_name!r} 没命中删除规则"
        assert action_class == ACTION_CLASS_IRREVERSIBLE
        assert assess_tier(tool_name, {"command": ["rm", "-rf", "D:/other/x"]},
                           r"D:\demo\proj") == TIER_EXTREME


def test_a_tool_without_a_command_still_falls_back_to_default() -> None:
    """Claude Code 侧一个字节都没变：Read / Write / Edit / Grep 入参里
    没有 ``command`` 键，照旧走 DEFAULT，不该被新门放过。"""
    for tool_name, payload in (
            ("Read", {"file_path": "D:/x.txt"}),
            ("Write", {"file_path": "D:/x.txt", "content": "hi"}),
            ("Edit", {"file_path": "D:/x.txt", "old_string": "a",
                      "new_string": "b"}),
            ("Grep", {"pattern": "rm -rf", "path": "D:/x"}),
            ("Bash", {}),                       # 有工具名但没有命令
            ("Bash", {"command": "   "}),
    ):
        assert assess_risk(tool_name, payload, r"D:\demo") == (
            DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS), tool_name


def test_submit_classifies_write_to_agent_settings(port) -> None:
    gateway = _gateway(port, timeout=5.0)
    payload = {
        "hook_event_name": "PermissionRequest",
        "session_id": "sess-write",
        "tool_name": "Write",
        "tool_input": {"file_path": "~/.claude/settings.json", "content": "{}"},
        "cwd": r"D:\demo",
    }
    result: dict = {}
    thread = threading.Thread(
        target=lambda: result.update(response=gateway.submit(payload)), daemon=True)
    thread.start()
    try:
        pending = _only_pending(gateway)
        assert (pending.severity, pending.rule, pending.action_class) == (
            "critical", "self_protect", ACTION_CLASS_IRREVERSIBLE)
        gateway.resolve(pending.request.request_id, APPROVE_ALLOW)
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        gateway.stop()


@pytest.mark.parametrize(
    ("tool_name", "file_path", "severity", "rule", "action_class"),
    [
        ("Write", "~/.claude/settings.json", "critical", "self_protect",
         ACTION_CLASS_IRREVERSIBLE),
        ("Edit", "~/.aws/credentials", "critical", "credential",
         ACTION_CLASS_IRREVERSIBLE),
        ("Write", ".env", "warn", "sensitive_write", ACTION_CLASS_RECOVERABLE),
        ("NotebookEdit", ".claude/settings.json", "critical", "self_protect",
         ACTION_CLASS_IRREVERSIBLE),
    ],
)
def test_write_and_edit_reuse_sensitive_path_classification(
        tool_name: str, file_path: str, severity: str, rule: str,
        action_class: str) -> None:
    classified = classify_tool_input(tool_name, {"file_path": file_path}, r"D:\demo")
    assert (classified.severity, classified.rule, classified.action_class) == (
        severity, rule, action_class)
    assert assess_risk(tool_name, {"file_path": file_path}, r"D:\demo") == (
        severity, rule, action_class)


def test_the_two_views_never_disagree() -> None:
    """严重度与档位同一个门：门不一致会出现"critical 而档位 unknown"，
    而警示计数与闸门各信一边。"""
    payloads = [
        {"command": ["rm", "-rf", "D:/other/x"]},
        {"command": "rm -rf D:/other/x"},
        {"file_path": "D:/x.txt"},
    ]
    for payload in payloads:
        severity, rule, action_class = assess_risk("shell", payload,
                                                   r"D:\demo\proj")
        tier = assess_tier("shell", payload, r"D:\demo\proj")
        if severity == "critical":
            assert tier == TIER_EXTREME, f"{payload} 严重度与档位不一致"
        else:
            assert tier == TIER_UNKNOWN, f"{payload} 非 critical 却给了档位 {tier}"


def test_assess_risk_without_cwd_is_scope_unknown_not_critical() -> None:
    """B8：拿不到工作目录 → 范围未知（warn），不再冒充 critical。

    这不是把安全放松了：warn 仍高于默认阈值 notice，仍然要人点；
    而且删除命令永远进不了 L2 只读白名单，所以照样不会被自动放行。
    换来的是播报不再对每条缺 cwd 的删除都喊狼来了。
    """
    severity, rule, action_class = assess_risk("Bash", {"command": "rm -rf x"})
    assert severity == "warn"
    assert rule == "delete"
    assert action_class == ACTION_CLASS_RECOVERABLE


@pytest.mark.parametrize("command", ["ls -la", "git status", "npm run build"])
def test_assess_risk_defaults_to_notice(command: str) -> None:
    severity, rule, action_class = assess_risk("Bash", {"command": command})
    assert severity == "notice"
    assert rule == ""
    # 未判定按**可恢复**算：宁可漏，不可错杀
    assert action_class == ACTION_CLASS_RECOVERABLE


def test_assess_risk_ignores_non_bash_tools() -> None:
    """Read/Glob 之类没有 command 字段；不猜它干什么。"""
    assert assess_risk("Read", {"file_path": "x"}) == (
        "notice", "", ACTION_CLASS_RECOVERABLE)
    assert assess_risk("Bash", None) == (
        "notice", "", ACTION_CLASS_RECOVERABLE)
    # 相对路径 + 没有工作目录 → 范围未知（B8），不是 critical
    assert assess_risk("Bash", {"command": "rm -rf x"}) == (
        "warn", "delete", ACTION_CLASS_RECOVERABLE)


# ── 三层门控（规格 §1） ─────────────────────────────────────────────────────

# 已签字的授权范围：L2 相关用例默认带上它，单独验"没授权"的用例再显式去掉。
SIGNED = AUTH_SCOPES


def test_gate_defaults_to_closed() -> None:
    """默认全关：auto_decide=off 时其余参数怎么设都不放行。"""
    assert auto_decide_gate(severity="notice", ai_judgement=True,
                            has_key=True, auto_decide=AUTO_OFF,
                            max_severity="notice", authorized_scopes=SIGNED)[0] is False


def test_gate_requires_l1_first() -> None:
    """不能跳级：没开 ai_judgement 就没有解释能力，此时自动决定是黑箱代办。"""
    eligible, why = auto_decide_gate(severity="notice", ai_judgement=False,
                                     has_key=True, auto_decide=AUTO_LOW_RISK_ONLY,
                                     max_severity="notice", authorized_scopes=SIGNED)
    assert eligible is False
    assert "ai_judgement" in why


def test_gate_requires_a_key() -> None:
    eligible, why = auto_decide_gate(severity="notice", ai_judgement=True,
                                     has_key=False, auto_decide=AUTO_LOW_RISK_ONLY,
                                     max_severity="notice", authorized_scopes=SIGNED)
    assert eligible is False
    assert "api_key" in why


def test_gate_requires_an_explicit_authorization() -> None:
    """规格 §2 硬规则 2：配置全开也不够，用户必须在授权入口签过字。

    这是"没有显式授权就不执行任何明确操作"的机械保证——光写配置不生效。
    """
    for scopes in ((), (AUTH_SCOPE_ADVICE,), (AUTH_SCOPE_AUTO,)):
        eligible, why = auto_decide_gate(
            severity="notice", ai_judgement=True, has_key=True,
            auto_decide=AUTO_LOW_RISK_ONLY, max_severity="notice",
            authorized_scopes=scopes)
        assert eligible is False, f"授权范围 {scopes} 居然放行了"
        assert "授权" in why


@pytest.mark.parametrize("rule_name", ["delete", "disk_root", "system_dir",
                                        "shadow_copy", "format_volume", "boot_entry"])
def test_gate_exclusion_does_not_depend_on_the_rule_name(rule_name: str) -> None:
    """C3 的核心：排除判据是**动作类别**，不是规则名。

    规则名会随规则库增删而变（C1 之后"删除类"会拆成好几条）。靠规则名排除，
    每加一条规则都得回来改门控，漏改的那条配上阈值开到顶就被 L2 放行了。
    所以这里用六个不同的规则名配同一个不可恢复类别，要求**全部**被挡住。
    """
    for max_severity in ("info", "notice", "warn", "critical"):
        eligible, why = auto_decide_gate(
            severity="critical", action_class=ACTION_CLASS_IRREVERSIBLE,
            ai_judgement=True, has_key=True,
            auto_decide=AUTO_LOW_RISK_ONLY, max_severity=max_severity,
            authorized_scopes=SIGNED)
        assert eligible is False, f"规则 {rule_name} / 阈值 {max_severity} 居然放行了"
        assert "永不进入 L2" in why


def test_critical_severity_is_never_auto_allowed() -> None:
    """第二道墙：极高危档本身不可自动放行，与动作类别无关（规格 §3）。

    防的是"将来某条规则忘了声明类别"——那时类别默认按可恢复算，
    若没有这道墙，一个 critical 动作就能被 L2 放行。
    """
    for max_severity in ("info", "notice", "warn", "critical"):
        eligible, why = auto_decide_gate(
            severity="critical", action_class=ACTION_CLASS_RECOVERABLE,
            ai_judgement=True, has_key=True,
            auto_decide=AUTO_LOW_RISK_ONLY, max_severity=max_severity,
            authorized_scopes=SIGNED)
        assert eligible is False, f"阈值 {max_severity} 放行了 critical"
        assert "极高危档" in why


def test_gate_takes_no_rule_argument() -> None:
    """门控签名里**刻意没有 rule**——收了就会有人顺着它写规则名判断。"""
    import inspect

    params = set(inspect.signature(auto_decide_gate).parameters)
    assert "rule" not in params, "门控又收 rule 了，规则名排除会跟着回来"
    assert "action_class" in params


@pytest.mark.parametrize("configured,expected", [
    ("notice", "notice"),
    ("warn", "warn"),
    ("critical", "warn"),        # 极高危档不可自动放行 → 压回 warn
    ("CRITICAL", "warn"),
    ("", "notice"),
    ("不认识的档", "notice"),
])
def test_max_severity_is_clamped_below_critical(configured: str, expected: str) -> None:
    """阈值旋钮最高只能开到 warn（规格 §3 + C3）。

    开到 critical 要么是没理解这个旋钮管什么，要么是想绕过极高危墙；
    两种情况下压回去并留日志，都比默默接受一个"开了却开不动"的配置好。
    """
    assert effective_max_severity(configured) == expected


def test_gate_respects_the_severity_threshold() -> None:
    eligible, why = auto_decide_gate(severity="warn", ai_judgement=True,
                                     has_key=True, auto_decide=AUTO_LOW_RISK_ONLY,
                                     max_severity="notice", authorized_scopes=SIGNED)
    assert eligible is False
    assert "超过阈值" in why


def test_gate_opens_when_all_six_hold() -> None:
    eligible, why = auto_decide_gate(severity="notice", ai_judgement=True,
                                     has_key=True, auto_decide=AUTO_LOW_RISK_ONLY,
                                     max_severity="notice", authorized_scopes=SIGNED,
                                     readonly=True)
    assert eligible is True
    assert why == "L2 门控通过"


def test_gate_refuses_when_not_readonly_even_if_everything_else_holds() -> None:
    """B2 第三道墙：可恢复 + 阈值之内，也不自动放行。

    `rm -rf build/` 按目标分档落在"可恢复"、severity=notice、阈值之内——
    没有只读白名单这道墙，它就会被 L2 自动放行。白名单外一律回落 L1。
    """
    eligible, why = auto_decide_gate(severity="notice", ai_judgement=True,
                                     has_key=True, auto_decide=AUTO_LOW_RISK_ONLY,
                                     max_severity="notice", authorized_scopes=SIGNED,
                                     readonly=False)
    assert eligible is False
    assert "只读白名单" in why


def test_advice_state_degrades_without_silently_succeeding() -> None:
    """四种状态都不许假装成功。"""
    assert advice_state(ai_judgement=False, has_key=False,
                        backend_ready=False) == "disabled"
    # 配置开了但没签字：必须说"未授权"，不能显示成"没有 key"——那是两件事
    assert advice_state(ai_judgement=True, has_key=True,
                        backend_ready=False, authorized=False) == "unauthorized"
    assert advice_state(ai_judgement=True, has_key=False,
                        backend_ready=False) == "no_key"
    assert advice_state(ai_judgement=True, has_key=True,
                        backend_ready=False) == "pending_backend"
    assert advice_state(ai_judgement=True, has_key=True, backend_ready=True) == "ready"


# ── 允许 / 拒绝 ─────────────────────────────────────────────────────────────

def test_allow_round_trip(port: int) -> None:
    gateway = _gateway(port)
    try:
        body = _decide_later(gateway, port, PAYLOAD, APPROVE_ALLOW)
        decision = body["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "allow"
        assert body["hookSpecificOutput"]["hookEventName"] == "PermissionRequest"
        # message 是 deny 专属字段，allow 时不带
        assert "message" not in decision
        assert gateway.stats()["allow"] == 1
    finally:
        gateway.stop()


def test_deny_carries_a_message_and_does_not_interrupt(port: int) -> None:
    gateway = _gateway(port)
    try:
        body = _decide_later(gateway, port, PAYLOAD, APPROVE_DENY)
        decision = body["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "deny"
        assert "拒绝" in decision["message"]
        # 刻意不 interrupt：掐掉整个回合会让 Claude 中途闭嘴
        assert decision["interrupt"] is False
        assert gateway.stats()["deny"] == 1
    finally:
        gateway.stop()


def test_deny_message_forbids_retrying_in_another_form(port: int) -> None:
    """规格 §18.2 F3：deny 的 message 必须是**禁止重试的硬指令**。

    真机实测：旧文案只写"用户拒绝了这次调用"，Claude Code 把它理解成
    "命令失败/路径写法有问题"，于是回「需要我改用这个形式再试一次吗？」——
    越拦越忙。所以这句话是写给 Claude 看的指令，不是写给用户的陈述。
    """
    gateway = _gateway(port)
    try:
        body = _decide_later(gateway, port, PAYLOAD, APPROVE_DENY)
        message = body["hookSpecificOutput"]["decision"]["message"]
        assert "不要换写法重试" in message
        assert "不要绕过" in message
        assert "等价" in message
        assert "等用户的下一步指示" in message
    finally:
        gateway.stop()


def test_deny_message_is_not_merely_a_statement(port: int) -> None:
    """反向守护：别退化成"用户拒绝了这次调用"那种陈述句。

    上面那条测试锁的是"该有的都有"，这条锁的是"不该出现的别出现"——
    两件事都要有人守，否则一次"简化文案"就会把 F3 带回来。
    """
    gateway = _gateway(port)
    try:
        body = _decide_later(gateway, port, PAYLOAD, APPROVE_DENY)
        message = body["hookSpecificOutput"]["decision"]["message"]
        assert message != "同桌猫：用户在 N.E.K.O 里拒绝了这次调用"
        # 至少出现一个祈使/禁止词，说明它是在下指令而不是在陈述
        assert any(word in message for word in ("不要", "停下", "等用户"))
    finally:
        gateway.stop()


def test_every_decision_is_audited(port: int, tmp_path: Path) -> None:
    gateway = _gateway(port, audit_path=tmp_path / "audit.jsonl")
    try:
        _decide_later(gateway, port, PAYLOAD, APPROVE_ALLOW)
        rows = gateway.audit_rows()
        assert len(rows) == 1
        row = rows[0]
        assert row["decided_by"] == DECIDED_BY_USER
        assert row["decision"] == "allow"
        assert row["session_id"] == "sess-1"
        assert "rm -rf build/" in row["tool_summary"]
        assert row["model"] == "-"
        assert "用户在" in row["reason"]
        # 落了一份 JSONL，插件重启后仍可查
        written = _wait_for_audit_file(tmp_path / "audit.jsonl", 1).strip()
        assert len(written.splitlines()) == 1
    finally:
        gateway.stop()


def test_audit_text_is_exportable(port: int) -> None:
    gateway = _gateway(port)
    try:
        _decide_later(gateway, port, PAYLOAD, APPROVE_ALLOW)
        text = gateway.audit_text()
        assert text.startswith("# 同桌猫审批审计（共 1 条）")
        assert "by=user" in text
        assert "allow" in text
    finally:
        gateway.stop()


# ── 到期：绝不发决定（本规格的核心） ─────────────────────────────────────────

def test_expiry_sends_no_decision(port: int) -> None:
    """到期只标 expired，**不发任何 decision**。

    这是整个规格的底线：插件不代用户判断。拦住调用的是宿主自己的
    onFailure:"block" 策略，不是我们。
    """
    gateway = _gateway(port, timeout=0.3)
    try:
        status, body = _post_status(port, PAYLOAD)

        assert status == 503                       # 非 2xx → 宿主按失败策略处理
        assert "hookSpecificOutput" not in body    # **没有任何 decision**
        assert body["reason"] == "no_decision"
        # 文案只写「宿主已自行处理，本插件未做判断」，不写"拒绝"
        assert "宿主已自行处理" in body["message"]
        assert "本插件未做判断" in body["message"]
        assert "拒绝" not in body["message"]

        rows = gateway.audit_rows()
        assert len(rows) == 1
        assert rows[0]["decided_by"] == DECIDED_BY_EXPIRED
        assert rows[0]["decision"] is None         # 审计里也记"没发决定"
        assert gateway.stats()["expired"] == 1
        assert gateway.undecided_count() == 0
    finally:
        gateway.stop()


def test_audit_row_exists_the_moment_the_client_gets_its_answer(port: int) -> None:
    """客户端一收到回填，审计行就必须已经在内存里。

    曾经的顺序是"先投递、后记账"，于是 `_post_status()` 返回后立刻读
    ``audit_rows()`` 会偶发少一行——实测 CI seed 下约 1/4 概率红一次。
    这不是测试写法问题，是产品语义问题：用户刚点的决定却查不到，像丢了。
    所以审计行进内存必须早于投递；只有**落盘**要等投递结果
    （``host_timeout`` 是投递失败才知道的，JSONL 是追加写的）。
    """
    gateway = _gateway(port, timeout=0.3, audit_path=None)
    try:
        status, _ = _post_status(port, PAYLOAD)
        assert status == 503
        # 不做任何等待：返回的这一刻就必须查得到
        rows = gateway.audit_rows()
        assert len(rows) == 1, f"回填已送达但审计行还没落：{rows}"
        assert rows[0]["decided_by"] == DECIDED_BY_EXPIRED
    finally:
        gateway.stop()


def test_expiry_audit_never_says_deny(port: int, tmp_path: Path) -> None:
    """规格 §2 硬规则 1：到期**不记录成「已拒绝」**。

    审计是最容易被误读的地方——一旦某行写着 deny，事后就说不清
    "是用户拒的还是插件拒的"。所以整份审计文本里都不许出现拒绝字样。
    """
    audit = tmp_path / "audit.jsonl"
    gateway = _gateway(port, timeout=0.3, audit_path=audit)
    try:
        _post_status(port, PAYLOAD)
        row = gateway.audit_rows()[0]
        assert row["decision"] is None
        assert row["decided_by"] == DECIDED_BY_EXPIRED
        text = gateway.audit_text()
        assert "deny" not in text
        assert "拒绝" not in text
        assert "无决定" in text          # 明写"没有决定"，不是"决定为拒绝"
        # 落盘的 JSONL 同样不能有
        written = _wait_for_audit_file(audit, 1)
        assert "deny" not in written
        assert "拒绝" not in written
    finally:
        gateway.stop()


def test_audit_rows_keep_the_command_for_the_human_reader(port: int) -> None:
    """内存里的审计行**不打码**：那是给用户自己对账看的。

    打码只针对落盘那一份。卡片、审计列表给用户看的都该是原文——
    看不清当时放行了什么就没法对账。
    """
    gateway = _gateway(port, timeout=0.3, audit_path=None)
    try:
        _post_status(port, PAYLOAD)
        row = gateway.audit_rows()[0]
        assert "rm -rf build/" in row["tool_summary"]
    finally:
        gateway.stop()


def test_the_disk_copy_is_redacted_even_though_the_memory_copy_is_not(
        port: int, tmp_path: Path) -> None:
    """同一行审计，两个版本：内存给用户看全文，磁盘脱敏（A 批 A4 第 4 条）。

    这两件事必须分开做。只在内存版脱敏 → 用户自己的屏幕变马赛克，
    对不了账；只在磁盘版脱敏（也就是不脱敏）→ 密钥留在 JSONL 里。
    所以这里两个方向都断言。
    """
    from plugin.plugins.agent_deskmate.approval import AuditRecord, audit_row_for_disk

    secret = "ghp_abcdefghijklmnopqrstuvwxyz0123456789"
    command = f"git push https://{secret}@github.com/x"
    entry = AuditRecord(tool_summary=f"Bash: {command}", decided_by="expired",
                        request_id="r1", ts=1.0)

    # 内存版（用户看的）：原文
    assert secret in entry.as_dict()["tool_summary"]
    assert secret in entry.as_text()
    # 落盘版：打码，而且非字符串字段不被碰
    row = audit_row_for_disk(entry)
    assert secret not in row["tool_summary"]
    assert row["ts"] == 1.0
    assert row["decision"] is None
    assert row["reason"] == ""

    # 端到端：真的写进文件的那一份也必须是打码的
    audit = tmp_path / "audit.jsonl"
    gateway = _gateway(port, timeout=0.3, audit_path=audit)
    try:
        payload = dict(PAYLOAD)
        payload["tool_input"] = {"command": command}
        _post_status(port, payload)
        written = _wait_for_audit_file(audit, 1)
        assert secret not in written, "密钥进了审计文件"
        assert "***" in written
        # 而内存里那条仍是原文
        assert secret in gateway.audit_rows()[0]["tool_summary"]
    finally:
        gateway.stop()


# ── 审计记来源 Agent（2026-11-29 F 批） ─────────────────────────────────
#
# 为什么值得几条测试：接 Codex 的 hooks 之后，同一个 `/hook/permission`
# 会收到别家 Agent 的请求。审计是唯一能回答"刚才放行了什么"的地方，
# 而它原来**不记来源**——CC 与 Codex 的记录混在一张表里，事后分不清
# 哪条是谁的。用户原话对应的场景：「刚才那个过期了之后的结果报一下」——
# 那一问我能答上来是因为只有一家；两家同时在跑就答不上了。

def test_the_audit_row_carries_the_agent() -> None:
    """Codex 的请求 → 审计行带 `agent="codex"`。

    ``session_id`` 只在**一家** Agent 内部唯一，两家的 uuid 空间毫无关系，
    所以光有 session_id 不够——必须另有来源这一维。
    """
    request = build_request({
        "tool_name": "Bash",
        "tool_input": {"command": "rm -rf build/"},
        "session_id": "01a2123f-a3db-7f52-b912-0be4b5b916d0",
        "cwd": r"D:\demo\proj",
        AGENT_FIELD: "codex",
    })
    entry = AuditRecord(decided_by="user", decision="allow",
                        session_id=request.session_id, agent=request.agent,
                        request_id=request.request_id, ts=1.0)
    assert entry.as_dict()["agent"] == "codex"
    assert "agent=codex" in entry.as_text()


def test_an_old_style_row_defaults_to_claude_code() -> None:
    """没传 agent 的老行 → `claude-code`，不是空串。

    空串会被 ``as_dict`` 显示成 "-"，而"没有来源"和"来源是 CC"
    是两件不同的事——后者是老路径的既有事实。
    """
    entry = AuditRecord(decided_by="expired", request_id="r1", ts=1.0)
    assert entry.agent == "claude-code"
    assert entry.as_dict()["agent"] == "claude-code"
    assert "agent=claude-code" in entry.as_text()


def test_a_nonsense_agent_never_reaches_the_audit() -> None:
    """形状不对的来源在 ``build_request`` 就被换掉，审计里不会出现怪值。

    审计是给人对账看的，一个 `agent=7` 或 `agent=codex; rm -rf /`
    会让人以为那是第四个 Agent。
    """
    for bad in ("", "Claude Code", "a" * 40, "codex; rm -rf /", 7, None):
        request = build_request({"tool_name": "Bash", AGENT_FIELD: bad})
        assert request.agent == "claude-code", f"{bad!r} 漏过去了"
    # 而认得出的形状原样保留
    assert build_request({"tool_name": "Bash",
                          AGENT_FIELD: "codex"}).agent == "codex"


def test_the_agent_survives_the_disk_redaction() -> None:
    """落盘版只脱敏字符串字段的值，不删字段——`agent` 得活到磁盘上。

    脱敏是防密钥，不是防元数据；把来源一起抹了，审计就白记了。
    """
    entry = AuditRecord(decided_by="user", decision="allow", agent="codex",
                        request_id="r1", ts=1.0)
    row = audit_row_for_disk(entry)
    assert row["agent"] == "codex"


# ── 显式授权（规格 §2 硬规则 2） ───────────────────────────────────────────


# ── A 批 A2：高风险不显示「建议允许」 ──────────────────────────────────────

@pytest.mark.parametrize("risk,action_class,expected", [
    # critical / 不可恢复：模型硬说 allow 也压成"无法判断"
    ("critical", "irreversible", CONCLUSION_UNSURE),
    ("critical", "recoverable", CONCLUSION_UNSURE),
    ("notice", "irreversible", CONCLUSION_UNSURE),
    # 其余照原样翻译
    ("notice", "recoverable", CONCLUSION_ALLOW),
    ("warn", "recoverable", CONCLUSION_ALLOW),
    # deny / unsure 不受影响——阀门是单向的
    ("critical", "irreversible", CONCLUSION_DENY),
])
def test_safe_conclusion_only_caps_allow(risk: str, action_class: str,
                                         expected: str) -> None:
    """``safe_conclusion`` 是单向阀门：**只压 allow**。

    压全部的话，模型说"建议拒绝"也会消失，而那也是用户该看到的信息。
    """
    suggestion = {CONCLUSION_ALLOW: "allow", CONCLUSION_DENY: "deny",
                  CONCLUSION_UNSURE: "unsure"}[expected]
    conclusion, conflict = safe_conclusion(suggestion, risk=risk,
                                           action_class=action_class)
    assert conclusion == expected
    if expected == CONCLUSION_UNSURE and suggestion == "allow":
        assert conflict, "压掉了一次 allow，却没说为什么"
    else:
        assert conflict == ""


def test_safe_conclusion_caps_allow_for_discard_rule() -> None:
    conclusion, conflict = safe_conclusion(
        "allow", risk="warn", action_class="recoverable", rule="discard")
    assert conclusion == CONCLUSION_UNSURE
    assert conflict


def test_safe_conclusion_never_invents_a_value() -> None:
    """认不出的模型取值 → 最保守的第三态，绝不外溢原始 token。"""
    conclusion, _ = safe_conclusion("banana", risk="notice",
                                    action_class="recoverable")
    assert conclusion == CONCLUSION_UNSURE


def test_expired_entry_is_kept_not_deleted(port: int) -> None:
    """过期不删，保留一段时间供 pending_list 事后查。"""
    gateway = _gateway(port, timeout=0.3, retention_seconds=3600)
    try:
        _post_status(port, PAYLOAD)
        rows = gateway.snapshot()
        assert len(rows) == 1
        row = rows[0]
        assert row["state"] == "settled"
        assert row["decided_by"] == DECIDED_BY_EXPIRED
        assert row["decision"] is None
        assert row["session_id"] == "sess-1"
        assert "rm -rf build/" in row["tool_summary"]
        assert row["created_time"]                  # ISO 时间，人能读
        # B2 之后按目标分档：`build/` 是可重建目录 → notice，不再是 critical
        assert row["risk"] == "notice"
        assert row["rule"] == "delete"
    finally:
        gateway.stop()


def test_expired_entry_is_pruned_after_retention(port: int) -> None:
    """保留期一到就清掉——内存不能无限涨。

    保留期必须大于到期时间，否则记录一了结就已经算过期，
    这个用例验的就不是"保留"而是"立即删"。
    """
    gateway = _gateway(port, timeout=0.3, retention_seconds=1.0)
    try:
        _post_status(port, PAYLOAD)
        assert len(gateway.snapshot()) == 1      # 保留期内还在
        time.sleep(1.6)                         # WSL/CI 定时器留出余量
        assert gateway.snapshot() == []          # 过了保留期才清
    finally:
        gateway.stop()


def test_expired_card_button_is_refused(port: int) -> None:
    """点过期的卡片按钮 → 明确告知已过期，不回填。"""
    gateway = _gateway(port, timeout=0.3)
    try:
        _post_status(port, PAYLOAD)
        rows = gateway.snapshot()
        request_id = rows[0]["request_id"]
        assert gateway.resolve(request_id, APPROVE_ALLOW) == "expired"
        assert gateway.stats()["allow"] == 0        # 没有回填
    finally:
        gateway.stop()


def test_delete_never_auto_decides_even_with_l2_open(port: int) -> None:
    """规格 §2 硬规则 3：删除类永远不走 L2。

    就算用户把 L2 全开、签了字、阈值调到最高，删除类命中后仍然只标 expired
    ——而且到期是"没决定"，不是"自动拒绝"。
    """
    gateway = _l2_gateway(port, lambda r: {"decision": "allow", "model": "m",
                                          "reason": "低风险"},
                          auto_decide_max_severity="critical")
    try:
        status, body = _post_status(port, PAYLOAD)
        assert status == 503
        assert "hookSpecificOutput" not in body
        rows = gateway.audit_rows()
        assert rows[0]["decided_by"] == DECIDED_BY_EXPIRED
        assert rows[0]["decision"] is None
    finally:
        gateway.stop()


def test_l2_gate_open_without_backend_still_refuses(port: int) -> None:
    """门控算得过但没接判断后端（5a）→ 不自动决定，转交用户。

    这正是"插件不许因为门控通过就替用户判断"的机械保证。

    2026-11-23 更新（待处理命题 3）：这里原来还断言一条「不自动决定」的日志。
    旧控制流是 `if eligible: return self._l2_decide(...)`，`_judge is None` 时
    那个分支会打这句；修复后这类请求改成**落到 B9**（见 test_b9_auto_review 第 7 节），
    没有 reviewer 时那个分支不打日志，日志断言因此失效。
    **行为保证一条没少，反而更强**：到期仍是"没决定"而不是"自动拒绝"，
    且插件自己没拍任何板——要放行得 B9 的模型点头，而 B9 要用户单独签过字。
    """
    gateway = _l2_gateway(port, None)
    try:
        payload = dict(PAYLOAD, tool_input={"command": "ls -la"})
        status, body = _post_status(port, payload)
        assert status == 503
        assert "hookSpecificOutput" not in body
        rows = gateway.audit_rows()
        assert rows[0]["decided_by"] == DECIDED_BY_EXPIRED
        assert rows[0]["decision"] is None
        # 反向保证：全程没有任何东西被自动放行（L2 和 B9 两条路都没放）。
        assert not any("自动放行" in message
                       for _, message in gateway._logger.lines)
    finally:
        gateway.stop()


def test_l2_needs_authorization_before_it_fires(port: int) -> None:
    """配置全开 + 后端就绪，但用户没签字 → 依然不自动决定。

    这是"没有显式授权就不执行任何明确操作"的端到端版本：单测里把授权去掉，
    其余条件全部满足，看它是否仍然什么都不做。
    """
    gateway = _l2_gateway(port, lambda r: {"decision": "allow", "model": "m",
                                          "reason": "低风险"},
                          authorize=False)
    try:
        status, body = _post_status(port, _low_risk_payload())
        assert status == 503
        assert "hookSpecificOutput" not in body
        assert gateway.audit_rows()[0]["decided_by"] == DECIDED_BY_EXPIRED
        assert gateway.stats()["ai"] == 0
    finally:
        gateway.stop()


# ── L2 自动放行（5b 的接缝；5a 用假后端验通路） ────────────────────────────

def _low_risk_payload() -> dict:
    return dict(PAYLOAD, tool_input={"command": "ls -la"})


def _l2_gateway(port: int, judge, *, authorize: bool = True,
                auto_decide_max_severity: str = "notice",
                timeout: float = 0.4) -> ApprovalGateway:
    gateway = _gateway(port, timeout=timeout, ai_judgement=True, has_api_key=True,
                       auto_decide=AUTO_LOW_RISK_ONLY,
                       auto_decide_max_severity=auto_decide_max_severity, judge=judge)
    if authorize:
        gateway.grant_authorization(AUTH_SCOPES)
    return gateway


def test_l2_auto_allow_is_audited_with_model_and_reason(port: int) -> None:
    gateway = _l2_gateway(port, lambda r: {"decision": "allow",
                                           "model": "deepseek-chat",
                                           "reason": "只读命令，无副作用"})
    try:
        status, body = _post_status(port, _low_risk_payload())
        assert status == 200
        decision = body["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "allow"
        # allow 不带 message（官方 schema：message/interrupt 是 deny 专属字段）
        assert "message" not in decision

        row = gateway.audit_rows()[0]
        assert row["decided_by"] == DECIDED_BY_AI
        assert row["decision"] == "allow"
        assert row["model"] == "deepseek-chat"
        assert row["reason"] == "只读命令，无副作用"
        # 授权溯源必须能在审计里查到：谁授权的、授权到什么范围、哪个版本
        assert "ai_judgement" in row["authorization"]
        assert "auto_decide" in row["authorization"]
        assert "v2" in row["authorization"]
        assert gateway.stats()["ai"] == 1
    finally:
        gateway.stop()


def test_l2_decides_at_event_time_not_at_expiry(port: int) -> None:
    """规格 §2 硬规则 4：事件发生那一刻就判，不让用户白等 570 秒。

    用 8 秒的到期窗口：如果实现是"等到期才判"，这个用例会等满 8 秒才回填，
    耗时直接暴露它。判定条件用耗时而不是等待循环，flaky 更低。
    """
    gateway = _l2_gateway(port, lambda r: {"decision": "allow", "model": "m",
                                          "reason": "低风险"}, timeout=8.0)
    try:
        started = time.monotonic()
        status, _ = _post_status(port, _low_risk_payload(), timeout=30.0)
        elapsed = time.monotonic() - started
        assert status == 200
        assert elapsed < 3.0, f"自动放行花了 {elapsed:.1f}s，像是等到期才判的"
    finally:
        gateway.stop()


def test_l2_never_auto_denies(port: int) -> None:
    """规格 §2 硬规则 3：L2 只可能 auto-allow，**永不 auto-deny**。

    后端说 deny 也只是个建议：插件不代用户拒绝，把卡片摆出来让人亲手点。
    """
    gateway = _l2_gateway(port, lambda r: {"decision": "deny", "model": "m",
                                          "reason": "看起来在动不该动的东西"},
                          timeout=30.0)
    try:
        result: dict = {}
        thread = threading.Thread(
            target=lambda: result.update(response=_post(port, _low_risk_payload())),
            daemon=True)
        thread.start()
        # 没有自动回填：请求应该还挂着等用户
        _wait_for_pending(gateway)
        assert gateway.undecided_count() == 1
        assert not result, "后端说 deny，插件却自己回填了"
        pending = _only_pending(gateway)
        gateway.resolve(pending.request.request_id, APPROVE_DENY)
        thread.join(timeout=10)

        decision = result["response"][1]["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "deny"
        row = gateway.audit_rows()[0]
        # 是用户点的 deny，不是 AI 代决的 deny
        assert row["decided_by"] == DECIDED_BY_USER
        assert gateway.stats()["ai"] == 0
    finally:
        gateway.stop()


def test_l2_auto_allow_does_not_pop_a_card(port: int) -> None:
    """自动放行不弹卡片——要人点就失去意义。

    但它必须留下一条可通知的记录（``take_auto_allowed``），否则用户根本看不见
    放过什么。看不见的放行等于后门。
    """
    gateway = _l2_gateway(port, lambda r: {"decision": "allow", "model": "m",
                                          "reason": "低风险"})
    try:
        status, _ = _post_status(port, _low_risk_payload())
        assert status == 200
        assert gateway.take_new() == []                 # 不建卡
        assert gateway.undecided_count() == 0
        auto = gateway.take_auto_allowed()
        assert len(auto) == 1
        assert auto[0].judge_model == "m"
        assert gateway.take_auto_allowed() == []        # 只通知一次
    finally:
        gateway.stop()


@pytest.mark.parametrize("bad", [None, {}, {"decision": "也许吧"}, "不是dict"])
def test_l2_invalid_verdict_falls_back_to_expired(port: int, bad: object) -> None:
    """判断后端给出无效决定 → 不自动决定，请求留给用户，走到期。"""
    gateway = _l2_gateway(port, lambda r: bad)
    try:
        status, body = _post_status(port, _low_risk_payload())
        assert status == 503
        assert "hookSpecificOutput" not in body
        row = gateway.audit_rows()[0]
        assert row["decided_by"] == DECIDED_BY_EXPIRED
        assert row["decision"] is None
    finally:
        gateway.stop()


def test_l2_backend_explosion_falls_back_to_expired(port: int) -> None:
    """后端抛异常不能炸掉审批——不自动决定，转交用户。"""

    def exploding(_: PendingApproval) -> dict:
        raise RuntimeError("模型服务挂了")

    gateway = _l2_gateway(port, exploding)
    try:
        status, body = _post_status(port, _low_risk_payload())
        assert status == 503
        assert "hookSpecificOutput" not in body
        assert gateway.audit_rows()[0]["decided_by"] == DECIDED_BY_EXPIRED
    finally:
        gateway.stop()


def test_user_click_beats_l2(port: int) -> None:
    """用户点了就以用户为准——L2 判完之前用户就点了，不许覆盖用户的决定。

    判断后端刻意放慢（等用户先点）：不这么做，"用户点"和"AI 判"谁先谁后
    是竞态，测出来的东西不稳定。要验的正是"用户已经决定了，AI 不许翻案"。
    """
    clicked = threading.Event()

    def slow_judge(_: PendingApproval) -> dict:
        clicked.wait(timeout=5.0)
        return {"decision": "allow", "model": "m", "reason": "低风险"}

    gateway = _gateway(port, timeout=30.0, ai_judgement=True, has_api_key=True,
                       auto_decide=AUTO_LOW_RISK_ONLY,
                       auto_decide_max_severity="notice", judge=slow_judge)
    gateway.grant_authorization(AUTH_SCOPES)
    try:
        result: dict = {}
        thread = threading.Thread(
            target=lambda: result.update(response=_post(port, _low_risk_payload())),
            daemon=True)
        thread.start()
        pending = _only_pending(gateway)
        gateway.resolve(pending.request.request_id, APPROVE_DENY)
        clicked.set()
        thread.join(timeout=10)

        behavior = result["response"][1]["hookSpecificOutput"]["decision"]["behavior"]
        assert behavior == "deny"
        assert gateway.audit_rows()[0]["decided_by"] == DECIDED_BY_USER
        assert gateway.stats()["ai"] == 0
    finally:
        gateway.stop()


# ── 连接已断开 ──────────────────────────────────────────────────────────────

def test_host_timeout_is_recorded_without_a_decision(port: int) -> None:
    """连接被宿主断开 → 记 host_timeout，**不发任何 decision**。

    直接驱动 respond 抛连接类异常，不走真实 socket：TCP 写入有缓冲，
    "关掉客户端再写"是否抛异常取决于时序，那种用例是 flaky 的。
    这里要验的是"投递失败时状态怎么变"，用可控注入更准。
    """
    gateway = _gateway(port, timeout=30.0)
    delivered: list[dict | None] = []

    def respond(result: dict | None) -> None:
        delivered.append(result)
        raise ConnectionResetError("宿主提前离开了")

    thread = threading.Thread(
        target=lambda: gateway.submit(PAYLOAD, respond=respond), daemon=True)
    thread.start()
    _wait_for_pending(gateway)
    pending = _only_pending(gateway)
    gateway.resolve(pending.request.request_id, APPROVE_ALLOW)
    thread.join(timeout=10)

    # 决定确实生成过（否则这个用例什么都没验到）
    assert len(delivered) == 1
    assert delivered[0]["hookSpecificOutput"]["decision"]["behavior"] == "allow"

    assert gateway.undecided_count() == 0
    assert gateway.stats()["host_timeout"] == 1
    assert gateway.stats()["allow"] == 0        # 没送到，不算"已允许"
    row = gateway.audit_rows()[0]
    assert row["decided_by"] == DECIDED_BY_HOST_TIMEOUT
    assert row["decision"] == "allow"           # 用户选过允许，但没送达
    assert "未送达" in row["reason"]


def test_real_disconnect_does_not_kill_the_server(port: int) -> None:
    """真实断线只验一件事：服务还活着，下一个请求照样能通。

    Windows 上抛的是 ConnectionAbortedError(10053)，不是 BrokenPipeError 的
    子类——只捕后两者会让这个异常冒出去把服务线程炸掉。
    """
    gateway = _gateway(port, timeout=30.0)
    try:
        sock = socket.create_connection(("127.0.0.1", int(port)), timeout=10)
        body = json.dumps(PAYLOAD).encode("utf-8")
        sock.sendall(
            b"POST " + HOOK_PATH.encode() + b" HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
            b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
        )
        pending = _only_pending(gateway)
        sock.close()
        time.sleep(0.1)
        gateway.resolve(pending.request.request_id, APPROVE_ALLOW)
        time.sleep(0.4)

        assert gateway.running() is True
        assert gateway.undecided_count() == 0
        # 服务还活着：还能接受新连接（不必走完整审批回路，那条上面已验过）
        with socket.create_connection(("127.0.0.1", int(port)), timeout=5):
            pass
    finally:
        gateway.stop()


# ── 重复点击 ────────────────────────────────────────────────────────────────

def test_double_click_is_idempotent(port: int) -> None:
    gateway = _gateway(port)
    try:
        result: dict = {}
        thread = threading.Thread(
            target=lambda: result.update(response=_post(port, PAYLOAD)), daemon=True)
        thread.start()
        pending = _only_pending(gateway)
        request_id = pending.request.request_id

        assert gateway.resolve(request_id, APPROVE_DENY) == "resolved"
        # 第二次、第三次：用户连点 / 多窗口各点一次
        assert gateway.resolve(request_id, APPROVE_ALLOW) == "already-resolved"
        assert gateway.resolve(request_id, APPROVE_ALLOW) == "already-resolved"
        thread.join(timeout=10)

        decision = result["response"][1]["hookSpecificOutput"]["decision"]
        assert decision["behavior"] == "deny"      # 第一次的决定不被翻案
        assert gateway.stats()["allow"] == 0
        assert gateway.stats()["deny"] == 1
        # 审计只有一条——重复点击不重复记账
        assert len(gateway.audit_rows()) == 1
    finally:
        gateway.stop()


def test_concurrent_resolve_has_one_winner(port: int) -> None:
    """两个线程同时点：只能有一个赢家，另一个拿到 already-resolved。"""
    gateway = _gateway(port)
    try:
        result: dict = {}
        thread = threading.Thread(
            target=lambda: result.update(response=_post(port, PAYLOAD)), daemon=True)
        thread.start()
        pending = _only_pending(gateway)
        request_id = pending.request.request_id

        outcomes: list[str] = []
        barrier = threading.Barrier(2)

        def click(decision: str) -> None:
            barrier.wait()
            outcomes.append(gateway.resolve(request_id, decision))

        threads = [threading.Thread(target=click, args=(d,))
                   for d in (APPROVE_ALLOW, APPROVE_DENY)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        thread.join(timeout=10)

        assert sorted(outcomes) == ["already-resolved", "resolved"]
        behavior = result["response"][1]["hookSpecificOutput"]["decision"]["behavior"]
        assert behavior in ("allow", "deny")
        assert gateway.stats()["allow"] + gateway.stats()["deny"] == 1
    finally:
        gateway.stop()


def test_resolve_unknown_request_id() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    assert gateway.resolve("不存在的id", APPROVE_ALLOW) == "unknown"


def test_resolve_rejects_unknown_decision() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    assert gateway.resolve("x", "也许吧") == "unknown"


# ── 无活跃会话 ──────────────────────────────────────────────────────────────

def test_payload_without_session_still_works(port: int) -> None:
    """后台/无会话场景：session_id 为空也要能建键、能回填，不能崩。"""
    gateway = _gateway(port)
    try:
        payload = {k: v for k, v in PAYLOAD.items() if k != "session_id"}
        body = _decide_later(gateway, port, payload, APPROVE_ALLOW)
        assert body["hookSpecificOutput"]["decision"]["behavior"] == "allow"
        rows = gateway.snapshot()
        assert rows[0]["session_id"] == ""
    finally:
        gateway.stop()


# ── HTTP 边界 ───────────────────────────────────────────────────────────────

def test_session_end_route_calls_handler_without_creating_pending(port: int) -> None:
    seen = []
    gateway = _gateway(port, session_end_handler=lambda *args: seen.append(args))
    try:
        status, body = _post(port, {"session_id": "s1", "reason": "prompt_input_exit"},
                             path=SESSION_END_PATH)
        assert status == 200 and body == {"ok": True}
        assert seen == [("claude-code", "s1", "prompt_input_exit")]
        assert gateway.undecided_count() == 0
    finally:
        gateway.stop()


def test_session_end_route_accepts_real_staging_cwd(port: int) -> None:
    seen = []
    gateway = _gateway(port, session_end_handler=lambda *args: seen.append(args))
    try:
        status, body = _post(port, {
            "session_id": "s1",
            "reason": "prompt_input_exit",
            "cwd": r"D:\work\agent_deskmate_release_249",
        }, path=SESSION_END_PATH)
        assert status == 200 and body == {"ok": True}
        assert seen == [("claude-code", "s1", "prompt_input_exit")]
    finally:
        gateway.stop()


def test_stop_route_accepts_real_staging_cwd(port: int) -> None:
    seen = []
    gateway = _gateway(port, stop_handler=lambda *args: seen.append(args))
    try:
        status, body = _post(port, {
            "session_id": "s1",
            "hook_event_name": "Stop",
            "cwd": r"D:\work\agent_deskmate_release_249",
            "background_tasks": [],
            "session_crons": [],
        }, path=STOP_PATH)
        assert status == 200 and body == {"ok": True}
        assert seen == [("claude-code", "s1", "clear", 0, 0)]
    finally:
        gateway.stop()


def test_wrong_path_is_404(port: int) -> None:
    gateway = _gateway(port)
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post(port, PAYLOAD, path="/hook/nope")
        assert excinfo.value.code == 404
        assert gateway.undecided_count() == 0
    finally:
        gateway.stop()


def test_bad_json_is_400(port: int) -> None:
    gateway = _gateway(port)
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{int(port)}{HOOK_PATH}",
            data=b"{ this is not json",
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=10)
        assert excinfo.value.code == 400
        assert gateway.undecided_count() == 0
    finally:
        gateway.stop()


def test_only_binds_loopback(port: int) -> None:
    """红线：只监听 127.0.0.1，不能监听 0.0.0.0 把审批暴露给局域网。"""
    gateway = _gateway(port)
    try:
        assert gateway._server.server_address[0] == "127.0.0.1"
    finally:
        gateway.stop()


def test_port_conflict_fails_soft(port: int) -> None:
    """端口被占用：起不来但不抛异常，观测与播报照常。

    Windows 上 HTTPServer 默认开 SO_REUSEADDR，两个 socket 能绑同一个端口，
    结果第二个服务起得来却永远收不到 hook——那种静默失败更难查，
    所以 start() 里先 connect_ex 探一次。
    """
    first = _gateway(port)
    try:
        logger = ListLogger()
        second = ApprovalGateway(logger, port=port, timeout_seconds=5)
        assert second.start() is False
        assert second.running() is False
        assert any(level == "error" for level, _ in logger.lines)
        assert any("端口" in message for _, message in logger.lines)
    finally:
        first.stop()


def test_stop_settles_every_pending_as_expired(port: int) -> None:
    """关服务时还挂着的请求：不代用户决定，只标 expired，且不回填。

    直接驱动 submit（不走 HTTP）：这里要验的是"stop 怎么收尾"，
    走真实客户端还得处理连接被关时的异常，与用例无关。
    """
    gateway = _gateway(port, timeout=30.0)
    delivered: list[dict | None] = []

    def respond(result: dict | None) -> None:
        delivered.append(result)

    thread = threading.Thread(
        target=lambda: gateway.submit(PAYLOAD, respond=respond), daemon=True)
    thread.start()
    _wait_for_pending(gateway)
    gateway.stop()
    thread.join(timeout=10)

    assert delivered == [None]                  # 没有任何 decision
    assert gateway.undecided_count() == 0
    assert gateway.audit_rows()[0]["decided_by"] == DECIDED_BY_EXPIRED
    assert gateway.audit_rows()[0]["decision"] is None


# ── 卡片四块（规格 §4） ─────────────────────────────────────────────────────

def _visible(html: str) -> str:
    """剥掉标签与实体之后的纯文本。

    断言"某个词有没有泄到界面上"时必须看**可见文本**：按钮上的
    ``data-neko-action="deskmate_deny"`` 是内部 id，不是给用户看的字，
    按整个 HTML 搜会把这种合法内容误判成泄漏（第一版就这么误报过）。
    """
    import html as _html
    import re as _re

    return _html.unescape(_re.sub(r"<[^>]+>", "", html))


def _card(**overrides) -> str:
    base = dict(subject="claude-code", tool_summary="Bash: rm -f x.txt",
                session_id="800257f3", working_directory=r"D:\demo",
                command="rm -f D:/other/x.txt",
                advice_state=ADVICE_STATE_READY,
                target_missing=False)
    base.update(overrides)
    return build_card_html(**base)


def test_card_html_has_only_what_the_decision_needs() -> None:
    """主卡只放决策需要的东西。

    2026-11-24 真机验收 §5.4 之后：**事实摘要 + 允许/拒绝分别会怎样 + 三按钮**。
    会话 id、工作目录、超时说明、免责说明、执行者、上游、模型的结论
    **全不在主卡上**——它们搬到「这是什么」了。这条两头都盯：
    该在的必须在，不该在的不许在。
    """
    html = _card()
    # 1) 标题
    assert "想执行" in html
    # 2) 事实摘要行（§5.1：第一行必须是能扫读的事实，不是结论）
    assert 'class="fact"' in html
    assert "删除文件：D:/other/x.txt" in html
    # 3) 按钮语义自明，主卡不再重复“允许→执行 / 拒绝→不执行”
    assert "允许 → 执行这次操作" not in html
    assert "拒绝 → 这次调用不执行" not in html
    # 4) **不在主卡上的东西**（B7：空字段不占位，无价值不显示）
    assert "执行：" not in html, "执行者还压在卡片上（B7 搬去「这是什么」了）"
    assert "上游：" not in html, "上游还压在卡片上（B7 搬去「这是什么」了）"
    assert "@ D:\\demo" not in html, "工作目录还压在卡片上"
    assert "宿主会自行处理" not in html, "超时说明还压在卡片上"
    assert "不掐掉整个回合" not in html, "免责说明还压在卡片上"
    # 5) 三个按钮
    for action in (ACTION_APPROVE, ACTION_DENY, ACTION_EXPLAIN):
        assert f'data-neko-action="{action}"' in html


def test_the_moved_lines_land_in_the_explain_card() -> None:
    """B7 第 3 条：执行者与上游搬去「这是什么」，不是删掉。"""
    explanation = explain_request(
        tool_name="Bash", tool_summary="Bash: rm -f x",
        working_directory=r"D:\demo", rule="delete", severity="critical",
        subject="claude-code", session_id="800257f3",
        upstream=[{"name": "node.exe",
                   "path": r"C:\Program Files\DeepSeek Harness\node.exe"}])
    assert explanation["actor"].startswith("执行：claude-code")
    assert "会话 800257f3" in explanation["actor"]
    assert "上游：" in explanation["upstream"]
    assert "DeepSeek Harness" in explanation["upstream"]


def test_the_explain_card_does_not_invent_an_upstream() -> None:
    explanation = explain_request(
        tool_name="Bash", tool_summary="Bash: ls", working_directory=None,
        rule="", severity="notice", upstream=[])
    assert "upstream" not in explanation


def test_the_fact_line_comes_before_the_buttons() -> None:
    """规格 P2 的"置于最上"在这里被实测反馈推翻：结论是别人的判断，
    事实是自己的依据，依据该在前（2026-11-24 真机验收 §5.1 原话：
    "第一行必须是事实摘要，不是「建议拒绝」"）。这条钉住新顺序。"""
    html = _card()
    fact_at = html.index('class="fact"')
    for later in ('data-neko-action="deskmate_approve"',):
        assert fact_at < html.index(later), f"{later} 排在事实行前面了"


def test_the_main_card_never_shows_a_conclusion() -> None:
    """2026-11-24 真机验收 §5.4：**主卡上不许再出现模型的结论**。

    正文只留「删哪个文件 + 允许/拒绝分别会怎样」，而结论是别人的判断，
    不该排在用户自己的依据前面。信息不丢——搬进「这是什么」了，
    见 test_card_advice.py 里那一组。这条是守门人：哪天有人把结论
    加回主卡，它会红。
    """
    for state in ("disabled", "unauthorized", "no_key", "pending_backend",
                  ADVICE_STATE_READY):
        html = _card(advice_state=state)
        assert 'class="verdict"' not in html, state
        assert CONCLUSION_ALLOW not in _visible(html), state
        assert CONCLUSION_DENY not in _visible(html), state
        assert CONCLUSION_UNSURE not in _visible(html), state


def test_card_has_no_banned_words() -> None:
    """规格 P2：全文不出现 放行/倾向/不建议，也不出现内部词。"""
    for phrase in BANNED_PHRASES + BANNED_INTERNAL:
        assert phrase not in _visible(_card()), f"卡片出现了禁用词 {phrase!r}"


def test_every_card_the_user_can_see_has_no_internal_words() -> None:
    """**每一张**给用户看的卡都不许泄内部词。

    原来只查审批卡，于是授权卡上留着「命中的 L0 规则」、
    「本次确认范围：ai_judgement、auto_decide」，结果卡上留着
    「已由 L2 自动放行」——用户在签字那一刻和看到结果的那一刻，
    都不该去猜那些词是什么（C5 同类缺陷）。

    ``BANNED_PHRASES`` 里的"放行"**不在授权卡这一列**：它是主卡的
    禁用词（防"倾向别放行"被扫读成"放行"），而授权卡是签字前逐句
    读的同意书，"低风险时自动放行"正是要写明白的那件事。
    """
    from plugin.plugins.agent_deskmate.approval import (
        AUTHORIZATION_TEXT,
        build_authorize_html,
        build_result_html,
        scope_text,
    )

    # 授权卡（签字前必须看懂的文案）
    for phrase in BANNED_INTERNAL:
        assert phrase not in _visible(build_authorize_html(scopes=AUTH_SCOPES)), (
            f"授权卡出现了内部词 {phrase!r}")
        assert phrase not in AUTHORIZATION_TEXT, (
            f"授权正文里出现了内部词 {phrase!r}")
    assert scope_text(AUTH_SCOPES) == ("模型建议、低风险时自动放行、"
                                     "让模型先审一次，低风险才放行、"
                                     "发送脱敏后的最终回复给模型做附加解读或可选完成摘要")
    # 结果卡（三种结局都要查）。第四条用人话版的授权溯源——
    # 它正是 _settle_approval_card 现在传进去的那一种。
    for note in ("已允许，Claude Code 继续执行。",
                 "已拒绝，这次调用被中止。",
                 "已过期：宿主已自行处理，本插件未做判断。",
                 "已凭你的授权自动放行（模型建议、低风险时自动放行、"
                 "让模型先审一次，低风险才放行（v1 已确认），"
                 "模型 m，理由 低风险）"):
        for phrase in BANNED_INTERNAL:
            assert phrase not in _visible(build_result_html(note)), (
                f"结果卡出现了内部词 {phrase!r}")
    # 签字前必须看到的那两句仍在（在标题行里，测试原本就逐句盯着）
    assert "模型判断可能出错" in AUTHORIZATION_HEADLINE
    assert "决定由你授权并承担后果" in AUTHORIZATION_HEADLINE


def test_card_shows_the_raw_command_in_its_preview() -> None:
    """它准备执行必须让用户看见原文，且只出现一次。"""
    text = _visible(_card(command="rm -rf D:/other/dir"))
    assert "rm -rf D:/other/dir" in text
    assert text.count("rm -rf") == 1


def test_card_scope_detects_a_system_directory() -> None:
    """2026-11-24 §5.1：范围不再是独立一行，折进事实行的小括号。
    措辞从长句压成了能并排读的短语。"""
    html = _card(command=r"rm -rf C:\Windows\System32")
    assert "系统目录" in html
    assert "范围：" not in html


def test_card_scope_says_inside_the_working_directory() -> None:
    html = _card(command="rm -rf D:/demo/build")
    assert "当前目录内" in html
    assert "范围：" not in html


def test_card_unknown_command_is_not_guessed() -> None:
    """未命中的命令原样显示 + 明说未识别，不许瞎猜。

    B7：**「看不出」那句不上卡片**。认不出命令时，后果行只能是空话，
    而空话占着最显眼的位置——那一行让给「这是什么」。
    """
    html = _card(command="npm run build")
    # 原文可见，但具体动作仍明确标为未识别；不猜后果，也不给模型结论。
    assert "暂未识别出具体动作" in html
    assert "npm run build" in _visible(html)
    assert "建议允许" not in html, "模型结论不该被写进卡片"


def test_card_echo_of_a_delete_is_not_a_delete() -> None:
    """规格 §5.2：echo "rm -rf C:\\" 不算删除——误报会训练用户无脑点确认。"""
    html = _card(command='echo "rm -rf C:\\"')
    # 原文可见，但 echo 里的 rm -rf 仍不许被当成真删除。
    assert "暂未识别出具体动作" in html
    assert 'echo "rm -rf' in _visible(html)
    assert "不可恢复" not in html


def test_card_highlights_high_risk_in_red() -> None:
    """规格 §2 硬规则 3：不可恢复动作 → 标红。

    2026-11-24 真机验收 §5.3：红字原文「任何配置都不会让它自动放行」是
    **一句假承诺**——自动放行是 ``auto_decide`` 配置项，今天关着而已。
    改成陈述当前状态。风险档与门控一个字没动（那是安全件），
    改的只是"不许替用户保证一件配置能决定的事"。
    """
    html = _card(action_class=ACTION_CLASS_IRREVERSIBLE)
    assert 'class="risk"' in html
    assert "风险提示：建议先别执行" in html
    assert "任何配置都不会" not in html
    assert "永远不会" not in html


def test_card_highlights_critical_even_without_a_class() -> None:
    """极高危档独立标红：万一将来某条规则忘了声明类别，红色也不能漏。"""
    html = _card(risk="critical")
    assert 'class="risk"' in html


def test_card_low_risk_is_not_red() -> None:
    """低风险不红：把每张卡都标成高风险，红色就没有信息量了。"""
    assert 'class="risk"' not in _card(risk="notice")


# ── C5：卡片文案不许泄配置键名与内部入口名 ─────────────────────────────────

@pytest.mark.parametrize("state", ["disabled", "unauthorized", "no_key",
                                   "pending_backend"])
def test_model_state_copy_is_a_plain_statement(state: str) -> None:
    """模型状态那句陈述：只说现在是什么状态，不指挥用户去配什么。

    它现在渲染在「这是什么」卡上（主卡正文是固定四行，放不下它），
    但性质不变：不许出现配置键名、不许出现内部入口名、不许索取。
    """
    text = advice_text(state)
    assert text in ADVICE_TEXT.values()
    for leaked in ("ai_judgement", "auto_decide", "api_key", "approval_authorize",
                   "key"):
        assert leaked not in text, f"{state} 泄了内部名词 {leaked!r}"
    for soliciting in ("填写", "即可", "配置后", "请调", "去确认"):
        assert soliciting not in text, f"{state} 出现了索取式措辞 {soliciting!r}"


@pytest.mark.parametrize("state", ["disabled", "no_key", "pending_backend"])
def test_model_state_copy_never_implies_the_gate_needs_a_key(state: str) -> None:
    """零 key 时也不许暗示闸门不工作——安全兜底与模型无关（规格 §12）。"""
    assert "安全兜底与模型无关" in advice_text(state)


def test_card_actions_map_three_buttons() -> None:
    actions = build_card_actions("req-1")
    assert set(actions) == {ACTION_APPROVE, ACTION_DENY, ACTION_EXPLAIN}
    assert actions[ACTION_APPROVE]["entry"] == ENTRY_DECIDE
    assert actions[ACTION_DENY]["entry"] == ENTRY_DECIDE
    assert actions[ACTION_EXPLAIN]["entry"] == ENTRY_EXPLAIN
    assert actions[ACTION_APPROVE]["args"] == {"request_id": "req-1", "decision": "allow"}
    assert actions[ACTION_DENY]["args"] == {"request_id": "req-1", "decision": "deny"}


def test_plan_card_shows_native_options_and_escaped_plan() -> None:
    html = build_card_html(
        subject="claude-code", tool_summary="ExitPlanMode: 计划",
        session_id="s", working_directory=None, tool_name=PLAN_REVIEW_TOOL,
        plan="1. 检查 <script>alert(1)</script>\n2. 跑测试",
    )
    assert "想按计划开始执行" in html
    assert "批准并自动接受编辑" in html
    assert "批准并手动确认编辑" in html
    assert "拒绝并继续规划" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)</script>" not in html
    for action in (ACTION_PLAN_ACCEPT, ACTION_PLAN_MANUAL, ACTION_PLAN_DENY):
        assert f'data-neko-action="{action}"' in html


def test_plan_card_actions_match_native_options() -> None:
    actions = build_card_actions("r-plan", PLAN_REVIEW_TOOL)
    assert set(actions) == {
        ACTION_PLAN_ACCEPT, ACTION_PLAN_MANUAL, ACTION_PLAN_DENY, ACTION_EXPLAIN,
    }
    assert actions[ACTION_PLAN_ACCEPT]["args"]["option"] == PLAN_OPTION_ACCEPT_EDITS
    assert actions[ACTION_PLAN_MANUAL]["args"]["option"] == PLAN_OPTION_MANUAL
    assert actions[ACTION_PLAN_DENY]["args"]["option"] == PLAN_OPTION_DENY


def test_card_escapes_agent_supplied_text() -> None:
    """工具参数是 Agent 产的：拼进 HTML 前必须转义，否则是注入面。

    2026-11-30 改了探针字段：主卡不再渲染命令原文（认不出的只报数量，
    真机反馈「这里只要展示简述」），所以原来拿 ``command`` 当探针
    验不到东西了——转义仍然在做，只是没有可见产物。
    改用 ``working_directory``：它现在**会**被渲染（目录行，官方同款），
    而且是同一类 Agent 产出的字符串。
    """
    html = build_card_html(subject="claude-code",
                           tool_summary='</p><script>alert(1)</script>',
                           session_id="s",
                           working_directory='</p><script>alert(1)</script>')
    assert "<script>" not in html, "Agent 给的字符串没转义就拼进 HTML 了"
    assert "&lt;script&gt;" in html, "转义没发生——探针字段选错了"
    # 命令那边同样不许漏：原文不进主卡，但也不许以未转义的形式漏出去
    assert "<script>" not in html


def test_result_card_says_expired_not_auto_denied() -> None:
    note = "已过期：宿主已自行处理，本插件未做判断。"
    html = build_result_html(note)
    assert "已过期" in html
    assert "自动拒绝" not in html
    assert "拒绝" not in html


# ── 「这是什么」 ────────────────────────────────────────────────────────────

def test_explain_delete_leads_with_facts_not_a_verdict() -> None:
    """2026-11-24 真机验收 §5.1：第一句必须是能扫读的事实摘要。

    原文「这是一次删除文件的操作，属于高风险。」被批一刀切——用户要决策的是
    「这个文件删了要不要紧」，不是「这条被标了什么档」。
    """
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: rm -rf x",
                                  working_directory=r"D:\demo", rule="delete",
                                  severity="critical", command="rm -rf x")
    assert "删除" in explanation["verdict"]
    assert "x" in explanation["verdict"]
    # 括号里跟的是这条请求独有的判据，不是每张卡都重复的那句话
    assert "当前目录" in explanation["verdict"]
    assert "高风险。" not in explanation["verdict"]
    assert "当前请求正在等待你确认" in explanation["extra"]


def test_explain_delete_falls_back_when_the_command_is_unknown() -> None:
    """命令为空或认不出时，事实行只剩「未识别的命令」——比"属于高风险"
    信息更少，所以退回原措辞。调用方不传 command 是正常路径。"""
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: rm -rf x",
                                  working_directory=r"D:\demo", rule="delete",
                                  severity="critical")
    assert "删除文件" in explanation["verdict"]
    assert "高风险" in explanation["verdict"]


def test_the_explain_card_says_what_expiry_really_does() -> None:
    """2026-11-24 真机验收 §5.5：「由 Claude Code 自己接手」被批含糊，
    且对 ``-p`` 无头会话没有说明。三句都已实测，可以写死。"""
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: rm -f x",
                                  working_directory=r"D:\demo", rule="delete",
                                  severity="critical", command="rm -f x")
    timeout = explanation["timeout"]
    assert "原本的确认流程" in timeout
    assert "无头会话" in timeout
    assert "等于不执行" in timeout
    # 到期不等于拒绝（规格 §2 硬规则 1）
    assert "未决定" in timeout
    assert "不代你判断" in timeout
    # 拒绝只中止这次调用、不掐回合（2026-11-24 09:43:56 实测）
    assert "不会掐掉整个回合" in timeout


def test_explain_does_not_repeat_the_tool_name() -> None:
    """``tool_summary`` 已经带「Bash: 」前缀，再拼一遍就是复读。"""
    explanation = explain_request(tool_name="Bash",
                                  tool_summary="Bash: rm -rf build/",
                                  working_directory=None, rule="delete",
                                  severity="critical")
    assert explanation["what"] == "Claude Code 请求执行 Bash: rm -rf build/"
    assert "Bash：Bash" not in explanation["what"]


def test_explain_falls_back_to_the_tool_name_alone() -> None:
    """拿不到摘要时就写工具名，不写一个空的「：」。"""
    explanation = explain_request(tool_name="Bash", tool_summary="",
                                  working_directory=None, rule="",
                                  severity="notice")
    assert explanation["what"] == "Claude Code 请求执行 Bash"


def test_explain_carries_no_internal_words() -> None:
    """2026-11-22 真机反馈：解释卡上漏过 L0 / critical / L2 / onFailure。

    这些是给我们排查用的，用户看到不知道那是什么（C5 同类缺陷）。
    **正文、模型理由、依据全部扫**——任何一块泄了都算泄。
    """
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: rm -rf x",
                                  working_directory=r"D:\demo", rule="delete",
                                  severity="critical", session_id="800257f3",
                                  model_reason="只读命令，无副作用",
                                  basis="工具 Bash；工作目录 D:\\demo")
    text = " ".join(explanation.values())
    for word in ("L0", "L1", "L2", "critical", "onFailure", "notice", "warn",
                 "delete", "api_key", "ai_judgement", "auto_decide"):
        assert word not in text, f"解释卡泄了内部词 {word!r}"


def test_explain_carries_the_session_and_working_directory() -> None:
    """规格 Q2：主卡不放了，但信息不丢——都在「这是什么」里。"""
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: ls",
                                  working_directory=r"D:\demo",
                                  rule="", severity="notice",
                                  session_id="800257f3-1234")
    assert "800257f3" in explanation["location"]
    assert "D:\\demo" in explanation["location"]


def test_explain_low_risk_still_does_not_decide() -> None:
    explanation = explain_request(tool_name="Bash", tool_summary="Bash: ls",
                                  working_directory=None, rule="", severity="notice")
    assert "低风险" in explanation["verdict"]
    assert "只转发、不代判" in explanation["extra"]


def test_explain_html_escapes() -> None:
    explanation = explain_request(tool_name="Bash",
                                  tool_summary="<script>x</script>",
                                  working_directory=None, rule="", severity="notice")
    html = build_explain_html(explanation)
    assert "<script>" not in html


# ── 「这是什么」的层次（2026-11-29 真机截图 + Opus 5.5 五条） ────────────────
#
# 用户原话：「你说这样的解释有意义吗？前半段没有用，中间半段看不懂，
# 后半段更没有什么用……他看得懂吗？他敢点吗？」
# 下面是那次的三条具体缺陷，逐条钉住。

def test_reassuring_facts_are_split_out_of_why(tmp_path: Path) -> None:
    """缺陷一：「不递归」和文件大小曾排在「为什么拦你」里。

    真机那条是「当前目录之外；不递归；不可恢复；8.1 KiB」——一条抬高风险、
    一条让人安心，并列在一行里读起来自相矛盾。现在拆成两行。
    """
    target = tmp_path / "activity.xlsx"
    target.write_text("x" * 8294, encoding="utf-8")
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: rm -f {target}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=f"rm -f {target}")
    # 抬高风险的那几条留在 why
    assert "不可恢复" in explanation["why"]
    # 安心的那几条单独一行，且**不在** why 里
    assert "不递归" in explanation["also"]
    assert "不递归" not in explanation["why"]
    assert "KiB" in explanation["also"]
    assert "KiB" not in explanation["why"]
    # 在工作目录内是好事，不是拦你的理由
    assert "当前目录内" in explanation["also"]


def test_being_inside_the_working_directory_is_not_a_reason_to_stop(
        tmp_path: Path) -> None:
    """同上的单点版：工作目录内 ≠ 拦你的理由。

    这条单独拎出来，是因为它是**安全方向**的：默认未列出的限定语进
    ``why``（见 ``_is_reassuring`` 的默认方向），所以只有明确登记为
    安心的才会被挪走。以后新增判据忘记登记，最多是多一条红字，
    不会把风险信息静默降级成安慰话。
    """
    target = tmp_path / "a.txt"
    target.write_text("hello", encoding="utf-8")
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: rm -f {target}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=f"rm -f {target}")
    assert "当前目录内" not in explanation["why"]
    assert explanation["why"], "没有抬高风险的判据时 why 该是空的"


def test_the_verdict_is_not_hidden_inside_details() -> None:
    """缺陷二：「模型建议」曾折在折叠块里，等于几乎看不到。

    它可能恰恰是用户最想看的那句。现在渲染在 ask 之后、细节之前——
    仍然排在"你自己要判断什么"后面（0.6.24：结论是别人的判断，
    不该排在用户自己的依据前面），只是不再藏起来。
    """
    explanation = explain_request(
        tool_name="Bash", tool_summary="Bash: rm -rf build/",
        working_directory=r"D:\demo", rule="delete", severity="critical",
        command="rm -rf build/", model_reason="只读命令，无副作用",
        conclusion=CONCLUSION_DENY, advice_state=ADVICE_STATE_READY)
    assert explanation["conclusion"], "这条用例没产出模型建议，测试没意义"
    html = build_explain_html(explanation)
    head, _, details = html.partition("<details>")
    assert explanation["conclusion"] in head, "结论被折进 details 了"
    assert explanation["conclusion"] not in details
    # 顺序：用户自己的判断依据（ask）在前，别人的判断（conclusion）在后
    assert head.index(explanation["ask"]) < head.index(explanation["conclusion"])


def test_no_advice_means_no_verdict_line() -> None:
    """没拿到模型建议时，「模型建议」整行不出现。

    建议层降级（没 key / 没签字 / 调用失败 / 状态未知）时说"建议允许"
    是替用户省掉最不该省的那一步。这条守着新位置没把闸门绕过去。
    """
    for state in (ADVICE_STATE_FALLBACK, "unauthorized", "no_key",
                  "pending_backend", ""):
        explanation = explain_request(
            tool_name="Bash", tool_summary="Bash: rm -rf build/",
            working_directory=r"D:\demo", rule="delete", severity="critical",
            command="rm -rf build/", conclusion=CONCLUSION_ALLOW,
            advice_state=state)
        assert "conclusion" not in explanation, f"{state} 下仍然给出了结论"


def test_the_bottom_line_does_not_repeat_no_recycle_bin(tmp_path: Path) -> None:
    """缺陷三：「没有回收站」在同一张卡上说了两遍。

    第一行说"删了找不回来，没有回收站"，第二行又说"而且不进回收站"——
    让用户把同一件事读两次。现在第一行只说"找不回来"。
    """
    # 目标必须真的存在，否则第一行说的是另一件事（"目标不存在"优先）
    target = tmp_path / "x.txt"
    target.write_text("x", encoding="utf-8")
    outside = tmp_path.parent / "elsewhere" / "x.txt"
    outside.parent.mkdir(parents=True, exist_ok=True)
    outside.write_text("x", encoding="utf-8")
    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: rm -f {outside}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=f"rm -f {outside}")
    assert "回收站" not in explanation["bottom_line"]
    assert "回收站" in explanation["does"]
    # 不可恢复那条优先于"不在项目里"（_bottom_line 的顺序即优先级），
    # 但两种情况下第一行都不该出现"没有回收站"——does 那一行已经说了。
    assert explanation["bottom_line"] in (
        "删了就找不回来。", "它不在你的项目里。")
    assert "当前目录之外" in explanation["why"]


def test_a_long_path_is_not_reported_as_missing(tmp_path: Path) -> None:
    """2026-11-29 发现的**假安慰**：路径超过 80 字时 stat 的是截断版。

    ``CommandFacts.targets`` 给人看，被截到 ``COMMAND_DISPLAY_MAX`` 字；
    ``file_facts`` 原来拿它去 stat，Windows 上一条 79 字以上的路径
    遍地都是，于是必然返回「目标不存在」→ 第一行变成
    「这个目标现在不存在，真跑起来也删不掉东西」——**文件明明在**。

    这不是排版问题：在一张高危审批卡上告诉用户"删不掉东西"，
    是往"敢点允许"的方向推。所以 stat 改用 ``raw_targets``。
    """
    deep = tmp_path
    for level in ("a-fairly-deep-directory-name", "another-fairly-deep-one",
                  "and-a-third-one-for-good-measure"):
        deep = deep / level
    deep.mkdir(parents=True, exist_ok=True)
    target = deep / "activity-signup-optimized.xlsx"
    target.write_text("x" * 8294, encoding="utf-8")
    assert len(str(target)) > 80, "这条用例要的是一条超过展示上限的路径"

    explanation = explain_request(
        tool_name="Bash", tool_summary=f"Bash: rm -f {target}",
        working_directory=str(tmp_path), rule="delete", severity="critical",
        command=f"rm -f {target}")
    assert "目标不存在" not in explanation["also"]
    assert "目标不存在" not in explanation["why"]
    assert explanation["bottom_line"] != "这个目标现在不存在，真跑起来也删不掉东西。"
    # 大小照样报得出来（走 also 那一行）
    assert "KiB" in explanation["also"]


def test_every_class_the_explain_card_uses_has_a_style() -> None:
    """不变式：卡片用了 class 就必须有样式。

    2026-11-29 发现 ``.lead`` / ``.why`` / ``.ask`` 用了很久却一条样式都
    没有——整张卡是同号灰字同一个 13px，用户跳读时抓不到主次。
    "看不懂"里有一部分是这个，不是文字写得不好。所以这条盯住：
    以后再加 class 忘了写 CSS，测试当场红。
    """
    explanation = explain_request(
        tool_name="Bash", tool_summary="Bash: rm -rf build/",
        working_directory=r"D:\demo", rule="delete", severity="critical",
        command="rm -rf build/", model_reason="只读命令，无副作用")
    html = build_explain_html(explanation)
    used = set(re.findall(r'class="([^"]+)"', html))
    assert used, "一条 class 都没用到，正则或卡片坏了"
    missing = [name for name in sorted(used) if f".{name} " not in CARD_CSS
               and f".{name}{{" not in CARD_CSS]
    assert not missing, f"这些 class 没有样式：{missing}"


# ── 显式授权（规格 §2 硬规则 2） ───────────────────────────────────────────

def test_authorization_starts_absent() -> None:
    """默认没签字：L1/L2 都不可用，哪怕配置全开。"""
    gateway = ApprovalGateway(ListLogger(), port=_free_port(), ai_judgement=True,
                              auto_decide=AUTO_LOW_RISK_ONLY, has_api_key=True)
    assert gateway.authorized_scopes() == ()
    snapshot = gateway.authorization_snapshot()
    assert snapshot["granted"] is False
    assert snapshot["scopes"] == []
    # 文案里必须有"可能出错"和"用户担责"两句——那是用户签字前该看到的话
    assert "模型" in snapshot["text"]
    assert AUTHORIZATION_HEADLINE in snapshot["headline"]
    assert gateway.advice_state() == "unauthorized"


def test_grant_writes_an_audit_row_with_scope_and_version(tmp_path: Path) -> None:
    """确认记录写进审计：时间、范围、授权版本（规格 §2 硬规则 2）。"""
    gateway = ApprovalGateway(ListLogger(), port=_free_port(),
                              authorization_path=tmp_path / "authorization.json")
    record = gateway.grant_authorization([AUTH_SCOPE_AUTO, AUTH_SCOPE_ADVICE,
                                          AUTH_SCOPE_REVIEW, "不是合法范围"])
    expected = {AUTH_SCOPE_ADVICE, AUTH_SCOPE_AUTO, AUTH_SCOPE_REVIEW}
    assert set(record.scopes) == expected              # 非法范围被丢掉，不猜
    assert set(gateway.authorized_scopes()) == expected

    rows = gateway.audit_rows()
    assert len(rows) == 1
    row = rows[0]
    assert row["kind"] == "authorization"
    assert row["decided_by"] == DECIDED_BY_AUTHORIZATION
    assert row["decision"] is None                    # 授权不是一次审批决定
    assert "ai_judgement" in row["authorization"]
    assert "auto_decide" in row["authorization"]
    assert "auto_review" in row["authorization"]
    assert "v2" in row["authorization"]
    assert "承担后果" in row["reason"]
    assert row["time"]                                # ISO 时间


def test_authorization_survives_a_restart(tmp_path: Path) -> None:
    """重启不吞掉用户已经做过的确认——但要靠配置开关才真正生效。"""
    path = tmp_path / "authorization.json"
    first = ApprovalGateway(ListLogger(), port=_free_port(),
                            authorization_path=path)
    first.grant_authorization(AUTH_SCOPES)

    second = ApprovalGateway(ListLogger(), port=_free_port(),
                             authorization_path=path)
    assert second.authorized_scopes() == AUTH_SCOPES

    # 授权在手，但配置关着 → 依然不动作（恢复授权 ≠ 自动开启）
    closed = ApprovalGateway(ListLogger(), port=_free_port(),
                             authorization_path=path,
                             ai_judgement=False, auto_decide=AUTO_OFF)
    assert closed.advice_state() == "disabled"
    assert closed.policy_snapshot()["auto_decide"] == AUTO_OFF


def test_authorization_write_failure_keeps_previous_file(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """授权文件必须原子替换；写失败不能把上次确认截成半截 JSON。"""
    path = tmp_path / "authorization.json"
    gateway = ApprovalGateway(ListLogger(), port=_free_port(),
                              authorization_path=path)
    gateway.grant_authorization([AUTH_SCOPE_ADVICE])
    original = path.read_bytes()

    def fail_fsync(_fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", fail_fsync)
    gateway.grant_authorization([AUTH_SCOPE_AUTO])

    assert path.read_bytes() == original
    assert list(tmp_path.glob("*.tmp")) == []


def test_authorization_file_is_not_a_remote_switch(tmp_path: Path) -> None:
    """读不懂/被篡改的授权文件当没有处理，不猜、不半效。"""
    path = tmp_path / "authorization.json"
    path.write_text("{ 不是 json", encoding="utf-8")
    assert load_authorization(path) is None
    path.write_text('{"scopes": ["nonsense"], "version": 1}', encoding="utf-8")
    record = load_authorization(path)
    # 能解析（scopes 是合法字段），但范围不在白名单里 → 等于没授权
    assert record is not None
    assert not set(record.scopes) & set(AUTH_SCOPES)
    assert load_authorization(None) is None
    assert load_authorization(tmp_path / "missing.json") is None


def test_grant_rejects_an_empty_scope_list() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    with pytest.raises(ValueError):
        gateway.grant_authorization([])
    with pytest.raises(ValueError):
        gateway.grant_authorization(["完全不相干的东西"])
    assert gateway.authorized_scopes() == ()


def test_authorize_card_carries_the_consent_text() -> None:
    """授权卡片的文案是验收项：必须含"可能出错"与"用户担责"。

    范围那一行原来直接印配置键名（``ai_judgement、auto_decide``），
    用户在签字这一刻不该去猜它们是什么。现在必须是人话，
    而且**两种 scope 都要点到自己**（不然就是含糊其辞的同意书）。
    """
    html = build_authorize_html(scopes=AUTH_SCOPES)
    assert AUTHORIZATION_HEADLINE in html
    assert "决定由你授权并承担后果" in html
    assert "模型建议" in html and "自动放行" in html
    assert "ai_judgement" not in html
    assert "auto_decide" not in html
    assert f'data-neko-action="{ACTION_AUTH_CONFIRM}"' in html
    assert f'data-neko-action="{ACTION_AUTH_CANCEL}"' in html
    # 两个按钮都指向授权入口，用 args 区分签不签字
    actions = build_authorize_actions(AUTH_SCOPES)
    assert set(actions) == {ACTION_AUTH_CONFIRM, ACTION_AUTH_CANCEL}
    assert actions[ACTION_AUTH_CONFIRM]["entry"] == ENTRY_AUTHORIZE
    assert actions[ACTION_AUTH_CONFIRM]["args"]["confirm"] is True
    assert actions[ACTION_AUTH_CANCEL]["args"]["confirm"] is False


def test_audit_and_card_use_different_wordings_for_the_same_authorization() -> None:
    """同一份授权，两种写法：审计要精确，卡片要能读。

    合并成一种的两种死法都见过：全用审计版 → 用户屏幕上出现配置键名；
    全用卡片版 → 事后对账说不清当时授的到底是哪个范围。
    """
    record = AuthorizationRecord(scopes=AUTH_SCOPES, confirmed_by="user")
    assert "ai_judgement" in record.as_audit_text()
    assert "ai_judgement" not in record.as_card_text()
    assert "模型建议" in record.as_card_text()
    # 版本号两处都要有——它是授权记录的代次，缺了就没法对账
    assert f"v{record.version}" in record.as_audit_text()
    assert f"v{record.version}" in record.as_card_text()


# ── 纪律：没有显式授权就不动作（规格 §2 硬规则 2） ─────────────────────────

def test_policy_is_read_only_at_runtime() -> None:
    """门控开关与授权只能来自用户配置 + 用户签字；运行期没有任何方法能改它们。"""
    gateway = ApprovalGateway(
        ListLogger(), port=_free_port(), ai_judgement=False, auto_decide=AUTO_OFF,
        auto_decide_max_severity="notice", has_api_key=False)
    before = gateway.policy_snapshot()

    # 把能点的操作全点一遍，再看快照有没有被动过
    gateway.resolve("x", APPROVE_ALLOW)
    gateway.undecided_count()
    gateway.snapshot()
    gateway.audit_rows()
    gateway.stats()
    gateway.advice_state()
    gateway.take_new()
    gateway.take_auto_allowed()

    assert gateway.policy_snapshot() == before
    assert before["ai_judgement"] is False
    assert before["auto_decide"] == AUTO_OFF
    assert before["authorized_scopes"] == []


def test_no_method_enables_the_policy() -> None:
    """反向守护：ApprovalGateway 上不存在能自我授权/自我开门的公开方法。

    ``grant_authorization`` 是唯一能写授权的方法，而它只能由用户在授权卡上点
    按钮触发——没有定时任务、hook、配置变更会调用它（``__init__.py`` 的
    ``on_config_change`` 刻意不碰它，另有测试盯着）。
    """
    forbidden = {"enable_ai", "enable_auto", "set_auto_decide", "set_ai_judgement",
                 "turn_on", "authorize", "auto_authorize", "self_authorize"}
    public = {name for name in dir(ApprovalGateway) if not name.startswith("_")}
    assert not (forbidden & public), f"出现了能自我授权的方法：{forbidden & public}"
    # grant_authorization 必须存在（否则用户无法授权），但名字不许在禁用表里
    assert "grant_authorization" in public


def test_config_change_does_not_touch_the_authorization() -> None:
    """on_config_change 不许恢复/修改授权——否则配置变更就能自我授权。

    这条守着"插件没有运行期自行打开授权的路径"。被测代码在 __init__.py，
    这里用源码断言而不是实例调用：要的是"这个方法里没有授权相关调用"。
    """
    import inspect

    from plugin.plugins import agent_deskmate

    source = inspect.getsource(agent_deskmate.AgentDeskmatePlugin.on_config_change)
    for token in ("grant_authorization", "_authorization", "authorization_path"):
        assert token not in source, f"on_config_change 里出现了 {token}"


# ── 响应体形状 ──────────────────────────────────────────────────────────────

def test_hook_response_shape() -> None:
    assert hook_response(APPROVE_ALLOW) == {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": {"behavior": "allow"},
        }
    }


@pytest.mark.parametrize("option,mode", [
    (PLAN_OPTION_ACCEPT_EDITS, "acceptEdits"),
    (PLAN_OPTION_MANUAL, "default"),
    ("", "acceptEdits"),
])
def test_plan_allow_returns_original_input_and_selected_mode(option, mode) -> None:
    plan = "1. 修复审批卡\n2. 跑测试"
    request = ApprovalRequest(session_id="s", request_id="r-plan",
                              tool_name=PLAN_REVIEW_TOOL, plan=plan)
    record = PendingApproval(request)
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    gateway._records[("s", "r-plan")] = record

    assert gateway.resolve("r-plan", APPROVE_ALLOW, option=option) == "resolved"
    decision = gateway._response_for(record)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "allow"
    assert decision["updatedInput"] == {"plan": plan}
    assert decision["updatedPermissions"] == [
        {"type": "setMode", "destination": "session", "mode": mode},
    ]


def test_plan_deny_keeps_claude_in_plan_mode() -> None:
    request = ApprovalRequest(session_id="s", request_id="r-plan",
                              tool_name=PLAN_REVIEW_TOOL, plan="计划")
    record = PendingApproval(request)
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    gateway._records[("s", "r-plan")] = record

    assert gateway.resolve("r-plan", APPROVE_DENY,
                           option=PLAN_OPTION_DENY) == "resolved"
    decision = gateway._response_for(record)["hookSpecificOutput"]["decision"]
    assert decision["behavior"] == "deny"
    assert decision["updatedPermissions"] == []
    assert decision["interrupt"] is False


def test_plan_unknown_option_does_not_resolve() -> None:
    request = ApprovalRequest(session_id="s", request_id="r-plan",
                              tool_name=PLAN_REVIEW_TOOL, plan="计划")
    record = PendingApproval(request)
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    gateway._records[("s", "r-plan")] = record

    assert gateway.resolve("r-plan", APPROVE_ALLOW, option="bypass") == "unknown"
    assert record.decided_by is None


def test_plan_review_never_auto_allows() -> None:
    request = ApprovalRequest(session_id="s", request_id="r-plan",
                              tool_name=PLAN_REVIEW_TOOL, plan="计划")
    record = PendingApproval(request)
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    assert gateway._maybe_auto_allow(record) is False
    assert gateway._maybe_allow_by_rule(record) is False


def test_allow_carries_no_rewrite_fields() -> None:
    """规格 P5.2：allow 时不带 updatedInput / updatedPermissions。

    我们没有要改写的参数，那就什么都别带。空对象在某些版本可能被理解成
    "把参数清空"——少给一个字段比多给一个可能被误解的字段安全。
    """
    decision = hook_response(APPROVE_ALLOW)["hookSpecificOutput"]["decision"]
    assert "updatedInput" not in decision
    assert "updatedPermissions" not in decision
    assert "message" not in decision


def test_deny_still_carries_the_full_shape() -> None:
    """deny 仍按官方示例带齐三个字段 + message + interrupt。"""
    decision = hook_response(APPROVE_DENY,
                             message="同桌猫：用户拒绝了")["hookSpecificOutput"]["decision"]
    assert decision["updatedInput"] == {}
    assert decision["updatedPermissions"] == []
    assert decision["interrupt"] is False
    assert "拒绝" in decision["message"]


def test_no_decision_response_has_no_decision() -> None:
    body = no_decision_response(reason="no_decision", timeout_seconds=570)
    assert body["ok"] is False
    assert "hookSpecificOutput" not in body
    assert "宿主已自行处理" in body["message"]
    assert "本插件未做判断" in body["message"]
    assert "拒绝" not in body["message"]


def test_no_decision_response_says_it_is_not_a_fault() -> None:
    """F4：只写"宿主已自行处理"时，CC 把到期理解成"hook 服务挂了"，
    反过来让用户去查端口——白担心一场。所以必须补一句"这是在等你，不是坏了"。
    """
    message = no_decision_response(reason="no_decision",
                                   timeout_seconds=570)["message"]
    assert "不是故障" in message
    assert "没有代替你作答" in message
    # 顺带守住规则 1 的不变式：到期文案里不许出现"拒绝"字样，
    # 一个都不行——出现了就等于把"没决定"写成了"决定拒绝"。
    assert "拒绝" not in message


def test_no_decision_response_has_no_internal_jargon() -> None:
    """给 CC 看的话里不出现内部词：端口号、地址、onFailure、503。

    那些是给我们排查用的。写进给 CC 看的话里，它只会顺着往下猜
    （"是不是端口被占了"），把用户带偏。
    """
    message = no_decision_response(reason="no_decision",
                                   timeout_seconds=570)["message"]
    for jargon in ("端口", "onFailure", "127.0.0.1", "503", "hook 服务"):
        assert jargon not in message, f"到期文案泄了内部词 {jargon!r}"


def test_stats_shape() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    assert gateway.stats() == {"pending": 0, "allow": 0, "deny": 0, "ai": 0,
                               "expired": 0, "host_timeout": 0, "terminal": 0,
                               "authorizations": 0, "running": 0}


def test_policy_snapshot_reflects_config() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port(), ai_judgement=True,
                              auto_decide=AUTO_LOW_RISK_ONLY, has_api_key=True,
                              auto_decide_max_severity="warn")
    assert gateway.policy_snapshot() == {
        "ai_judgement": True, "auto_decide": AUTO_LOW_RISK_ONLY,
        "auto_decide_max_severity": "warn", "has_api_key": True,
        "judge_connected": False, "authorized_scopes": [],
    }
    # 签字后快照要能反映出来——用户要能从 status 入口看到自己授了什么
    gateway.grant_authorization(AUTH_SCOPES)
    assert gateway.policy_snapshot()["authorized_scopes"] == list(AUTH_SCOPES)


def test_gateway_clamps_the_threshold_at_construction() -> None:
    """配置写成 critical 时，网关建起来就是 warn（规格 §3 + C3）。

    只夹纯函数不够：配置是从文件读进来的，必须确认网关真的用了夹过的值，
    否则 `auto_decide_max_severity = "critical"` 会原样进 policy_snapshot，
    用户在 status 入口看到的是一个"开了却开不动"的假象。
    """
    gateway = ApprovalGateway(ListLogger(), port=_free_port(),
                              auto_decide_max_severity="critical")
    assert gateway.policy_snapshot()["auto_decide_max_severity"] == "warn"


def test_audit_records_the_action_class(port: int) -> None:
    """审计要能看出"当时判定这是不可恢复动作"——不能只剩一个规则名。

    规则名会随规则库改（C1 之后"delete"可能变成"disk_root"），
    事后翻审计时类别才是稳定的那一维。
    """
    gateway = _gateway(port, timeout=0.3)
    try:
        _post_status(port, PAYLOAD)          # rm -rf build/ → 删除类
        row = gateway.audit_rows()[0]
        # B2 之后按目标分档：`build/` 是可重建的构建产物目录 → 可恢复档。
        # 原来"出现删除 token 就一律 irreversible + critical"。
        assert row["action_class"] == ACTION_CLASS_RECOVERABLE
        assert row["severity"] == "notice"

        # 工作区外的目标仍然不可恢复（`cwd` 是 D:\demo\N.E.K.O）
        gateway3 = _gateway(_free_port(), timeout=0.3)
        try:
            _post_status(gateway3.port, dict(PAYLOAD,
                                             tool_input={"command": "rm -rf D:/other/x.txt"}))
            row = gateway3.audit_rows()[0]
            assert row["action_class"] == ACTION_CLASS_IRREVERSIBLE
            assert row["severity"] == "critical"
            assert "class=irreversible" in gateway3.audit_text()
        finally:
            gateway3.stop()

        gateway2 = _gateway(_free_port(), timeout=0.3)
        try:
            _post_status(gateway2.port, dict(PAYLOAD,
                                             tool_input={"command": "ls -la"}))
            row = gateway2.audit_rows()[0]
            assert row["action_class"] == ACTION_CLASS_RECOVERABLE
        finally:
            gateway2.stop()
    finally:
        gateway.stop()


def test_authorization_record_round_trips_through_json() -> None:
    record = AuthorizationRecord(scopes=AUTH_SCOPES, confirmed_by="user",
                                 note="测试")
    restored = AuthorizationRecord.model_validate(json.loads(record.model_dump_json()))
    assert restored.scopes == AUTH_SCOPES
    assert restored.version == 2
    assert "v2" in restored.as_audit_text()
    assert restored.as_dict()["scopes"] == list(AUTH_SCOPES)
    assert restored.as_dict()["confirmed_time"]


# ── 协作面（不需要真发 HTTP） ────────────────────────────────────────────────

def _record(rid: str, **overrides) -> PendingApproval:
    request = ApprovalRequest(session_id="s", request_id=rid, tool_name="Bash",
                              tool_summary="Bash: ls")
    record = PendingApproval(request)
    for key, value in overrides.items():
        if hasattr(record, key):
            setattr(record, key, value)
    return record


def test_take_new_is_exclusive() -> None:
    """取走即占位，timer 每 1 秒跑一次，不能重复建卡。"""
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    with gateway._lock:
        gateway._records[("s", "r1")] = _record("r1")
    assert len(gateway.take_new()) == 1
    assert gateway.take_new() == []
    gateway.attach_card("r1", "card-1")
    with gateway._lock:
        assert gateway._records[("s", "r1")].card_id == "card-1"


def _card_record(rid: str = "r1", **request_fields) -> PendingApproval:
    fields = {
        "session_id": "s", "request_id": rid, "agent": "claude-code",
        "tool_name": "Bash", "tool_summary": "Bash: rm -rf build/",
        "tool_use_id": "tool-1", "full_command": "rm -rf build/",
    }
    fields.update(request_fields)
    record = PendingApproval(ApprovalRequest(**fields))
    record.card_id = "card-1"
    return record


def test_pending_card_for_requires_an_exact_live_match() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    with gateway._lock:
        gateway._records[("s", "r1")] = _card_record()
    args = dict(agent="claude-code", session="s", tool_use_id="tool-1",
                command="rm -rf build/")
    assert gateway.pending_card_for(**args) == "card-1"
    for key, value in (("agent", "codex"), ("session", "other"),
                       ("tool_use_id", "tool-2"), ("command", "rm -rf other/")):
        assert gateway.pending_card_for(**{**args, key: value}) is None
    assert gateway.pending_card_for(**{**args, "tool_use_id": ""}) is None


def test_pending_card_for_rejects_building_settled_auto_and_expired() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port(), timeout_seconds=10)
    with gateway._lock:
        gateway._records[("s", "building")] = _card_record("building", card_id="")
        gateway._records[("s", "settled")] = _card_record(
            "settled", decided_by=DECIDED_BY_USER)
        gateway._records[("s", "auto")] = _card_record("auto", auto=True)
        expired = _card_record("expired")
        expired.request.received_at = time.time() - 11
        gateway._records[("s", "expired")] = expired
    args = dict(agent="claude-code", session="s", tool_use_id="tool-1",
                command="rm -rf build/")
    assert gateway.pending_card_for(**args) is None


def test_pending_card_for_rejects_ambiguous_duplicates() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    with gateway._lock:
        gateway._records[("s", "r1")] = _card_record("r1")
        gateway._records[("s", "r2")] = _card_record("r2")
    assert gateway.pending_card_for(
        agent="claude-code", session="s", tool_use_id="tool-1",
        command="rm -rf build/",
    ) is None


def test_settle_pending_cards_only_once() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    with gateway._lock:
        gateway._records[("s", "r1")] = _record(
            "r1", card_id="card-1", decided_by=DECIDED_BY_USER, decision=APPROVE_ALLOW)
    assert len(gateway.settle_pending_cards()) == 1
    gateway.mark_announced("r1")
    assert gateway.settle_pending_cards() == []


def test_find_returns_none_for_unknown() -> None:
    gateway = ApprovalGateway(ListLogger(), port=_free_port())
    assert gateway.find("nope") is None


def test_the_warning_banner_keeps_the_risk_marker() -> None:
    """规格 §2 硬规则 3：不可恢复动作必须被标成高风险。

    2026-11-24 真机验收 §5.3 只许改"任何配置都不会让它自动放行"那句假承诺，
    **不许把风险标记一起删掉**——那是安全件，不是措辞。这条守着它。
    """
    assert "高风险" in WARNING_BANNER
    # 假承诺的两处措辞都不许回来
    assert "任何配置都不会" not in WARNING_BANNER
    assert "永远不会" not in WARNING_BANNER


def test_final_reply_scope_has_independent_cloud_copy_and_preserves_scopes(tmp_path) -> None:
    from plugin.plugins.agent_deskmate.approval import (
        AUTH_SCOPE_FINAL_REPLY_CLOUD,
    )

    gateway = ApprovalGateway(ListLogger(), audit_path=tmp_path / "audit",
                            authorization_path=tmp_path / "authorization.json")
    gateway.grant_authorization([AUTH_SCOPE_AUTO])
    record = gateway.grant_authorization(
        [AUTH_SCOPE_FINAL_REPLY_CLOUD], preserve_existing=True)
    assert set(record.scopes) == {AUTH_SCOPE_AUTO, AUTH_SCOPE_FINAL_REPLY_CLOUD}
    only = build_authorize_html(scopes=(AUTH_SCOPE_FINAL_REPLY_CLOUD,))
    assert "用户可见最终回复" in only
    assert "隐藏思维链" in only
    assert "不能证明任务仍在运行" in only
    assert AUTHORIZATION_HEADLINE in only


def test_non_ascii_relay_token_is_rejected_without_handler_crash(port) -> None:
    from plugin.plugins.agent_deskmate.approval import _HookHandler

    gateway = _gateway(port, relay_token="secret-token")
    try:
        assert _HookHandler.timeout > 0
        request = urllib.request.Request(
            f"http://127.0.0.1:{int(port)}/health",
            headers={"X-Deskmate-Token": "é"}, method="GET",
        )
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(request, timeout=5)
        assert excinfo.value.code == 403
    finally:
        gateway.stop()
