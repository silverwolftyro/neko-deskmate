"""AgentHUD 任务卡（0.6.26）。**照着使魔任务 HUD 的形状做，但 entirely 我们自己的实现。**

## 参考的是什么

用户在 2026-11-27 给了两张官方截图，第二张（使魔任务 HUD）是真正的原本：

    🐾 使魔   ● 2  ◐ 0
    ├─ 跑单元测试 · agent-1      [运行中]
    │    运行命令 npm test / 在目录 D:/work/neko
    │    [始终允许] [这件事里都允许] [只这一次] [拒绝]
    ├─ 改文档 · agent-2          [等你回话]
    └─ 查资料：同类项目怎么写…    [等你回话]

**关键在结构：任务才是单位，提问挂在任务下面。** 我们第一版把待决审批平铺成一列，
只回答"有几件在等我"；这个形状同时回答"谁在跑、在跑什么、跑了多久"——
上下文回来了，而那才是这个东西的价值。

## 为什么不能直接用官方组件

链条在前端监听器里写死，没有插件能挂进去的地方：

    NekoPowerAskBlock.tsx:187  give() → onAction({action:'nekopower_ask_answer',
                                                   payload:{taskId, questionId,...}})
    app-nekopower-ask.js:840   全前端只有这一个监听器接它
    app-nekopower-ask.js:196   fetch('/api/agent/commissions/' + taskId + '/answer')
    agent_router.py:717        代理到 NekoPower agent 进程的 /console/commissions/{id}

发一个 ``nekopower_ask`` block，卡渲染得出来，但点下去 POST 到一个不存在的
commission id → 404 → 没反应。**比不做更糟**，所以形状照抄、实现自己做。

## 三条从官方那儿学到、但按我们的数据落地的

1. **按会话分组。** 数据本来就有：``snapshot()`` 每行带 ``agent`` / ``session_id``，
   tracker 的 ``SessionState`` 带四态灯、轮次、类别计数。不需要新数据源。
2. **每行四个按钮，``args`` 带各自的 ``request_id``。** 按钮 id 必须全局唯一
   （``actions`` 是字典，两个审批共用 "allow_once" 会互相覆盖），
   所以前缀上 request_id。
3. **没有输入框。** 官方那个「补一句」是原生 React 组件的能力；
   我们的 ``html_card`` 是禁脚本 iframe + 固定 JSON args，
   文档原话「不提供通用表单、数据绑定或 JavaScript 运行时」。
   拒绝理由走 ``approval.build_decision()`` 的 deny ``message`` 字段（已有），
   用户在 Claude Code 自己的输入框里补充——那本来就是它的通道。

## 什么时候显示 / 收起

一个会话满足任一条件就显示：**有待决审批** / **灯不是 IDLE** /
**最近 300 秒内有过事件**。全都不满足 → 整个面板收起。

300 秒取 ``tracker`` 的 ``unclosed_action_seconds`` 默认值——同一个"多久没动静
算结束"的判据，不另立一套。
"""

from __future__ import annotations

import html
from dataclasses import dataclass

from .allowrules import BUTTON_SCOPES
from .broadcast import SEVERITY_LABEL
from .commands import COMMAND_DISPLAY_MAX

#: 面板标题。窗口内直接以视图标题显示页签，与「任务」并列。
TITLE = "同桌猫 · 任务卡"

#: 会话多久没动静就从面板上消失。与 ``tracker`` 的 ``unclosed_action_seconds``
#: 默认值同义——"多久没动静算结束"只该有一个判据。
IDLE_AFTER_SECONDS = 300.0

#: 一个视图里最多几个会话。再多就截断——这个面板是"看一眼现在什么情况"，
#: 不是监控墙。真有人同时开十几个会话，他需要的是另一个工具。
MAX_SESSIONS = 5

#: 最近事件流水上限。
MAX_NOTICES = 5

#: 「在等你」面板提交失败之后，隔多久才重试一次（2026-11-28 H 条）。
#:
#: 签名改成"成功后才记"之后，失败会让下一 tick 就重试——这是对的
#: （老实现在 try 之前记，于是一次失败就再也不重试，有待决审批却没有 HUD）。
#: 但 ``approval_tick`` 是 1 秒一轮，不限流的话一次持续失败就是每秒一发。
#:
#: 取 30 秒：用户点重载、宿主恢复都是秒级到分钟级的事，30 秒足够；
#: 再短就开始和 tick 频率本身打架了。
WAITING_RETRY_SECONDS = 30.0

