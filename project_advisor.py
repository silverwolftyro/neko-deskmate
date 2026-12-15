"""Read-only project facts for YUI's host-chat advisor.

This module is deliberately a leaf: it reads tracker/approval memory only and
returns a fixed whitelist of facts.  It never reads transcripts, repository
files, credentials, host UI, timers, or push APIs.  The host main model owns
all natural-language intent recognition and all advice generation.
"""

from __future__ import annotations

import math
import ntpath
import re
import time
from dataclasses import dataclass
from typing import Any, Callable

from .background import (
    BACKGROUND_ACTIVE,
    BACKGROUND_CLEAR,
    BACKGROUND_SCHEDULED,
    BACKGROUND_UNKNOWN,
    BACKGROUND_UNOBSERVED,
)
from .final_reply import redact_final_reply

TOOL_NAME = "ask_project_advisor"
TOOL_TIMEOUT = 10.0
MAX_QUESTION_CHARS = 500
MAX_PROJECT_CHARS = 120
MAX_SESSION_CHARS = 128
MAX_SUMMARY_CHARS = 160
MAX_ITEMS = 5
STALE_AFTER_SECONDS = 900.0
SCOPES = ("status", "progress", "risks", "tests", "next_steps")

TOOL_DESCRIPTION = (
    "YUI 项目顾问：仅在用户明确询问某个项目的状态、进展、阻塞、完成、"
    "错误、测试、风险或下一步建议时调用。只走宿主聊天，不新建窗口、不挤占"
    "喵能力任务、不主动提示。只读插件已经观测到的安全项目事实，不执行命令、"
    "不修改文件、不审批、不注入终端、不派任务，也不要为了调用本工具读取"
    "transcript、仓库文件或测试日志。闲聊、通知、审批确认不得调用。"
    "任务清单只提供安全计数，计划只提供状态与步骤数，测试结果只提供已识别框架与成败；"
    "不提供标题、计划正文、命令或输出，缺数据时必须说明不知道。"
    "查询喵能力/使魔任务请用 query_tasks；查询单个 Claude Code 会话的"
    "自由文本活动请用 ask_coding_agents。"
)

TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_QUESTION_CHARS,
            "description": "用户真正的问题，例如「这个项目现在卡在哪」。",
        },
        "project": {
            "type": "string",
            "maxLength": MAX_PROJECT_CHARS,
            "description": "可选的非路径项目名；不要传盘符、UNC 或绝对路径。",
        },
        "session": {
            "type": "string",
            "maxLength": MAX_SESSION_CHARS,
            "description": "可选精确会话标识；只有用户已提供或宿主明确给出时才填。",
        },
        "scope": {
            "type": "string",
            "enum": list(SCOPES),
            "description": "可选事实范围；tests 只返回已识别的测试框架与成败。",
        },
    },
    "required": ["question"],
    "additionalProperties": False,
}

_BASE_LIMITATIONS = (
    "仅基于插件已观测的内存事实，不读取完整对话、命令、工具输出或仓库文件。",
    "任务清单仅含计数；测试结果仅含已识别框架、成败与退出码，不含标题、命令或输出。",
)
_LIGHT_PRIORITY = {
    "waiting": 5,
    "error": 4,
    "running": 3,
    "idle": 2,
    "stopped": 1,
}
_BACKGROUND_PRIORITY = {
    BACKGROUND_ACTIVE: 5,
    BACKGROUND_SCHEDULED: 4,
    BACKGROUND_UNKNOWN: 3,
    BACKGROUND_UNOBSERVED: 2,
    BACKGROUND_CLEAR: 1,
}
_KIND_LABELS = {
    "bash": "执行命令",
    "shell": "执行命令",
    "powershell": "执行命令",
    "edit": "修改文件",
    "write": "修改文件",
    "multiedit": "修改文件",
    "notebookedit": "修改文件",
    "read": "查阅代码",
    "grep": "查阅代码",
    "glob": "查阅代码",
    "ls": "查阅代码",
    "task": "子代理任务",
    "agent": "子代理任务",
    "todowrite": "更新任务清单",
    "taskcreate": "更新任务清单",
    "taskupdate": "更新任务清单",
}
_WAITING_LABELS = {
    "input": "等待用户输入",
    "plan_review": "等待计划审核",
    "question": "等待用户回答",
    "approval": "等待审批",
}
_COMPLETION_STATUSES = frozenset({
    "waiting", "retrying", "ready", "missed", "failed", "not_requested", "unknown",
})
_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}\b"
)
_PATH_LIKE_PROJECT = re.compile(r"^(?:[A-Za-z]:|\\\\|//|[\\/])")
_COMMAND_LIKE_SUMMARY = re.compile(
    r"(?i)(?:```|\$\s|(?:^|\s)PS\s|(?:^|\s)(?:rm|curl|git|npm|pnpm|yarn|"
    r"python|powershell|pwsh|cmd)\s+(?:-|/|run\b|install\b))"
)
_RELATIVE_FILE_PATH = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])(?:\.{1,2}[\\/])?(?:[A-Za-z0-9_.-]+[\\/])+"
    r"[A-Za-z0-9_.-]+\.(?:py|js|jsx|ts|tsx|json|md|txt|toml|ya?ml|sh|ps1)\b"
)


