"""Claude Code / Codex 审批复核的轻量任务上下文读取。

只使用 hook 载荷给出的 ``transcript_path``，只读文件尾部 256 KiB。
不猜目录、不读环境变量、不缓存、不写盘；任何失败都退化为 ``None``。
"""
from __future__ import annotations

import hashlib
import json
import logging
import queue
import re
import stat
import threading
from pathlib import Path
from typing import Any

from .events import AGENT_CLAUDE_CODE, AGENT_CODEX

LOG = logging.getLogger(__name__)
TAIL_BYTES = 256 * 1024
DEFAULT_TIMEOUT_SECONDS = 1.0
DEFAULT_ROOT = Path.home()


def _clip(text: str, max_chars: int) -> str:
    value = str(text or "").strip()
    if len(value) <= max_chars:
        return value
    return value[: max_chars - 1] + "…"


_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{12,}|"
    r"(?:token|api[_-]?key|secret)\s*[=:]\s*[^\s]+)",
    re.I,
)


def clean_intent_text(text: str, limit: int = 120) -> str:
    """One-line, bounded display text; never emit control characters or obvious secrets."""
    value = re.sub(r"[\x00-\x1f\x7f]", " ", str(text or ""))
    value = re.sub(r"\s+", " ", value).strip()
    value = _SECRET_RE.sub("[已隐藏]", value)
    return _clip(value, max(1, limit))


IntentCache = dict[tuple[str, str], dict[str, str]]


def copy_intent_cache(cache: IntentCache | None) -> IntentCache:
    """Copy bounded in-memory display metadata for transactional adapter polls."""
    return {key: dict(value) for key, value in (cache or {}).items()}


def update_intent_cache(cache: IntentCache, agent: str, session: str,
                        user_task: str = "", agent_lead: str = "") -> None:
    """Merge one bounded intent observation without retaining transcript records."""
    if not session:
        return
    task = clean_intent_text(user_task)
    lead = clean_intent_text(agent_lead)
    if not task and not lead:
        return
    value = cache.setdefault((agent, session), {})
    if task and value.get("user_task") != task:
        value["user_task"] = task
        # A new user goal starts a new intent window; do not carry an old
        # assistant explanation across the boundary.
        value.pop("agent_lead", None)
    if lead:
        value["agent_lead"] = lead


def intent_from_cache(cache: IntentCache, agent: str,
                      session: str) -> tuple[str, str]:
    value = cache.get((agent, session)) or {}
    return str(value.get("user_task") or ""), str(value.get("agent_lead") or "")


def _validated_path(transcript_path: str, root: Path) -> Path | None:
    """只接受根目录内的绝对 ``.jsonl`` 普通文件；解析符号链接后仍须在根内。"""
    try:
        raw = Path(transcript_path).expanduser()
        if not raw.is_absolute():
            return None
        resolved_root = root.resolve()
        path = raw.resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    if path.suffix.lower() != ".jsonl" or not path.is_relative_to(resolved_root):
        return None
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except OSError:
        return None
    return path


def _tail_lines(path: Path) -> list[dict[str, Any]]:
    with path.open("rb") as handle:
        handle.seek(0, 2)
        size = handle.tell()
        start = max(0, size - TAIL_BYTES)
        handle.seek(start)
        data = handle.read(TAIL_BYTES)
    if start:
        data = data.partition(b"\n")[2]
    if data and not data.endswith(b"\n"):
        data = data.rpartition(b"\n")[0]
    lines: list[dict[str, Any]] = []
    for raw in data.decode("utf-8", errors="replace").splitlines():
        if not raw.strip():
            continue
        try:
            line = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(line, dict):
            lines.append(line)
    return lines


def _content_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [block for block in content if isinstance(block, dict)]
    return []


_SYNTHETIC_USER_BLOCK_RE = re.compile(
    r"<(task-notification|system-reminder|local-command-caveat|local-command-name|"
    r"local-command-stdout|command-name|command-message|command-args)\b[^>]*>.*?</\1\s*>",
    re.S | re.I,
)
_IMAGE_PLACEHOLDER_RE = re.compile(
    r"\[Image\s*#\d+\]|\[Image:\s*source:[^\]]*\]",
    re.I,
)
_PLACEHOLDER_CONTENT_RE = re.compile(r"<placeholder_content\b[^>]*/>", re.I)
_PASTED_CONTENT_RE = re.compile(
    r"<pasted_content\b[^>]*>.*?</pasted_content\s*>", re.S | re.I)