#: 哪些严重度才配拿「始终允许 / 这件事里都允许」这两个**一键放行**按钮。
#:
#: 2026-11-28 B 条。这个面板是一键放行面，而它原来只显示前 80 字的摘要——
#: 尾巴上的 ``&& rm -rf ~`` 看不见，用户却在一个看不见全局的界面上点了
#: "以后别再问"。上次 #1 修的是审批卡，这个面板是同一件事换了位置复发。
#:
#: 门槛取 **warn 以下**：notice 才是"删的是重建得回来的东西"。
#: warn（工作区内的其他路径 / 看不懂的命令）与更重的一律只留
#: 「只这一次 / 拒绝」——要建规则，去审批卡那儿看全文再点。
#:
#: **白名单而不是黑名单**：将来加一档严重度，默认是"不配一键放行"。
#: 反过来的话新档位会自动继承最宽的权限，而没有人会注意到该改这里。
_ONE_CLICK_ALLOW_RISKS = frozenset({"info", "notice"})

WAITING_CSS = """
section { padding: 12px; font-size: 13px; line-height: 1.5; }
.head { display: flex; align-items: center; gap: 8px; margin: 0 0 10px; }
.count { color: #888; font-size: 12px; }
.session { border: 1px solid #e4e4e7; border-radius: 8px;
           padding: 8px 10px; margin: 0 0 8px; }
.session.waiting { border-color: #f0b429; }
.session.error { border-color: #e11d48; }
.who { font-weight: 600; margin: 0 0 2px; }
.badge { display: inline-block; font-size: 11px; padding: 1px 6px;
         border-radius: 999px; margin-left: 6px; vertical-align: middle; }
.badge.run { background: #dcfce7; color: #166534; }
.badge.wait { background: #fef3c7; color: #92400e; }
.badge.err { background: #ffe4e6; color: #9f1239; }
.badge.idle { background: #f4f4f5; color: #52525b; }
.badge.risk { background: #fee2e2; color: #991b1b; }
.meta { color: #71717a; font-size: 12px; margin: 0 0 6px; }
.ask { background: #fafafa; border-radius: 6px; padding: 6px 8px;
       margin: 6px 0 0; }
.ask p { margin: 0 0 4px; }
.ask .dir { color: #71717a; font-size: 12px; }
.ask .note { color: #b45309; font-size: 12px; }
.row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.row button { font-size: 12px; padding: 4px 10px; cursor: pointer; }
.row button.deny { color: #be123c; }
.log { color: #52525b; font-size: 12px; margin: 8px 0 0; }
.log ul { margin: 4px 0 0; padding-left: 18px; }
.log li { margin: 0 0 2px; }
"""

#: 四态灯 → 徽标文案与 class。**给用户看的是人话，不是枚举名**。
_STATUS = {
    "running": ("运行中", "run"),
    "waiting": ("等你回话", "wait"),
    "error": ("出事了", "err"),
    "idle": ("闲着", "idle"),
}


