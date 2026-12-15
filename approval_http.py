"""审批 HTTP 适配层：路由、认证、请求限额与回填。

模块不导入 approval；通过 ``_GatewayProtocol`` 描述现有 Gateway 的公共接口与
少量同类私有边界。server 生命周期仍由 ApprovalGateway 作为组合根管理。
"""

from __future__ import annotations

import hmac
import json
import re
import select
import socket
from http.server import BaseHTTPRequestHandler
from typing import Any, Protocol

from .agent_event import parse_agent_event
from .approval_cards import APPROVE_ALLOW, PASSTHROUGH_TOOLS, agent_display
from .approval_contracts import (
    AGENT_EVENT_PATH,
    HEALTH_PATH,
    HOOK_PATH,
    INPUT_POST_PATH,
    INPUT_PRE_PATH,
    INPUT_PROMPT_PATH,
    INPUT_SKILL_PATH,
    MAX_BODY_BYTES,
    SESSION_END_PATH,
    STOP_PATH,
)
from .approval_contracts import (
    MAX_INFLIGHT as MAX_INFLIGHT,
)
from .background import background_snapshot
from .events import AGENT_CLAUDE_CODE
from .hook_observation import parse_hook_observation
from .security_alert import MAX_ALERT_BODY_BYTES, SECURITY_ALERT_PATH


class _GatewayProtocol(Protocol):
    _relay_auth_required: bool
    _relay_token: str
    _input_guard: Any
    _session_end_handler: Any
    _stop_handler: Any
    _logger: Any
    timeout_seconds: float

    def acquire_slot(self) -> bool: ...
    def release_slot(self) -> None: ...
    def submit(self, payload: Any, *, respond: Any = None,
               disconnect_check: Any = None) -> dict | None: ...
    def record_security_alert(self, payload: Any) -> tuple[int, dict]: ...
    def record_agent_event(self, event: Any) -> str: ...


INPUT_PATHS = frozenset({
    INPUT_PRE_PATH, INPUT_SKILL_PATH, INPUT_POST_PATH, INPUT_PROMPT_PATH,
})
INPUT_MAX_BODY_BYTES = 4 * 1024 * 1024
# 探活端点。中继转发之前先打这里；插件没起来时中继据此交还原生权限流程。
# 同时挂起的审批请求上限。每个请求占一个 handler 线程，而且会一直阻塞到
# 用户点按钮或到期（默认 570s）——不设上限的话，一个乱发的客户端就能
# 把线程吃光。超出的请求回 503，中继把它当"没有决定"交还原生流程。
# 探活应答里的身份标识。**中继靠它确认"对面是自己这一版插件"**：
# 端口上住的可能是别的程序（A 批 A3：插件没启动时若其它进程占了 48921，
# 中继会把完整命令发给它，还会把它返回的任意内容转交 Claude Code）。
# 只答 "ok" 是不够的——那只能证明"有个 HTTP 服务在听"。
HEALTH_SERVICE = "agent_deskmate"
HEALTH_TOKEN = "deskmate-approval-v1"


def is_user_interaction_tool(payload: Any) -> bool:
    """只识别明确的用户交互工具；返回 True 表示插件不作决定。"""
    if not isinstance(payload, dict):
        return False
    return str(payload.get("tool_name") or "").strip() in PASSTHROUGH_TOOLS


#: 中继写进请求体的来源字段名。**刻意带前缀**——同 ``UPSTREAM_FIELD``：
#: 请求体是 Claude Code / Codex 的，将来它加一个叫 ``agent`` 的字段，
#: 不带前缀的我们就会把它的值当成归因显示给用户。
AGENT_FIELD = "deskmate_agent"

#: 合法的 agent id。**只认形状，不认名单**：认不出显示名时 ``agent_display``
#: 原样印 id（那是事实），所以这里不必维护一张"哪些 Agent 存在"的表——
#: 那张表一定会过期，而过期的后果是把新 Agent 静默归成 claude-code。
#:
#: **首字符必须是字母**：纯数字（``"7"``）也是"形状合法"的，但没有任何
#: Agent 叫那个名字——那种值只会来自串了线的请求或别人的字段，
#: 而它是一个**归因**，印在用户做判断的那张卡上。
_AGENT_ID_RE = re.compile(r"^[a-z][a-z0-9._-]{0,31}$")


