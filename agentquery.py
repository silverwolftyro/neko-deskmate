"""让 Yui 查问本机编码 Agent 的活动（0.6.27）。

## 它回答什么问题

用户问「我的 CC 刚才在干嘛」「有没有在等我」「跑完了吗」的时候，
Yui 调这个工具拿一份摘要，再用她自己的话回答。

在那之前，观测层采了一堆数据但**用户没法问**——想知道只能翻日志或翻转译。
这是「替你看着 Agent」真正兑现的那一半：前面做的都是"看"，这个是"能说"。

## 为什么用 ``@llm_tool`` 而不是 ``@plugin_entry``

2026-11-27 查证过（完整取舍见
``05-任务与实验/TASK-2026-11-27-Yui查问编码Agent活动-取舍待拍板.md``）：

- ``@plugin_entry`` 的消费者不含主对话模型——它要经喵能力分派
  （用户问 → Yui 调 ``dispatch_task`` → 喵能力侧模型挑入口 → 才轮到我们）。
  本机日志佐证：Yui 的工具表里 ``agent_deskmate`` 出现 0 次。
- 而这个用例正是官方文档那句「克制使用」的例外里说的
  「**必须**让主对话模型直接调用的能力」：用户当场问、Yui 当场答。

代价也认：每请求多一份 schema（那张表已经有 30+ 个工具，边际相对小），
以及 **main_server 重启后失效且插件探不到**——恢复靠重载插件。

## 三条硬规矩

1. **只收一句 ``question``，不收 id。** ``prompts_task_tools.py`` 的 docstring
   写得很明白：主对话会话**几轮就换一次**，给它 id 它记不住。
2. **描述写窄。** 明写"不是喵能力/使魔任务"——这是防误调最强的杠杆，
   因为 ``query_tasks`` 已经在答"在办什么"了，两条工具挨得太近。
3. **返回前脱敏。** ``tool_summary`` 里是命令原文，可能含密钥；
   用户目录路径也不该出现在送给模型的文本里（``redact`` + 家目录替换）。

## 数据从哪儿来

**只用内存里已有的东西，不新开 I/O**：tracker 的会话状态（谁在跑、灯是什么、
这一轮用了什么）、审批快照（谁在等）、最近通知流水（刚发生了什么）。

v1 **不做** jsonl 冷数据路径。理由：上面的三样已经覆盖"在跑 / 在等 /
刚发生"，而"三天前干了什么"是另一个问题，需要一份懒建的索引——
那是独立一块工作，混进来只会让这版两边都验不透。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .events import is_transport_session
from .panel_state import _DECIDED_BY_OUTCOME, _DECIDED_BY_SUBJECT
from .redact import redact

#: 工具名。``[A-Za-z0-9_.-]{1,64}`` 且不能全是点——拼进 callback URL 路径段。
TOOL_NAME = "ask_coding_agents"

#: 给模型看的描述。**窄是故意的**：``query_tasks`` 已经在答"在办什么"，
#: 两条工具挨得太近就会互相误调。所以这里把边界说到不留缝。
# 描述里那两句（点名数据源 + 不要派任务）是**必须的**，不是修辞。
#
# 2026-11-27 真机三轮：
#  · 问「刚才在干嘛」→ 用这个工具（5 次）
#  · 问「在干嘛」→ 派任务（0.6.29 加了「不要为此派任务」，没用）
#  · 问「刚才都在干什么」→ 又派任务，而且派的活是
#    **读 ~/.claude/projects——那正是这个工具的数据源**。
#
# 最后那一条说明了真正的原因：她不是更信任 dispatch_task，
# 是**不知道这个工具背后已经读了什么**。原先写「插件已经观测到的数据」
# 太虚，她无从判断那够不够。所以现在把数据源点名。
#
# 2026-11-27 真机：问「我的 CC **刚才**在干嘛」她调这个工具（5 次全是过去时），
# 问「我的 CC **在干嘛**」她改走 ``dispatch_task`` 派了个任务去跑 PowerShell。
# 根因在宿主侧——``prompts_task_tools.py`` 的 ``DISPATCH_TOOL_DESCRIPTION``
# 原话是「查资料、**看状态也算**」，它明说了"看状态"可以派给它。
# 于是"现在时"被她判成需要现场查，"过去时"才落到我们这儿。
#
# 而派任务是错的：慢（起任务 + 一连串审批）、要人点、
# 而且答案我们早就观测到了。所以描述里必须把这一格明确抢回来。
#
# 2026-11-29 真机（0.6.44 装机后）又问了一次「刚才那条怎么就让它跑了」，
# **她去了 query_tasks**，答"没有在办的任务啦，主人是指哪条呀？"——
# 3b 的能力加了，描述没改，她根本不知道这工具也管已决的审批。
# 描述里原先只有"审批**挂起**状态"，而这个问题问的是**已经决定**的那条。
# 0.6.27 那条教训的反面：写窄能防误调，但**加了能力不补描述，
# 等于没加**。所以这儿明确点出"为什么被放过/拒掉"这一格。
TOOL_DESCRIPTION = (
    "查问用户自己电脑上开着的 Claude Code 在跑什么、跑完了没有、"
    "有没有在等人、刚才出了什么事。"
    "**也回答「刚才那条审批为什么被放过/拒掉」——谁决定的、什么档、凭什么**"
    "（命令原文不在这儿，要知道具体命令去聊天里翻那张卡）。"
    "**它已经读过 ~/.claude/projects 里的会话记录、审批挂起状态和已决定的"
    "放行/拒绝记录——问 CC 刚才干了什么、刚才为什么放行时直接用它，"
    "不要派任务去读那些目录**，那是白费一遍还要人批准。"
    "目前只看得到 Claude Code；喵能力/使魔的任务用 query_tasks 问。"
    "闲聊不调。"
)

TOOL_PARAMETERS = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "description": "用户想问的那句话，例如「我的 CC 刚才在干嘛」。"
                           "留空就返回最近在跑的概况。",
        },
    },
}

#: 单次调用超时。这个工具只读内存，20 秒是给"宿主转发 + 模型解析"留的余量。
TOOL_TIMEOUT = 20.0

#: 摘要长度上限。**几百字**——再长模型会开始复述而不是概括，
#: 而用户等的是"一句话说清"。
#: 2026-11-28 K 条：这是**最后一道闸**，不再是唯一一道。原来三段共用它，
#: 于是 4–5 个会话就能把「有没有在等我」整段顶出 400 字之外——
#: 而那句话恰恰是这个工具存在的理由。
SUMMARY_MAX = 400

#: 各段各自的上限。**段与段之间不许互相挤**——见 ``SUMMARY_MAX`` 的注释。
PENDING_MAX = 5       # 待决审批最多列几条
SESSIONS_MAX = 5      # 会话最多列几个
NOTICES_MAX = 5       # 最近发生最多几条
AUDIT_MAX = 4         # 最近的放行/拒绝决定最多回几条（2026-11-29 3b）
LINE_MAX = 120        # 单行最多多少字

#: 灯 → 人话。**不把枚举名送给模型**——它不认识，而且会照着念出来。
_STATUS_WORDS = {
    "running": "在跑",
    "waiting": "在等人",
    "error": "出事了",
    "idle": "闲着",
    "stopped": "已关闭",
}


def _home() -> str:
    """用户主目录。拿不到就返回空串（调用方按"不替换"处理）。"""
    try:
        return str(Path(os.path.expanduser("~")))
    except Exception:  # noqa: BLE001 —— 取不到主目录不该让工具炸
        return ""


def _scrub(text: str, home: str, *, workspace_mode: str = "dirname",
            labels: dict[str, str] | None = None) -> str:
    """送给模型之前的最后一道处理。

    两步，都是必需的：

    1. ``redact()`` —— 密钥形状。``tool_summary`` 里是**命令原文**，
       ``export TOKEN=xxx`` 这种就在里面。
    2. **家目录替换成 ``~``** —— 用户目录路径不该出现在送给模型的文本里，
       而且它又长又占字数，替换后摘要能多说一件事。

    ``workspace_mode`` 管**家目录底下那一段**怎么给模型（2026-11-28，深审 K 条
    里标「可能」的那半）：

    - ``"dirname"``（默认）—— 保留**末级目录名**。用户在问"我在弄哪个项目"，
      没有这个名字 Yui 根本答不了，功能废一半。所以默认给。
    - ``"label"`` —— 只说「项目 A」「项目 B」，一个字节的真实路径都不给。
      给不想让任何目录名出机器的人。

    **为什么不是二选一的"给/不给"**：全不给的话这个工具退化成
    "有几个会话在跑"，而那正是它要取代的那句废话。
    """
    safe = redact(text or "")
    if home:
        # **两个方向都要换**。Windows 上 expanduser 给反斜杠，
        # 而命令行里常写成正斜杠。只换一边，另一半原样送给模型——
        # 2026-11-27 第一版正是这么漏的。
        for spelling in {home, home.replace("\\", "/"),
                        home.replace("/", "\\")}:
            if spelling:
                safe = safe.replace(spelling, "~")
    if workspace_mode == "label":
        safe = _label_workspaces(safe, labels)
    return safe


#: 「项目 A / 项目 B」的编号顺序。按第一次出现的次序发号，
#: 这样同一轮摘要里同一个项目始终是同一个字母——模型要靠它把
#: "这个项目出了什么事"归到一起去。
_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def _project_name(workspace: str, home: str) -> str:
    """工作目录 → **末级目录名**。给模型的那一份。

    ``D:\\demo\\N.E.K.O\\agent_deskmate`` → ``agent_deskmate``。

    **只给最后一级**：中间那些（``workspace`` / ``N.E.K.O``）对
    "哪个项目"这个问题没有信息量，却把用户名和盘布局一起送出去。
    深审 K 条点的正是这个：家目录换掉之后，项目目录名照旧原样出门。

    拿不到工作目录就返回空串——调用方按"不提项目"处理，不猜。
    """
    text = str(workspace or "").strip().rstrip("\\/")
    if not text:
        return ""
    # 先把家目录前缀去掉：剩下的最后一级就是项目名。
    if home:
        for spelling in {home, home.replace("\\", "/"),
                         home.replace("/", "\\")}:
            if spelling and text.lower().startswith(spelling.lower()):
                text = text[len(spelling):].strip("\\/")
                break
    parts = [p for p in re.split(r"[\\/]+", text) if p]
    return parts[-1] if parts else ""

#: 家目录替换之后剩下的路径段。形如 ``~/work/proj`` / ``~/pkg/a/b``。
_LABEL_PATH_RE = re.compile(r"~[\\/][^\s，。；、）)」』]+")


def _label_workspaces(text: str,
                      seen: dict[str, str] | None = None) -> str:
    """把 ``~/…`` 形式的路径换成「项目 A」这类编号。

    **只换 ``~`` 开头的**：那正是我们刚刚把家目录替换成的形态，
    所以这一段必然是我们自己造出来的。原样的绝对路径（``D:/other/x``）
    不换——它不是家目录下的东西，换了反而把"这个路径在工作区外"这个
    更重要的事实盖掉。

    ``seen`` 是**调用方共享的那本账**。整个摘要必须共用一本：
    各段各建一本的话，每个会话都叫「项目 A」，而模型要靠这个字母把
    "同一个项目出了什么事"归到一起去。默认值只是为了让单独调用它
    （测试、别处复用）不至于炸。
    """
    if seen is None:
        seen = {}

    def _sub(match: re.Match[str]) -> str:
        raw = match.group(0)
        name = seen.get(raw)
        if name is None:
            index = len(seen)
            name = (f"项目 {_LABELS[index]}"
                    if index < len(_LABELS) else f"项目 {index + 1}")
            seen[raw] = name
        return name

    return _LABEL_PATH_RE.sub(_sub, text)


def _elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return "不到 1 分钟"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟"


def summarize(*, sessions: list, approvals: list, notices: list,
              now: float, home: str = "",
              workspace_mode: str = "dirname",
              audit: list | None = None) -> str:
    """内存里的几样 → 一份几百字的摘要。**纯函数**，便于单测。

    ``sessions`` 是 ``ProgressTracker.sessions()``，
    ``approvals`` 是 ``ApprovalGateway.snapshot()``，
    ``notices`` 是最近的 ``Notice.headline``，
    ``audit`` 是最近的审批决定（``ApprovalGateway.audit_rows()``，
    **最新在前**；可省）。

    ``workspace_mode`` 见 ``_scrub``：``"dirname"``（默认）给末级目录名，
    ``"label"`` 只说「项目 A」。用户在问"我在弄哪个项目"，默认得答得出来。
    """
    home = home or _home()
    lines: list[str] = []
    # label 档的编号账本。**整个摘要共用一本**——各段各建一本的话，
    # 每个会话都叫「项目 A」，模型没法把同一个项目的事归到一起去。
    labels: dict[str, str] = {}

    pending = [row for row in approvals if row.get("state") == "pending"]

    # ── 在等的（最前：用户点这个工具要问的就是这件事）──
    # 2026-11-28 K 条从后面搬到前面。原顺序是会话 → 待审批 → 最近发生，
    # 共用 400 字；4–5 个会话时"有没有在等我"被 text[:399] 整段截掉。
    if pending:
        lines.append(f"⚠️ 有 {len(pending)} 个 Claude Code 的审批在等你：")
        for row in pending[:PENDING_MAX]:
            text = _scrub(str(row.get("tool_summary") or ""), home,
                         workspace_mode=workspace_mode, labels=labels)
            age = now - float(row.get("created_at") or now)
            lines.append(f"- {text}（已等 {_elapsed(age)}）")

    # ── 在跑的会话 ──
    # 只列有活动的： tracker 会留着彻底闲着的会话，全列出来就是浪费字数。
    active = [s for s in sessions
              if _light_of(s) != "idle"
              or now - float(getattr(s, "last_event_at", 0) or 0) <= 300]
    active.sort(key=lambda s: -float(getattr(s, "last_event_at", 0) or 0))

    if active:
        if lines:
            lines.append("")
        lines.append(f"有 {len(active)} 个 Claude Code 会话有活动：")
        for state in active[:SESSIONS_MAX]:
            agent = str(getattr(state, "agent", "") or "未知")
            light = _light_of(state)
            status = _STATUS_WORDS.get(light, light)
            if light == "waiting":
                status = {"input": "等你输入", "plan_review": "计划待审阅",
                          "question": "等你回答"}.get(
                              getattr(state, "waiting_kind", ""), status)
            age = now - float(getattr(state, "last_event_at", 0) or 0)
            kinds = getattr(state, "round_kinds", None) or {}
            tally = ", ".join(
                f"{name} {count} 次"
                for name, count in sorted(kinds.items(),
                                          key=lambda kv: (-kv[1], kv[0]))[:3])
            # 短会话 id：**两个 claude-code 分会话不带它就读不出谁是谁**。
            # 披露级别和 AgentHUD 卡片一样（那儿也显示 8 位），不是新泄。
            raw_session = str(getattr(state, "session", "") or "")
            short = "" if is_transport_session(raw_session) else raw_session[:8]
            who = f"{agent} · {short}" if short else agent
            # **项目名**（2026-11-28）。用户在问"我在弄哪个项目"，
            # 没有这个名字这个工具就退化成"有几个会话在跑"——而那正是它
            # 要取代的那句废话。所以默认给末级目录名；
            # 更严的模式见 ``_scrub`` 的 ``workspace_mode``。
            #
            # **label 档也要走**：只脱敏流水段是不够的——会话段自己就在
            # 报目录名，用户设了更严的档却照样出去，那个开关就是假的。
            project = _project_name(
                str(getattr(state, "workspace", "") or ""), home)
            if project:
                if workspace_mode == "label":
                    project = _label_workspaces(f"~/{project}", labels)
                who += f" · {project}"
            bit = f"- {who}：{status}"
            if age > 0:
                bit += f"，最近动静 {_elapsed(age)}前"
            if tally:
                bit += f"，这一轮 {tally}"
            lines.append(_clip_line(bit, LINE_MAX))
    else:
        lines.append("没有在跑的 Claude Code 会话。")

    # ── 最近发生 ──
    if notices:
        lines.append("")
        lines.append("最近发生：")
        for line in list(notices)[-NOTICES_MAX:]:
            clean = _scrub(str(line), home,
                           workspace_mode=workspace_mode, labels=labels)
            lines.append(f"- {_clip_line(clean, LINE_MAX)}")

    # ── 最近的放行/拒绝决定（2026-11-29 方向三 3b）──
    # 回答"刚才那条怎么就让它跑了"。在此之前这个工具只能答"在跑/在等/刚发生"，
    # 事后追问没有入口——用户想问"凭什么放的"只能去翻 audit.jsonl。
    #
    # **刻意不列 tool_summary**：那是命令原文，而这个工具的产出会进主对话
    # 模型的上下文。只回三样——谁决定的、什么档、凭什么。会话 id 仍给 8 位
    # 短号，和上面会话段同一披露级别，不是新泄。
    #
    # 主语复用 ``panel_state._DECIDED_BY_SUBJECT``：那儿是 G 条（2026-11-28）
    # 刚修好的"谁放行的"判据，原来写成"你"会把 AI/规则放行算到用户头上。
    # **不另写一套**——两套判据必然漂移，而这个项目已经为"两套判据"付过学费。
    #
    # **``audit`` 是最新在前**（``ApprovalGateway.audit_rows()`` 的顺序），
    # 所以取前几条而不是后几条——写成 ``[-N:]`` 会拿到最旧的 N 条，
    # 那正好是最不该看的。
    if audit:
        decided = [row for row in audit if row.get("decided_by")]
        if decided:
            lines.append("")
            lines.append("最近的放行/拒绝决定：")
            for row in decided[:AUDIT_MAX]:
                lines.append(
                    f"- {_audit_line(row, home, workspace_mode, labels)}")

    text = "\n".join(lines)
    if len(text) > SUMMARY_MAX:
        text = text[:SUMMARY_MAX - 1] + "…"
    return text


def _audit_line(row: dict, home: str, workspace_mode: str,
                labels: dict[str, str]) -> str:
    """一条审计 → 一行人话。**不含命令原文**（见 ``summarize`` 的说明）。"""
    by = str(row.get("decided_by") or "")
    decision = str(row.get("decision") or "")
    verb = "允许" if decision == "allow" else (
        "拒绝" if decision == "deny" else "没有决定")
    severity = str(row.get("severity") or "")
    rule = str(row.get("rule") or "")
    grade = f"{severity}/{rule}" if severity and rule else (severity or rule)

    if by in _DECIDED_BY_OUTCOME:
        # 到期/回填断开：``_DECIDED_BY_OUTCOME`` 那句**本身就是结论**
        # （「到期未决定」「回填时连接断开，没送出去」），**不再接动词**。
        # 接了会拼出「到期未决定没有决定了」这种话——2026-11-29 真机数据
        # 上一次就撞见了，规格 §2 硬规则 1 说的"到期不记成拒绝"也会被
        # 这句病句搅浑。
        bit = _DECIDED_BY_OUTCOME[by]
    else:
        bit = f"{_DECIDED_BY_SUBJECT.get(by, '有东西')}{verb}了"
    if grade:
        bit += f"（{grade}）"
    short = str(row.get("session_id") or "")[:8]
    if short:
        bit += f" 会话 {short}"
    # **命令摘要（脱敏后）**——2026-11-29 补，原先这条不给。
    #
    # 为什么不给的写法是错的：同一份摘要里「**待决**」那段从 0.6.27 起一直在给
    # 脱敏后的命令摘要（走同一个 ``_scrub``，密钥形状由 ``redact()`` 打成 ***）。
    # 已决这段不给，并没有减少真实泄露——同一个模型、同一套脱敏、同一份摘要——
    # 买到的只是不一致。后果用户当场撞到：问"刚才那条是什么"，
    # Yui 答得出谁放的、什么档，答不出是什么命令。
    #
    # 大小姐当时的原话是「命令摘要照走现有脱敏，不给原命令」。我读成了
    # "不要命令"——但"照走脱敏"这句话只在**包含**摘要时才有意义，
    # 不然何必提脱敏。所以补齐，口径与待决段一致。
    command = _scrub(str(row.get("tool_summary") or ""), home,
                     workspace_mode=workspace_mode, labels=labels)
    if command:
        bit += f"：{command}"
    reason = _scrub(str(row.get("reason") or ""), home,
                    workspace_mode=workspace_mode, labels=labels)
    if reason:
        bit += f" —— {reason}"
    return _clip_line(bit, LINE_MAX)


def _clip_line(text: str, limit: int) -> str:
    """单行截断。**只在行级截**——段与段之间不许互相挤（K 条）。"""
    text = str(text or "")
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _light_of(state: object) -> str:
    """``Light`` 枚举 → 字符串。两种形态都要认（真枚举 / 测试里的裸串）。"""
    light = getattr(state, "light", "")
    return str(getattr(light, "value", light) or "idle")


def empty_answer() -> str:
    """一条活动都没有时给模型的话。

    **必须明确说"没有"**：让 Yui 能直接答"没有"，而不是拿着一份空摘要编。
    这是用户点名的验收项之一——误报和漏报在这个工具上一样贵。
    """
    return ("我这边没有在跑的 Claude Code 会话，也没有在等的审批。"
            "喵能力/使魔那边的任务我看不见，要那些得另问。")
