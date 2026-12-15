"""审批持久化 schema 与文件 I/O。

Gateway 继续持有锁、内存记录和事务顺序；本模块只提供无状态 schema、脱敏与
磁盘读写 helper，不反向依赖 approval。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from .approval_cards import AUTHORIZATION_VERSION, scope_text
from .events import AGENT_CLAUDE_CODE
from .hooksetup import atomic_write_json
from .redact import redact

# decided_by 的取值。
DECIDED_BY_USER = "user"                # 用户点了 → 回填
DECIDED_BY_EXPIRED = "expired"          # 我们先到期 → **不回填、不记成拒绝**
DECIDED_BY_HOST_TIMEOUT = "host_timeout"  # 连接被宿主断开 → **不回填**
DECIDED_BY_TERMINAL = "terminal"      # Agent 终端 / 原生流程已处理 → 同步卡片
DECIDED_BY_AI = "ai"                    # L2 自动放行 → 回填，但必须可审计
DECIDED_BY_RULE = "rule"                  # 用户点过「始终允许/这件事里都允许」→ 回填
# 只出现在 kind="authorization" 的审计行上：那是"谁确认了授权"，
# 不是一次审批决定。决定类的 decided_by 永远只有上面几个值。
DECIDED_BY_AUTHORIZATION = "authorization"


# 审计文件的落盘滚动阈值（字节）。审计行含已脱敏的命令摘要，只追加不轮转的
# 话长期运行会无限涨，所以按大小滚动：超了就把当前文件改名成 ``.1``
# （覆盖旧备份）再写新的。只留「当前 + 一个 .1」两份——和内存条数上限
# 同一个取舍：查不了那么远，磁盘也不能被日志吃光。
AUDIT_FILE_MAX_BYTES = 1024 * 1024   # 1 MB


class AuthorizationRecord(BaseModel):
    """用户对 L1/L2 的显式授权确认。

    写在磁盘上，插件重启后恢复——恢复的不是"自动开启"：配置里
    ``ai_judgement=false`` / ``auto_decide="off"`` 时，授权记录在手也不会有
    任何动作。它只是避免重启把用户已经做过的确认吞掉。
    """

    version: int = AUTHORIZATION_VERSION
    scopes: tuple[str, ...] = ()
    confirmed_at: float = Field(default_factory=time.time)
    confirmed_by: str = Field(default="user")
    note: str = Field(default="")

    def as_audit_text(self) -> str:
        """审计里的授权溯源：版本 + 范围 + 谁签的字。

        **这一版给审计用**：键名（``ai_judgement``）在审计里是有用的
        精确信息，事后对账要靠它。卡片上看的是 ``as_card_text``——
        同一个事实的两种写法，别混用。
        """
        return f"v{self.version}:{','.join(self.scopes) or '-'} by={self.confirmed_by}"

    def as_card_text(self) -> str:
        """卡片上的授权溯源：同一件事的人话版。

        结果卡上原来直接印 ``as_audit_text()``，于是用户看到
        「授权 v1:ai_judgement,auto_decide by=user」——那是在让用户
        猜配置键名（C5 同类缺陷）。审计要精确，卡片要能读。
        """
        return f"{scope_text(tuple(self.scopes))}（v{self.version} 已确认）"

    def as_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "scopes": list(self.scopes),
            "confirmed_time": _iso(self.confirmed_at),
            "confirmed_by": self.confirmed_by,
            "note": self.note,
        }


def load_authorization(path: Any) -> AuthorizationRecord | None:
    """从磁盘恢复授权确认。文件不存在/读不懂/校验不过都当没有——不猜。"""
    if path is None:
        return None
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return AuthorizationRecord.model_validate(raw)
    except ValidationError:
        return None


class AuditRecord(BaseModel):
    """一条审计行。每次决定都写一条，含 L2 的授权溯源、模型与理由。"""

    # kind = decision（一次审批决定）| authorization（一次授权确认）。
    # 两者共用一张表：授权是决定的依据，拆开就查不到"这条自动放行凭的是什么"。
    kind: str = Field(default="decision")
    ts: float = Field(default_factory=time.time)
    request_id: str = ""
    session_id: str = ""
    # 来源 Agent（2026-11-29 F 批）。**为什么必须有**：接 Codex 的 hooks 之后，
    # 同一个 `/hook/permission` 会收到别家 Agent 的请求，而审计原来是唯一能
    # 回答"刚才放行了什么"的地方——现在 CC 与 Codex 的记录混在一张表里，
    # 分不清哪条是谁的，事后对账就断了。
    #
    # 注意这与 ``session_id`` 不是一回事：session_id 只在一家 Agent 内部唯一，
    # 两家的 uuid 空间毫无关系。而 ``ProgressTracker`` 的桶键本来就是
    # ``(agent, session)`` 两元组——审计少这一维，等于比状态机还粗。
    #
    # 默认 ``claude-code`` 而不是空：CC 那条路是老路径，历史行没有这个字段，
    # 用默认值填空比留空串好读（空串会被 ``as_dict`` 显示成 "-"，
    # 而"没有来源"和"来源是 CC"是两件不同的事）。
    agent: str = Field(default=AGENT_CLAUDE_CODE,
                       description="来源 Agent：claude-code / codex / …")
    tool_summary: str = ""
    decision: str | None = Field(default=None, description="allow / deny；None = 没发决定")
    decided_by: str = Field(description="user / ai / expired / host_timeout；授权行为 authorization")
    model: str = Field(default="", description="给出该决定的模型；空 = 非模型决定")
    reason: str = Field(default="", description="一句话理由")
    rule: str = Field(default="", description="命中的 L0 规则；空 = 未命中")
    severity: str = Field(default="", description="L0 风险档")
    action_class: str = Field(
        default="", description="动作类别：recoverable / irreversible；空 = 未涉及")
    authorization: str = Field(default="", description="生效中的授权溯源；空 = 未涉及授权")
    # 模型建议被风险档压掉时的那句说明（2026-11-22 A 批 A2）。
    # **必须落审计**：卡片上只看得到"无法判断"，看不到"模型本来想说 allow"——
    # 而事后复盘时这两者的差别很大（一个是模型含糊，一个是模型说反了）。
    advice_note: str = Field(default="", description="模型建议与风险档的冲突说明；空 = 无冲突")
    # B9：自动审查档给出的风险档。**只有自动放行时才非空**——
    # 它是"凭什么放行"的一部分，与 decision/model/reason 并列。
    review_risk: str = Field(default="", description="自动审查档判出的风险档；空 = 未走该档")
    uncertain: bool = Field(default=False, description="命令是否存在解析不确定性")
    uncertainty_reasons: tuple[str, ...] = Field(
        default=(), description="解析不确定性原因码")

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ts": self.ts,
            "time": _iso(self.ts),
            "request_id": self.request_id,
            "session_id": self.session_id,
            "agent": self.agent or AGENT_CLAUDE_CODE,
            # tool_summary 里带命令原文，**这里是原文**：审计列表是给用户
            # 自己对账看的，看不清当时放行了什么就没法对账（与卡片同理）。
            # 落盘那一份由 ``audit_row_for_disk`` 脱敏——两件事分开做，
            # 因为"用户要看全文"和"磁盘不许留密钥"是两个方向的要求。
            "tool_summary": self.tool_summary,
            "decision": self.decision,
            "decided_by": self.decided_by,
            "model": self.model or "-",
            "reason": self.reason,
            "rule": self.rule or "-",
            "severity": self.severity or "-",
            "action_class": self.action_class or "-",
            "authorization": self.authorization or "-",
            "advice_note": self.advice_note or "-",
            # B9：自动审查档的风险档。空 = 没走那条路（用 "-" 与其他空值一致）。
            "review_risk": self.review_risk or "-",
            "uncertain": self.uncertain,
            "uncertainty_reasons": list(self.uncertainty_reasons),
        }

    def as_text(self) -> str:
        note = f" | {self.advice_note}" if self.advice_note else ""
        uncertainty = (f" | uncertain={','.join(self.uncertainty_reasons)}"
                       if self.uncertainty_reasons else "")
        return (f"{_iso(self.ts)} | {self.kind} | {self.decision or '无决定'} | "
                f"by={self.decided_by} | rule={self.rule or '-'} | "
                f"class={self.action_class or '-'} | "
                f"auth={self.authorization or '-'} | model={self.model or '-'} | "
                f"agent={self.agent or AGENT_CLAUDE_CODE} | "
                f"req={self.request_id or '-'} | "
                f"session={self.session_id or '无'} | {self.tool_summary}"
                f" | {self.reason}{note}{uncertainty}")


def audit_row_for_disk(entry: AuditRecord) -> dict[str, Any]:
    """审计行的**落盘版**：每个字符串字段都过一遍脱敏。

    A 批 A4 第 4 条。审计是唯一一份"用户没点也会落盘"的记录（到期同样
    写一行），所以它的泄露面比日志还大——``tool_summary`` 里带着命令
    原文，命令里就可能带着 ``GITHUB_TOKEN=…``。

    刻意只在这一层脱敏：``as_dict`` / ``as_text`` 保持原文，因为用户
    在 ``audit_list`` 里要看全文才能对账。把脱敏塞进 ``as_dict`` 会让
    用户自己的屏幕也变成马赛克，而那是另一种失败。
    """
    row = entry.as_dict()
    for key, value in row.items():
        if isinstance(value, str):
            row[key] = redact(value)
    return row


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(float(epoch), tz=timezone.utc).isoformat()


# decided_by → stats() 里的计数字段名。**user 有两个字段**（allow / deny），
# 所以不能只按 decided_by 查表，得连 decision 一起看（见 _count_field）。
_COUNT_FIELDS = {
    DECIDED_BY_AI: "stats_ai",
    DECIDED_BY_EXPIRED: "stats_expired",
    DECIDED_BY_HOST_TIMEOUT: "stats_host_timeout",
    DECIDED_BY_TERMINAL: "stats_terminal",
}


def append_audit_row(path: Path, entry: AuditRecord) -> None:
    """追加一条已脱敏审计行；父目录创建与轮转由调用方按原顺序负责。"""
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(audit_row_for_disk(entry),
                                ensure_ascii=False) + chr(10))


def rotate_audit_file(path: Path, logger: Any) -> None:
    """当前审计文件超过阈值就改名成 ``.1``，再由调用方写新文件。"""
    try:
        size = path.stat().st_size
    except OSError:
        return
    if size <= AUDIT_FILE_MAX_BYTES:
        return
    backup = path.parent / (path.name + ".1")
    path.replace(backup)
    logger.info(
        "审计文件已达 {} 字节，轮转为 {}，后续写入新文件",
        AUDIT_FILE_MAX_BYTES, backup.name,
    )


def persist_authorization(path: Path, record: AuthorizationRecord) -> None:
    """原子写入授权确认；失败由 Gateway 包装层按原语义记录。"""
    atomic_write_json(path, record.model_dump())