@dataclass(frozen=True)
class ApprovalRow:
    """一条待决审批。"""

    request_id: str
    text: str
    working_directory: str
    #: 本地规则判的严重度（``info`` / ``notice`` / ``warn`` / ``critical``）。
    #: **不给人看原始值**——那几个词在 ``BANNED_INTERNAL`` 里；徽标走
    #: ``broadcast.SEVERITY_LABEL`` 那套人话。
    risk: str = ""
    #: **完整命令**的字数，不是摘要的字数。用户拿它判断"我看全了没有"。
    command_length: int = 0
    #: 这条已经等了多久。**不是会话的"最近动静"**——会话可能刚跑完一步，
    #: 而那张卡从一步之前就挂在那儿了。用户问的是"这事等了我多久"。
    wait_age: float = 0.0

    @property
    def one_click_ok(self) -> bool:
        """这条配不配那两个一键放行按钮。见 ``_ONE_CLICK_ALLOW_RISKS``。"""
        return self.risk in _ONE_CLICK_ALLOW_RISKS

    @property
    def buttons(self) -> dict[str, dict[str, object]]:
        """四个按钮，高危时只剩两个。**id 前缀 request_id**——
        ``actions`` 是字典，两条审批共用 "allow_once" 会互相覆盖，
        屏幕上只有一个能点。"""
        rid = self.request_id
        out: dict[str, dict[str, object]] = {}
        if self.one_click_ok:
            out[f"always_{rid}"] = {
                "entry": "approval_decide",
                "args": {"request_id": rid, "decision": "allow",
                         "scope": BUTTON_SCOPES["allow_always"]}}
            out[f"session_{rid}"] = {
                "entry": "approval_decide",
                "args": {"request_id": rid, "decision": "allow",
                         "scope": BUTTON_SCOPES["allow_session"]}}
        out[f"once_{rid}"] = {
            "entry": "approval_decide",
            "args": {"request_id": rid, "decision": "allow",
                     "scope": "once"}}
        out[f"deny_{rid}"] = {"entry": "approval_decide",
                              "args": {"request_id": rid,
                                       "decision": "deny"}}
        return out


@dataclass(frozen=True)
class SessionCard:
    """一个会话的一格。"""

    agent: str
    session: str
    status: str                 # running / waiting / error / idle
    elapsed: float
    summary: str                # 这一轮在干什么（类别概括）
    approvals: tuple[ApprovalRow, ...]
    workspace: str = ""

    @property
    def waiting(self) -> bool:
        return bool(self.approvals)

    def signature(self) -> tuple:
        # 严重度与命令长度也进来：它们变了，屏幕上那一行就变了
        # （徽标、截断说明、按钮个数），不变签名就不会重画。
        #
        # 年龄按**分钟**取整——每秒变的话就是每秒一次投递，而这个面板
        # 挂在审批 tick 上（见 ``_sync_waiting_view``）。老实现把年龄整个
        # 漏在签名外，于是「等了 N 分钟」是冻结的：分钟数改了签名不变，
        # 早退那条先 return，update 永远走不到。
        return (self.agent, self.session, self.status,
                tuple((a.request_id, a.risk, a.command_length)
                      for a in self.approvals),
                _age_bucket(self.elapsed),
                tuple(_age_bucket(a.wait_age) for a in self.approvals),
                tuple(a.text for a in self.approvals))


@dataclass(frozen=True)
class WaitingState:
    """面板的一次快照。纯数据，便于单测。"""

    cards: tuple[SessionCard, ...]
    notices: tuple[str, ...]

    @property
    def count(self) -> int:
        return sum(len(c.approvals) for c in self.cards)

    @property
    def oldest_age(self) -> float:
        """最久那条**审批**等了多久。

        刻意不用 ``SessionCard.elapsed``（会话的"最近动静"）——会话可能刚
        跑完一步，而卡从一步之前就挂着。用户问的是"这事等了我多久"。
        """
        ages = [row.wait_age for c in self.cards for row in c.approvals]
        return max(ages) if ages else 0.0

    def signature(self) -> tuple:
        """什么算「真变了」。

        计数**单独一项**：它变了是真事件，该重新 create 让面板再亮一次
        （用户可能刚手动关掉它，见 ``_sync_waiting_view``）。其余变动
        （加了条流水、徽标换了、分钟数跳了）只 update，不重建——
        每分钟重建一次就是每分钟亮一次圆点。
        """
        return (self.count, tuple(c.signature() for c in self.cards),
                self.notices)


# ── 纯函数层：快照 → 面板状态 ──────────────────────────────────────────