def _clean_text(value: object, *, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = " ".join(value.split())
    return text if len(text) <= limit else ""


def validate_advisor_request(
    *,
    question: object = "",
    project: object = "",
    session: object = "",
    scope: object = "",
) -> tuple[str, str, str, str]:
    """Validate and normalize tool input without echoing user data in errors."""
    if not isinstance(question, str) or not question.strip():
        raise ValueError("question 必须是非空字符串")
    question_text = question.strip()
    if len(question_text) > MAX_QUESTION_CHARS:
        raise ValueError("question 过长")

    if project is None:
        project = ""
    if session is None:
        session = ""
    if scope is None:
        scope = ""
    if not isinstance(project, str) or not isinstance(session, str) or not isinstance(scope, str):
        raise ValueError("project、session 和 scope 必须是字符串")

    project_text = project.strip()
    session_text = session.strip()
    scope_text = scope.strip()
    if len(project_text) > MAX_PROJECT_CHARS or len(session_text) > MAX_SESSION_CHARS:
        raise ValueError("project 或 session 过长")
    if project_text and (_PATH_LIKE_PROJECT.match(project_text)
                         or "/" in project_text or "\\" in project_text):
        raise ValueError("project 必须是非路径项目名")
    if scope_text and scope_text not in SCOPES:
        raise ValueError("scope 不在允许范围内")
    return question_text, project_text, session_text, scope_text


def _workspace_key(workspace: object) -> str:
    text = str(workspace or "").strip()
    if not text:
        return ""
    return ntpath.normcase(ntpath.normpath(text))


def _workspace_basename(workspace: object) -> str:
    key = _workspace_key(workspace)
    if not key:
        return ""
    return ntpath.basename(key.rstrip("\\/"))


def _state_project_key(state: Any) -> tuple[str, ...]:
    workspace = _workspace_key(getattr(state, "workspace", None))
    if workspace:
        return ("workspace", workspace)
    return (
        "session",
        str(getattr(state, "agent", "") or ""),
        str(getattr(state, "session", "") or ""),
    )


@dataclass(frozen=True, slots=True)
class _Selection:
    kind: str
    states: tuple[Any, ...] = ()
    project_count: int = 0
    excluded_without_workspace: int = 0


def _select_states(sessions: list[Any], *, project: str, session: str) -> _Selection:
    candidates = list(sessions)
    if session:
        candidates = [state for state in candidates
                      if str(getattr(state, "session", "") or "") == session]
        if not candidates:
            return _Selection("none")
        if len(candidates) > 1:
            return _Selection("ambiguous", project_count=len(candidates))

    if project:
        wanted = project.casefold()
        candidates = [state for state in candidates
                      if _workspace_basename(getattr(state, "workspace", None)).casefold()
                      == wanted]
        if not candidates:
            return _Selection("none")

    if not candidates:
        return _Selection("none")

    groups: dict[tuple[str, ...], list[Any]] = {}
    for state in candidates:
        groups.setdefault(_state_project_key(state), []).append(state)
    if len(groups) > 1:
        return _Selection("ambiguous", project_count=len(groups))

    selected = tuple(next(iter(groups.values())))
    excluded = sum(1 for state in sessions if not _workspace_key(getattr(state, "workspace", None)))
    return _Selection(
        "session" if session else "project",
        selected,
        excluded_without_workspace=excluded,
    )


def _light(state: Any) -> str:
    value = getattr(state, "light", "unknown")
    value = str(getattr(value, "value", value) or "unknown")
    return value if value in _LIGHT_PRIORITY else "unknown"


def _timestamp(value: object) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number >= 0 else 0.0


def _kind_label(value: object) -> str:
    return _KIND_LABELS.get(str(value or "").strip().casefold(), "其他工具")


def _current_step(states: tuple[Any, ...]) -> str:
    ordered = sorted(
        states,
        key=lambda state: (
            _LIGHT_PRIORITY.get(_light(state), 0),
            _timestamp(getattr(state, "last_activity_at", 0)),
            _timestamp(getattr(state, "last_event_at", 0)),
        ),
        reverse=True,
    )
    for state in ordered:
        kinds = getattr(state, "round_kinds", None)
        if isinstance(kinds, dict) and kinds:
            try:
                top = max(kinds, key=lambda key: int(kinds[key]))
            except (TypeError, ValueError):
                top = next(iter(kinds))
            return _kind_label(top)
    if any(_light(state) in {"running", "waiting", "error"} for state in states):
        return "处理当前任务"
    return ""


def _completed_facts(states: tuple[Any, ...]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for state in states:
        last_round = getattr(state, "last_round", None)
        if not isinstance(last_round, (tuple, list)) or len(last_round) < 4:
            continue
        try:
            round_number = int(last_round[0])
            steps = int(last_round[1])
        except (TypeError, ValueError):
            continue
        finished_at = _timestamp(last_round[3])
        rows.append({"round": round_number, "steps": steps, "finished_at": finished_at})
    rows.sort(key=lambda row: float(row["finished_at"]), reverse=True)
    return rows[:MAX_ITEMS]


def _safe_completion_summary(value: object) -> str:
    text = _clean_text(value, limit=600)
    if not text:
        return ""
    text = _UUID.sub("[标识已打码]", redact_final_reply(text))
    text = "".join(char for char in text if ord(char) >= 32 and ord(char) != 127)
    text = " ".join(text.split())
    if (not text or len(text) > MAX_SUMMARY_CHARS
            or _COMMAND_LIKE_SUMMARY.search(text) or _RELATIVE_FILE_PATH.search(text)):
        return ""
    return text


def _completion_fact(states: tuple[Any, ...]) -> tuple[dict[str, object], bool]:
    candidates = [
        state for state in states
        if str(getattr(state, "completion_summary_status", "") or "") in _COMPLETION_STATUSES
    ]
    if not candidates:
        return {"status": "unknown"}, False
    state = max(
        candidates,
        key=lambda item: (
            _timestamp(getattr(item, "last_event_at", 0)),
            _timestamp(getattr(item, "last_activity_at", 0)),
        ),
    )
    status = str(state.completion_summary_status)
    fact: dict[str, object] = {"status": status}
    if status != "ready":
        return fact, False
    summary = _safe_completion_summary(getattr(state, "completion_summary", ""))
    if summary:
        fact["text"] = summary
        return fact, False
    return fact, True


def _failure_facts(states: tuple[Any, ...]) -> list[dict[str, object]]:
    totals: dict[str, list[float]] = {}
    for state in states:
        pending = getattr(state, "pending_failures", None)
        if not isinstance(pending, dict):
            continue
        for key, value in pending.items():
            if not isinstance(key, (tuple, list)) or not key:
                continue
            if not isinstance(value, (tuple, list)) or len(value) < 2:
                continue
            try:
                count = int(value[1])
            except (TypeError, ValueError):
                continue
            if count <= 0:
                continue
            label = _kind_label(key[0])
            row = totals.setdefault(label, [0.0, 0])
            row[0] = min(row[0], _timestamp(value[0])) if row[0] else _timestamp(value[0])
            row[1] += count
    rows = [
        {"kind": kind, "count": int(count), "first_at": first_at}
        for kind, (first_at, count) in totals.items()
    ]
    rows.sort(key=lambda row: (-int(row["count"]), -float(row["first_at"])))
    return rows[:MAX_ITEMS]


def _background_fact(states: tuple[Any, ...]) -> dict[str, object]:
    statuses = [
        str(getattr(state, "background_status", BACKGROUND_UNKNOWN) or BACKGROUND_UNKNOWN)
        for state in states
    ]
    statuses = [status if status in _BACKGROUND_PRIORITY else BACKGROUND_UNKNOWN
                for status in statuses]
    status = max(statuses, key=lambda item: _BACKGROUND_PRIORITY[item], default=BACKGROUND_UNKNOWN)
    return {
        "status": status,
        "tasks": sum(max(0, int(getattr(state, "background_tasks", 0) or 0)) for state in states),
        "crons": sum(max(0, int(getattr(state, "background_crons", 0) or 0)) for state in states),
    }


def _approval_fact(states: tuple[Any, ...], rows: list[dict[str, Any]]) -> dict[str, int]:
    keys = {
        (str(getattr(state, "agent", "") or ""), str(getattr(state, "session", "") or ""))
        for state in states
    }
    pending = sum(
        1 for row in rows
        if (str(row.get("agent", "") or ""), str(row.get("session_id", "") or "")) in keys
    )
    return {"pending": pending}


def _blockers(states: tuple[Any, ...], background: dict[str, object],
              approvals: dict[str, int]) -> list[str]:
    rows: list[str] = []
    for state in states:
        if _light(state) != "waiting":
            continue
        label = _WAITING_LABELS.get(
            str(getattr(state, "waiting_kind", "") or ""), "等待中",
        )
        if label not in rows:
            rows.append(label)
    if background["status"] in {BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN}:
        rows.append("后台状态尚未确认结束")
    if approvals["pending"]:
        rows.append("有待决审批")
    return rows[:3]



def _nonnegative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _latest_project_fact(states: tuple[Any, ...], attribute: str,
                         allowed: dict[str, type]) -> dict[str, object]:
    candidates: list[tuple[float, dict[str, Any]]] = []
    for state in states:
        value = getattr(state, attribute, None)
        if not isinstance(value, dict):
            continue
        observed = _timestamp(value.get("observed_at") or value.get("finished_at"))
        candidates.append((observed, value))
    if not candidates:
        return {"status": "unknown"}
    _, value = max(candidates, key=lambda item: item[0])
    row: dict[str, object] = {}
    for key, expected in allowed.items():
        if expected is int:
            number = _nonnegative_int(value.get(key))
            if number is not None:
                row[key] = number
        elif expected is float:
            number = _timestamp(value.get(key))
            if number:
                row[key] = number
        elif isinstance(value.get(key), expected):
            row[key] = value[key]
    return row or {"status": "unknown"}


def _task_facts(states: tuple[Any, ...]) -> dict[str, object]:
    row = _latest_project_fact(states, "project_tasks", {
        "total": int, "pending": int, "in_progress": int,
        "completed": int, "observed_at": float,
    })
    if row.get("status") != "unknown":
        counts = [row.get(key) for key in ("pending", "in_progress", "completed")]
        if not all(isinstance(count, int) for count in counts):
            return {"status": "unknown"}
        if sum(counts) != row.get("total"):
            return {"status": "unknown"}
    return row


def _plan_facts(states: tuple[Any, ...]) -> dict[str, object]:
    row = _latest_project_fact(states, "project_plan", {
        "state": str, "step_count": int, "observed_at": float,
    })
    if row.get("state") not in {"pending", "in_progress", "completed", "unknown"}:
        return {"status": "unknown"}
    return row


def _test_facts(states: tuple[Any, ...]) -> dict[str, object]:
    row = _latest_project_fact(states, "project_test", {
        "framework": str, "status": str, "exit_code": int,
        "started_at": float, "finished_at": float,
    })
    if row.get("framework") not in {"pytest", "npm", "vitest", "jest", "go", "cargo"}:
        return {"status": "unknown"}
    if row.get("status") not in {"passed", "failed", "unknown"}:
        return {"status": "unknown"}
    return row

def _scope_facts(facts: dict[str, object], scope: str) -> dict[str, object]:
    if not scope or scope == "next_steps":
        return facts
    if scope == "status":
        keys = ("status", "current_step", "observed_at", "background")
    elif scope == "progress":
        keys = ("status", "current_step", "observed_at", "completed",
                "completion_summary", "tasks", "plan")
    elif scope == "risks":
        keys = ("status", "observed_at", "failures", "blockers", "background", "approvals")
    else:  # tests
        return {key: facts[key] for key in ("tests",) if key in facts}
    return {key: facts[key] for key in keys if key in facts}


def _empty_snapshot(now: float, target: dict[str, object], limitations: list[str]) -> dict[str, object]:
    return {
        "generated_at": now,
        "target": target,
        "facts": {},
        "limitations": limitations,
    }


def empty_advisor_snapshot(*, now: float | None = None,
                           limitation: str = "项目顾问暂时不可用。") -> dict[str, object]:
    """Safe fallback for unexpected provider failures; never includes error text."""
    return _empty_snapshot(
        _timestamp(time.time() if now is None else now),
        {"kind": "none"},
        [*_BASE_LIMITATIONS, limitation],
    )


@dataclass(frozen=True, slots=True)
class ProjectContextProvider:
    """Project-isolated, read-only projection over tracker and approval memory."""

    tracker: Any
    approval: Any
    now: Callable[[], float] = time.time
    stale_after: float = STALE_AFTER_SECONDS

    def snapshot(
        self,
        *,
        question: object,
        project: object = "",
        session: object = "",
        scope: object = "",
    ) -> dict[str, object]:
        _question, project_text, session_text, scope_text = validate_advisor_request(
            question=question, project=project, session=session, scope=scope,
        )
        now = _timestamp(self.now())
        limitations = list(_BASE_LIMITATIONS)

        sessions: list[Any] = []
        if self.tracker is None:
            limitations.append("进度跟踪服务未运行。")
        else:
            try:
                sessions = list(self.tracker.sessions() or [])
            except Exception:  # noqa: BLE001 - optional status must degrade safely
                limitations.append("进度跟踪服务暂时不可用。")

        selection = _select_states(sessions, project=project_text, session=session_text)
        if selection.excluded_without_workspace:
            limitations.append("部分会话缺少工作区信息，已排除。")
        if selection.kind == "ambiguous":
            limitations.append("多个项目或会话无法唯一确定，请指明项目或会话。")
            target: dict[str, object] = {
                "kind": "ambiguous", "project_count": selection.project_count,
            }
            return _empty_snapshot(now, target, limitations)
        if selection.kind == "none":
            limitations.append("未找到匹配项目的已观测会话。")
            return _empty_snapshot(now, {"kind": "none"}, limitations)

        approval_rows: list[dict[str, Any]] = []
        if self.approval is None:
            limitations.append("审批服务未运行。")
        else:
            try:
                approval_rows = list(self.approval.advisor_pending_rows() or [])
            except Exception:  # noqa: BLE001 - keep tracker facts on approval failure
                limitations.append("审批状态暂时不可用。")

        states = selection.states
        observed_at = max(
            (
                max(
                    _timestamp(getattr(state, "last_event_at", 0)),
                    _timestamp(getattr(state, "last_activity_at", 0)),
                )
                for state in states
            ),
            default=0.0,
        )
        status = max(
            (_light(state) for state in states),
            key=lambda value: _LIGHT_PRIORITY.get(value, 0),
            default="unknown",
        )
        completion, completion_dropped = _completion_fact(states)
        if completion_dropped:
            limitations.append("完成摘要未通过安全校验，已省略。")
        background = _background_fact(states)
        approvals = _approval_fact(states, approval_rows)
        facts: dict[str, object] = {
            "status": status,
            "current_step": _current_step(states),
            "observed_at": observed_at,
            "completed": _completed_facts(states),
            "completion_summary": completion,
            "failures": _failure_facts(states),
            "blockers": _blockers(states, background, approvals),
            "background": background,
            "approvals": approvals,
            "tasks": _task_facts(states),
            "plan": _plan_facts(states),
            "tests": _test_facts(states),
        }
        if observed_at and now - observed_at > self.stale_after:
            limitations.append("这份进展快照可能已过期。")
        if scope_text == "tests" and facts["tests"] == {"status": "unknown"}:
            limitations.append("尚未观察到可识别的测试结果。")
        if scope_text in {"progress", "next_steps"} and facts["tasks"] == {"status": "unknown"}:
            limitations.append("尚未观察到任务清单。")
        return {
            "generated_at": now,
            "target": {"kind": selection.kind},
            "facts": _scope_facts(facts, scope_text),
            "limitations": limitations,
        }