def _agent_of(raw: Any) -> str:
    """请求体里的来源字段 → agent id。形状不对就按 claude-code。

    **不猜、不补**：空的、超长的、带空格的都退回默认值。归因是给用户做
    判断用的依据之一，编一个比没有更危险。
    """
    text = str(raw or "").strip()
    return text if _AGENT_ID_RE.match(text) else AGENT_CLAUDE_CODE


def _port_in_use(port: int) -> bool:
    """127.0.0.1:port 上有没有别的东西在 listen。

    只连不听：连得上说明已被占用。故意不 accept/不发数据——
    那会干扰对方（可能是另一个插件实例）。
    """
    import socket

    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", int(port))) == 0


def hook_response(behavior: str, *, message: str = "",
                  updated_input: dict[str, Any] | None = None,
                  updated_permissions: list[dict[str, Any]] | None = None) -> dict:
    """按官方 schema 组装回填体。

    普通 allow 仍不带 ``updatedInput`` / ``updatedPermissions``，避免某些版本
    把空对象理解成“把参数清空”。ExitPlanMode 的 allow 必须显式带回
    ``updatedInput``，并用 ``setMode`` 对齐 Claude 原生的计划审核选项。
    """
    decision: dict[str, Any] = {"behavior": behavior}
    if behavior == APPROVE_ALLOW:
        if updated_input is not None:
            decision["updatedInput"] = updated_input
        if updated_permissions is not None:
            decision["updatedPermissions"] = updated_permissions
    else:
        decision["updatedInput"] = {}
        decision["updatedPermissions"] = []
    if message:
        decision["message"] = message
        # 刻意不设 interrupt=True：拒绝这一次调用就好，
        # 掐掉整个回合会让 Claude 中途闭嘴，用户还得重新发起。
        decision["interrupt"] = False
    return {
        "hookSpecificOutput": {
            "hookEventName": "PermissionRequest",
            "decision": decision,
        }
    }


def no_decision_response(*, reason: str, timeout_seconds: float,
                         agent: str = AGENT_CLAUDE_CODE) -> dict:
    """到期时的响应体：**不含任何 decision**。

    配 503 一起用。宿主看到"插件没给决定"就按它自己的流程办
    （command hook 的默认失败语义是非阻断，所以它回去弹原生权限框）。
    那是宿主的决定，不是我们的——我们只说"我没有决定"。
    文案只写「宿主已自行处理，本插件未做判断」，不许出现"拒绝"字样。

    **F4（2026-11-21 真机实测）**：只写上面两句时，Claude Code 把到期理解成
    "hook 服务挂了"，反过来建议用户去查端口——用户白担心一场。所以补一句
    人话说明"这是在等你，不是它坏了"。刻意不出现端口号、地址、
    ``onFailure`` 这类内部词：那是给我们排查用的，写进给 CC 看的话里只会添乱。

    ``agent`` 只影响那句话里点谁的名。中继把 503 翻成空对象、**不转交这段
    文案**，所以它只出现在直接打 ``/hook/permission`` 的集成方与我们的日志里；
    仍然按来源写对，是因为那句话一旦被人看见，写错宿主名就是错归因。
    """
    who = agent_display(agent)
    return {
        "ok": False,
        "submitted": False,
        "reason": reason,
        "message": (
            f"同桌猫：{timeout_seconds:g} 秒内无人决定。"
            "宿主已自行处理本次调用，本插件未做判断。"
            "（这不是故障——同桌猫一直在等你做决定，没有代替你作答；"
            f"超时后由 {who} 自己接手这次权限请求。）"
        ),
    }