def _clean_user_display_text(value: Any) -> str:
    """Remove transport envelopes and image markers from display-only user text."""
    text = str(value or "").strip()
    text = _SYNTHETIC_USER_BLOCK_RE.sub("", text)
    # Unclosed synthetic envelopes are still transport data, never a user goal.
    text = re.sub(r"<task-notification\b[^>]*>.*$", "", text, flags=re.S | re.I)
    text = _IMAGE_PLACEHOLDER_RE.sub("", text)
    text = _PLACEHOLDER_CONTENT_RE.sub("", text)
    text = _PASTED_CONTENT_RE.sub("", text)
    text = re.sub(r"<pasted_content\b[^>]*>.*$", "", text, flags=re.S | re.I)
    return re.sub(r"\s+", " ", text).strip()


def clean_user_display_text(value: Any) -> str:
    """Public display-only cleaner shared by intent capture and Hub rendering."""
    return _clean_user_display_text(value)


def _user_text(line: dict[str, Any]) -> str:
    if line.get("isMeta") or line.get("isSidechain"):
        return ""
    message = line.get("message")
    if not isinstance(message, dict):
        return ""
    if message.get("isMeta") or message.get("isSidechain"):
        return ""
    parts: list[str] = []
    for block in _content_blocks(message.get("content")):
        if block.get("type") != "text":
            continue
        text = _clean_user_display_text(block.get("text"))
        if not text or text.lower().startswith("system:"):
            continue
        parts.append(text)
    return _clean_user_display_text("\n".join(parts))


def _assistant_blocks(line: dict[str, Any]) -> list[dict[str, Any]]:
    message = line.get("message")
    if line.get("type") != "assistant" or not isinstance(message, dict):
        return []
    return _content_blocks(message.get("content"))


def _tool_use_command(block: dict[str, Any]) -> str:
    tool_input = block.get("input")
    if not isinstance(tool_input, dict):
        return ""
    return str(tool_input.get("command") or "").strip()


