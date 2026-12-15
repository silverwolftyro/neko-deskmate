"""设置面板的状态计算。**纯函数**——所有输入由调用方（插件方法）喂进来，
这里不碰文件系统、不读配置、不问审批服务。可单测，也不需要宿主。

设计约束（来自 `05-任务与实验/TASK-2026-11-25-设置面板.md`）：

- 面板是**控制面**，不是观测面。所以这里不给实时事件流，只给
  「需要你注意」+「最近几条」两个有限的列表。
- **宁少不猜**。取不到的值就不放进 state，让面板显示"未知"，
  而不是塞一个看起来像数据的占位符。
"""

from __future__ import annotations

from typing import Any

from .agent_identity import with_agent_prefix

# 「正在观测的会话」最多列几个。同上。
SESSION_LIMIT = 8
# 最近审批记录最多列几条。
APPROVAL_LIMIT = 5
# 「最近发生」整份列表的上限。审批与被 B11 压掉的播报**混排**后一起截断——
# 用户要的是"刚才发生了什么"，不是"刚才弹了几张卡"。
LOG_LIMIT = 20
# B11 压掉播报的痕迹最多取几条（插件侧 deque 也是这么大）。
REVIEW_LOG_LIMIT = 20


def _short(session: str) -> str:
    return session[:8] if session else ""