def session_cards(*, approvals: list[dict], sessions: list, now: float,
                  max_sessions: int = MAX_SESSIONS) -> tuple[SessionCard, ...]:
    """审批快照 + tracker 会话状态 → 分组后的面板卡。

    ``approvals`` 是 ``ApprovalGateway.snapshot()``（已含已了结的，这里只取
    ``state == "pending"``）。``sessions`` 是 ``ProgressTracker.sessions()``。

    **两侧的会话都进来**：tracker 知道"谁在跑"，快照知道"谁在等"。
    只有一边有的照样显示——在跑但没待决的是大多数，只显示有待决的就把
    这个面板退化成了待办清单，而那正是我们第一版的问题。
    """
    pending: dict[tuple[str, str], list[ApprovalRow]] = {}
    for row in approvals:
        if row.get("state") != "pending":
            continue
        key = (str(row.get("agent") or ""), str(row.get("session_id") or ""))
        created = float(row.get("created_at") or 0)
        pending.setdefault(key, []).append(ApprovalRow(
            request_id=str(row.get("request_id") or ""),
            text=_clip(str(row.get("tool_summary") or "")),
            working_directory=str(row.get("working_directory") or ""),
            risk=str(row.get("risk") or ""),
            command_length=int(row.get("command_length") or 0),
            wait_age=max(0.0, now - created) if created else 0.0,
        ))

    known: dict[tuple[str, str], object] = {}
    for state in sessions or []:
        known[(str(getattr(state, "agent", "")),
               str(getattr(state, "session", "")))] = state

    cards: list[SessionCard] = []
    for key in sorted(set(pending) | set(known)):
        state = known.get(key)
        rows = tuple(pending.get(key, ()))
        if state is None:
            # 只在快照里、tracker 没见过的会话：仍要显示（它在等），
            # 但状态只能猜——按"在等"算，不假装知道更多。
            cards.append(SessionCard(agent=key[0], session=key[1],
                                     status="waiting", elapsed=0.0,
                                     summary="", approvals=rows))
            continue
        elapsed = max(0.0, now - float(getattr(state, "last_event_at", 0) or 0))
        light = str(getattr(getattr(state, "light", ""), "value",
                            getattr(state, "light", "")) or "idle")
        if rows:
            status = "waiting"
        else:
            status = light if light in _STATUS else "idle"
        if not rows and status == "idle" and elapsed > IDLE_AFTER_SECONDS:
            continue                     # 什么都不做的会话不占版面
        cards.append(SessionCard(
            agent=key[0], session=key[1], status=status, elapsed=elapsed,
            summary=_round_summary(state), approvals=rows,
            workspace=str(getattr(state, "workspace", "") or ""),
        ))

    # 有待决的排前面——这个面板首先要回答"要不要现在去点"。
    cards.sort(key=lambda c: (not c.waiting, -c.elapsed))
    return tuple(cards[:max_sessions])


def _clip(text: str) -> str:
    return text[:COMMAND_DISPLAY_MAX]


def _age_bucket(seconds: float) -> int:
    """年龄按分钟取整——签名用的粒度。

    每秒都变的话签名每秒都变，而这个面板挂在审批 tick 上，那就是每秒一次
    投递。而**整个漏掉**（老实现）更糟：分钟数跳了签名不变，
    ``_sync_waiting_view`` 的早退先 return，「等了 N 分钟」从此冻结。
    """
    return max(0, int(seconds)) // 60


def _risk_badge(row: ApprovalRow) -> str:
    """严重度徽标。**人话，不是枚举名**——那几个词在 ``BANNED_INTERNAL`` 里。

    没有严重度就不显示：徽标的价值在于"这一条比别人危险"，
    人人都有一个的时候它只是噪音。
    """
    label = SEVERITY_LABEL.get(row.risk)
    if not label:
        return ""
    return f'<span class="badge risk">{html.escape(label)}</span>'


def _truncation_note(row: ApprovalRow) -> str:
    """超长命令必须明说——这个面板是**一键放行面**。

    上次 #1 修的是审批卡（``commands.command_display_note``）；这个面板
    照着做了摘要，却没做那行提示，于是 ``&& rm -rf ~`` 挂在第 200 字上，
    用户在一个只看得见前 80 字的界面上点了「始终允许」。
    同一件事换了位置复发，所以这条也要有。

    **不直接复用 ``command_display_note``**：它那句"完整命令在『这是什么』里"
    指的是审批卡的解释卡，这个面板上没有那个入口。指向不存在的地方比不指更糟。
    """
    if row.command_length <= COMMAND_DISPLAY_MAX:
        return ""
    return (f"命令共 {row.command_length} 字，只显示前 "
            f"{COMMAND_DISPLAY_MAX} 字，尾部未显示；全文在审批卡里")


