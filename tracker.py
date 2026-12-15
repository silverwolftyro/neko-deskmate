"""C 批 §二：三态灯状态机。只认 `Signal`，不认任何一家 Agent。

**它要解决的就是问卷那句原话：「我能不能移开视线？如果需要我，我会知道吗？」**

所以它**不是仪表盘，是警报器**。设计后果全部从这一句推出来：

1. **默认全静音。** 全新实例 + 一串健康事件 → 零条通知。
   每次开口都必须是因为"这件事需要你动手"。
2. **只有跃迁触发，节点不触发。** 没有"N 分钟汇报一次"的定时器
   （问卷补充槽原话：「被 review / CI 反复唤醒烧钱」「成本掣肘」）。
3. **指纹去重。** 同一件事不播两遍。一次构建失败能刷十几条 tool_result，
   合并成一条——否则用户第 2 条就开始无视，第 10 条一定无视。
4. **指名道姓，不报数。** 用 `workspace`，不用会话 id——用户不认识
   `abc123`，认识 `D:\\proj`。多会话并行时，不带目录的通知等于没说。

**一个例外必须写明，否则实现者会漏**：**未回包超时**只能靠轮询发现——
没有新事件就没有触发源。所以它挂在 `tick()` 上（不新增定时器），
tick 只负责**评估**是否超时，不自行产生播报；发射仍是边沿触发，
且每个未闭环 action 最多发一次。
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Container, Iterable

from .agent_identity import agent_display, with_agent_prefix
from .background import (
    BACKGROUND_ACTIVE,
    BACKGROUND_CLEAR,
    BACKGROUND_SCHEDULED,
    BACKGROUND_UNKNOWN,
    BACKGROUND_UNOBSERVED,
    normalize_background_silence,
)
from .events import transport_session
from .progress import (
    Light,
    Role,
    Signal,
    failure_is_loud,
    notify_enabled,
)
from .project_facts import result_from_start
from .project_facts import timestamp as fact_timestamp
from .session_policy import BLOCKING_WAITING_KINDS
from .session_policy import RECENT_ACTION_TTL_SECONDS as RECENT_ACTION_TTL_SECONDS
from .stage_policy import (
    StageContext,
    StagePolicy,
    StageTask,
    apply_stage_policy,
    expected_from_lead,
    finished_stage,
    merge_stage,
    stage_from_lead,
    stage_from_tool,
    waiting_stage,
)

# 审批等待只由审批卡 / Hub / HUD 呈现；状态仍进入 tracker，但不生成
# Notice。必须在事件源与升级两处拦截，否则任一路都会泄漏到聊天或语音。
CARD_ONLY_WAITING_KINDS = frozenset({"approval", "plan_review"})

# ── 阈值 ────────────────────────────────────────────────────────────────
# 全部可调。默认值的依据写在注释里，不许拍脑袋。

@dataclass(frozen=True)
class TrackerConfig:
    """状态机的全部可调参数。冻结，便于测试注入。"""

    # 🟡 开始等你之后多久升级一次（「还在等你，已经 X 分钟」）。
    # 注意：非审批等待的首次「在等你」立即播，不等这个阈值——Agent 完全停摆、
    # 用户完全缺席，晚 3 分钟说没有任何好处。这个阈值只管升级那一次。
    wait_escalate_seconds: float = 180.0
    # 有 action 一直没配对 outcome 多久算「未回包」。
    # 判据**必须**是"有 action 无配对 outcome"，不能是"多久没新事件"——
    # 实测有无新记录的空档达 12 h / 36 h，那些是会话根本没动。
    unclosed_action_seconds: float = 300.0
    # 两次 boundary 间隔超过它才值得播报完成状态（防滴答感）。
    boundary_round_seconds: float = 600.0
    # 显式 end_turn 后，安静多久确认一次完成。独立于旧 boundary 门槛，
    # 避免用户已有配置里的 600 秒继续推迟完成播报。
    completion_quiet_seconds: float = 30.0
    # **契约默认之外，还要开口的角色**。
    #
    # ``progress.NOTIFY_DEFAULTS`` 把 BOUNDARY 定为默认关，理由原话是
    # "知会类且最吵：每一轮结束都响，正是训练用户忽略插件的那个"
    # （``test_progress.py`` 钉着这条不动）。但 2026-11-26 用户明确要求
    # 跑完要提醒、而且要 Yui 说出来——那是一个更具体的需求，覆盖那条默认。
    #
    # 默认值留空（中立）：数据类不替产品做决定，产品默认由 ``__init__``
    # 从配置传进来。这样"契约默认是什么"和"这个插件默认给什么"是两件事，
    # 前者有测试钉着，后者用户一行配置就能关掉。
    extra_notify_roles: frozenset[str] = frozenset()
    # 同一 (会话, 类别) 的失败在这个窗口内合并成一条。
    fail_coalesce_seconds: float = 120.0
    # **失败确认窗口**：一次响亮失败之后，等这么久看 Agent 能不能自己恢复。
    # 实测依据（2026-11-23，真机一个 80 小时的会话）：93 次响亮失败里
    # **85 次在 120 秒内自己恢复了，中位数约 15 秒**——Agent 改个参数重试、
    # 换个写法重试，都是常态。那些用户根本不需要知道。
    # 只有过了这个窗口还没恢复的才开口：通知量从 93 降到 8。
    # 代价是"它卡住了"这件事晚 2 分钟才知道——对"出错发现晚"来说，
    # 2 分钟是噪音；对"别拿假警报训练我无视你"来说，这是生死线。
    failure_confirm_seconds: float = 120.0
    # 失败提醒档位：light 默认只确认未恢复失败；medium 增加 5/10 次
    # 重试提醒；heavy 立即标红并在 3/5 次提醒。Agent 碰壁后换思路是
    # 正常推进，轻度/中度都不会因单次失败立刻标红。
    failure_profile: str = "light"
    @property
    def retry_escalate_at(self) -> tuple[int, ...]:
        return {
            "light": (),
            "medium": (5, 10),
            "heavy": (3, 5),
        }[self.failure_profile]

    def __post_init__(self) -> None:
        if self.failure_profile not in {"light", "medium", "heavy"}:
            raise ValueError(f"unknown failure_profile: {self.failure_profile!r}")

    # **会话清理门槛**：超过这么久没有动静的会话从 ``_sessions`` 里删掉，
    # 连它自己的 ``fingerprints`` 一起。
    #
    # ``_sessions`` 是 (agent, session) 为键、只增不减的字典：会话彻底结束
    # 之后条目永远留着，长期运行的插件（真机实测单个会话跑过 80 小时）
    # 会让它一直涨。``fingerprints`` 同理——它记在 ``SessionState`` 上，
    # 会话走了它才走得了。
    #
    # 24 小时 = 86400 秒，比 ``boundary_round_seconds``（10 分钟）高两个
    # 数量级：正常使用不可能被误伤，只有"一整天一个事件都没有"的会话才清。
    # **判据用会话自己的 ``last_event_at``**，不另立定时器——清理挂在
    # ``tick()`` 上自然发生（tick 本来就在轮询，见模块 docstring）。
    session_idle_seconds: float = 86400.0


DEFAULT_CONFIG = TrackerConfig()


def classify_session_end_reason(reason: object) -> str:
    """把 SessionEnd 原因收敛成 Hub 清理用的内部枚举。

    只认明确原因；缺失、``other`` 和未来新增值都按 unknown 保守处理。
    原始 reason 不进入状态或卡片，避免把协议细节当成展示内容。
    """
    value = str(reason or "").strip().lower()
    if value in {"prompt_input_exit", "logout"}:
        return "user_exit"
    if value == "clear":
        return "session_clear"
    return "unknown"


# ── 通知 ────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Notice:
    """一条要播出去的通知。与 `Signal` 一样不含内容字段。

    `who` 指名用（workspace 项目短名，退回 agent 名）；
    `headline` 第一行必须是结论；`detail` 是可选第二行——
    **只含安全信息，不含命令行**。想带命令原文的调用方（审批中继那条路）
    自己拼，那条路有它自己的披露规则。
    """

    role: Role
    light: Light
    agent: str
    session: str
    who: str
    headline: str
    detail: str
    at: float
    fingerprint: str
    kind: str = ""
    # 指名用的工作目录原文（没有就是 None）。**``who`` 分不出这两者**：
    # 拿不到目录时 ``who`` 会退回 agent 名，而 ``claude-code`` 是**所有**
    # 无目录会话的共同退回值。P1c 的同目录合并必须只认真有目录的，
    # 否则会把一堆互不相干的会话揉成一条。
    workspace: str | None = None
    # 给 Yui **念**的那一句。短、能念、**没有路径**。
    #
    # 2026-11-26 真机：她把 ``headline + detail`` 整条念了出来——
    # 「claude-code · D:\\demo\\…\\agent_deskmate 这一轮跑完了
    #  第 1 轮，共 2 步（Bash 2 次） · 会话 xxxxxxxx」。
    # 用户原话：「他把这句话读出来了，他真就读出来了」
    # 「特别是直接读路径，那个更不应该」。
    #
    # 路径与会话 id 是给人**复制粘贴**的，不是给人**听**的。
    # 这一项空着表示"没有专门的口语句"，调用方退回 headline。
    spoken: str = ""
    # 同一失败 incident 的后续升级只出文字，不再让 YUI 重复开口。
    voice_allowed: bool = True
    # 私密解读只把正文推给用户，日志与失败诊断仅记录长度，不记录内容。
    log_content: bool = True

    def display_headline(self) -> str:
        return with_agent_prefix(self.agent, self.headline)

    def lines(self) -> tuple[str, ...]:
        """普通视图只返回有信息的行；空 detail 不占第二行。"""
        headline = self.display_headline()
        if self.detail:
            return (headline, self.detail)
        return (headline,)


# ── 每会话状态 ──────────────────────────────────────────────────────────

#: 第二行“近期行为”只留最近 2 分钟、最多 6 个直接工具动作；展示时再取 3 条。
#: 这里绝不保存命令、参数、输出、prompt 或模型推理。
RECENT_ACTION_LIMIT = 6


@dataclass
class RecentAction:
    """一个有界的直接工具动作；只含类别、时间与结果。"""

    action_id: str
    kind: str
    started_at: float
    ended_at: float = 0.0
    ok: bool | None = None


@dataclass
class SessionState:
    """一个 (agent, session) 的全部进度状态。可变，由 tracker 独占。"""

    agent: str
    session: str
    workspace: str | None = None
    # 官方会话标题只用于 Hub 展示；不参与 Signal、播报正文、模型或日志。
    session_title: str = ""
    # 有界的当前用户目标与 agent 意图说明；长期保留到新目标出现。
    intent_user_task: str = ""
    intent_agent_lead: str = ""
    # 折叠胶囊第三行：只在阶段变化时替换原文，预期无依据时留空。
    stage_task: str = ""
    expected_task: str = ""
    stage_kind: str = ""
    light: Light = Light.IDLE
    # SessionEnd 的关闭时刻与原因。保留原因而不保留原始 reason，Hub 才能
    # 对“用户退出 / 清会话 / 未知结束”实行不同保留时长。
    stopped_at: float | None = None
    close_cause: str = "unknown"
    last_event_at: float = 0.0
    # 最后一次**真实活动**的时刻（2026-11-29 加）。与 last_event_at 的分别：
    # 后者被任何角色的事件刷新（含网关行），前者只被 action / outcome 刷新。
    #
    # 为什么要分开：网关 ``proxy_request_logs`` 的每一行都映射成
    # ``EVENT_TURN_END``（``events.py:472``），而 Claude Code 的**后台收尾请求**
    # （真机实录：1 token in / 89 out、latency 5.9s）也是一行。它把
    # last_event_at 往前推，静音门槛于是重新计时——用户 19:13 就干完了，
    # 「跑完了」19:26 才响，白等 13 分钟。
    #
    # **不是"网关行不算活动"**：它确实是活动，只是不说明"Agent 在替你干活"。
    # 而"整体跑完了"这个判断要的是后者。
    last_activity_at: float = 0.0
    # 未闭环的动作：action_id -> (kind, since)。**必须是 dict，不能是单槽**——
    # Claude Code 会并行发多个工具调用（实测常见），单槽会被后一个覆盖，
    # 前一个的 outcome 永远配不上。真机 dry run 第一次就抓到这条：
    # 105 条"失败"全是这么来的假货，占单个会话通知数的 55%。
    open_actions: dict[str, tuple[str, float]] = field(default_factory=dict)
    # 仅供 Hub 第二行展示；内存有界，不进入通知、模型、日志或持久化。
    recent_actions: deque[RecentAction] = field(
        default_factory=lambda: deque(maxlen=RECENT_ACTION_LIMIT))
    rounds: int = 0            # 单调计数，不是比例
    actions: int = 0
    # **本轮**步数（2026-11-29 加）。boundary 时清零。
    #
    # 为什么不能拿 ``sum(round_kinds.values())`` 代替：``round_kinds`` 刻意
    # **不收空 kind**（"说不清是什么工具"的活动不该在汇总里留一个没有名字的项，
    # 见 test_tracker 的 test_an_empty_kind_is_not_tallied）。所以那个求和会
    # 把真实活动漏掉——第一版守卫就是这么写的，那条测试当场抓住。
    round_actions: int = 0
    # 这一轮用过的**类别**计数（``kind → 次数``），boundary 时清零。
    #
    # 为什么只记类别不记内容：``progress.Signal`` 没有任何能装内容的字段，
    # 那是隐私红线的结构性保证（``test_progress.py::test_signal_has_no_content_field``
    # 钉着）。"它干了什么"只能由类别回答——``bash 7 次、edit 4 次``
    # 是有信息量的概括，``rm -rf …`` 不是我们能碰的东西。
    round_kinds: dict[str, int] = field(default_factory=dict)
    # 失败链按 (类别, 子代理或父会话) 分桶，避免不同子代理互相清零/混责。
    fail_streak: dict[tuple[str, str], int] = field(default_factory=dict)
    ok_streak: dict[tuple[str, str], int] = field(default_factory=dict)
    waiting_episode: float | None = None
    waiting_escalated: bool = False
    # 待确认的失败：(kind, 子代理或父会话) -> [首次失败时间, 连续次数]。
    # **失败不立刻播**——先看 Agent 能不能自己恢复（见 config 里的实测依据）。
    # 成功只清自己那一条链，不能把其他工具仍未恢复的失败一起抹掉。
    pending_failures: dict[tuple[str, str], list] = field(default_factory=dict)
    # 已播过主通知的 incident；同一次失败不再补一条“出事了”。
    reported_incidents: set[tuple[str, str]] = field(default_factory=set)
    failure_notified: dict[tuple[str, str], float] = field(default_factory=dict)
    # 每个 incident 是否已获得语音资格；成功恢复时按 key 清除。
    failure_voice_at: dict[tuple[str, str], float] = field(default_factory=dict)
    last_failure_voice_at: float = 0.0
    # 转录 system error 与网关同一模型请求过去重。
    last_model_failure: tuple[float, str] | None = None
    # 刚跑完的那一轮的快照：(轮号, 步数, {类别: 次数}, 结束时刻)。
    # None = 没有待报的一轮。
    #
    # **为什么要有它**：turn_end 是每一轮 assistant 回合结束都会发的，
    # 不是任务结束。2026-11-27 真机：用户还在跑，Yui 却说「已经跑完闲着啦」
    # ——因为每一轮结束都把灯设成 IDLE。用户原话：「不可能跑完一条你就死了，
    # 需要整体跑完才算结束」。
    #
    # 所以改成：边界只记账，「跑完了」那条通知等会话真安静下来再发。
    # 计数器当场清掉（否则和下一轮混），内容留在这儿给那时候用。
    last_round: tuple | None = None
    # 已经为"未回包"开过口的 action_id。每个未闭环 action 最多一次。
    unclosed_reported: set[str] = field(default_factory=set)
    # ── 子代理维度（2026-11-30 F 批） ─────────────────────────────────────
    # 三张平行的表，**都不替代上面的口径，只回答"是谁"**。
    #
    # 为什么不加进桶键：桶键是 `(agent, session)`，子代理与父会话共用一个桶
    # 是**有意的**——父会话的「第 N 轮，共 M 步」今天包含子代理的步数，
    # 那个数字不能变小。加一维要回答九个语义问题（失败链两级都要记、
    # 灯要不要向上聚合、审批 blocked 要不要覆盖子代理桶……），见
    # `06-随手笔记/子代理无独立标注-2026-11-29.md` §最小可用版本。
    #
    # 而"当某个子代理出问题时，用户没办法直观知道"这个痛点，只需要
    # 通知能指名——所以先加可观测性，不动状态机语义。
    #
    #: 子代理 → 它自己那一路的连续失败次数。与 `fail_streak`（父会话口径）
    #: 分开记：父会话那条混了所有子代理，指不出名。
    subagent_fail: dict[str, int] = field(default_factory=dict)
    #: 子代理 → 它最近在失败的那个类别。通知里说清"它在兜什么"。
    subagent_kind: dict[str, str] = field(default_factory=dict)
    #: 子代理 → 最近一次直接工具类别。只存类别，不存命令、参数或输出。
    subagent_activity_kind: dict[str, str] = field(default_factory=dict)
    #: 子代理 → 最近一次活动时刻。将来面板排序用；也用来收尾
    #: （长时间不活动的子代理条目该退掉，不然 26 个子代理能把面板撑爆）。
    subagent_seen: dict[str, float] = field(default_factory=dict)
    # 指纹 → 上次播报时间。去重只此一处。
    fingerprints: dict[str, float] = field(default_factory=dict)
    # 升级过的重试链档位，到过就再也不升。
    retry_reported: set[tuple[tuple[str, str], int]] = field(default_factory=set)
    # 显式回合结束后的完成确认与交互等待状态。
    completion_due_at: float | None = None
    # 可选最终回复摘要：只存内存，不进入 pending-completions 或日志。
    completion_event_id: str | None = None
    completion_summary_deadline: float | None = None
    completion_summary: str = ""
    # 完成摘要启用后的明确状态：waiting / ready / missed / failed。
    # missed = 未识别到最终回复；failed = 已识别但摘要失败。
    completion_summary_status: str = ""
    # 本轮已识别到最终正文。它比 transient 的 event_id / status 活得更久：
    # 候选被竞态清空后，也不能把“已识别但没摘要”误播成普通停下来了。
    completion_summary_expected: bool = False
    # 本轮第一个 action 的时刻；只用于完成通知显示客观耗时。
    round_started_at: float | None = None
    waiting_kind: str = ""
    waiting_action_id: str | None = None
    # Claude Stop hook 最近一次后台任务快照。unobserved 表示还没收到 Stop，
    # 不能与 clear 混为一谈；active / scheduled / unknown 都禁止完成确认。
    background_status: str = BACKGROUND_UNOBSERVED
    background_tasks: int = 0
    background_crons: int = 0
    # 最近一次 Stop 后台快照时刻；超时只改变展示，不自动放行完成。
    background_observed_at: float = 0.0
    # YUI 阶段2：只存安全结构化事实，不含标题、计划正文、命令或输出。
    project_tasks: dict[str, Any] | None = None
    project_plan: dict[str, Any] | None = None
    project_test: dict[str, Any] | None = None
    project_last_round: dict[str, Any] | None = None
    project_completion: dict[str, Any] | None = None
    _project_test_starts: dict[str, Any] = field(default_factory=dict, repr=False)

    def key(self) -> tuple[str, str]:
        return (self.agent, self.session)


# ── 状态机 ──────────────────────────────────────────────────────────────

#: 通知里子代理标识最多显示几位。`agentId` 是 16 位 hex，全印出来
#: 在一条通知里占掉半行，而用户要的是"是哪一个"不是完整 id。
SUBAGENT_ID_SHOWN = 8

#: 只有失败次数**达到这个比例**才指名。父会话自己的失败占多数时，
#: 指名一个只贡献了两次的子代理是在误导——那句话会读成"就是它干的"。
SUBAGENT_BLAME_MIN_SHARE = 0.5


def _subagent_clause(state: "SessionState", kind: str, subagent: str = "") -> str:
    """「主要是子代理 xxx」那半句。说不清就返回空串——**不猜是谁**。

    判据两条，都要过：
    1. 该子代理自己那一路的连续失败 ≥ 父会话总连续数的一半
       （``SUBAGENT_BLAME_MIN_SHARE``）；
    2. 它失败的类别正是通知里说的那个类别。

    只显示前 ``SUBAGENT_ID_SHOWN`` 位：用户要的是"是哪一个"，
    不是完整 id（完整 id 在会话清单里能查）。

    取最大值而不是第一个：并派出去好几个子代理时，
    连续失败最多的那个才是"在兜圈子"的那个。
    """
    total = state.fail_streak.get((kind, subagent), 0)
    if total <= 0:
        return ""
    best, best_n = "", 0
    for subagent, count in state.subagent_fail.items():
        if count < best_n or state.subagent_kind.get(subagent) != kind:
            continue
        best, best_n = subagent, count
    if not best or best_n * 2 < total:
        return ""
    shown = best[:SUBAGENT_ID_SHOWN]
    return f"（主要是子代理 {shown}）"


class ProgressTracker:
    """把 `Signal` 流变成 `Notice` 流。**零 I/O、零 key、零模型调用。**"""

    def __init__(self, config: TrackerConfig | None = None, *,
                 stage_policy: StagePolicy | None = None) -> None:
        self._config = config or DEFAULT_CONFIG
        self._stage_policy = stage_policy
        self._sessions: dict[tuple[str, str], SessionState] = {}

    # ── 查询 ─────────────────────────────────────────────────────────────

    def sessions(self) -> list[SessionState]:
        """全部会话，按「欠你的」排序：🟡 顶最上，然后 🔴，然后 🟢。"""
        order = {Light.WAITING: 0, Light.ERROR: 1, Light.RUNNING: 2,
                 Light.IDLE: 3, Light.STOPPED: 4}
        return sorted(self._sessions.values(),
                      key=lambda s: (order.get(s.light, 9), -s.last_event_at))

    def state_of(self, agent: str, session: str) -> SessionState | None:
        return self._sessions.get((agent, session))

    def observe_session_title(self, agent: str, session: str, title: str) -> bool:
        """Merge bounded official display metadata without advancing activity state."""
        if (not isinstance(title, str) or not title or len(title) > 120
                or any(ord(char) < 32 or ord(char) == 127 for char in title)):
            return False
        key = (agent, session)
        state = self._sessions.get(key)
        if state is None:
            state = SessionState(agent=agent, session=session)
            self._sessions[key] = state
        if state.light is Light.STOPPED or state.session_title == title:
            return False
        state.session_title = title
        return True

    def _apply_stage(self, state: SessionState, candidate: StageTask) -> bool:
        """Merge one stage observation without retaining raw event content."""
        before = (state.stage_task, state.stage_kind, state.expected_task)
        recent = list(state.recent_actions)
        tool_ok = recent[-1].ok if recent else None
        test_status = str((state.project_test or {}).get("status") or "")
        context = StageContext(
            stage_kind=candidate.kind,
            tool_kinds=tuple(str(value[0] or "") for value in state.open_actions.values()),
            tool_ok=tool_ok,
            test_status=test_status,
            waiting_kind=state.waiting_kind,
            has_approval=state.waiting_kind == "approval",
            finished=candidate.kind == "finish",
            expected_task=candidate.expected,
            observed_at=state.last_event_at,
        )
        selected = apply_stage_policy(self._stage_policy, context, candidate)
        state.stage_task, state.stage_kind, state.expected_task = merge_stage(
            state.stage_task, state.stage_kind, state.expected_task, selected)
        return before != (state.stage_task, state.stage_kind, state.expected_task)

    def observe_intent(self, agent: str, session: str, user_task: str = "",
                       agent_lead: str = "") -> bool:
        """Merge bounded display intent without advancing activity or notification state."""
        def clean(value: str) -> str:
            if (not isinstance(value, str) or len(value) > 120
                    or any(ord(char) < 32 or ord(char) == 127 for char in value)):
                return ""
            return value.strip()
        task = clean(user_task)
        lead = clean(agent_lead)
        if not task and not lead:
            return False
        key = (agent, session)
        state = self._sessions.get(key)
        if state is None:
            state = SessionState(agent=agent, session=session)
            self._sessions[key] = state
        if state.light is Light.STOPPED:
            return False
        changed = False
        if task and state.intent_user_task != task:
            state.intent_user_task = task
            state.intent_agent_lead = lead
            state.stage_task = ""
            state.expected_task = ""
            state.stage_kind = ""
            changed = True
        elif lead and state.intent_agent_lead != lead:
            state.intent_agent_lead = lead
            changed = True
        candidate = stage_from_lead(state.intent_agent_lead)
        if candidate is not None:
            if self._apply_stage(state, candidate):
                changed = True
        else:
            expected = expected_from_lead(state.intent_agent_lead)
            if expected and state.expected_task != expected:
                state.expected_task = expected
                changed = True
        return changed

    def clear_intent_lead(self, agent: str, session: str) -> bool:
        """Clear only the recent behavior explanation at a turn boundary."""
        state = self._sessions.get((agent, session))
        if state is None or not state.intent_agent_lead:
            return False
        state.intent_agent_lead = ""
        return True

    def observe_project_facts(self, event: Any) -> None:
        """Merge count-only project facts from a unified event into memory."""
        facts = getattr(event, "project_facts", None)
        if facts is None and str(getattr(event, "event", "") or "") != "tool_result":
            return
        state = self._sessions.get((event.agent, event.session))
        if state is None:
            if facts is None:
                return
            state = SessionState(agent=event.agent, session=event.session)
            self._sessions[(event.agent, event.session)] = state
        if state.light is Light.STOPPED:
            return
        at = fact_timestamp(getattr(event, "ts", ""))
        if at:
            state.last_event_at = max(state.last_event_at, at)
        if facts is not None and facts.task_summary is not None:
            state.project_tasks = facts.task_summary.model_dump()
        if facts is not None and facts.plan_status is not None:
            state.project_plan = facts.plan_status.model_dump()
        action_id = str(getattr(event, "tool_use_id", "") or "")
        if facts is not None and facts.test_start is not None and action_id:
            state._project_test_starts[action_id] = facts.test_start
            while len(state._project_test_starts) > 64:
                state._project_test_starts.pop(next(iter(state._project_test_starts)))
        if (facts is not None and facts.test_start is not None
                and not getattr(event, "subagent_id", "")):
            self._apply_stage(state, StageTask(text="运行回归与验证", kind="verify"))
        if str(getattr(event, "event", "") or "") == "tool_result" and action_id:
            start = state._project_test_starts.pop(action_id, None)
            if start is not None:
                state.project_test = result_from_start(
                    start, is_error=getattr(event, "is_error", None),
                    exit_code=getattr(event, "status_code", None),
                    finished_at=at,
                ).model_dump()

    @staticmethod
    def _clear_completion_summary(state: SessionState) -> None:
        state.completion_event_id = None
        state.completion_summary_deadline = None
        state.completion_summary = ""
        state.completion_summary_status = ""

    def mark_completion_summary_retry(self, agent: str, session: str,
                                      event_id: str, retry_at: float) -> bool:
        """Hold the generic completion template for one bounded retry."""
        state = self._sessions.get((str(agent), str(session)))
        if (state is None or not event_id or state.last_round is None
                or state.completion_due_at is None
                or state.light is not Light.WAITING
                or state.waiting_kind != "input"
                or state.background_status in {
                    BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                    BACKGROUND_UNKNOWN,
                }):
            return False
        state.completion_summary_status = "retrying"
        state.completion_summary_deadline = max(
            float(retry_at), state.completion_summary_deadline or 0.0)
        return True

    def mark_completion_summary_missed(self, agent: str, session: str,
                                       event_id: str) -> bool:
        """Mark a summary-enabled turn whose final reply was not captured.

        This does not create a summary or change the completion deadline. It
        only prevents the fallback from claiming a normal stop when the user
        explicitly asked for a summary.
        """
        state = self._sessions.get((str(agent), str(session)))
        if (state is None or not event_id or state.last_round is None
                or state.completion_due_at is None
                or state.light is not Light.WAITING
                or state.waiting_kind != "input"
                or state.background_status in {
                    BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                    BACKGROUND_UNKNOWN,
                }):
            return False
        state.completion_summary_status = "missed"
        return True

    def expect_completion_summary(self, agent: str, session: str,
                                  event_id: str, deadline: float) -> bool:
        """为一个真实完成候选设置有界等待；不改变原完成 due 时间。"""
        state = self._sessions.get((str(agent), str(session)))
        if (state is None or not event_id or state.last_round is None
                or state.completion_due_at is None
                or state.light is not Light.WAITING
                or state.waiting_kind != "input"
                or state.background_status in {
                    BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                    BACKGROUND_UNKNOWN,
                }):
            return False
        state.completion_event_id = event_id
        state.completion_summary_deadline = max(
            float(deadline), state.completion_summary_deadline or 0.0)
        state.completion_summary_status = "waiting"
        state.completion_summary_expected = True
        return True

    def cancel_completion_summary(self, agent: str, session: str,
                                  event_id: str = "") -> bool:
        """撤销完成摘要等待，保留原本的结构化完成时间。"""
        state = self._sessions.get((str(agent), str(session)))
        if (state is None or state.completion_event_id is None
                or (event_id and state.completion_event_id != event_id)):
            return False
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        return True

    def resolve_completion_summary(self, agent: str, session: str,
                                   event_id: str, summary: Any,
                                   now: float) -> bool:
        """接受清洗后的完成摘要；失败 / 跨回合 / 竞态时请求结构化回退。"""
        state = self._sessions.get((str(agent), str(session)))
        if (state is None or not event_id
                or state.completion_event_id != event_id
                or state.last_round is None or state.completion_due_at is None):
            return False
        ended_at = float(state.last_round[3])
        clear_stop = (state.background_status == BACKGROUND_CLEAR
                      and state.background_observed_at > 0
                      and abs(state.last_event_at
                              - state.background_observed_at) <= 0.001)
        valid = (
            state.light is not Light.STOPPED
            and state.light is not Light.ERROR
            and state.waiting_kind not in BLOCKING_WAITING_KINDS
            and state.background_status not in {
                BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                BACKGROUND_UNKNOWN,
            }
            and (state.last_event_at <= ended_at + 1.0 or clear_stop)
            and state.last_activity_at <= ended_at + 1.0
        )
        if not valid:
            new_activity = (
                (state.last_event_at > ended_at + 1.0 and not clear_stop)
                or state.last_activity_at > ended_at + 1.0
            )
            if new_activity:
                # 旧回合已被后续活动超越：取消完成，而不是把旧回合播成
                # “停下来了”。后台 active 不属于新活动，保留 last_round 供
                # 后续 Stop clear 收尾。
                state.last_round = None
                state.completion_due_at = None
                state.completion_summary_expected = False
            self._clear_completion_summary(state)
            return False
        text = " ".join(str(summary or "").split())
        if text and len(text) <= 600:
            state.completion_summary = text
            state.completion_summary_deadline = None
            state.completion_summary_status = "ready"
            state.completion_due_at = float(now)
            return True
        self._clear_completion_summary(state)
        state.completion_summary_status = "failed"
        state.completion_due_at = float(now)
        return False

    def counts(self) -> dict[str, int]:
        """几个在跑 / 几个在等你 / 几个出事。`status` 入口用，永不推送。"""
        result = {"running": 0, "waiting": 0, "error": 0, "idle": 0,
                  "stopped": 0}
        for state in self._sessions.values():
            result[state.light.value] = result.get(state.light.value, 0) + 1
        return result

    def pending_completions(self) -> list[dict[str, Any]]:
        """导出正在等待 30 秒确认的完成状态，供重载前暂存。

        只含恢复所需的时间、项目目录与计数，不含命令或会话内容，也不送模型。
        旧 boundary 的 600 秒静默语义不在这里——它没有明确的
        ``completion_due_at``。
        """
        items: list[dict[str, Any]] = []
        for state in self._sessions.values():
            if (state.last_round is None or state.completion_due_at is None
                    or state.light is not Light.WAITING
                    or state.waiting_kind != "input"
                    or state.background_status in {
                        BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                        BACKGROUND_UNKNOWN,
                    }):
                continue
            rounds, actions, ranked, ended_at = state.last_round
            items.append({
                "agent": state.agent,
                "session": state.session,
                "workspace": state.workspace,
                "rounds": rounds,
                "actions": actions,
                "ranked": list(ranked),
                "started_at": state.round_started_at,
                "ended_at": ended_at,
                "due_at": max(
                    state.completion_due_at,
                    state.completion_summary_deadline or 0.0,
                ),
            })
        return items

    def restore_completion(self, record: dict[str, Any]) -> bool:
        """恢复一条重载前的完成确认；数据不合法或会话已继续前进就拒绝。"""
        try:
            agent = str(record.get("agent") or "")
            session = str(record.get("session") or "")
            workspace = record.get("workspace")
            workspace = None if workspace in (None, "") else str(workspace)
            ended_at = float(record["ended_at"])
            due_at = float(record["due_at"])
            raw_started_at = record.get("started_at")
            started_at = (None if raw_started_at in (None, "")
                          else float(raw_started_at))
            rounds = int(record["rounds"])
            actions = int(record["actions"])
            raw_ranked = record["ranked"]
        except (KeyError, TypeError, ValueError):
            return False
        if not isinstance(raw_ranked, list):
            return False
        # 复用 Signal 的字段校验：agent/session/workspace/时间/类别都不许
        # 控制字符或超长。恢复文件是本插件写的，但仍按不可信输入处理。
        try:
            Signal(role=Role.BOUNDARY, agent=agent, session=session,
                   workspace=workspace, at=ended_at)
            Signal(role=Role.BOUNDARY, agent=agent, session=session,
                   workspace=workspace, at=due_at)
        except ValueError:
            return False
        if rounds <= 0 or actions <= 0 or due_at < ended_at:
            return False
        if started_at is not None and (started_at < 0 or started_at > ended_at):
            return False
        ranked: list[tuple[str, int]] = []
        for item in raw_ranked:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                return False
            kind, count = item
            if not isinstance(kind, str) or not isinstance(count, int)                     or isinstance(count, bool) or count <= 0:
                return False
            try:
                Signal(role=Role.BOUNDARY, agent=agent, session=session,
                       workspace=workspace, at=ended_at, kind=kind)
            except ValueError:
                return False
            ranked.append((kind, count))
        key = (agent, session)
        state = self._sessions.get(key)
        if state is not None:
            if state.light is Light.STOPPED or state.last_event_at > ended_at:
                return False
            if state.background_status in {
                BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
            }:
                return False
            if state.last_round is not None and state.completion_due_at is not None:
                return False
        else:
            state = SessionState(agent=agent, session=session)
            self._sessions[key] = state
        if workspace and not state.workspace:
            state.workspace = workspace
        state.last_event_at = max(state.last_event_at, ended_at)
        state.last_activity_at = max(state.last_activity_at, ended_at)
        state.rounds = max(state.rounds, rounds)
        state.actions = max(state.actions, actions)
        state.last_round = (rounds, actions, tuple(ranked), ended_at)
        state.round_started_at = started_at
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        state.completion_due_at = due_at
        state.light = Light.WAITING
        state.waiting_kind = "input"
        state.waiting_action_id = None
        state.waiting_episode = None
        state.waiting_escalated = False
        self._apply_stage(state, waiting_stage("input"))
        return True

    # ── 主入口 ───────────────────────────────────────────────────────────

    def feed(self, signal: Signal) -> list[Notice]:
        """吃一条信号，返回这次要播的通知（通常为空）。"""
        state = self._sessions.get(signal.key())
        if state is None:
            state = SessionState(agent=signal.agent, session=signal.session)
            self._sessions[signal.key()] = state

        if state.light is Light.STOPPED and signal.role is not Role.ACTIVITY:
            return []
        if signal.role in (Role.ACTIVITY, Role.BOUNDARY, Role.WAITING) and signal.subagent_id:
            # 子代理交接只记可观测事实，不能推进父会话完成判定所用的时钟。
            state.subagent_seen[signal.subagent_id] = signal.at
            kind = str(getattr(signal, "kind", "") or "").strip()
            if kind:
                state.subagent_activity_kind[signal.subagent_id] = kind[:80]
            return []
        if signal.workspace and not state.workspace:
            state.workspace = signal.workspace
        state.last_event_at = max(state.last_event_at, signal.at)
        # 只有"真的动了手"才推进静音判据用的那个时钟。见字段注释。
        if signal.role in _ACTIVITY_ROLES:
            state.last_activity_at = max(state.last_activity_at, signal.at)

        handler = _HANDLERS.get(signal.role)
        if handler is None:
            return []
        return handler(self, state, signal)

    def tick(
        self,
        now: float,
        blocked: Container[tuple[str, str]] = (),
    ) -> list[Notice]:
        """轮询评估。**只评估超时，不自行产生播报**（见模块 docstring 的例外说明）。

        ``blocked``：**暂不评估「未回包」的 (agent, session) 集合**——当前有审批
        挂在等人点的会话。见 ``_tick_one`` 里那条注释，重点是"跳过评估"而不是
        "过滤通知"，两者差一个漏报。
        """
        notices: list[Notice] = []
        for state in sorted(self._sessions.values(),
                            key=lambda s: (s.agent, s.session)):
            notices.extend(self._tick_one(state, now, blocked))
        # 清理排在评估**之后**：这一轮该说的话先说完（会话状态还在），
        # 再删安静了 24 小时的条目。反了的话，一个恰好在这轮到期的
        # 「这一轮跑完了」会连状态一起被删掉，那条通知从此不再出现。
        self._prune_idle_sessions(now, blocked)
        return notices

    def _prune_idle_sessions(
        self,
        now: float,
        blocked: Container[tuple[str, str]] = (),
    ) -> None:
        """删掉超过 ``session_idle_seconds`` 没有动静的会话（含其指纹表）。

        **判据是会话自己的 ``last_event_at``**：一整天没有任何事件的会话
        才算结束。``last_event_at`` 是 0 表示"从没收到过带时间的事件"——
        那种会话不知道它多老，不猜，留着。

        **``blocked`` 里的会话不删**：那些正挂着等人点的审批卡，
        ``release_gate`` 还要靠它们的 ``open_actions`` 作废被扣住的动作
        （见那儿的文档）。提前删掉的话，挂起解除那一刻找不到要作废的东西，
        300 秒后多播一条「有一步没有回包」——正是那个假警报。

        **还有没开口的话的会话不删**：``pending_failures`` 里躺着没确认的
        失败，那句话还没说，删了就是漏报——而漏报正是这个插件最怕的。
        （正常配置下确认窗口只有 120 秒，24 小时还没确认只可能是
        ``failure_confirm_seconds`` 被开到极大，那种会话留着不亏。）
        ``open_actions`` 反过来**不**拦着：未回包 300 秒就报过了，
        24 小时之后删掉吞不掉任何一句话。

        同一个 (agent, session) 之后再来事件会重建一个全新状态：会话 id
        不复用，所以重建的那个必然是新会话，去重状态从头开始是对的。

        ``session_idle_seconds`` **刻意不接进 ``_tracker_config``**（2026-11-28）：
        它是兜底的内存卫生参数，不是用户该调的东西。接出去就要给它写
        "改了要不要立刻生效""默认值改了老配置怎么办"一整套，
        而 24 小时这个数调大调小都不改变任何用户可见的行为——
        接出去只是多一个会坏的东西。哪天真有人要调，那时再接。
        """
        cfg = self._config
        stale = [key for key, state in self._sessions.items()
                 if key not in blocked
                 and state.last_event_at > 0
                 and now - state.last_event_at > cfg.session_idle_seconds
                 and state.background_status not in {
                     BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                 }
                 and not state.pending_failures]
        for key in stale:
            del self._sessions[key]

    def observe_stop(self, agent: str, session: str, at: float,
                     status: str, tasks: int = 0, crons: int = 0) -> bool:
        """应用 Claude Stop 的后台任务快照，不产生完成播报。

        active / scheduled / unknown 都只是暂停完成判定；只有后续 Stop 明确
        返回 clear，或会话真的关闭，才允许按既有规则收尾。
        """
        state = self._sessions.get((agent, session))
        if state is None:
            state = SessionState(agent=agent, session=session)
            self._sessions[(agent, session)] = state
        elif state.light is Light.STOPPED:
            return False
        state.last_event_at = max(state.last_event_at, at)
        state.background_status = status
        state.background_tasks = max(0, int(tasks))
        state.background_crons = max(0, int(crons))
        state.background_observed_at = at
        if status == BACKGROUND_CLEAR:
            # 不覆盖计划 / 问题 / 审批等待；这些状态本来就禁止完成确认。
            if (state.light in (Light.ERROR, Light.STOPPED)
                    or state.waiting_kind in {
                        "plan_review", "question", "approval",
                    }):
                return True
            state.light = Light.WAITING
            state.waiting_kind = "input"
            state.waiting_action_id = None
            state.waiting_episode = None
            state.waiting_escalated = False
            state.completion_due_at = (
                at + self._config.completion_quiet_seconds
                if state.last_round is not None else None)
            self._apply_stage(state, waiting_stage("input"))
            return True
        if status not in {BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED,
                          BACKGROUND_UNKNOWN}:
            return False
        if state.waiting_kind in BLOCKING_WAITING_KINDS:
            return True
        state.completion_due_at = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        state.waiting_episode = None
        state.waiting_escalated = False
        state.waiting_action_id = None
        if status == BACKGROUND_ACTIVE:
            state.light = Light.RUNNING
            state.waiting_kind = ""
        else:
            state.light = Light.WAITING
            state.waiting_kind = "background"
            self._apply_stage(state, waiting_stage("background"))
        return True

    def confirm_background_clear(self, agent: str, session: str, at: float,
                                 silence_seconds: float) -> bool:
        """用户确认超时后台状态已结束；不终止 Agent，只解除完成闸门。

        只有超过静默上限的 active / scheduled / unknown 才能确认。确认后
        沿用 Stop clear 的收尾规则；没有完整轮次时不凭空生成完成播报。
        """
        state = self._sessions.get((agent, session))
        if state is None or state.light is Light.STOPPED:
            return False
        if state.background_status not in {
            BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
        }:
            return False
        observed_at = state.background_observed_at
        timeout = normalize_background_silence(silence_seconds)
        if (timeout <= 0 or observed_at <= 0 or at < observed_at
                or at - observed_at < timeout):
            return False
        state.background_status = BACKGROUND_CLEAR
        state.background_tasks = 0
        state.background_crons = 0
        state.background_observed_at = at
        if (state.light in (Light.ERROR, Light.STOPPED)
                or state.waiting_kind in {
                    "plan_review", "question", "approval",
                }):
            return True
        state.light = Light.WAITING
        state.waiting_kind = "input"
        state.waiting_action_id = None
        state.waiting_episode = None
        state.waiting_escalated = False
        state.completion_due_at = (
            at + self._config.completion_quiet_seconds
            if state.last_round is not None else None)
        self._apply_stage(state, waiting_stage("input"))
        return True

    def stop(self, agent: str, session: str, at: float,
             reason: object = "") -> bool:
        """SessionEnd：会话已关闭，清理所有会在超时后误报的未结状态。"""
        state = self._sessions.get((agent, session))
        if state is None:
            # SessionEnd 可能比转录轮询先到。先记墓碑，后到的迟到事件
            # 才会被 feed() 忽略，而不是把已关闭会话重新打开。
            state = SessionState(agent=agent, session=session)
            self._sessions[(agent, session)] = state
        elif state.light is Light.STOPPED:
            # 重复结束不重置保留期；后来的明确原因可以把 unknown 升级，
            # 但未知重复事件不能把明确原因降级。
            cause = classify_session_end_reason(reason)
            if state.close_cause == "unknown" and cause != "unknown":
                state.close_cause = cause
            return False
        state.light = Light.STOPPED
        state.stopped_at = at
        state.close_cause = classify_session_end_reason(reason)
        state.last_event_at = max(state.last_event_at, at)
        state.open_actions.clear()
        state.recent_actions.clear()
        state.unclosed_reported.clear()
        state.pending_failures.clear()
        state.reported_incidents.clear()
        state.completion_due_at = None
        state.last_round = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        state.waiting_episode = None
        state.waiting_kind = ""
        state.waiting_action_id = None
        state.background_status = BACKGROUND_CLEAR
        state.background_tasks = 0
        state.background_crons = 0
        state.background_observed_at = at
        state.stage_task = ""
        state.expected_task = ""
        state.stage_kind = ""
        return True

    def release_gate(self, keys: Container[tuple[str, str]]) -> dict[tuple[str, str], int]:
        """闸门挂起解除：作废这些会话里仍未闭环的动作。返回各会话作废数。

        2026-11-24 真机（0.6.0 验收 §3）：卡片 12:33 弹出、12:42:53 到期，
        12:44:09 宿主张口就是一条「有一步没有回包 / Bash 执行了 10 分 46 秒」。
        那个动作 12:33 就发出去了，**没有结果是因为我们扣着它等审批**，
        不是 Agent 卡住。

        而到期按设计**不回填**（``approval.DECIDED_BY_EXPIRED``：不拒绝、
        不回填、不记成"已拒绝"），所以那个 outcome 永远不会来。
        也就是说：**每一张没人点的卡，到期后都必然产出这么一条假警报**，
        还把耗时写成一个夸大的数字。用户越忙没点，通知越多、越像 Agent
        坏了——正是这个插件最怕的警报疲劳。

        ``tick(blocked=...)`` 只挡得住"挂着的时候"，挡不住解除的那一秒：
        挂起标记一消失，早就过了 ``unclosed_action_seconds`` 的旧动作
        立刻被判成"它可能卡住了"。所以解除时要**作废**这些动作——
        工具没跑成就没有结果可等，继续挂在 ``open_actions`` 里只会变成
        一条指错方向的播报。

        **作废而不是把时钟推到当下**：推时钟能让这一轮不报，但 300 秒后
        照样报一条，文案依旧是"它可能卡住了"，只是晚了一点的假警报；
        而无头会话（``-p``）永远等不到原生确认框，那个 outcome 不会来。

        **为什么可以整会话作废**：Agent 被 hook 挡住时发不出新的工具调用，
        所以这一刻会话里开着的行为只有三种——被扣住的那个、同一批并行
        的兄弟、以及结果已经在路上的那个。前两种没有合法结果可等，
        第三种即便被作废，它的 outcome 到达时 ``_on_outcome`` 走
        "配不上"分支照旧处理（成功清零、失败进确认窗口），不会漏。

        **必须在 ``tick`` 之前调**：反了的话这一轮 tick 先把假警报发出去，
        作废再来已经是马后炮。
        """
        dropped: dict[tuple[str, str], int] = {}
        for state in self._sessions.values():
            if state.key() not in keys:
                continue
            count = 0
            for action_id in list(state.open_actions):
                del state.open_actions[action_id]
                # 和 _on_outcome 配对成功时保持一致：两个结构一起收，
                # 别留下一个再也配不上的孤儿记号。
                state.unclosed_reported.discard(action_id)
                count += 1
            if count:
                dropped[state.key()] = count
        return dropped

    # ── 内部 ─────────────────────────────────────────────────────────────

    def _tick_one(self, state: SessionState, now: float,
                  blocked: Container[tuple[str, str]] = ()) -> list[Notice]:
        notices: list[Notice] = []
        cfg = self._config

        # 未回包：有 action 一直没配对 outcome。**逐个查**，不是只看一个——
        # 并行发起的多个调用各自有自己的超时。
        #
        # ⚠️ 审批挂起时整段跳过，不是把发出的通知过滤掉。区别是致命的：
        # 评估一旦跑过，action_id 就进 ``unclosed_reported``，那个 action
        # **从此永远不再报**。审批挂着的那几分钟恰好会被这一口吞掉——
        # 等用户点完卡、Agent 真的卡死了，该报的那一次已经不报了。
        # 精度变成了漏报，而漏报正是这个插件存在的理由。
        #
        # 顺带一说这不是理论问题：2026-11-24 真机，三张卡等人时 300 秒后
        # 连发三条「有一步没有回包 / 它可能卡住了」，而真实原因是
        # **权限请求在等审批**（hook 阻塞），Agent 根本没卡。
        if state.key() not in blocked:
            for action_id in sorted(state.open_actions):
                if action_id in state.unclosed_reported:
                    continue
                kind, since = state.open_actions[action_id]
                if now - since < cfg.unclosed_action_seconds:
                    continue
                state.unclosed_reported.add(action_id)
                state.light = Light.ERROR
                notice = self._emit(
                    state, now,
                    role=Role.OUTCOME, light=Light.ERROR,
                    fingerprint=f"unclosed|{state.agent}|{state.session}|{action_id}",
                    headline=self._headline(state, "有一步没有回包"),
                    detail=(f"{kind or '某一步'} 执行了 {_elapsed(now - since)}"
                            "，没有结果——它可能卡住了"),
                    kind=kind,
                )
                if notice is not None:
                    notices.append(notice)

        # 🟡 升级：等了太久还在等。每个 episode 只升一次。
        if (state.light is Light.WAITING
                and state.waiting_episode is not None
                and not state.waiting_escalated
                and now - state.waiting_episode >= cfg.wait_escalate_seconds):
            state.waiting_escalated = True
            if state.waiting_kind not in CARD_ONLY_WAITING_KINDS:
                notice = self._emit(
                    state, now,
                    role=Role.WAITING, light=Light.WAITING,
                    fingerprint=(f"wait_esc|{state.agent}|{state.session}"
                                 f"|{state.waiting_episode:g}"),
                    headline=self._headline(state, "还在等你"),
                    detail=f"已经 {_elapsed(now - state.waiting_episode)}，它完全停着",
                    spoken=self._says(
                        state,
                        f"还在等你，已经 {_elapsed(now - state.waiting_episode)}。"),
                )
                if notice is not None:
                    notices.append(notice)

        # 待确认的失败：过了确认窗口还没恢复的，这才开口。
        notices.extend(self._confirm_failures(state, now))
        notices.extend(self._settle_finished_round(state, now))
        return notices

    def _settle_finished_round(self, state: SessionState,
                               now: float) -> list[Notice]:
        """显式 end_turn 等短静默确认；旧 boundary 仍沿用长静默门槛。"""
        if state.last_round is None:
            return []
        if state.background_status in {
            BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
        }:
            return []
        # The final-reply manager keeps retrying through the quiet window.
        # Never emit a fallback before that recovery window has expired.
        if state.completion_summary_status == "retrying":
            return []
        if state.light in (Light.IDLE, Light.ERROR, Light.STOPPED):
            return []
        if state.waiting_kind in BLOCKING_WAITING_KINDS:
            return []

        rounds, _actions, _ranked, ended_at = state.last_round
        if state.completion_due_at is not None:
            if state.light is not Light.WAITING or state.waiting_kind != "input":
                return []
            due = state.completion_due_at
        else:
            if state.light is not Light.RUNNING or state.last_activity_at <= 0:
                return []
            due = state.last_activity_at + self._config.boundary_round_seconds
        due = max(due, state.completion_summary_deadline or 0.0)
        if now < due:
            return []

        started_at = state.round_started_at
        duration = (max(0.0, ended_at - started_at)
                    if started_at is not None else None)
        summary = state.completion_summary
        summary_status = state.completion_summary_status
        summary_expected = state.completion_summary_expected
        state.project_last_round = {
            "round": rounds, "steps": _actions, "finished_at": ended_at,
        }
        state.project_completion = {
            "status": summary_status or "unknown", "observed_at": ended_at,
        }
        state.last_round = None
        state.completion_due_at = None
        state.round_started_at = None
        state.waiting_kind = ""
        state.waiting_action_id = None
        state.light = Light.IDLE
        self._apply_stage(state, finished_stage())
        self._clear_completion_summary(state)
        state.completion_summary_expected = False

        if summary:
            notice = self._emit(
                state, now,
                role=Role.BOUNDARY, light=Light.IDLE,
                fingerprint=f"round|{state.agent}|{state.session}|{rounds}",
                window=float("inf"),
                headline=self._headline(state, summary),
                detail="",
                spoken=summary,
                kind="completion_summary",
                voice_allowed=True,
                log_content=False,
            )
        elif summary_status in {"failed", "missed"} or summary_expected:
            if summary_status == "missed":
                headline = self._headline(state, "本轮结束，但最终回复未捕获")
                detail = "完成静默窗口内未读到最终回复；请查看 Agent 原始回复"
                spoken = (f"{state.agent} 这轮结束了，但最终回复没读到，"
                          "你看一下原始回复。")
            else:
                headline = self._headline(state, "本轮结束，但摘要生成失败")
                detail = "未能生成完成摘要；请查看 Agent 原始回复"
                spoken = f"{state.agent} 这轮结束了，但摘要没生成出来，你看一下原始回复。"
            notice = self._emit(
                state, now,
                role=Role.BOUNDARY, light=Light.IDLE,
                fingerprint=f"round|{state.agent}|{state.session}|{rounds}",
                window=float("inf"),
                headline=headline,
                detail=detail,
                spoken=spoken,
            )
        else:
            detail = f"跑了 {_elapsed(duration)}" if duration is not None else ""
            notice = self._emit(
                state, now,
                role=Role.BOUNDARY, light=Light.IDLE,
                fingerprint=f"round|{state.agent}|{state.session}|{rounds}",
                window=float("inf"),
                headline=self._headline(state, "停下来了，等你继续"),
                detail=detail,
                spoken=_spoken_line(state.agent),
            )
        return [notice] if notice is not None else []

    def _on_activity(self, state: SessionState, signal: Signal) -> list[Notice]:
        """A new user task supersedes the previous failure/waiting episode."""
        state.pending_failures.clear()
        state.reported_incidents.clear()
        state.failure_notified.clear()
        state.failure_voice_at.clear()
        state.last_model_failure = None
        state.fail_streak.clear()
        state.ok_streak.clear()
        state.retry_reported.clear()
        state.open_actions.clear()
        state.recent_actions.clear()
        state.unclosed_reported.clear()
        state.last_round = None
        state.round_actions = 0
        state.round_kinds = {}
        state.round_started_at = None
        state.stage_task = ""
        state.expected_task = ""
        state.stage_kind = ""
        state.waiting_kind = ""
        state.waiting_action_id = None
        state.waiting_episode = None
        state.waiting_escalated = False
        state.completion_due_at = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        state.light = Light.RUNNING
        return []

    def _on_action(self, state: SessionState, signal: Signal) -> list[Notice]:
        # Agent 继续执行就是恢复信号。一次诊断命令失败后，只要它又发起
        # 新动作，就不该在 120 秒后补报「出事了」；真正停下不恢复的失败
        # 仍会留在 pending_failures 里，由 _confirm_failures 提醒。
        state.pending_failures.clear()
        if state.light is Light.ERROR:
            state.light = Light.RUNNING
        if state.round_actions == 0:
            state.round_started_at = signal.at
        state.actions += 1
        state.round_actions += 1
        if signal.kind:
            # 只累类别。空 kind 不记——它表示"说不清是什么工具"，
            # 记一个空串键只会让汇总里出现一个没有名字的项。
            state.round_kinds[signal.kind] = state.round_kinds.get(signal.kind, 0) + 1
        if signal.action_id:
            state.open_actions[signal.action_id] = (signal.kind, signal.at)
            if signal.kind and not signal.subagent_id:
                state.recent_actions.append(RecentAction(
                    action_id=signal.action_id, kind=signal.kind,
                    started_at=signal.at))
        # 还在跑就不是"在等你"了：用户处理完了，或者它自己往下走了。
        if state.light is Light.WAITING:
            state.waiting_episode = None
            state.waiting_escalated = False
        state.waiting_kind = ""
        state.waiting_action_id = None
        if state.completion_due_at is not None:
            state.last_round = None
        state.completion_due_at = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        if state.light is not Light.ERROR:
            state.light = Light.RUNNING
        if not signal.subagent_id:
            candidate = stage_from_lead(state.intent_agent_lead)
            if candidate is None and signal.action_id in state._project_test_starts:
                candidate = StageTask(text="运行回归与验证", kind="verify")
            if candidate is None:
                candidate = stage_from_tool(signal.kind)
            self._apply_stage(state, candidate)
        # action 默认不播（见 progress.NOTIFY_DEFAULTS）。留这条分支
        # 是为了开关表改的时候有地方可改，也为了让测试能断言"它真的没播"。
        return []

    def _on_outcome(self, state: SessionState, signal: Signal) -> list[Notice]:
        action_id = signal.action_id
        if action_id and action_id in state.open_actions:
            kind = state.open_actions.pop(action_id)[0] or signal.kind
            state.unclosed_reported.discard(action_id)
        else:
            kind = signal.kind

        # 审批闸门自己造成的失败只闭环，不当成 Agent 的失败，也不进入
        # 第二行近期行为（否则用户会看到工具失败，实际只是审批未放行）。
        if signal.self_inflicted:
            return []

        ok = bool(signal.ok)
        if not signal.subagent_id:
            if not state.stage_task:
                self._apply_stage(state, stage_from_tool(kind))
            elif state.stage_kind == "other" and state.project_test:
                finished_at = float(state.project_test.get("finished_at") or 0)
                if finished_at and finished_at >= signal.at - 1:
                    self._apply_stage(state, StageTask(text="运行回归与验证", kind="verify"))
        if action_id and not signal.subagent_id:
            # 只闭环最近行为，不把子代理任务混进父会话的第二行。
            for recent in reversed(state.recent_actions):
                if recent.action_id != action_id:
                    continue
                recent.kind = kind or recent.kind
                recent.ended_at = signal.at
                recent.ok = ok
                break
            else:
                if kind:
                    state.recent_actions.append(RecentAction(
                        action_id=action_id, kind=kind, started_at=signal.at,
                        ended_at=signal.at, ok=ok))

        # Agent 自己的交互工具返回了：用户已经回到会话并完成操作。
        if ((state.waiting_action_id and action_id == state.waiting_action_id)
                or (state.waiting_kind == "input" and action_id)):
            state.waiting_episode = None
            state.waiting_escalated = False
            state.waiting_kind = ""
            state.waiting_action_id = None
            if state.light is Light.WAITING:
                state.light = Light.RUNNING
        if state.completion_due_at is not None:
            state.last_round = None
        state.completion_due_at = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)

        if ok:
            # 并行工具里只要有一个成功 outcome，就说明会话仍在推进。
            # 取消此前尚未确认的失败，避免把一次已恢复的命令错误报成
            # 整个会话「出事」。连续失败链保留，靠它识别真正的兜圈子。
            state.pending_failures.clear()
            if state.light is Light.ERROR:
                state.light = Light.RUNNING
        subagent = signal.subagent_id
        if subagent:
            state.subagent_seen[subagent] = signal.at
            if ok:
                state.subagent_fail[subagent] = 0
            else:
                state.subagent_fail[subagent] = (
                    state.subagent_fail.get(subagent, 0) + 1)
                state.subagent_kind[subagent] = kind

        key = (kind, subagent)
        # 同一模型请求可能同时写进转录 system error 与网关账本；不同来源
        # 在 5 秒内出现时只计一次，避免“出事了”被双份证据放大。
        if not ok and not action_id and kind == "模型请求":
            previous = state.last_model_failure
            if (previous is not None and abs(signal.at - previous[0]) <= 5.0
                    and previous[1] != signal.source_type):
                return []
            state.last_model_failure = (signal.at, signal.source_type)

        streak = state.ok_streak if ok else state.fail_streak
        streak[key] = streak.get(key, 0) + 1
        if ok:
            state.fail_streak[key] = 0
            state.pending_failures.pop(key, None)
            state.reported_incidents.discard(key)
            state.failure_notified.pop(key, None)
            state.failure_voice_at.pop(key, None)
            state.retry_reported = {item for item in state.retry_reported
                                    if item[0] != key}
            if state.light is Light.ERROR and not state.pending_failures:
                state.light = Light.RUNNING
            return []

        notices: list[Notice] = []
        streak_n = state.fail_streak.get(key, 0)
        loud = failure_is_loud(kind)
        if loud:
            # 轻度/中度：单次失败先保持当前灯，进入确认窗口。只有重度
            # 才立即标红；确认未恢复或显式重试升级在任意档位都会变红。
            if self._config.failure_profile == "heavy":
                state.light = Light.ERROR
            pending = state.pending_failures.get(key)
            if pending is None:
                state.pending_failures[key] = [signal.at, 1]
            else:
                pending[1] += 1

        # 空 kind 不知道是不是“同一步”，不能升级成兜圈子。
        if kind:
            for threshold in self._config.retry_escalate_at:
                marker = (key, threshold)
                if streak_n < threshold or marker in state.retry_reported:
                    continue
                state.retry_reported.add(marker)
                last = state.failure_notified.get(key)
                if (key in state.reported_incidents and last is not None
                        and signal.at - last < self._config.fail_coalesce_seconds):
                    continue
                state.light = Light.ERROR
                voice = self._failure_voice_allowed(state, key, signal.at)
                notice = self._emit(
                    state, signal.at,
                    role=Role.OUTCOME, light=Light.ERROR,
                    fingerprint=(f"retry|{state.agent}|{state.session}|{kind}|"
                                 f"{subagent}|{threshold}"),
                    headline=self._headline(state, "在兜圈子"),
                    detail=(f"{kind} 连续失败 {streak_n} 次，"
                            "它可能在原地打转" + _subagent_clause(state, kind, subagent)),
                    spoken=self._says(
                        state, f"在兜圈子，同一步连着失败 {streak_n} 次。"),
                    kind=kind,
                    voice_allowed=voice,
                )
                if notice is not None:
                    notices.append(notice)
                    state.reported_incidents.add(key)
                    state.failure_notified[key] = signal.at
                    if voice:
                        state.failure_voice_at[key] = signal.at
                        state.last_failure_voice_at = signal.at
        return notices

    def _failure_voice_allowed(self, state: SessionState,
                               key: tuple[str, str], at: float) -> bool:
        """同一 incident 只给一次语音资格；会话级冷却仍然生效。"""
        return (
            key not in state.failure_voice_at
            and (state.last_failure_voice_at == 0.0
                 or at - state.last_failure_voice_at
                 >= self._config.fail_coalesce_seconds)
        )

    def _confirm_failures(self, state: SessionState,
                          now: float) -> list[Notice]:
        """确认窗口过了还没恢复的失败，才发一条主通知。"""
        cfg = self._config
        notices: list[Notice] = []
        for key in sorted(state.pending_failures):
            kind, subagent = key
            first_at, count = state.pending_failures[key]
            if now - first_at < cfg.failure_confirm_seconds:
                continue
            del state.pending_failures[key]
            state.light = Light.ERROR
            # 同一 incident 已经报过“兜圈子”，不再补一条“出事了”。
            if key in state.reported_incidents:
                continue
            voice = self._failure_voice_allowed(state, key, now)
            notice = self._emit(
                state, now,
                role=Role.OUTCOME, light=Light.ERROR,
                fingerprint=f"fail|{state.agent}|{state.session}|{kind}|{subagent}",
                window=cfg.fail_coalesce_seconds,
                headline=self._headline(state, "出事了"),
                detail=f"{kind or '有一步'} 执行失败，它没自己恢复",
                spoken=self._says(state, "出事了，它没自己恢复。"),
                kind=kind,
                voice_allowed=voice,
            )
            if notice is not None:
                notices.append(notice)
                state.reported_incidents.add(key)
                state.failure_notified[key] = now
                if voice:
                    state.failure_voice_at[key] = now
                    state.last_failure_voice_at = now
        return notices

    def _wait_for_input(self, state: SessionState, at: float, *,
                        has_round: bool) -> None:
        """显式回合结束：立即显示等你输入，完成播报再等短静默确认。"""
        if state.light in (Light.ERROR, Light.STOPPED) or state.pending_failures:
            return
        if state.background_status in {
            BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
        }:
            state.completion_due_at = None
            state.completion_summary_expected = False
            self._clear_completion_summary(state)
            state.waiting_action_id = None
            state.waiting_episode = None
            state.waiting_escalated = False
            if state.background_status == BACKGROUND_ACTIVE:
                state.light = Light.RUNNING
                state.waiting_kind = ""
            else:
                state.light = Light.WAITING
                state.waiting_kind = "background"
            return
        state.light = Light.WAITING
        state.waiting_kind = "input"
        state.waiting_action_id = None
        state.waiting_episode = None
        state.waiting_escalated = False
        # 真实 Claude end_turn 会依次产生 boundary + waiting_input：前者
        # 已经设好 30 秒完成确认，后者只负责立即显示「等你输入」，不能把
        # 这个计时清空，否则会退回 boundary_round_seconds=600 秒。
        # 只有显式 boundary 才启动计时；单独的 waiting_input 不启动。
        if has_round:
            state.completion_due_at = at + self._config.completion_quiet_seconds
        self._apply_stage(state, waiting_stage(state.waiting_kind))

    def _on_boundary(self, state: SessionState, signal: Signal) -> list[Notice]:
        # 网关每一行成功请求都映射 turn_end；它不是 Claude 的回合结束，
        # 不能把会话切成“等你输入”或重置完成确认。
        if signal.source_type == "proxy_request_logs":
            # 网关成功请求说明模型调用已恢复；清掉同一请求尚未确认的
            # 失败和跨来源去重记忆，避免纯文字重试成功后补报「出事」。
            state.pending_failures.pop(("模型请求", ""), None)
            state.last_model_failure = None
            if state.light is Light.ERROR and not state.pending_failures:
                state.light = Light.RUNNING
            # 0 token 的认证 / 传输失败按 Agent 聚合在合成桶里；成功请求
            # 可能带另一个真实 session_id，必须跨桶清除这类失败，否则合成
            # 错误卡会在真实会话恢复后永远留着。
            transport = self._sessions.get(
                (signal.agent, transport_session(signal.agent)))
            if transport is not None and transport is not state:
                failed_at = (transport.last_model_failure[0]
                             if transport.last_model_failure else 0.0)
                if not failed_at or signal.at >= failed_at:
                    transport.pending_failures.pop(("模型请求", ""), None)
                    transport.last_model_failure = None
                    transport.reported_incidents.discard(("模型请求", ""))
                    transport.failure_notified.pop(("模型请求", ""), None)
                    transport.failure_voice_at.pop(("模型请求", ""), None)
                    if not transport.pending_failures:
                        self._sessions.pop(
                            (signal.agent, transport_session(signal.agent)), None)
            return []
        if signal.subagent_id:
            # 子代理也写 end_turn，但它不代表父会话在等用户输入。
            state.subagent_seen[signal.subagent_id] = signal.at
            kind = str(getattr(signal, "kind", "") or "").strip()
            if kind:
                state.subagent_activity_kind[signal.subagent_id] = kind[:80]
            return []
        if (state.round_actions <= 0 and state.last_round is not None
                and abs(signal.at - float(state.last_round[3])) <= 0.001):
            # 同一结束边界的重复记录：没有新动作，不是新回合。不能在这里
            # 清掉已识别正文的摘要等待，否则候选稍后会被当成跨回合丢弃。
            return []
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        # 「间隔不够就不说」那道闸**不在这里**，在 ``_settle_finished_round``
        # （按 ``last_event_at`` 安静多久判）。理由不变：低于
        # ``boundary_round_seconds`` 的"跑完了"是噪音，不是进度。

        # 这一轮结束了：还没闭环的动作是孤儿，别让它们在超时后
        # 变成"未回包"假警报——那一轮已经翻篇了。
        # **这几行与"要不要播"无关**：状态清扫永远做，通知可以不放。
        state.open_actions.clear()
        state.waiting_episode = None
        state.waiting_escalated = False

        # 一个工具调用都没有的一轮（纯文字回合）**不算一轮，也不播**。
        #
        # 2026-11-27 真机抓到：15:58:28 播了一条
        # 「claude-code 这一轮跑完了，共 0 步。」——那一轮零个工具调用，
        # 这句话不传递任何信息，而它每次纯文字回合都会响一次。
        # 用户对这一条的原话是「别让我麻木」：一个确定性噪音源，
        # 每响一次就把真正有内容的那几条往下推一分。
        #
        # **rounds 也不递增**：否则"第 N 轮"会把空轮也算进去，
        # 下一个有内容的通知会说"第 5 轮"而用户只见过 3 条。
        # 判据从 state.actions 改成本轮步数：网关行也是 boundary，而它不带来
        # 任何工具调用。按累计 actions 判时这道门永远开着——于是每个网关请求
        # 都算"一轮"，rounds 被撑到 703（真机：694 行网关记录）。
        state.expected_task = ""
        if state.round_actions <= 0:
            # 纯文字回合也显示等你输入，但不播“共 0 步”。
            self._wait_for_input(state, signal.at, has_round=False)
            return []

        state.rounds += 1

        # 类别与次数只保留为内部诊断事实，不再进入普通完成通知或任务卡。
        ranked = sorted(state.round_kinds.items(),
                        key=lambda kv: (-kv[1], kv[0]))

        # **只记账，不设灯、不发通知**——那一轮结束了不等于任务结束了。
        #
        # 2026-11-27 真机：每一轮结束都发一条「这一轮跑完了」并把灯设成 IDLE，
        # 结果用户还在跑的时候 Yui 说「已经跑完闲着啦」。用户原话：
        # 「不可能跑完一条你就死了，需要整体跑完才算结束」。
        #
        # Claude Code 不发射「任务结束」这种事件，唯一能用的判据是
        # **会话安静下来了**。而 boundary_round_seconds 的配置语义本来就是
        # 「两轮之间安静这么久算上一轮结束了」（见 config.example.toml）
        # ——门槛是现成的，不用另立一个。
        #
        # 通知由 _tick_one 的安静过渡发，见那儿。``ranked`` 是 ``sorted()``
        # 出来的新 list，清 round_kinds 不影响它；快照只供内部诊断与恢复。
        state.last_round = (state.rounds, state.round_actions, tuple(ranked),
                            signal.at)
        state.round_kinds = {}
        state.round_actions = 0
        self._wait_for_input(state, signal.at, has_round=True)
        return []

    def _on_waiting(self, state: SessionState, signal: Signal) -> list[Notice]:
        if signal.subagent_id:
            state.subagent_seen[signal.subagent_id] = signal.at
            kind = str(getattr(signal, "kind", "") or "").strip()
            if kind:
                state.subagent_activity_kind[signal.subagent_id] = kind[:80]
            return []
        kind = signal.waiting_kind or "approval"
        if kind == "input":
            self._wait_for_input(state, signal.at, has_round=False)
            return []
        if state.waiting_episode is not None and state.waiting_kind == kind:
            return []
        state.waiting_episode = signal.at
        state.waiting_escalated = False
        state.waiting_kind = kind
        state.waiting_action_id = signal.waiting_action_id
        state.completion_due_at = None
        state.completion_summary_expected = False
        self._clear_completion_summary(state)
        state.light = Light.WAITING
        self._apply_stage(state, waiting_stage(kind))
        if kind in CARD_ONLY_WAITING_KINDS:
            return []
        if kind == "question":
            headline = self._headline(state, "有问题等你回答")
            detail = f"请回到 {agent_display(state.agent)} 回答它的问题"
            spoken = self._says(state, f"有问题等你回答，回到 {agent_display(state.agent)} 吧。")
        else:
            headline = self._headline(state, "在等你")
            detail = signal.reason or "它停在那儿，需要你处理才能继续"
            spoken = self._says(state, "在等你，它停住了。")
        notice = self._emit(
            state, signal.at,
            role=Role.WAITING, light=Light.WAITING,
            fingerprint=(f"wait|{state.agent}|{state.session}|{kind}|"
                         f"{signal.waiting_action_id or ''}"),
            headline=headline,
            detail=detail,
            spoken=spoken,
        )
        return [notice] if notice is not None else []

    # ── 共用 ─────────────────────────────────────────────────────────────

    def _who(self, state: SessionState) -> str:
        """普通视图只显示项目短名；完整路径留在面板详情与诊断信息里。"""
        text = str(state.workspace or "").strip().replace("\\", "/")
        name = text.rsplit("/", 1)[-1].strip() if text else ""
        return name or state.agent

    def _headline(self, state: SessionState, text: str) -> str:
        """Project name stays secondary; Agent attribution is always first."""
        who = self._who(state)
        project = "" if who == state.agent else who
        body = f"{project} {text}" if project else str(text)
        return with_agent_prefix(state.agent, body)

    def _says(self, state: SessionState, what: str) -> str:
        """给 Yui 念的那一句里的**主语**。只要 agent 名，不要路径。

        ``_who`` 优先给 workspace，那是给**眼睛**的——2026-11-26 真机证明
        路径念出来是灾难（用户原话：「特别是直接读路径，那个更不应该」）。
        所以语音侧另走一份：只有 agent 名，最多加一句它自己的话。

        ``what`` 是那句自己的话，**调用方负责保证它短、没有路径、没有 UUID**。

        中间那个空格是**刻意的**：agent 名（`claude-code`）和后面的中文之间
        没有分词，TTS 会把两者粘成一个词——0.6.21 出包前跑了一遍原句预览，
        打出来是「claude-code出事了」，才补上。``_spoken_line``（跑完那条）
        一直有这个空格，两边要对上。
        """
        who = state.agent or "它"
        return f"{who} {what}"

    def _emit(self, state: SessionState, at: float, *, role: Role,
              light: Light, fingerprint: str, headline: str, detail: str,
              kind: str = "", window: float | None = None,
              spoken: str = "", voice_allowed: bool = True,
              log_content: bool = True) -> Notice | None:
        """构造一条通知，过三道闸：默认开关、指纹去重。

        返回 None 表示"这条不该开口"。**三道闸任何一道挡住都返回 None**，
        调用方不许自己判断——否则去重逻辑会散到各处，然后某处漏掉。

        ``spoken`` 是给 Yui 念的那一句（见 ``Notice.spoken``）。空表示
        "没有专门的口语句"，调用方退回 headline。
        """
        if not (notify_enabled(role) or role in self._config.extra_notify_roles):
            return None

        previous = state.fingerprints.get(fingerprint)
        if previous is not None:
            span = window if window is not None else self._config.fail_coalesce_seconds
            if at - previous < span and voice_allowed:
                return None

        state.fingerprints[fingerprint] = at
        return Notice(
            role=role, light=light,
            agent=state.agent, session=state.session,
            who=self._who(state),
            workspace=state.workspace,
            headline=headline, detail=detail,
            at=at, fingerprint=fingerprint, kind=kind,
            spoken=spoken, voice_allowed=voice_allowed,
            log_content=log_content,
        )


#: 哪些角色算"真实活动"。**boundary 不算**——它是"这一轮交接了"的记账，
#: 不是"干了什么"；而网关每一行都映射成它（见 SessionState.last_activity_at）。
#: 把 boundary 排除在外，后台收尾请求就推不动静音判据。
_ACTIVITY_ROLES = frozenset({Role.ACTIVITY, Role.ACTION, Role.OUTCOME})

_HANDLERS = {
    Role.ACTIVITY: ProgressTracker._on_activity,
    Role.ACTION: ProgressTracker._on_action,
    Role.OUTCOME: ProgressTracker._on_outcome,
    Role.BOUNDARY: ProgressTracker._on_boundary,
    Role.WAITING: ProgressTracker._on_waiting,
}


#: 能进语音台的 agent 名。**白名单，不是黑名单**。
#:
#: 2026-11-28 注入面窄修。agent 名从转译文件里读出来，只过了
#: "非空 / 不太长 / 无控制字符"三重校验——没有字符集约束。它会原样进
#: ``_spoken_line`` 的台词，而台词进 ``read_instruction`` 的指令区，
#: 那一轮**已确认带工具权限**。所以这里再加一道：agent 名本来就是
#: ``[A-Za-z0-9_.\- ]`` 这一档，出现别的直接弃用。
#:
#: 白名单而不是黑名单的理由：黑名单只能列已知的坏字符，
#: 而这一档的价值恰在于"只放行认得出来的那种"。
_SPEAKABLE_NAME_RE = re.compile(r"[A-Za-z0-9_.\- ]+")


def _spoken_line(agent: str, text: str = "停下来了，等你看看。") -> str:
    """给 Yui 念的短状态句。**只带 agent 名，不带路径、工具名或次数**。

    agent 名来自转译文件，仍按不可信输入处理：只允许白名单字符，不合格
    就退回“它”。完成通知不再根据工具统计生成语义。
    """
    who = agent if _SPEAKABLE_NAME_RE.fullmatch(agent or "") else "它"
    line = " ".join(str(text or "").split()) or "停下来了，等你看看。"
    if not line.endswith("。"):
        line += "。"
    return f"{who} {line}"


def _elapsed(seconds: float) -> str:
    """「4 分 12 秒」这种。不到一分钟就说「不到 1 分钟」。"""
    total = max(0, int(seconds))
    if total < 60:
        return "不到 1 分钟"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {secs} 秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} 小时 {minutes} 分"


def notices_to_lines(notices: Iterable[Notice]) -> list[str]:
    """把通知摊成行。测试与调用方共用，免得各写一份格式。"""
    lines: list[str] = []
    for notice in notices:
        lines.extend(notice.lines())
    return lines
