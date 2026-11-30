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
.session.done { border-color: #a1a1aa; }
.who { font-weight: 600; margin: 0 0 2px; }
.badge { display: inline-block; font-size: 11px; padding: 1px 6px;
         border-radius: 999px; margin-left: 6px; vertical-align: middle; }
.badge.run { background: #dcfce7; color: #166534; }
.badge.wait { background: #fef3c7; color: #92400e; }
.badge.err { background: #ffe4e6; color: #9f1239; }
.badge.idle { background: #f4f4f5; color: #52525b; }
.badge.done { background: #f4f4f5; color: #3f3f46; }
.badge.risk { background: #fee2e2; color: #991b1b; }
.doing { color: #3f3f46; font-size: 12px; margin: 0 0 2px; }
/* resume 行：**两行截断**。2026-11-30 真机反馈"显示不了完全 / UI 拥挤"——
   老实现把 `claude --resume <完整 UUID>` 原样印，而 HUD 只有 320px 宽，
   一个 UUID 自己能折成三四行；底下还挂着 5 个会话，iframe 有 640px 硬顶
   （宿主 HtmlCardBlock.tsx:135），于是整块溢出不剪。
   官方同款做法：static/app/app-nekopower-ask.js:425-430 用
   `webkitLineClamp:3` 只显示三行，超过的进「看全部」。
   这里取 2 行而不是官方的 3——HUD 比官方那个面板更窄，3 行仍会挤爆。
   `overflow-wrap:anywhere` 让长 UUID 在词中间折，不然它永不换行、
   直接横向冲出容器。 */
.resume { color: #71717a; font-size: 11px; margin: 4px 0 0;
          font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
          display: -webkit-box; -webkit-box-orient: vertical;
          -webkit-line-clamp: 2; overflow-wrap: anywhere; }
.meta { color: #71717a; font-size: 12px; margin: 0 0 6px; }
.ask { background: #fafafa; border-radius: 6px; padding: 6px 8px;
       margin: 6px 0 0; }
/* 同上的三行截断，对象是工具摘要那一行。聊天审批卡那边
   （approval.py:1512-1514）早就这么做了，HUD 这边漏了。 */
.ask p { margin: 0 0 4px; display: -webkit-box; -webkit-box-orient: vertical;
         -webkit-line-clamp: 3; overflow-wrap: anywhere; }
.ask .dir { color: #71717a; font-size: 12px; }
.row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.row button { font-size: 12px; padding: 4px 10px; cursor: pointer; }
.row button.deny { color: #be123c; }
/* 「这是什么」用中性色：它不是决定，是"先看明白再决定"。
   高危时一键放行那两个被藏掉，剩下的按钮里最该显眼的就是它。 */
.row button.explain { color: #3f3f46; border-color: #a1a1aa; }
.log { color: #52525b; font-size: 12px; margin: 8px 0 0; }
.log ul { margin: 4px 0 0; padding-left: 18px; }
.log li { margin: 0 0 2px; }
"""

#: 四态灯 → 徽标文案与 class。**给用户看的是人话，不是枚举名**。
#:
#: ``done``（2026-11-29 加）= 真跑完过、现在安静了。**和 ``idle`` 不是一回事**：
#: ``idle`` 是"从没跑过东西"，``done`` 是"刚干完一波"。用户看见「已完成」
#: 知道该去收成果，看见「闲着」知道那是个空会话。原来的四态把两者混成一个，
#: 于是刚跑完的会话显示「闲着」——2026-11-27 真机上 Yui 就说错过
#: 「已经跑完闲着啦」，用户原话「不可能跑完一条你就死了」。
_STATUS = {
    "running": ("运行中", "run"),
    "waiting": ("等你回话", "wait"),
    "error": ("出事了", "err"),
    "idle": ("闲着", "idle"),
    "done": ("已完成", "done"),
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
        # 「这是什么」——**每条都带，不分风险档**（2026-11-29 补）。
        #
        # 为什么必须补：这张 HUD 卡是**一键放行面**，而它从来只有四个决定按钮。
        # 聊天审批卡早有「这是什么」（``approval.ACTION_EXPLAIN``），这张没有——
        # 用户看着「critical」不知道那是什么，想解释没有入口，只能在不理解
        # 的情况下点或者拒。高危时一键放行那两个被藏掉（``_ONE_CLICK_ALLOW_RISKS``），
        # 剩下的「只这一次 / 拒绝」同样需要解释才敢点。
        #
        # 入口用 ``approval_explain``：它**另发一条**说明卡而不替换原卡
        # （2026-11-22 两轮真机反馈的结论），所以从视图上下文调也安全。
        out[f"explain_{rid}"] = {
            "entry": "approval_explain",
            "args": {"request_id": rid}}
        return out


@dataclass(frozen=True)
class SessionCard:
    """一个会话的一格。"""

    agent: str
    session: str
    status: str                 # running / waiting / error / idle / done
    elapsed: float
    summary: str                # 这一轮在干什么（类别概括）
    approvals: tuple[ApprovalRow, ...]
    workspace: str = ""
    #: **此刻正在执行什么**（``tracker.SessionState.open_actions`` 的类别）。
    #: 空 = 此刻没有未闭环的工具调用。这是"谁在跑什么"里"什么"的那一半——
    #: 只有 agent 名和一堆计数，用户看不出它是卡住了还是在干活。
    doing: str = ""
    #: 回到这个会话的命令（``claude --resume <session id>``）。
    #: **印成可见文本而不是按钮**：SDK 里没有剪贴板、也没有拉起外部程序的
    #: 能力（11-27 树核过：只有 ``profile_activate`` 激活配置档、
    #: ``activate_watcher`` 适配器内部回调，都不是窗口）。
    #: 所以"点了跳前台"这条路插件侧走不通，能做的就是把命令摆在这儿让用户
    #: 自己复制——总比给一串看不出是谁的 8 位哈希强。
    resume: str = ""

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
                tuple(a.text for a in self.approvals),
                # 这三个也必须进签名：它们变了屏幕上那一行就变了
                # （「正在执行 Bash」出现/消失、目录换了、命令文案换了），
                # 不进签名就不会重画——和 0.6.31 修的年龄冻结同一类病。
                self.doing, self.resume, self.workspace)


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
                                     summary="", approvals=rows,
                                     resume=_resume_command(key[0], key[1])))
            continue
        elapsed = max(0.0, now - float(getattr(state, "last_event_at", 0) or 0))
        light = str(getattr(getattr(state, "light", ""), "value",
                            getattr(state, "light", "")) or "idle")
        if rows:
            status = "waiting"
        else:
            status = light if light in _STATUS else "idle"
            # **跑完过又安静 → 「已完成」，不是「闲着」**（2026-11-29）。
            # 2026-11-27 真机：用户还在跑，Yui 说「已经跑完闲着啦」——
            # 因为每一轮结束灯都置 IDLE。用户原话「不可能跑完一条你就死了」。
            # 判据取 ``rounds > 0``：至少完整走过一轮，那才是"干完一波"；
            # 从没跑过的照样是「闲着」，两者对用户是不同的事。
            if status == "idle" and int(getattr(state, "rounds", 0) or 0) > 0:
                status = "done"
        if not rows and status in ("idle", "done") \
                and elapsed > IDLE_AFTER_SECONDS:
            # 什么都不做的会话不占版面。**但 grace 期内的 done 要留**——
            # 那 300 秒就是"完成后还能看见一会儿"，不需要另造计时器。
            continue
        cards.append(SessionCard(
            agent=key[0], session=key[1], status=status, elapsed=elapsed,
            summary=_round_summary(state), approvals=rows,
            workspace=str(getattr(state, "workspace", "") or ""),
            doing=_doing_now(state),
            resume=_resume_command(key[0], key[1]),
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


# 2026-11-30：``_truncation_note`` 删了。它产出那句
# 「命令共 N 字，只显示前 80 字，尾部未显示；全文在『这是什么』里」，
# 而用户真机反馈的原话是「你那个只显示前 80 字有用吗？这里只要展示简述」。
# 那句话说的是**我们的显示限制**，不是这次操作；且它在本面板上每一条审批
# 占一行，5 个会话时占 5 行——那正是「Agent hub 显示不了完全」的直接原因。
# 它原本还兼着指路（"全文在『这是什么』里"），路由「这是什么」按钮自己承担，
# 那条按钮每条都在（tests/test_waiting_view.py 的
# test_a_long_command_says_so_on_the_hud 钉着）。
#
# **它守的那件事没有因此失守**：本面板的摘要行有 80 字上限（``_clip``），
# 超长时有 CSS 三行截断（见 WAITING_CSS 的 .ask p），
# 而完整原文在「这是什么」里。少的只是一句元话，不是一条信息。


def _doing_now(state: object) -> str:
    """此刻正在执行什么。取 ``open_actions`` 的类别，**不取内容**。

    ``open_actions`` 是 ``action_id -> (kind, since)``：Claude Code 会并行发
    多个工具调用（实测常见），所以同一时刻可能有好几条。这里只报类别与条数——
    「正在执行 Bash（2 个）」。内容碰不得：``progress.Signal`` 没有 content
    字段，那是隐私红线的结构性保证。
    """
    actions = getattr(state, "open_actions", None) or {}
    kinds: dict[str, int] = {}
    for value in actions.values():
        try:
            kind = str(value[0] or "")
        except (TypeError, IndexError):
            continue
        if kind:
            kinds[kind] = kinds.get(kind, 0) + 1
    if not kinds:
        return ""
    ranked = sorted(kinds.items(), key=lambda kv: (-kv[1], kv[0]))
    parts = [f"{name}" if count == 1 else f"{name} ×{count}"
             for name, count in ranked[:3]]
    return "正在执行 " + "、".join(parts)


def _resume_command(agent: str, session: str) -> str:
    """回到这个会话的命令。

    **只对 Claude Code 给**：别的 Agent 的 resume 语法我们不知道，编一个
    比不给更糟（用户照着敲会报错，还以为是我们弄坏的）。将来接了 Codex
    之类的适配器，在这里按 agent 分岔，别在调用处写 if。

    印成可见文本而不是做成按钮：SDK 里没有剪贴板、也没有拉起外部程序的
    能力（11-27 树核过）。所以"点了跳前台"插件侧做不到，能做的是把命令
    摆出来让用户自己复制。
    """
    if not session:
        return ""
    if "claude" not in (agent or "").lower():
        return ""
    return f"claude --resume {session}"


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
    # 「正在执行 Bash」单独一行：它是"谁在跑什么"里最直接的那一半，
    # 混在 meta 里会被计数挤掉。
    doing_html = (f'<p class="doing">{html.escape(card.doing)}</p>'
                  if card.doing else "")
    # 目录：从 ``workspace`` 取，不再是只有一串看不出是谁的哈希。
    # **完整路径可以直接显示**：这个面板是 ``create_view`` 的 HUD 视图，
    # 底层是 blind 投递、不走模型（0.6.25 核过：零 key 也看得见），
    # 所以不受 `[progress].workspace_mode` 管——那条管的是**送给模型**的
    # 查询工具摘要。用户要的正是"这是哪个项目"，给了目录才答得上。
    where_html = (f'<p class="meta">在目录 {html.escape(card.workspace)}</p>'
                  if card.workspace else "")
    resume_html = (f'<p class="resume">{html.escape(card.resume)}</p>'
                   if card.resume else "")
    asks = "".join(_ask_html(row) for row in card.approvals)
    return (f'<div class="session {css}">'
            f'<p class="who">{who}'
            f'<span class="badge {css}">{label}</span></p>'
            f"{doing_html}{meta_html}{where_html}{resume_html}{asks}</div>")


def _ask_html(row: ApprovalRow) -> str:
    line = html.escape(row.text or "未知工具")
    badge = _risk_badge(row)
    where = (f'<p class="dir">在目录 {html.escape(row.working_directory)}</p>'
             if row.working_directory else "")
    # 2026-11-30：「命令共 N 字，只显示前 80 字」这句从 HUD 撤了，
    # 与聊天审批卡同一轮、同一个理由——它说的是**我们的显示限制**，
    # 不是这次操作，用户原话「你那个只显示前 80 字有用吗？这里只要展示简述」。
    # 卡那边连截断一起撤了；HUD 这边仍然截断到 80 字（``_clip``），
    # 所以那句的"前提"还在——但用户已经明说不要它，而去看全文的路是
    # 「这是什么」按钮，那句话指的是这条路，不是唯一的路。
    # 撤掉之后 HUD 每条审批少一行，5 个会话时那是 5 行。
    # 按钮按 ``row.buttons`` 出，不按四个写死：高危时一键放行那两个
    # 不在字典里（见 ``_ONE_CLICK_ALLOW_RISKS``），HTML 也就不该有。
    # 两边同源才不会出现"屏幕上有、点了没反应"。
    labels = {
        "always": "始终允许", "session": "这件事里都允许",
        "once": "只这一次", "deny": "拒绝", "explain": "这是什么",
    }
    buttons = "".join(
        f'<button class="{kind}" data-neko-action="{action_id}">'
        f'{labels[kind]}</button>'
        for action_id in row.buttons
        for kind in [action_id.split("_", 1)[0]]
    )
    return (f'<div class="ask"><p>{line}{badge}</p>{where}'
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
