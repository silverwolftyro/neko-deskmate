"""Safe structured project facts observed from Agent tool events.

Only counts, fixed enums, timestamps and exit codes cross this boundary. Task
titles, plan text, commands, tool output and paths are deliberately discarded.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, Field

from .shell_syntax import basename, simple_commands

TASK_STATUSES = frozenset({"pending", "in_progress", "completed"})
PLAN_STATUSES = frozenset({"pending", "in_progress", "completed"})
TEST_FRAMEWORKS = frozenset({"pytest", "npm", "vitest", "jest", "go", "cargo"})
TEST_STATUSES = frozenset({"running", "passed", "failed", "unknown"})


class ProjectFact(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TaskSummary(ProjectFact):
    total: int = Field(ge=0, le=1000)
    pending: int = Field(ge=0, le=1000)
    in_progress: int = Field(ge=0, le=1000)
    completed: int = Field(ge=0, le=1000)
    observed_at: float = Field(ge=0)


class PlanStatus(ProjectFact):
    state: str = Field(pattern="^(pending|in_progress|completed|unknown)$")
    step_count: int | None = Field(default=None, ge=0, le=1000)
    observed_at: float = Field(ge=0)


class TestStart(ProjectFact):
    framework: str = Field(pattern="^(pytest|npm|vitest|jest|go|cargo)$")
    started_at: float = Field(ge=0)


class TestResult(ProjectFact):
    framework: str = Field(pattern="^(pytest|npm|vitest|jest|go|cargo)$")
    status: str = Field(pattern="^(passed|failed|unknown)$")
    exit_code: int | None = Field(default=None)
    started_at: float = Field(ge=0)
    finished_at: float = Field(ge=0)


class ProjectFacts(ProjectFact):
    task_summary: TaskSummary | None = None
    plan_status: PlanStatus | None = None
    test_start: TestStart | None = None


def timestamp(value: object) -> float:
    """ISO8601 or epoch seconds to finite epoch seconds; invalid becomes zero."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if math.isfinite(number) and number >= 0 else 0.0
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    number = parsed.timestamp()
    return number if math.isfinite(number) and number >= 0 else 0.0


def task_summary_from_todos(value: object, *, observed_at: float) -> TaskSummary | None:
    """Count a complete TodoWrite snapshot without retaining any task text."""
    if not isinstance(value, list) or len(value) > 1000:
        return None
    counts = {status: 0 for status in TASK_STATUSES}
    for row in value:
        if not isinstance(row, dict):
            return None
        status = row.get("status")
        if status not in TASK_STATUSES:
            return None
        counts[status] += 1
    return TaskSummary(
        total=len(value), pending=counts["pending"],
        in_progress=counts["in_progress"], completed=counts["completed"],
        observed_at=observed_at,
    )


def plan_status_from_tool(name: str, tool_input: object, *,
                          observed_at: float) -> PlanStatus | None:
    """Project Claude plan review and Codex update_plan into count-only facts."""
    if name == "ExitPlanMode":
        return PlanStatus(state="pending", step_count=None, observed_at=observed_at)
    if name != "update_plan" or not isinstance(tool_input, dict):
        return None
    rows = tool_input.get("plan")
    if not isinstance(rows, list) or len(rows) > 1000:
        return None
    statuses: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        status = row.get("status")
        if status not in PLAN_STATUSES:
            return None
        statuses.append(status)
    if not statuses:
        return None
    if all(status == "completed" for status in statuses):
        state = "completed"
    elif "in_progress" in statuses:
        state = "in_progress"
    else:
        state = "pending"
    return PlanStatus(state=state, step_count=len(statuses), observed_at=observed_at)


def _python_pytest(tokens: list[str]) -> bool:
    return (len(tokens) >= 3 and basename(tokens[0]) in {"python", "python3", "py"}
            and tokens[1:3] == ["-m", "pytest"])


def _framework_of_tokens(tokens: list[str]) -> str | None:
    if not tokens:
        return None
    head = basename(tokens[0]).casefold()
    rest = [token.casefold() for token in tokens[1:]]
    if any(flag in rest for flag in ("--help", "-h", "/?", "-?", "--version", "-V")):
        return None
    if head in {"pytest", "py.test"} or _python_pytest(tokens):
        return "pytest"
    if head in {"npm", "pnpm", "yarn"} and (
            rest[:1] == ["test"] or rest[:2] == ["run", "test"]):
        return "npm"
    if head in {"npx", "pnpm", "yarn", "bun"} and rest:
        runner = rest[-1] if head == "npx" and rest[:1] == ["--yes"] else rest[0]
        if runner in {"vitest", "jest"}:
            return runner
    if head == "go" and rest[:1] == ["test"]:
        return "go"
    if head == "cargo" and rest[:1] == ["test"]:
        return "cargo"
    return None


def test_framework_from_command(command: object) -> str | None:
    """Recognize only commands whose every segment is the same test runner."""
    if not isinstance(command, str) or not command.strip():
        return None
    try:
        commands = simple_commands(command)
    except (TypeError, ValueError):
        return None
    frameworks = {_framework_of_tokens(tokens) for tokens in commands if tokens}
    if not frameworks or None in frameworks or len(frameworks) != 1:
        return None
    return next(iter(frameworks))


def facts_from_tool_use(tool: str, tool_input: object, *,
                        observed_at: float) -> ProjectFacts | None:
    """Extract only approved structured facts from a tool call."""
    facts = ProjectFacts()
    if tool == "TodoWrite" and isinstance(tool_input, dict):
        facts = facts.model_copy(update={
            "task_summary": task_summary_from_todos(
                tool_input.get("todos"), observed_at=observed_at),
        })
    plan = plan_status_from_tool(tool, tool_input, observed_at=observed_at)
    if plan is not None:
        facts = facts.model_copy(update={"plan_status": plan})
    if tool == "Bash" and isinstance(tool_input, dict):
        framework = test_framework_from_command(tool_input.get("command"))
        if framework is not None:
            facts = facts.model_copy(update={
                "test_start": TestStart(framework=framework, started_at=observed_at),
            })
    return facts if any(value is not None for value in facts.model_dump().values()) else None


def result_from_start(start: TestStart, *, is_error: object,
                      exit_code: object, finished_at: float) -> TestResult:
    """Finalize a recognized test run without reading its output."""
    code: int | None = None
    if isinstance(exit_code, int) and not isinstance(exit_code, bool):
        code = exit_code
    if is_error is True or (code is not None and code != 0):
        status = "failed"
    elif is_error is False or code == 0:
        status = "passed"
    else:
        status = "unknown"
    return TestResult(
        framework=start.framework, status=status, exit_code=code,
        started_at=start.started_at, finished_at=finished_at,
    )