class _HookHandler(BaseHTTPRequestHandler):
    """只认 POST /hook/permission。其余一律 404，不猜意图。"""

    gateway: _GatewayProtocol
    # 只连不发的客户端不能无限占住处理线程。
    timeout = 10.0

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # 基类默认往 stderr 打访问日志；插件的日志走 self.logger，这里静音。
        return

    def do_GET(self) -> None:  # noqa: N802  标准库命名
        """探活。中继（hook_relay.py）在转发之前先打这里，1s 超时。

        回答里带**服务标识与 token**：中继要确认对面是自己这一版插件，
        而不是端口上随便一个 HTTP 服务（见 HEALTH_TOKEN 的说明）。
        只回答"活着"是不够的——那证明不了一件事：对面不会把命令送给别人。

        这个端点**不占 in-flight 额度**：它必须一直应答，否则插件一忙，
        中继就会以为插件死了，从此不再转发（那比忙更糟）。
        """
        if self.path.split("?", 1)[0] != HEALTH_PATH:
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        if self.gateway._relay_auth_required:
            supplied = self.headers.get("X-Deskmate-Token", "")
            if (not self.gateway._relay_token
                    or not hmac.compare_digest(supplied.encode("utf-8"),
                                             self.gateway._relay_token.encode("utf-8"))):
                self._respond(403, {"ok": False, "reason": "unauthorized"})
                return
        self._respond(200, {"ok": True, "service": HEALTH_SERVICE})

    def do_POST(self) -> None:  # noqa: N802  标准库命名
        path = self.path.split("?", 1)[0]
        if (path not in (HOOK_PATH, SESSION_END_PATH, STOP_PATH,
                         SECURITY_ALERT_PATH, AGENT_EVENT_PATH)
                and path not in INPUT_PATHS):
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        if self.gateway._relay_auth_required:
            supplied = self.headers.get("X-Deskmate-Token", "")
            if (not self.gateway._relay_token
                    or not hmac.compare_digest(supplied.encode("utf-8"),
                                             self.gateway._relay_token.encode("utf-8"))):
                self._respond(403, {"ok": False, "reason": "unauthorized"})
                return
        if path == SESSION_END_PATH:
            self._handle_session_end()
            return
        if path == STOP_PATH:
            self._handle_stop()
            return
        if path == SECURITY_ALERT_PATH:
            self._handle_security_alert()
            return
        if path == AGENT_EVENT_PATH:
            self._handle_agent_event()
            return
        if path in INPUT_PATHS:
            self._handle_input_guard(path)
            return
        # 挂起数量有上限（见 MAX_INFLIGHT）。拿不到额度就回 503：
        # 中继把 503 当"插件没有决定"，于是交还原生权限流程——
        # 用户照样能批准，只是不走我们的卡片。
        if not self.gateway.acquire_slot():
            self._respond(503, {"ok": False, "reason": "busy"})
            return
        try:
            self._handle_post()
        finally:
            # 必须在 submit 返回之后放：它要阻塞到用户点按钮或到期，
            # 提前放就等于没限流。
            self.gateway.release_slot()

    def _handle_security_alert(self) -> None:
        """Accept a relay alert without creating an approval or using a slot."""

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_ALERT_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        status, result = self.gateway.record_security_alert(payload)
        self._respond(status, result)

    def _handle_agent_event(self) -> None:
        """Accept a validated sidecar observation event without approval slots."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        try:
            event = parse_agent_event(payload)
        except (ValueError, TypeError):
            self._respond(400, {"ok": False, "reason": "invalid_agent_event"})
            return
        result = self.gateway.record_agent_event(event)
        if result == "queue_full":
            self._respond(429, {"ok": False, "reason": "agent_event_queue_full"})
            return
        if result != "accepted":
            self._respond(503, {"ok": False, "reason": "agent_events_unavailable"})
            return
        self._respond(200, {"ok": True})

    def _handle_input_guard(self, path: str) -> None:
        """Plugin-owned semantic filtering and state intake; malformed requests abstain."""

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > INPUT_MAX_BODY_BYTES:
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, {})
            else:
                self._respond(200, {})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, {})
            else:
                self._respond(200, {})
            return
        if not isinstance(payload, dict):
            if path in {INPUT_PRE_PATH, INPUT_SKILL_PATH}:
                self._respond(200, {})
            else:
                self._respond(200, {})
            return
        observation = parse_hook_observation(payload)
        if observation is not None:
            try:
                self.gateway.record_agent_event(observation)
            except Exception:
                # State observation failure must not become a security decision.
                pass
        guard = self.gateway._input_guard
        if path == INPUT_PRE_PATH and guard is not None:
            guard.pre_tool(payload)
        elif path == INPUT_SKILL_PATH and guard is not None:
            guard.pre_skill(payload)
        elif path == INPUT_POST_PATH and guard is not None:
            guard.post_tool(payload)
        elif path == INPUT_PROMPT_PATH and guard is not None:
            guard.note_prompt(payload)
        self._respond(200, {})

    def _handle_session_end(self) -> None:
        """接收 Claude SessionEnd；不占审批额度，也不返回审批决定。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        session = str(payload.get("session_id") or "").strip()
        reason = str(payload.get("reason") or "other").strip()
        if not session or len(session) > 128:
            self._respond(400, {"ok": False, "reason": "bad_session"})
            return
        if self.gateway._session_end_handler is not None:
            self.gateway._session_end_handler(  # noqa: SLF001  同类回调边界
                AGENT_CLAUDE_CODE, session, reason[:64])
        self._respond(200, {"ok": True})

    def _handle_stop(self) -> None:
        """接收 Claude Stop 的后台任务快照；不占审批额度，不返回控制决定。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        if not isinstance(payload, dict):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return
        session = str(payload.get("session_id") or "").strip()
        if not session or len(session) > 128:
            self._respond(400, {"ok": False, "reason": "bad_session"})
            return
        status, tasks, crons = background_snapshot(payload)
        if self.gateway._stop_handler is not None:
            self.gateway._stop_handler(  # noqa: SLF001  同类回调边界
                AGENT_CLAUDE_CODE, session, status, tasks, crons)
        self._respond(200, {"ok": True})

    def _handle_post(self) -> None:
        if self.path.split("?", 1)[0] != HOOK_PATH:
            self._respond(404, {"ok": False, "reason": "not_found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY_BYTES:
            self._respond(400, {"ok": False, "reason": "bad_length"})
            return
        try:
            payload = json.loads(self.rfile.read(length))
        except (ValueError, OSError):
            self._respond(400, {"ok": False, "reason": "bad_json"})
            return

        if is_user_interaction_tool(payload):
            agent = _agent_of(payload.get(AGENT_FIELD))
            self._deliver(None, agent)
            return
        try:
            # 来源先在这儿取一次、绑进回调：``submit`` 的回调只收结果，
            # 而 503 那段文案要点谁的名（E 批）。用默认参数而不是闭包变量——
            # 这个 handler 每个请求一个线程，闭包变量会互相串。
            agent = _agent_of(payload.get(AGENT_FIELD)
                              if isinstance(payload, dict) else None)
            self.gateway.submit(
                payload,
                respond=lambda result, _a=agent: self._deliver(result, _a),
                disconnect_check=self._client_disconnected,
            )
        except Exception as exc:  # noqa: BLE001  handler 崩了会带走整个服务
            self.gateway._logger.warning(  # noqa: SLF001  同类，允许
                "审批处理异常（{}）：{}", type(exc).__name__, exc,
            )
            self._respond(500, {"ok": False, "reason": "internal_error"})
            return

    def _client_disconnected(self) -> bool:
        """Claude Code 终端接管后会关闭 hook 连接；用 MSG_PEEK 不消费数据。"""
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            if not readable:
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return False

    def _deliver(self, result: dict | None, agent: str = "") -> None:
        """把回填结果写回连接。``None`` = 插件没有决定 → 503 + 无 decision。"""
        if result is None:
            self._respond(503, no_decision_response(
                reason="no_decision",
                timeout_seconds=self.gateway.timeout_seconds,
                agent=agent,
            ))
            return
        self._respond(200, result)

    def _respond(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