def tool_input_digest(tool_input: Any) -> str:
    """工具输入的稳定指纹；只用于内存定位，不记录原文。"""
    if not isinstance(tool_input, dict):
        return ""
    try:
        raw = json.dumps(tool_input, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"))
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _pre_tool_text(line: dict[str, Any], tool_index: int) -> str:
    """只取同一条 assistant 消息中、目标 tool_use 之前的文本。"""
    parts: list[str] = []
    for block in _assistant_blocks(line)[:tool_index]:
        if block.get("type") != "text":
            continue
        text = str(block.get("text") or "").strip()
        lowered = text.lower()
        if text and "<system-reminder" not in lowered and not lowered.startswith("system:"):
            parts.append(text)
    return "\n".join(parts).strip()


def claude_record_intent(record: dict[str, Any], tool_use_id: str = "") -> tuple[str, str]:
    """Extract only user task text or the target tool call's assistant preamble."""
    if record.get("type") == "user":
        return clean_intent_text(_user_text(record)), ""
    if record.get("type") != "assistant":
        return "", ""
    for index, block in enumerate(_assistant_blocks(record)):
        if block.get("type") != "tool_use":
            continue
        if tool_use_id and str(block.get("id") or "") != tool_use_id:
            continue
        return "", clean_intent_text(_pre_tool_text(record, index))
    return "", ""


def _latest_user_task(lines: list[dict[str, Any]]) -> str:
    for line in reversed(lines):
        if line.get("type") == "user":
            text = _user_text(line)
            if text:
                return text
    return ""


def _read_claude(path: Path, max_chars: int, *, tool_use_id: str,
                 tool_name: str, command: str,
                 input_digest: str) -> tuple[dict[str, str] | None, str]:
    lines = [
        line for line in _tail_lines(path)
        if not line.get("isMeta") and not line.get("isSidechain")
    ]
    boundary = 0
    for index, line in enumerate(lines):
        message = line.get("message")
        if (line.get("type") == "user" and isinstance(message, dict)
                and any(block.get("type") == "tool_result"
                        for block in _content_blocks(message.get("content")))):
            boundary = index + 1
    candidates = lines[boundary:]
    matches: list[tuple[int, int]] = []
    for line_index, line in enumerate(candidates):
        for block_index, block in enumerate(_assistant_blocks(line)):
            if block.get("type") != "tool_use":
                continue
            if tool_use_id:
                if str(block.get("id") or "") != tool_use_id:
                    continue
            else:
                if tool_name and str(block.get("name") or "") != tool_name:
                    continue
                if input_digest:
                    if tool_input_digest(block.get("input")) != input_digest:
                        continue
                elif command and _tool_use_command(block) != command.strip():
                    continue
            matches.append((boundary + line_index, block_index))

    target: tuple[int, int] | None = None
    if tool_use_id or input_digest or command or tool_name:
        if len(matches) == 1:
            target = matches[0]
        elif len(matches) > 1:
            return None, "target_ambiguous"
        else:
            return None, "target_not_found"
    else:
        # 兼容旧调用方：没有定位信息时仍取最后一个有调用前说明的 tool_use。
        for line_index in range(len(candidates) - 1, -1, -1):
            blocks = _assistant_blocks(candidates[line_index])
            tool_indices = [index for index, block in enumerate(blocks)
                            if block.get("type") == "tool_use"]
            if tool_indices:
                block_index = tool_indices[-1]
                if _pre_tool_text(candidates[line_index], block_index):
                    target = (boundary + line_index, block_index)
                    break

    user_task = _latest_user_task(lines[:target[0]] if target else lines)
    if not user_task:
        return None, "no_user_task"
    agent_lead = _pre_tool_text(lines[target[0]], target[1]) if target else ""
    return {
        "user_task": _clip(user_task, max_chars),
        "agent_lead": _clip(agent_lead, max_chars),
    }, "ok"


def _payload(line: dict[str, Any]) -> dict[str, Any]:
    value = line.get("payload")
    return value if isinstance(value, dict) else {}


def _codex_user_text(value: Any) -> str:
    """去掉 Codex 注入的环境/系统块，只保留真实用户消息。"""
    text = str(value or "").strip()
    if not text:
        return ""
    wrapped = re.search(r"<user_message>(.*?)</user_message>", text, re.S | re.I)
    if wrapped:
        return _clean_user_display_text(wrapped.group(1))
    text = re.sub(
        r"<(environment_context|system_reminder|developer_instructions)>.*?</\1>",
        "", text, flags=re.S | re.I,
    ).strip()
    text = _clean_user_display_text(text)
    if not text or text.lower().startswith("system:"):
        return ""
    return text


def _message_text(content: Any, accepted: tuple[str, ...]) -> str:
    parts: list[str] = []
    for block in _content_blocks(content):
        if block.get("type") not in accepted:
            continue
        text = str(block.get("text") or "").strip()
        if text:
            parts.append(text)
    return "\n".join(parts).strip()


def _arguments_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _call_command(payload: dict[str, Any]) -> str:
    args = _arguments_dict(payload.get("arguments") or payload.get("input"))
    for key in ("cmd", "command", "command_line"):
        value = args.get(key)
        if isinstance(value, str):
            return value.strip()
    return ""


def _codex_events(lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in lines:
        outer = line.get("type")
        payload = _payload(line)
        kind = str(payload.get("type") or "")
        if outer == "response_item" and kind == "message":
            role = str(payload.get("role") or "")
            if role == "user":
                text = _codex_user_text(
                    _message_text(payload.get("content"), ("input_text", "text")))
                if text:
                    events.append({"kind": "user", "text": text})
            elif role == "assistant":
                text = _message_text(payload.get("content"), ("output_text", "text"))
                if text:
                    events.append({"kind": "assistant", "text": text})
        elif outer == "event_msg" and kind == "user_message":
            text = _codex_user_text(payload.get("message"))
            if text:
                events.append({"kind": "user", "text": text})
        elif outer == "event_msg" and kind == "agent_message":
            text = str(payload.get("message") or "").strip()
            if text:
                events.append({"kind": "assistant", "text": text})
        elif outer == "response_item" and kind in ("function_call", "custom_tool_call"):
            events.append({
                "kind": "call",
                "call_id": str(payload.get("call_id") or ""),
                "name": str(payload.get("name") or ""),
                "command": _call_command(payload),
            })
        elif outer == "response_item" and kind in ("function_call_output", "custom_tool_call_output"):
            events.append({"kind": "result", "call_id": str(payload.get("call_id") or "")})
        elif outer == "event_msg" and kind == "item_completed":
            item = payload.get("item")
            if isinstance(item, dict):
                events.append({"kind": "result", "call_id": str(item.get("id") or "")})
        elif outer == "event_msg" and kind in ("task_started", "turn_context"):
            events.append({"kind": "turn_start", "turn_id": str(payload.get("turn_id") or "")})
        elif outer == "event_msg" and kind in ("task_complete", "turn_aborted"):
            events.append({"kind": "turn_end", "turn_id": str(payload.get("turn_id") or "")})
    return events


def codex_record_intent(record: dict[str, Any]) -> tuple[str, str]:
    """Extract only real user text or visible assistant text from one rollout record."""
    user = ""
    assistant = ""
    for event in _codex_events([record]):
        if event["kind"] == "user" and not user:
            user = event["text"]
        elif event["kind"] == "assistant" and not assistant:
            assistant = event["text"]
    return clean_intent_text(user), clean_intent_text(assistant)


def _normalise_command(command: str) -> str:
    return " ".join(str(command or "").split())


def _tool_name_matches(left: str, right: str) -> bool:
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    aliases = {
        "shell": {"shell", "bash", "exec_command"},
        "bash": {"shell", "bash", "exec_command"},
        "exec_command": {"shell", "bash", "exec_command"},
    }
    return a == b or b in aliases.get(a, set())


def _read_codex(path: Path, max_chars: int, *, tool_use_id: str,
                tool_name: str, command: str, turn_id: str) -> dict[str, str] | None:
    events = _codex_events(_tail_lines(path))
    starts = [
        index for index, event in enumerate(events)
        if event["kind"] == "turn_start"
        and (not turn_id or not event.get("turn_id") or event.get("turn_id") == turn_id)
    ]
    if not starts:
        return None
    # turn_id 唯一时取该轮最早起点；turn_context 可能晚于用户消息，
    # 取最后一个起点会把用户消息切掉。无 turn_id 才退回最新轮次。
    start = starts[0] if turn_id else starts[-1]
    current = events[start + 1:]
    result_ids = {event.get("call_id") for event in current if event["kind"] == "result"}
    calls = [
        (index, event) for index, event in enumerate(current)
        if event["kind"] == "call" and event.get("call_id") not in result_ids
    ]
    target: tuple[int, dict[str, Any]] | None = None
    if tool_use_id:
        matches = [(index, event) for index, event in calls
                   if event.get("call_id") == tool_use_id]
        if len(matches) == 1:
            target = matches[0]
    else:
        matches = []
        for index, event in calls:
            if tool_name and not _tool_name_matches(event.get("name", ""), tool_name):
                continue
            if command and _normalise_command(event.get("command", "")) != _normalise_command(command):
                continue
            matches.append((index, event))
        if len(matches) == 1:
            target = matches[0]
        elif not command and not tool_name and len(calls) == 1:
            target = calls[0]
    if target is None:
        return None
    target_index = start + 1 + target[0]
    previous_end = -1
    for index in range(target_index - 1, -1, -1):
        if events[index]["kind"] == "turn_end":
            previous_end = index
            break
    user_task = ""
    for index in range(target_index - 1, previous_end, -1):
        event = events[index]
        if event["kind"] == "user":
            user_task = event["text"]
            break
    if not user_task:
        return None
    lead_boundary = previous_end
    for index in range(target_index - 1, previous_end, -1):
        if events[index]["kind"] == "result":
            lead_boundary = index
            break
    leads: list[str] = []
    for event in events[lead_boundary + 1:target_index]:
        if event["kind"] != "assistant":
            continue
        text = event["text"]
        if text and (not leads or leads[-1] != text):
            leads.append(text)
    return {
        "user_task": _clip(user_task, max_chars),
        "agent_lead": _clip("\n".join(leads), max_chars),
    }


def read_agent_intent(agent: str, transcript_path: str, max_chars: int = 500, *,
                      tool_use_id: str = "", tool_name: str = "", command: str = "",
                      tool_input_digest: str = "", turn_id: str = "",
                      timeout: float = DEFAULT_TIMEOUT_SECONDS,
                      claude_root: Path | None = None,
                      codex_root: Path | None = None,
                      reason_out: list[str] | None = None) -> dict[str, str] | None:
    """返回任务上下文；任何失败返回 ``None``，并可写出不含内容的原因码。"""
    def fail(reason: str) -> None:
        if reason_out is not None:
            reason_out.append(reason)

    if not transcript_path:
        fail("missing_path")
        return None
    if max_chars < 1:
        fail("invalid_max_chars")
        return None
    if agent == AGENT_CLAUDE_CODE:
        root = claude_root or DEFAULT_ROOT / ".claude"
    elif agent == AGENT_CODEX:
        root = codex_root or DEFAULT_ROOT / ".codex"
    else:
        fail("unsupported_agent")
        return None
    path = _validated_path(transcript_path, root)
    if path is None:
        fail("invalid_path")
        return None
    result: queue.Queue[tuple[dict[str, str] | None, str]] = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            if agent == AGENT_CLAUDE_CODE:
                value, reason = _read_claude(
                    path, max_chars, tool_use_id=tool_use_id,
                    tool_name=tool_name, command=command,
                    input_digest=tool_input_digest)
            else:
                intent = _read_codex(path, max_chars, tool_use_id=tool_use_id,
                                     tool_name=tool_name, command=command,
                                     turn_id=turn_id)
                value, reason = intent, ("ok" if intent else "no_context")
            result.put((value, reason))
        except Exception as exc:  # noqa: BLE001  读取失败绝不能影响审批
            LOG.debug("read_agent_intent failed (%s)", type(exc).__name__)
            result.put((None, "read_error"))

    thread = threading.Thread(target=worker, name="agent-intent-read", daemon=True)
    thread.start()
    thread.join(max(0.0, float(timeout)))
    if thread.is_alive():
        LOG.debug("read_agent_intent timeout")
        fail("timeout")
        return None
    try:
        value, reason = result.get_nowait()
    except queue.Empty:
        fail("read_error")
        return None
    fail(reason)
    return value
