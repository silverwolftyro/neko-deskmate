"""Pending approval records and their public snapshot projection.

This leaf module owns one approval record.  It does not own the Gateway lock,
HTTP service, pending registry, or SDK interactions.
"""

from __future__ import annotations

import threading
from typing import Any

from .approval_cards import APPROVE_DENY, _target_is_opaque
from .approval_request import ApprovalRequest
from .approval_store import (
    DECIDED_BY_EXPIRED,
    DECIDED_BY_HOST_TIMEOUT,
    AuditRecord,
    _iso,
)
from .commands import (
    DEFAULT_ACTION_CLASS,
    DEFAULT_RISK_SEVERITY,
    TIER_UNKNOWN,
    action_phrase,
    command_length,
)
from .dry_run import is_git_clean_dry_run as _is_git_clean_dry_run


class PendingApproval:
    """一条审批记录。

    ``decided_by`` 为 None 表示还没决定（pending）；有值表示已了结。
    了结不等于删除——记录按 ``retention_seconds`` 保留，供事后查。

    ``auto`` 为 True 表示这条是 L2 在用户授权下自动放行的：它**不该弹卡片**
    （自动放行还要人点就失去意义），只要一条 blind 通知 + 一条审计。
    """

    def __init__(self, request: ApprovalRequest) -> None:
        self.request = request
        self.event = threading.Event()
        self.decision: str | None = None       # allow / deny，仅用户或 L2 能填
        self.decided_by: str | None = None
        #: 计划审核选项；普通审批为空。
        self.decision_option: str = ""
        self.permission_mode: str = ""
        self.card_id: str | None = None
        self.card_announced = False
        # 风险、规则命中与**动作类别**：建请求时就由 L0 定好。
        # 类别是独立于规则名的一维，门控与红条都只认它（规格 §16.3 C3）。
        self.severity: str = DEFAULT_RISK_SEVERITY
        self.rule: str = ""
        self.action_class: str = DEFAULT_ACTION_CLASS
        # **目标档位**（B2）：recoverable / normal / extreme / unknown。
        # severity 与 action_class 都由它推出来，但推不回去——normal 与 unknown
        # 都落 warn/recoverable，红字计数却要分开算，所以单独存一份。
        self.risk_tier: str = TIER_UNKNOWN
        # L2 决定时填。
        self.judge_model: str = ""
        self.judge_reason: str = ""
        # B9：自动审查档判出的风险档（low / medium / high）。
        # 空 = 这条路没走过。审计要能看出"凭什么放行的"——
        # 只写"模型说允许"不够，得写它判的是哪一档。
        self.review_risk: str = ""
        # 生效中的授权（"v1:ai_judgement,auto_decide by=user"）——L2 审计要能
        # 追溯到"是谁授权的"，不能只写"AI 决定的"。
        self.authorization: str = ""
        # 同一件事的**人话版**，给卡片与通知用。审计要精确到配置键名，
        # 用户屏幕上不能出现键名（C5 同类缺陷）——两个字段各管一头，
        # 谁也不许替谁说话。
        self.authorization_card: str = ""
        # L2 自动放行标记 + 通知是否已发。
        self.auto = False
        self.auto_announced = False
        # B9/P1：**正在等审查结果**。这期间不建卡片——建了就得带
        # 「允许 / 拒绝」两个按钮，而结果可能是自动放行，那一屏按钮
        # 等于请用户点一个已经决定完的动作（真机实测到的竞态：
        # 建卡 tick 1s vs 审查 1-2s，卡先弹出来）。
        # 审查结束（无论放行还是转人工）都会清掉它。
        self.reviewing = False
        # 已经进内存的审计行。投递失败时要把它改成最终状态（见 note_host_timeout）。
        self.audit_entry: AuditRecord | None = None
        # 这一条拿到的模型建议。**只给「这是什么」卡用**——主卡只显示结论行，
        # 理由与依据按规格 P3 折叠进解释卡，不让它们干扰扫读。
        self.advice: dict[str, str] = {}
        # 「这是什么」说明卡的 id。它是**追加**的一条新消息，不占审批卡
        # （2026-11-22 真机反馈：原来解释卡替换审批卡，按钮全没了）。
        # 记下 id 是为了重复点时更新同一张，而不是越点越多。
        self.explain_card_id: str | None = None
        # 统一命令事实快照；分类、卡片、Hub 与解释复核共用，不重复解析。
        self.analysis: Any | None = None
        #: 检查时唯一目标不存在。只用于展示，不改变风险档位与门控。
        self.target_missing: bool = False

    @property
    def uncertain(self) -> bool:
        return self.analysis is not None and not self.analysis.certain

    @property
    def uncertainty_reasons(self) -> tuple[str, ...]:
        return tuple(getattr(self.analysis, "reasons", ()) or ())

    @property
    def key(self) -> tuple[str, str]:
        return (self.request.session_id, self.request.request_id)

    def is_pending(self) -> bool:
        return self.decided_by is None

    def settled(self) -> bool:
        return self.decided_by is not None

    def needs_card(self) -> bool:
        """该建卡片吗。**审查结果出来之前不算**（P1）。"""
        return self.card_id is None and not self.settled() and not self.auto and not self.reviewing

    def needs_announce(self) -> bool:
        return self.card_id is not None and self.settled() and not self.card_announced

    def as_dict(self) -> dict[str, Any]:
        """pending_list 的一行。"""
        return {
            "request_id": self.request.request_id,
            "session_id": self.request.session_id,
            # agent 一并给出：轮询循环要拿 (agent, session) 去匹配进度状态机的
            # 会话桶（桶键必须带 agent，否则两个 Agent 撞同一个 session id 会互相
            # 污染）。放在这里而不是让调用方硬编 "claude-code"——那是一条看不见的
            # 耦合，中继哪天按来源分流就断了。
            "agent": self.request.agent,
            "tool_use_id": self.request.tool_use_id,
            # P1c：这一条最终**工具没有跑**吗。到期没人点、回填被断开 =
            # 我们没把"允许"送出去，宿主回退到它自己的原生权限流程；
            # 用户点拒绝 = 明确不让跑。两种情况工具都没跑，紧随其后那条
            # tool_result is_error 是**我们自己造成的**，不该记成 Agent 故障
            # （2026-11-24 真机：三条「出事了」全是这么来的）。
            # 允许（用户点 / L2 自动放行）之后工具真的跑了，它的失败是真实失败。
            "tool_did_not_run": (
                self.decided_by in (DECIDED_BY_EXPIRED, DECIDED_BY_HOST_TIMEOUT)
                or self.decision == APPROVE_DENY),
            "tool_name": self.request.tool_name,
            "tool_summary": self.request.tool_summary,
            "plan": self.request.plan,
            "decision_option": self.decision_option,
            "actions": ([action_phrase(fact) for fact in self.analysis.actions
                         if fact.known] if self.analysis is not None else []),
            # **完整命令**的字数，不是摘要的字数（2026-11-28 B 条）。
            # HUD 那个一键放行面只显示前 ``COMMAND_DISPLAY_MAX`` 字，
            # 不告诉用户"你没看全"就是请他在信息不全的情况下点"允许"。
            # 与卡片、播报共用 ``commands.command_length``——同一个数字。
            "command_length": command_length(self.request.full_command),
            "working_directory": self.request.working_directory,
            "created_at": self.request.received_at,
            "created_time": _iso(self.request.received_at),
            "state": "pending" if self.is_pending() else "settled",
            "risk": self.severity,
            "rule": self.rule,
            "action_class": self.action_class,
            "uncertain": self.uncertain,
            "uncertainty_reasons": list(self.uncertainty_reasons),
            "target_missing": self.target_missing,
            "dry_run": _is_git_clean_dry_run(self.request.full_command, self.analysis),
            "opaque_target": _target_is_opaque(self.analysis),
            "decision": self.decision,
            "decided_by": self.decided_by,
            "auto": self.auto,
        }
