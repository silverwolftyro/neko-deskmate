"""C 批契约层：进度与出错播报的统一信号（纯数据 + 纯函数，零 I/O）。

**这个模块为什么存在**（2026-11-23 定稿；问卷依据见任务书 §一）：

问卷 12 份里最疼的两条是「出错发现晚」7/12、「不知道进度」6/12。
这两个抱怨在用户那里不是两件事，是**同一件事的两面**：

    我能不能移开视线？如果需要我，我会知道吗？

每次派一个 Agent 出去，用户就默默签约了一份「我得时不时回去看看」。
多开几个（问卷补充：有人同时 1–4 个、2–3 个、1–2 个），这份税就是 N 倍。
所以「多 Agent 乱」4/12 不是第四个独立抱怨，是同一个问题的 N>1 版本。

因此本模块的目标不是"多给信息"，是**把"盯着"这个负担从用户身上卸下来**。

**由此推出的唯一设计原则：精度 > 召回。**
宁可漏报一个错误，不可误报一次。漏报损失用户几分钟；误报永久损失用户
对整个系统的信任——一次假的"它卡住了"，会让用户以后每次看到黄灯都先去
确认真假，那等于把警戒税又还给他，还多一层怀疑。
推论：**这是个警报器，不是仪表盘。** 默认全静音，任何一响都有意义。
（B12 删掉「有 N 条待判断」计数播报正是同一原则：那条 0→1→0 的抖动
就是典型的狼来了。）

**契约对所有 Agent 通用**：问卷 Q1 里 Codex 8 > Claude Code 6，结论 5 原话
「工具很分散，要适配器中立，别绑死某一家」。所以本模块不得出现任何
单一 Agent 的概念——`agent` 只是一个不透明的身份字符串，不是"Claude"。

**`Signal` 没有任何能装内容的字段——这是隐私红线的结构性保证，不是注释。**
没有 `command`、没有 `summary`、没有 `content`。适配器要报"它干了什么"，
只能报类别（`kind`，如 `bash` / `edit`）。想加内容字段的人必须先过
`tests/test_progress.py::test_signal_has_no_content_field`。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from enum import Enum
from typing import Any

# ── 五个角色 ──────────────────────────────────────────────────────────────
# 与"背后是哪家 Agent"无关。缺角是降级，不是故障：没有 waiting 角色
# 事件源时不会变 🟡，但 🟢/🔴 照报；已有 waiting / waiting_input 事件源
# 的会话可进入等待态（任务书 §1.3 原则）。

ROLE_ACTIVITY = "activity"  # 用户发起新任务，旧失败 episode 已结束
ROLE_ACTION = "action"      # 它动手了吗
ROLE_OUTCOME = "outcome"    # 结果如何（靠 action_id 与 action 配对）
ROLE_BOUNDARY = "boundary"  # 这一轮交接了吗
ROLE_WAITING = "waiting"    # 在等人吗（+ 一句话原因）
ROLES = (ROLE_ACTIVITY, ROLE_ACTION, ROLE_OUTCOME, ROLE_BOUNDARY, ROLE_WAITING)


class Role(str, Enum):
    """信号的五种角色。`str` 混基是为了能直接和字符串比大小写敏感地相等。"""

    ACTIVITY = ROLE_ACTIVITY
    ACTION = ROLE_ACTION
    OUTCOME = ROLE_OUTCOME
    BOUNDARY = ROLE_BOUNDARY
    WAITING = ROLE_WAITING


# ── 三态灯 ────────────────────────────────────────────────────────────────
# 进度 = **控制权在谁手里**，不是百分比。Agent 自己都不知道百分之多少，
# 任何插件宣称知道都是在编（任务书 §2.1）。

LIGHT_IDLE = "idle"        # 静默：没有未闭环的事
LIGHT_RUNNING = "running"  # 🟢 在跑
LIGHT_WAITING = "waiting"  # 🟡 在等你
LIGHT_ERROR = "error"      # 🔴 出事了
LIGHT_STOPPED = "stopped"  # ⚪ 已关闭（含用户主动退出）
LIGHTS = (LIGHT_IDLE, LIGHT_RUNNING, LIGHT_WAITING, LIGHT_ERROR, LIGHT_STOPPED)


class Light(str, Enum):
    IDLE = LIGHT_IDLE
    RUNNING = LIGHT_RUNNING
    WAITING = LIGHT_WAITING
    ERROR = LIGHT_ERROR
    STOPPED = LIGHT_STOPPED


# ── 字段长度上限 ──────────────────────────────────────────────────────────
# 不是为了好看，是为了让"装得下内容"在物理上变困难：
# 一条 shell 命令动辄几百字，类别名不会。超限直接拒收，不截断——
# 截断会把 `export SECRET=abcdef...` 切成一个看似无害的前缀，反而危险。
KIND_MAX = 64
WORKSPACE_MAX = 260        # Windows MAX_PATH 量级
AGENT_MAX = 64
SESSION_MAX = 128
REASON_MAX = 120

# 控制字符一律不收。换行尤其危险：一条通知的第一行必须是结论，
# 注入一个 \n 就能把"失败了"伪装成"已自动放行"。
_FORBIDDEN = tuple(chr(c) for c in range(0x20)) + ("\x7f",)


@dataclass(frozen=True)
class Signal:
    """一条进度信号。**不可变**，且不含任何内容字段。

    字段取舍（2026-11-23 改过一次，理由记在这里免得后人改回去）：

    `agent` 是后加的一等字段。原契约只有 `session` + `workspace`，
    实际用起来会发现两个问题：

    1. **正确性**：状态机按 session 键分桶，两个 Agent 撞了同一个 session id
       就会互相污染状态。所以桶键必须是 `(agent, session)`，不是一个字符串。
    2. **指名**：四个窗口同时开时，一条「它在等你」是废的——用户还得去查
       是哪个，那个"查"的成本正是我们要消灭的东西。用户认识的是
       "哪个 Agent / 哪个目录"，不是一个 UUID。

    没有 `severity` 字段是刻意的：严重度由消费它的规则层决定
    （`rules.py` 已有整套阶梯），契约不预设。同一件事在不同规则下
    可以是 notice 也可以是 critical，塞进契约就等于让契约替规则拍板。
    """

    role: Role
    agent: str
    session: str
    workspace: str | None
    at: float
    action_id: str | None = None
    ok: bool | None = None
    reason: str | None = None
    kind: str = ""
    # 子代理标识（2026-11-30 F 批）。**不参与桶键**——桶键仍是
    # `(agent, session)` 二元组（见 `key()` 的理由），子代理与父会话
    # 本来就共用一个桶。它只是让 tracker 能在**会话内部**指出"是谁"：
    # 「在兜圈子」原来只能说到会话一级，而本机一个会话挂 26 个子代理时，
    # 那句话等于没说（2026-11-29 真机截图反馈）。
    #
    # 空串 = 父会话自己的事件。action / outcome 用它指名失败链；
    # waiting / boundary 用它识别子代理回合，避免误改成父会话等待状态。
    subagent_id: str = ""
    # P1c：这次失败是**插件自己的闸门造成的**（审批到期/拒绝后 Claude 收到的
    # 那条 tool_result is_error）。 tracker 只闭环、不当成 Agent 的失败记账。
    # 默认 False——绝大多数失败都是真实的，需要调用方显式指认。
    self_inflicted: bool = False
    # 等待类型与关联工具调用：只用于把 Agent 自己的交互引导回对应会话。
    waiting_kind: str = ""
    waiting_action_id: str | None = None
    # 来源类型用于同一模型请求在转录与网关两侧去重。
    source_type: str = ""

    def __post_init__(self) -> None:
        role = self.role
        if not isinstance(role, Role):
            raise ValueError(f"role 必须是 Role，得到 {role!r}")

        _require_text("agent", self.agent, AGENT_MAX, allow_empty=False)
        _require_text("session", self.session, SESSION_MAX, allow_empty=False)

        if self.workspace is not None:
            _require_text("workspace", self.workspace, WORKSPACE_MAX,
                          allow_empty=False)

        at = self.at
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            raise ValueError(f"at 必须是数字，得到 {at!r}")
        if not math.isfinite(float(at)) or float(at) <= 0:
            raise ValueError(
                f"at 必须是有限正数（epoch 秒），得到 {at!r}；"
                "0 或 NaN 会让超时判断静默失效"
            )

        if self.action_id is not None:
            _require_text("action_id", self.action_id, SESSION_MAX,
                          allow_empty=False)
        if self.reason is not None:
            _require_text("reason", self.reason, REASON_MAX, allow_empty=False)
        _require_text("kind", self.kind, KIND_MAX, allow_empty=True)
        # 子代理 id 在动作与回合边界上都有意义。
        # 不限长度上限不行吗——不行，它要进通知文案与指纹，
        # 一个几百字节的怪值会把通知撑变形。
        if self.subagent_id:
            _require_text("subagent_id", self.subagent_id, KIND_MAX,
                          allow_empty=False)
            if self.role not in (Role.ACTION, Role.OUTCOME,
                                 Role.ACTIVITY, Role.WAITING, Role.BOUNDARY):
                raise ValueError(
                    f"subagent_id 在 {self.role.value} 上没有意义")

        # 字段归属：只有该用它的角色能填。这是"结构即约束"的一部分——
        # 一条 action 上挂个 ok=True 是适配器写错了，让它当场炸，
        # 而不是等到状态机里变成一个解释不了的幽灵状态。
        if role is not Role.OUTCOME and self.ok is not None:
            raise ValueError(f"ok 只有 outcome 有意义，{role.value} 上不许填")
        if self.action_id is not None and role not in (Role.ACTION, Role.OUTCOME):
            raise ValueError(
                f"action_id 只有 action / outcome 有意义，{role.value} 上不许填")
        if self.waiting_kind:
            _require_text("waiting_kind", self.waiting_kind, KIND_MAX,
                          allow_empty=False)
            if role is not Role.WAITING:
                raise ValueError("waiting_kind 只有 waiting 有意义")
        if self.waiting_action_id is not None:
            _require_text("waiting_action_id", self.waiting_action_id,
                          SESSION_MAX, allow_empty=False)
            if role is not Role.WAITING:
                raise ValueError("waiting_action_id 只有 waiting 有意义")
        if role is not Role.WAITING and self.reason is not None:
            raise ValueError(f"reason 只有 waiting 有意义，{role.value} 上不许填")
        # 同 ok：自伤只在"失败了"这件事上有意义。一条 action 上挂 self_inflicted
        # 是适配器写错了，让它当场炸，而不是留成一个解释不了的幽灵状态。
        if self.self_inflicted and role is not Role.OUTCOME:
            raise ValueError(
                f"self_inflicted 只有 outcome 有意义，{role.value} 上不许填")

    # ── 两个派生量 ────────────────────────────────────────────────────────

    def key(self) -> tuple[str, str]:
        """状态机的桶键。**必须是二元组**，理由见 `agent` 字段的说明。"""
        return (self.agent, self.session)

    def who(self) -> str:
        """播报里指名前用的身份。用户不认识 UUID，认识目录和 Agent 名。

        目录优先：四个 Agent 同时开时，用户是靠"哪个项目"定位的，
        Agent 名只是次级线索。两者都拿不出时才退回会话 id（罕见，
        且那种情况下指名本来就不可能，调用方应当降级为不指名）。
        """
        if self.workspace:
            return self.workspace
        return self.agent


def _require_text(name: str, value: Any, limit: int, *, allow_empty: bool) -> None:
    """字段级校验：类型、长度、无控制字符。超限拒收，不截断。"""
    if not isinstance(value, str):
        raise ValueError(f"{name} 必须是 str，得到 {type(value).__name__}")
    if not allow_empty and not value:
        raise ValueError(f"{name} 不许为空")
    if len(value) > limit:
        raise ValueError(
            f"{name} 长度 {len(value)} 超过上限 {limit}；"
            "契约不装内容，超限大概率是适配器把命令/输出塞进来了")
    for bad in _FORBIDDEN:
        if bad in value:
            raise ValueError(f"{name} 含控制字符 {bad!r}；换行能伪造通知首行")


# ── 默认开关 ──────────────────────────────────────────────────────────────
# 精度 > 召回的直接落地。**默认开启的集合 = 「需要用户动手」的集合**，
# 一分不多。知会类（action / boundary）默认全关：它们在技术上成立，
# 在注意力上是净损失——每次"它跑完了"都在训练用户忽略这个插件。

@dataclass(frozen=True)
class NotifyDefault:
    role: Role
    enabled: bool
    why: str


NOTIFY_DEFAULTS: tuple[NotifyDefault, ...] = (
    NotifyDefault(
        Role.ACTIVITY, False,
        "用户发起新任务只恢复状态，不需要再滴答式通知一次",
    ),
    NotifyDefault(
        Role.WAITING, True,
        "插件存在的理由：Agent 完全卡死，只有我们知道它在等人点",
    ),
    NotifyDefault(
        Role.OUTCOME, True,
        "「出错发现晚」是问卷原话；纯本地判定，零 key 可用",
    ),
    NotifyDefault(
        Role.ACTION, False,
        "知会类。它在跑是常态，报它就是滴答式播报",
    ),
    NotifyDefault(
        Role.BOUNDARY, False,
        "知会类且最吵：每一轮结束都响，正是训练用户忽略插件的那个",
    ),
)

# 语音（`respond`）全关：声音是给"要你动手"的，知会类用声音打断是净损失。
VOICE_DEFAULT = False
VOICE_WHY = "声音只配「要你动手」；知会类用声音打断是净损失"

# 汇总永不推送，只在 `status` 里可查。推送汇总 = 滴答式播报。
DIGEST_PUSH = False
DIGEST_WHY = "推送汇总就是定时播报；要查自己用 status 入口"


def notify_enabled(role: Role | str) -> bool:
    """这个角色默认开口吗。纯函数，测试与调用方共用同一份真相。

    用 `==` 而不是 `is`：`Role` 是 `str` 混基枚举，`Role.WAITING == "waiting"`
    为真而 `is` 为假。调用方从配置里读出来的多半是裸字符串，
    用 `is` 会把一个完全合法的 `"waiting"` 推到下面那句报错上——
    那种报错读起来像"你没给这个角色定过开关"，会把人带去找错地方。
    """
    for item in NOTIFY_DEFAULTS:
        if item.role == role:
            return item.enabled
    raise ValueError(
        f"没有为 {role!r} 定过默认开关；新角色必须先在这里表态，"
        "否则它会静默变成不播——或者更坏，播")


# ── 哪些失败值得开口 ───────────────────────────────────────────────────────
# 精度 > 召回的直接落地：**不是每次失败都该响**。
#
# 实测依据（2026-11-23，30 个转录文件，161 个 is_error=true）：
#   Bash 80 / Edit 42 / WebFetch 10 / Read 7 / Grep 6 / Write 4 / Glob 2 / 其余 10
# 其中 Read + Grep + Glob 共 15 个是**预期内的失败**——`grep` 没匹配到
# 退出码 1、文件本来就不存在，那是搜索的正常结果，不是 Agent 卡住。
# 一律当 🔴 就是狼来了。
#
# **按语义分类，不按名字列清单**：分界线是"这个工具改不改世界"。
# 读/找类失败多半是正常搜索结果；写/执行类失败才是真卡住。
# 这样换一家 Agent 同样成立——新工具叫什么名字不影响它属于哪边。
#
# 未知工具默认算响：宁可多响一个可关的，不比一个看起来坏掉的。
# （音量由 fail_coalesce_seconds 兜底，且整档可在配置里关掉。）

BENIGN_FAILURE_KINDS = frozenset({
    # 读 / 找：失败 = 没找到，是正常搜索结果
    "grep", "egrep", "fgrep", "rg", "findstr", "select-string",
    "glob", "read", "ls", "dir", "find", "where", "which",
    "get-childitem", "get-content", "get-location",
    "cat", "type", "more", "less", "head", "tail", "printenv", "env",
    "whoami", "hostname", "date", "pwd",
})


def failure_is_loud(kind: str) -> bool:
    """这次失败值得开口吗。纯函数。

    空 `kind` 算响：那通常是会话级错误（如 api_error），
    不是某个工具没找到东西——那种当然该响。
    """
    name = (kind or "").strip().lower()
    if not name:
        return True
    return name not in BENIGN_FAILURE_KINDS


# ── 事件 → 信号 映射（CC 适配器）──────────────────────────────────────────
# 放在契约层而不是适配器里，是因为"哪类事件算哪个角色"本身就是契约的
# 一部分：换一家 Agent 时，变的只是"事件从哪来"，不是"这类事算哪个角色"。
#
# 现有四类事件 → 三个角色。`tool_result` 是 C 批新接上的：
# 在它之前，「命令失败了但没报 error」这种最常见的失败一条都看不见
# （实测 30 个转录文件里 161 个 is_error=true 的 tool_result 全被丢弃）。
#
# 注意 **`ok` 只能从 `is_error` 推**，而且推不出就必须丢：
# 无证据判 True 会压掉一次真失败（最坏方向），无证据判 False 会造一次
# 假警报（精度原则禁止的方向）。两条都不如丢。

def signal_from_event(event: Any, *, self_inflicted: bool = False) -> Signal | None:
    """把一条 `UnifiedEvent` 映射成 Signal。认不出的类型返回 None。

    ``self_inflicted`` 由调用方指认（见 ``gated.GatedFailureLog``）：
    这次失败是插件自己的闸门造成的。**只有 outcome 分支会用它**——
    其它角色上传了会被 ``Signal.__post_init__`` 拒收，所以这里刻意
    不替调用方"兜着"，形状错了就该当场炸。

    时间不可信时**返回 None，不造一个时间**：`at` 是超时判断的唯一依据，
    编一个值会让"未回包"和"停滞"两类检测同时静默失效。
    这与本仓「不确定的信息不许编」是同一条硬约束。
    """
    kind = getattr(event, "event", "")
    role = _ROLE_FOR_EVENT.get(kind)
    if role is None:
        return None

    at = _epoch(getattr(event, "ts", ""))
    if at is None:
        return None

    tool = getattr(event, "tool", None) or ""
    if role is Role.ACTIVITY:
        return Signal(
            role=role,
            agent=_text(getattr(event, "agent", "")),
            session=_text(getattr(event, "session", "")),
            workspace=_optional(getattr(event, "working_directory", None)),
            at=at,
            subagent_id=_clip(getattr(event, "subagent_id", "")),
            source_type=_text(getattr(event, "source_type", "")),
        )

    if role is Role.ACTION:
        action_id = getattr(event, "tool_use_id", None)
        if not action_id:
            # 没有 id 就无法和 outcome 配对，而配对是 outcome 的全部意义。
            # 硬编一个 id 等于制造一对假配对，比没有更坏。
            return None
        return Signal(
            role=role,
            agent=_text(getattr(event, "agent", "")),
            session=_text(getattr(event, "session", "")),
            workspace=_optional(getattr(event, "working_directory", None)),
            at=at,
            action_id=action_id,
            kind=_clip(tool),
            subagent_id=_clip(getattr(event, "subagent_id", "")),
            source_type=_text(getattr(event, "source_type", "")),
        )

    if role is Role.OUTCOME:
        # 成败判不出就不判。见上面关于 ok 的说明。
        is_error = getattr(event, "is_error", None)
        if is_error is None:
            return None
        return Signal(
            role=role,
            agent=_text(getattr(event, "agent", "")),
            session=_text(getattr(event, "session", "")),
            workspace=_optional(getattr(event, "working_directory", None)),
            at=at,
            action_id=_optional(getattr(event, "tool_use_id", None)),
            ok=not bool(is_error),
            kind=_outcome_kind(event),
            self_inflicted=bool(self_inflicted),
            subagent_id=_clip(getattr(event, "subagent_id", "")),
            source_type=_text(getattr(event, "source_type", "")),
        )

    if role is Role.WAITING:
        event_kind = str(getattr(event, "event", "") or "")
        tool = _clip(tool)
        if event_kind == "waiting_input":
            waiting_kind = "input"
        elif tool == "ExitPlanMode":
            waiting_kind = "plan_review"
        elif tool == "AskUserQuestion":
            waiting_kind = "question"
        else:
            waiting_kind = "approval"
        return Signal(
            role=role,
            agent=_text(getattr(event, "agent", "")),
            session=_text(getattr(event, "session", "")),
            workspace=_optional(getattr(event, "working_directory", None)),
            at=at,
            kind=tool,
            waiting_kind=waiting_kind,
            waiting_action_id=_optional(getattr(event, "tool_use_id", None)),
            subagent_id=_clip(getattr(event, "subagent_id", "")),
            source_type=_text(getattr(event, "source_type", "")),
        )

    # boundary：不带 action_id、不带 ok。它标记的是"这一轮交接了"，
    # 不是某一次动作的结果。
    return Signal(
        role=role,
        agent=_text(getattr(event, "agent", "")),
        session=_text(getattr(event, "session", "")),
        workspace=_optional(getattr(event, "working_directory", None)),
        at=at,
        kind=_clip(tool),
        subagent_id=_clip(getattr(event, "subagent_id", "")),
        source_type=_text(getattr(event, "source_type", "")),
    )


_ROLE_FOR_EVENT = {
    "turn_start": Role.ACTIVITY,
    "tool_use": Role.ACTION,
    "turn_end": Role.BOUNDARY,
    "waiting_input": Role.WAITING,
    "waiting": Role.WAITING,
    "error": Role.OUTCOME,
    "tool_result": Role.OUTCOME,
}

# ``kind`` 为空时按来源给的类别壳。
#
# 为什么需要它（2026-11-24 真机验收 §4.4）：屏幕原文是
# 「merge6 出事了 / **有一步** 执行失败，它没自己恢复」和
# 「appr 在兜圈子 / **同一步** 连续失败 3 次」——而真实原因是网关 502。
# 文案没错，但用户读不出"是什么在执行"。
#
# 空 kind 的 outcome 只有两种来源，**两种都不是"某一步"**：
#   * ``proxy_request_logs`` —— 网关账本的一行 = 一次模型/上游请求；
#   * ``system`` —— 转录里的 system/level=error 记录 = 会话级 API 报错。
#
# **按来源给，不按内容猜**：``summary`` 里就有 "api_error（502）" 这句文本，
# 但契约层不装内容（隐私红线），而且那句文本的形状随时会变——按它分类，
# 上游一改文案分类就静默失效。
KIND_BY_SOURCE_TYPE = {
    "proxy_request_logs": "模型请求",
    "system": "模型请求",
}


def _outcome_kind(event: Any) -> str:
    """outcome 的类别名。工具名优先，空了按来源给壳（见 KIND_BY_SOURCE_TYPE）。

    认不出来的来源**留空**，让 tracker 用「有一步」兜底——那是最后的诚实：
    我们确实不知道是哪一类。填个猜的名字比空着更坏。
    """
    tool = getattr(event, "tool", None) or ""
    clipped = _clip(tool)
    if clipped:
        return clipped
    source = str(getattr(event, "source_type", "") or "").strip().lower()
    return KIND_BY_SOURCE_TYPE.get(source, "")


def _epoch(iso: str) -> float | None:
    """ISO8601 UTC → epoch 秒。解析不出返回 None（不猜）。"""
    text = (iso or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    value = parsed.timestamp()
    return value if math.isfinite(value) and value > 0 else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _optional(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _clip(value: str) -> str:
    """类别名归一：去首尾空白、压掉内部换行。不截断——超限交给校验拒收。"""
    return " ".join((value or "").split())


def signal_fields() -> tuple[str, ...]:
    """`Signal` 的字段名清单。测试用它钉住"字段集合恰好是这些"。

    加字段之所以是破坏性变更：契约是跨适配器的，多一个字段就意味着
    每一家适配器都要回答"这个字段我填什么"，而填不出来时的默认值
    会悄悄变成语义。宁可加角色，不加字段。
    """
    return tuple(f.name for f in fields(Signal))