def build_panel_state(
    *,
    running: bool,
    hook: dict[str, Any],
    roots: list[str],
    api_key_set: bool,
    model_status: dict[str, Any] | None = None,
    notifications: dict[str, Any] | None = None,
    auto_review_enabled: bool,
    broadcast_review_stats: dict[str, int] | None = None,
    authorized_scopes: list[str],
    explain_verbosity: str,
    explain_include_context: bool = False,
    warning_emphasis: str,
    warning_first_n: int,
    speak: bool = False,
    sessions: list[dict[str, Any]],
    approvals: list[dict[str, Any]],
    approval_stats: dict[str, int] | None = None,
    review_log: list[dict[str, Any]] | None = None,
    now: float,
    agents: list[dict[str, Any]] | None = None,
    agent_sessions: dict[str, list[dict[str, Any]]] | None = None,
    external_events: dict[str, int] | None = None,
    dsh_observer: dict[str, Any] | None = None,
    input_guard: list[dict[str, Any]] | None = None,
    security_alerts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """把插件的内部状态压成面板要的那一份。

    ``hook`` 是 ``hookhealth.HookHealth.as_dict()`` 的结果。
    ``sessions`` / ``approvals`` 由调用方从 tracker / approval 快照转换，
    这里只做裁剪与排序，不重新解释它们的含义。
    ``agents`` 是 ``discovery.discover_agents()`` 的结果（``as_dict`` 后的），
    缺省 ``None`` 表示调用方没做发现——面板据此不渲染那张卡，
    而不是渲染一个空的"没检测到 Agent"吓唬人。
    ``agent_sessions`` 是 ``agent id → 会话行``，由
    ``adapters/sessions.py`` 盘出来。与上面的 ``sessions`` **不是一回事**：
    那个来自事件流水线（插件启动后的新事件），这个来自磁盘/数据库
    （本机实际有哪些会话）。两条路的事实互相独立，不许互相冒充。
    """
    attention: list[dict[str, Any]] = []

    if not running:
        attention.append({
            "ts": now,
            "tone": "danger",
            "title": "插件已停止",
            "detail": "面板上的按钮点不动，观测也停了。"
                      "在插件管理器里启动它。",
            "action": None,
        })

    # hook 的问题排在 roots 前面：它让整个审批功能失效，后果更硬。
    if hook.get("state") not in (None, "ok"):
        attention.append({
            "ts": now,
            "tone": hook.get("tone", "danger"),
            "title": hook.get("title", "审批功能有问题"),
            "detail": hook.get("detail", ""),
            "action": hook.get("action"),
        })

    guard_hook = hook.get("input_guard")
    if isinstance(guard_hook, dict) and guard_hook.get("state") not in (None, "ok"):
        attention.append({
            "ts": now,
            "tone": guard_hook.get("tone", "danger"),
            "title": guard_hook.get("title", "输入防护未连接"),
            "detail": guard_hook.get("detail", ""),
            "action": guard_hook.get("action"),
        })

    alert_rows = list(security_alerts or [])
    if alert_rows:
        attention.append({
            "ts": now,
            "tone": "danger",
            "title": f"安全告警：{len(alert_rows)} 条需你知晓",
            "detail": "请到「喵能力任务」查看；「已知晓」只关闭提醒，不代表操作已执行、已停止或已修复。",
            "action": None,
        })

    guard_rows = list(input_guard or [])
    if guard_rows:
        pending = sum(row.get("state") == "pending" for row in guard_rows)
        active = sum(row.get("state") in {"active", "unconfirmed"} for row in guard_rows)
        attention.append({
            "ts": now,
            "tone": "danger",
            "title": f"键鼠接管防护：{len(guard_rows)} 条未结束警示",
            "detail": (
                f"{pending} 条等待当场授权，{active} 条接管中或结束状态未确认。"
                "请到「喵能力任务」查看；没有可信停止确认时不会宣称已停止。"
            ),
            "action": None,
        })

    if not roots:
        attention.append({
            "ts": now,
            "tone": "warning",
            "title": "没声明你自己的目录",
            "detail": "高危通知的主语会显示「发起者未知」——不是插件坏了，"
                      "是它不知道该不该说「你自己开的」。在「设置」页声明"
                      "你常开会话的目录即可。",
            "action": None,
        })

    if speak and not api_key_set:
        attention.append({
            "ts": now,
            "tone": "warning",
            "title": "猫娘复述已开启但缺模型密钥",
            "detail": "配置还开着，但没有可用模型连接，所以只会出文字。"
                      "在「AI 解释（可选）」里填 key，或关闭猫娘复述。",
            "action": None,
        })

    if auto_review_enabled and not api_key_set:
        attention.append({
            "ts": now,
            "tone": "warning",
            "title": "自动审查已启用但缺模型密钥",
            "detail": "配置还开着，但没有可用模型连接，所以不会送审。"
                      "在「AI 解释（可选）」里填 key，或关闭自动审查。",
            "action": None,
        })

    # 自动审查开了但没签字：这个状态必须显式，不能静默失效
    # （配置开成 true 而功能不生效，用户会以为面板的开关是坏的）。
    if auto_review_enabled and "auto_review" not in authorized_scopes:
        attention.append({
            "ts": now,
            "tone": "danger",
            "title": "自动审查已启用但未确认授权",
            "detail": "配置里开着，但你还没在「确认授权」里签过字，"
                      "所以它不会替你放行任何东西。去签字，或者关掉它。",
            "action": "approval_authorize",
            "action_scopes": "auto_review",
        })

    final_reply_mode = str((notifications or {}).get("final_reply_mode") or "off")
    final_reply_signed = "final_reply_cloud" in authorized_scopes
    completion_enabled = bool((notifications or {}).get("final_reply_completion"))
    if final_reply_mode == "info" and not api_key_set:
        attention.append({
            "ts": now,
            "tone": "warning",
            "title": "最终回复解读已开启但缺模型密钥",
            "detail": "信息优先需要 key 才能生成解读；当前不会读取或外发最终回复。"
                      "请在「AI 解释（可选）」里填 key，或切回关闭 / 隐私优先。",
            "action": None,
        })
    elif (final_reply_mode == "info"
          and not final_reply_signed):
        attention.append({
            "ts": now,
            "tone": "danger",
            "title": "最终回复解读还未确认云端授权",
            "detail": "信息优先只会在你签字后读取脱敏的用户可见最终回复，"
                      "并发送到配置的模型端点；不发送隐藏思维链、工具输出或审批数据。",
            "action": "approval_authorize",
            "action_scopes": "final_reply_cloud",
        })

    if completion_enabled and (
            final_reply_mode != "info" or not api_key_set
            or not final_reply_signed
            or not bool((notifications or {}).get("boundary_notify", True))):
        attention.append({
            "ts": now,
            "tone": "danger" if not final_reply_signed else "warning",
            "title": "完成播报摘要已开启但当前不会生效",
            "detail": "需要信息优先、模型 key、final_reply_cloud 授权与完成播报同时开启；"
                      "任一条件不满足时继续使用结构化完成播报。",
            "action": ("approval_authorize"
                       if final_reply_mode == "info" and not final_reply_signed
                       else None),
            "action_scopes": ("final_reply_cloud"
                              if final_reply_mode == "info" and not final_reply_signed
                              else None),
        })

    # ── 会话列表 ───────────────────────────────────────────────────────────
    session_rows = []
    for state in sorted(
        sessions,
        key=lambda s: float(s.get("last_event_at") or 0.0),
        reverse=True,
    )[:SESSION_LIMIT]:
        session_rows.append({
            "agent": state.get("agent", ""),
            "short": _short(state.get("session", "")),
            "workspace": state.get("workspace") or "",
            "light": state.get("light", "idle"),
            "rounds": int(state.get("rounds") or 0),
            "last_event_at": state.get("last_event_at") or 0.0,
            "last_broadcast_at": state.get("last_broadcast_at") or 0.0,
        })

    # 「需要你注意」与「最近发生」是**两份不同的列表**。
    # 曾经把 attention 也塞进 log，结果日志页同一句出现两遍
    # （2026-11-25 真机截图：roots 提示在上下两区各显示一次）。
    recent: list[dict[str, Any]] = []
    for row in approvals[:APPROVAL_LIMIT]:
        recent.append({
            "ts": float(row.get("created_at") or 0.0),
            "tone": _approval_tone(row),
            "text": _approval_text(row),
        })

    # B11 压掉的播报也进这份列表。
    #
    # 2026-11-26 之前这里只有审批卡片，于是"没弹卡"就等于"最近发生"空着——
    # 真机上用户打开日志页看到「还没有记录。」，而插件刚刚静默吞了
    # 两条删除播报，面板上一个字都不提。B11 的四个计数器在设置页，
    # 日志页看不到，两边对不上。
    #
    # ** tone 用 ``info`` 而不是 warning/danger**：这条记录说的是
    # "没有打扰你"，不是"出事了"。给它一个警告色，用户会以为漏了什么，
    # 那就把 B11 省下来的注意力又赔进去了。
    for row in (review_log or [])[:REVIEW_LOG_LIMIT]:
        text = str(row.get("text") or "").strip()
        if not text:
            continue
        agent = str(row.get("agent") or "").strip()
        if agent:
            text = with_agent_prefix(agent, text)
        recent.append({
            "ts": float(row.get("ts") or 0.0),
            "tone": "info",
            "text": text,
        })

    # 按时间倒序，让「最近」真的是最近。审批与压制混排——
    # 用户要的是"刚才发生了什么"，不是"刚才弹了几张卡"。
    recent.sort(key=lambda r: r.get("ts") or 0.0, reverse=True)
    del recent[LOG_LIMIT:]

    # 最近一次播报 = 所有会话的 fingerprint 计时里的最大值。
    # 取不到就留 0，面板显示"—"——不拿"最近事件"冒充"最近播报"。
    last_broadcast = 0.0
    for state in sessions:
        try:
            value = float(state.get("last_broadcast_at") or 0.0)
        except (TypeError, ValueError):
            value = 0.0
        if value > last_broadcast:
            last_broadcast = value

    # ── 本机 Agent 清单 ─────────────────────────────────────────────────────
    # 只收 ``reported`` 的（absent = 本机没装，说出来是噪音）。
    # 顺序按 badge 排：看得见内容的靠前，blind 靠后——用户第一眼该看到
    # "插件在干活"，而不是一列"不支持"。
    #
    # **转 badge / label / detail / state + 会话，外加 home 与 data**。
    # 后两样 2026-11-30 又加回来了：自动发现上线之后（用户没配
    # `codex_sessions_dir` 时插件自己去发现），"数据在哪"从"用户的隐私"
    # 变成"用户该知道的事"——他看得见自己机器上有什么，也才看得见
    # 插件是不是真读到了那儿。用户原话是「他们不可能为此翻我自己都
    # 不知道的地方的」，反过来说，插件发现了什么就该告诉他。
    #
    # 早先摘掉的理由（面板不渲染、白透绝对路径）也还成立，所以现在是
    # **面板真的渲染了才传**（`ui/panel.tsx` 每行那两行小字），
    # 不是先把路径塞回去等谁来用。
    #
    # **计数按 badge 不按 state**：observable 内部还要分 full / metadata，
    # 合成一个"正在观测 N"会把"只看得到请求记录"的那个也算进去，
    # 汇总行于是比徽标说得还漂亮。
    _BADGE_ORDER = {
        "full": 0, "metadata": 1, "conditional": 2, "feasible": 3, "blind": 4,
    }
    # 每个 Agent 在面板上最多列几个会话。再多就该有专门一页了，
    # 而不是把状态卡变成第二份文件管理器。
    AGENT_SESSION_LIMIT = 3

    agent_rows: list[dict[str, Any]] = []
    for row in agents or []:
        if not row.get("reported", True):
            continue
        state = str(row.get("state") or "")
        badge = str(row.get("badge") or state)
        agent_id = str(row.get("id") or "")
        # 会话由调用方单独盘（``adapters/sessions.py``），按 agent id 发。
        # 盘不到就空列表——**不许用事件流水线的会话数冒充**，
        # 那两条路的事实是互相独立的，混在一起就再也对照不出来了。
        # 计数用**全量**，展示只展示前几条：数字要真，列表要短。
        full = list((agent_sessions or {}).get(agent_id) or [])
        own = full[:AGENT_SESSION_LIMIT]
        # 数据落点与家目录。`data` 为 None = 不知道读什么（blind / 纯网关）。
        # **网关那个哨兵对象不透**——它是 `Path("<gateway>")`，
        # 透到前端会显示成一个假路径，比不显示更糟。
        data = row.get("data")
        home = row.get("home")
        gateway_marker = getattr(data, "name", "") == "<gateway>"
        agent_rows.append({
            "badge": badge,
            "label": str(row.get("label") or agent_id),
            "detail": str(row.get("detail") or ""),
            "state": state,
            "session_total": len(full),
            "session_live": sum(1 for s in full if s.get("live")),
            "sessions": own,
            "data": "" if gateway_marker or data is None else str(data),
            "home": "" if home is None else str(home),
        })
    agent_rows.sort(key=lambda r: (_BADGE_ORDER.get(r["badge"], 9), r["label"]))

    stats = approval_stats or {}
    received_request = bool(
        approvals
        or stats.get("pending")
        or any(stats.get(key) for key in (
            "allow", "deny", "ai", "expired", "host_timeout", "terminal",
        ))
    )

    return {
        "running": running,
        "onboarding": {"received_request": received_request},
        "last_broadcast_at": last_broadcast,
        "hook": hook,
        "roots": list(roots),
        "api_key_set": api_key_set,
        "model": dict(model_status or {}),
        "notifications": dict(notifications or {}),
        "auto_review": {
            "enabled": auto_review_enabled,
            "signed": "auto_review" in authorized_scopes,
            "advice_signed": "ai_judgement" in authorized_scopes,
            "auto_signed": "auto_decide" in authorized_scopes,
        },
        "final_reply": {
            "mode": final_reply_mode,
            "signed": "final_reply_cloud" in authorized_scopes,
        },
        "explain_verbosity": explain_verbosity,
        "explain_include_context": bool(explain_include_context),
        "warning_emphasis": warning_emphasis,
        "warning_first_n": warning_first_n,
        # 播报方式。``speak_available`` 单独一个字段而不是让前端去推：
        # 没配 key 时 respond 走不了（红线 3），控件必须置灰并说清原因，
        # 而不是"能点、点了不生效"——那正是假控件的定义。
        "speak": bool(speak),
        "speak_available": bool(api_key_set),
        # B11：播报审查。空 key 时必须明确不可用；已开启但缺 key 由 attention 提示。
        "broadcast_review": bool(auto_review_enabled),
        "broadcast_review_available": bool(api_key_set),
        # 三个计数回答"这东西花了多少 key"。只增不减，重载归零——
        # 面板显示时说明是本次启动以来的量，别让它冒充历史总量。
        "broadcast_review_stats": dict(broadcast_review_stats or {}),
        "session_count": len(sessions),
        "sessions": session_rows,
        "attention": attention,
        "recent": recent,
        "agents": agent_rows,
        "external_events": {
            key: int((external_events or {}).get(key, 0) or 0)
            for key in ("queued", "capacity", "received", "dropped", "last_received_at")
        },
        "dsh_observer": {
            "state": str((dsh_observer or {}).get("state") or "unknown"),
            "detected": bool((dsh_observer or {}).get("detected")),
            "profile": str((dsh_observer or {}).get("profile") or ""),
            "profile_inferred": bool((dsh_observer or {}).get("profile_inferred")),
            "version": str((dsh_observer or {}).get("version") or ""),
            "installed": bool((dsh_observer or {}).get("installed")),
            "configured": bool((dsh_observer or {}).get("configured")),
            "restart_required": bool((dsh_observer or {}).get("restart_required")),
            "reason": str((dsh_observer or {}).get("reason") or ""),
            "message": str((dsh_observer or {}).get("message") or ""),
        },
        # 顶部「本机 N 个 Agent，观测中 M 个」用的计数。
        # 自己数而不复用 discovery.summarize：那边吃 AgentProbe 对象，
        # 这边已经转成 dict 了，为了复用再转回去是纯浪费。
        "agent_summary": _count_states(agent_rows),
        "input_guard": guard_rows,
    }


#: 谁做的决定 → 这句话的主语。**没有条目就退回"有东西"**——不猜。
#:
#: 2026-11-28 G 条。原来查的是 ``decision`` 的 ``approve`` / ``expired``，
#: 而生产的取值是 ``allow`` / ``deny`` / ``None``（``approval.py:118-119``）——
#: 那个键永远命不中，页面于是显示「你allow了 Bash」。而 ``decided_by``
#: 压根没进文案：AI 放行、规则放行都写"你"，到期写"你未决定了"。
#:
#: **为什么必须在乎**：「看不见的放行等于后门」是这个项目 0.6.x 早期
#: 定下的规矩，而"谁放行了什么"被写成"你放的"，正是那条规矩要防的事。
#: 用户看到"我允许过这个"会去回忆自己点没点过——而他没有。
_DECIDED_BY_SUBJECT = {
    "user": "你",
    "ai": "自动审查档",
    "rule": "你之前点的规则",
    "authorization": "你",
}

#: 没有主语的那两种：到期与回填断开。两者都**不是拒绝**——
#: 规格 §2 硬规则 1：到期只标记，不发任何决定、不记成拒绝。
_DECIDED_BY_OUTCOME = {
    "expired": "到期未决定",
    "host_timeout": "回填时连接断开，没送出去",
    "terminal": "已在 Agent 终端处理",
}


def _count_states(rows: list[dict[str, Any]]) -> dict[str, int]:
    """按徽标 key 计数。只数五种要报告的，``absent`` 不算。"""
    counts = {key: 0 for key in
              ("full", "metadata", "conditional", "feasible", "blind")}
    for row in rows:
        badge = row.get("badge")
        if badge in counts:
            counts[badge] += 1
    return counts


def _approval_tone(row: dict[str, Any]) -> str:
    """这条记录的色调。**跟着"谁做的决定"走，不跟着 decision 走。**

    G 条：自动放行原来是 ``success``——和用户自己点的一模一样。
    那一栏本该回答"刚才发生了什么"，结果把"插件自己放的"涂成了
    "你成功的操作"。
    """
    decided_by = str(row.get("decided_by") or "")
    if not decided_by:
        return "default"
    if str(row.get("decision") or "") == "deny":
        return "warning"
    if decided_by in _DECIDED_BY_OUTCOME:
        return "default"
    if decided_by == "user":
        return "success"
    # ai / rule：不是用户做的，涂成中性的 info。
    return "info"


def _approval_text(row: dict[str, Any]) -> str:
    """一条审批记录的人话。**只用具名字段，不猜**。

    主语由 ``decided_by`` 定，动词由 ``decision`` 定——两个字段各管一头，
    谁也替不了谁。原来只有一个 ``decision``，于是"谁"那一维整个丢了。
    """
    tool = str(row.get("tool_name") or "某个工具")
    summary = str(row.get("tool_summary") or "").strip()
    head = summary[:40] + ("…" if len(summary) > 40 else "") if summary else ""
    session = _short(str(row.get("session_id") or ""))
    where = " 会话 {}".format(session) if session else ""
    what = f"{tool}（{head}）{where}" if head else f"{tool}{where}"

    decided_by = str(row.get("decided_by") or "")
    if not decided_by:
        text = f"还在等你决定：{what}"
    elif decided_by in _DECIDED_BY_OUTCOME:
        text = f"{_DECIDED_BY_OUTCOME[decided_by]}：{what}"
    else:
        who = _DECIDED_BY_SUBJECT.get(decided_by, "有东西")
        verb = "拒绝" if str(row.get("decision") or "") == "deny" else (
            "允许" if who == "你" else "放行")
        text = f"{who}{verb}了 {what}"
    return with_agent_prefix(str(row.get("agent") or ""), text)