def _round_summary(state: object) -> str:
    """这一轮在干什么。**只报类别**，和 tracker 的 boundary 通知同一套话——
    不能面板一套、播报一套。"""
    kinds = getattr(state, "round_kinds", None) or {}
    ranked = sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))
    if not ranked:
        return ""
    tally = ", ".join(f"{name} {count} 次" for name, count in ranked[:3])
    return f"这一轮 {tally}"


def _elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return "不到 1 分钟"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟"


# ── 渲染 ──────────────────────────────────────────────────────────────

def build_waiting_html(state: WaitingState) -> str:
    """面板正文。**动态内容全部转义**：工具摘要里有命令原文。"""
    if not state.cards:
        return ("<section><p class=\"meta\">"
                "现在没有在跑的编码 Agent 会话。</p></section>")
    head = (f"{state.count} 个审批在等你"
            if state.count else "在跑的会话")
    if state.count and state.oldest_age:
        head += f" · 最久的已等 {_elapsed(state.oldest_age)}"
    body = "".join(_session_html(card) for card in state.cards)
    log = _log_html(state.notices)
    return (f"<section><p class=\"head\">{html.escape(head)}</p>"
            f"{body}{log}</section>")


def _session_html(card: SessionCard) -> str:
    label, css = _STATUS.get(card.status, _STATUS["idle"])
    who = f"{html.escape(card.agent or '未知')}"
    short = card.session[:8]
    if short:
        who += f" · {html.escape(short)}"
    meta = []
    if card.elapsed:
        meta.append(f"最近动静 {_elapsed(card.elapsed)}前")
    if card.summary:
        meta.append(html.escape(card.summary))
    meta_html = (f'<p class="meta">{html.escape(" · ".join(meta))}</p>'
                 if meta else "")
    asks = "".join(_ask_html(row) for row in card.approvals)
    return (f'<div class="session {css}">'
            f'<p class="who">{who}'
            f'<span class="badge {css}">{label}</span></p>'
            f"{meta_html}{asks}</div>")


def _ask_html(row: ApprovalRow) -> str:
    line = html.escape(row.text or "未知工具")
    badge = _risk_badge(row)
    where = (f'<p class="dir">在目录 {html.escape(row.working_directory)}</p>'
             if row.working_directory else "")
    note = _truncation_note(row)
    note_html = (f'<p class="note">{html.escape(note)}</p>' if note else "")
    # 按钮按 ``row.buttons`` 出，不按四个写死：高危时一键放行那两个
    # 不在字典里（见 ``_ONE_CLICK_ALLOW_RISKS``），HTML 也就不该有。
    # 两边同源才不会出现"屏幕上有、点了没反应"。
    labels = {
        "always": "始终允许", "session": "这件事里都允许",
        "once": "只这一次", "deny": "拒绝",
    }
    buttons = "".join(
        f'<button class="{kind}" data-neko-action="{action_id}">'
        f'{labels[kind]}</button>'
        for action_id in row.buttons
        for kind in [action_id.split("_", 1)[0]]
    )
    return (f'<div class="ask"><p>{line}{badge}</p>{where}{note_html}'
            f'<div class="row">{buttons}</div></div>')


def _log_html(notices: tuple[str, ...]) -> str:
    if not notices:
        return ""
    items = "".join(f"<li>{html.escape(line)}</li>" for line in notices)
    return (f'<div class="log">最近发生<ul>{items}</ul></div>')


def build_waiting_actions(state: WaitingState) -> dict[str, dict[str, object]]:
    """整个面板的按钮映射。**每个按钮带各自那条的 request_id。**"""
    out: dict[str, dict[str, object]] = {}
    for card in state.cards:
        for row in card.approvals:
            out.update(row.buttons)
    return out


def build_waiting_summary(state: WaitingState) -> str:
    """复制/导出用的那一行。"""
    if state.count:
        return (f"{state.count} 个审批在等你 · 最久的已等 "
                f"{_elapsed(state.oldest_age)}")
    running = len(state.cards)
    return f"{running} 个会话在跑" if running else "没有在跑的会话"
