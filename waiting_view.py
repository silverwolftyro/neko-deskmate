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

import hashlib
import html
import math
import re
import time
from dataclasses import dataclass

from .agent_identity import agent_display
from .approval import IRREVERSIBLE_CLASSES, compact_path
from .background import (
    BACKGROUND_ACTIVE,
    BACKGROUND_CLEAR,
    BACKGROUND_SCHEDULED,
    BACKGROUND_STATUSES,
    BACKGROUND_UNKNOWN,
    BACKGROUND_UNOBSERVED,
    DEFAULT_BACKGROUND_SILENCE_SECONDS,
    background_is_stale,
)
from .broadcast import SEVERITY_LABEL
from .commands import COMMAND_DISPLAY_MAX
from .completion import activity_label
from .events import is_transport_session
from .hub_card_view import (
    COMPACT_CARD_CSS,
    SubagentSummary,
    normalize_hub_card_mode,
    render_compact_card,
    subagent_summaries,
)
from .security_alert import summary_for as security_alert_summary
from .session_policy import (
    BLOCKING_WAITING_KINDS,
    IDLE_AFTER_SECONDS,
    INTERACTIVE_WAITING_KINDS,
    RECENT_ACTION_TTL_SECONDS,
)
from .stage_policy import stage_from_lead, stage_from_tool, waiting_stage

#: 面板标题。窗口内直接以视图标题显示页签，与「任务」并列。
TITLE = "同桌猫 · 任务卡"

#: 会话多久没动静就从面板上消失。与 ``tracker`` 的 ``unclosed_action_seconds``
#: 默认值同义——"多久没动静算结束"只该有一个判据。

#: 已关闭卡片的默认保留时长。用户可在设置面板逐项调整；0 表示立即隐藏。
DEFAULT_STOPPED_RETENTION_SECONDS = {
    "user_exit": 15.0,
    "session_clear": 60.0,
    "unknown": IDLE_AFTER_SECONDS,
}
STOPPED_RETENTION_MAX_SECONDS = 86400.0

#: 「忽视」只隐藏 Hub 卡片 15 分钟；不抑制通知，不终止会话。
HUB_SNOOZE_SECONDS = 15 * 60
HUB_INTENT_MODES = ("stage", "expected", "compare")
HUB_TOOL_NAME_MODES = ("original", "zh", "both")
HUB_DETAIL_OPTIONS = ("natural", "stage", "concise")
DEFAULT_HUB_DETAIL_OPTIONS = ("natural", "stage")
RECENT_ACTION_DISPLAY_LIMIT = 3

TOOL_LABELS_ZH = {
    "Bash": "终端",
    "PowerShell": "终端",
    "Read": "读取文件",
    "Edit": "编辑文件",
    "Write": "写入文件",
    "MultiEdit": "批量编辑",
    "NotebookEdit": "编辑笔记本",
    "Glob": "查找文件",
    "Grep": "搜索内容",
    "WebFetch": "抓取网页",
    "WebSearch": "网页搜索",
    "Task": "子任务",
    "Agent": "子代理",
    "TodoWrite": "更新任务清单",
    "TaskCreate": "创建任务",
    "TaskUpdate": "更新任务",
    "TaskList": "查看任务列表",
    "ExitPlanMode": "提交计划",
    "AskUserQuestion": "询问用户",
}
HUB_RESTORE_ACTION = "hub_restore_cards"
HUB_RESTORE_CARD_ENTRY = "hub_restore_card"
HUB_DISMISS_ENTRY = "hub_dismiss_card"
HUB_TOGGLE_ENTRY = "hub_toggle_card"
HUB_TOGGLE_SUBS_ENTRY = "hub_toggle_subagents"
HUB_CONFIRM_BACKGROUND_END_ENTRY = "hub_confirm_background_end"
INPUT_GUARD_DECIDE_ENTRY = "input_guard_decide"
INPUT_GUARD_REVOKE_ENTRY = "input_guard_revoke"
INPUT_GUARD_ACK_ENTRY = "input_guard_ack"
SECURITY_ALERT_ACK_ENTRY = "security_alert_ack"


def normalize_hub_intent_mode(value: object) -> str:
    """Normalize new stage modes and safely migrate legacy saved values."""
    mode = str(value or "").strip().lower()
    aliases = {"direction": "stage", "goal": "stage", "both": "compare"}
    mode = aliases.get(mode, mode)
    return mode if mode in HUB_INTENT_MODES else "stage"


def normalize_hub_tool_name_mode(value: object) -> str:
    """Display-only tool naming; never changes the underlying tool identifier."""
    mode = str(value or "").strip().lower()
    return mode if mode in HUB_TOOL_NAME_MODES else "original"


def normalize_hub_detail_options(value: object) -> tuple[str, ...]:
    """Normalize optional third-line enhancements without inventing defaults."""
    if value is None:
        return DEFAULT_HUB_DETAIL_OPTIONS
    if isinstance(value, str):
        items = re.split(r"[,，\s]+", value)
    elif isinstance(value, (list, tuple, set, frozenset)):
        items = list(value)
    else:
        return DEFAULT_HUB_DETAIL_OPTIONS
    selected = {str(item).strip().lower() for item in items}
    return tuple(item for item in HUB_DETAIL_OPTIONS if item in selected)


def format_tool_names(value: str, mode: object = "original") -> str:
    """Format direct tool names for Hub only; unknown tools stay unchanged."""
    mode = normalize_hub_tool_name_mode(mode)
    names = [name.strip() for name in str(value or "").split("、") if name.strip()]
    formatted: list[str] = []
    for name in names:
        label = TOOL_LABELS_ZH.get(name)
        if mode == "zh" and label:
            formatted.append(label)
        elif mode == "both" and label:
            formatted.append(f"{name}（{label}）")
        else:
            formatted.append(name)
    return "、".join(formatted)


def normalize_stopped_retention(values: object) -> dict[str, float]:
    """收敛关闭保留配置；坏值退回默认，合法值限制在 0..24 小时。"""
    source = values if isinstance(values, dict) else {}
    result: dict[str, float] = {}
    for cause, default in DEFAULT_STOPPED_RETENTION_SECONDS.items():
        try:
            value = float(str(source.get(cause, default)).strip())
        except (TypeError, ValueError):
            value = default
        if value != value or value in (float("inf"), float("-inf")):
            value = default
        result[cause] = min(STOPPED_RETENTION_MAX_SECONDS, max(0.0, value))
    return result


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

WAITING_CSS = """
html, body { margin: 0; padding: 0; overflow-y: auto; scrollbar-gutter: stable; }
section { padding: 8px; font-size: 13px; line-height: 1.4; max-width: 100%;
          width: 100%; box-sizing: border-box; overflow-x: hidden;
          overflow-y: visible;
          overflow-wrap: anywhere; word-break: break-word;
          color: var(--neko-popup-text, #333); }
.head { display: flex; align-items: center; gap: 8px; margin: 0 0 8px; }
.count { color: var(--neko-popup-text-sub, #888); font-size: 12px; }
.session { border: 1px solid var(--neko-popup-border-color, #e4e4e7);
           border-radius: 9px; padding: 7px 9px; margin: 0 0 6px;
           background: var(--neko-popup-bg, rgba(255,255,255,.9));
           max-width: 100%; width: 100%; min-width: 0; box-sizing: border-box;
           overflow-x: hidden; overflow-wrap: anywhere;
           word-break: break-word; }
.session.expanded { max-height: 360px; overflow: auto;
                    scrollbar-gutter: stable; }
.session.collapsed { padding: 5px 9px; }
.session.collapsed.manage-menu:not(details) { display: flex; align-items: center; gap: 8px; }
.session.collapsed > .capsule { width: 100%; min-width: 0; }
.session.collapsed .manage { display: none; }
.capsule > .who, .session > .who { margin-bottom: 2px; min-width: 0; max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }
.identity { min-width: 0; overflow-wrap: anywhere; color: var(--neko-popup-text-sub, #71717a);
            font-size: 11px; font-weight: 400; line-height: 1.35; }
.detail-identity { margin: 0 0 4px; }
.status-line { display: flex; align-items: center; gap: 6px; flex-wrap: wrap;
               min-width: 0; margin: 0 0 2px; }
.status-line .activity { min-width: 0; overflow-wrap: anywhere;
                         color: var(--neko-popup-text, #333); font-size: 12px; }
.status-line .tool { min-width: 0; overflow-wrap: anywhere;
                     color: var(--neko-popup-text-sub, #666); font-size: 11px;
                     padding-left: 6px; border-left: 1px solid var(--neko-popup-border-color, #e4e4e7); }
.capsule > .meta, .session > .meta { margin: 0; min-width: 0;
                                     overflow: visible; text-overflow: clip;
                                     white-space: normal; overflow-wrap: anywhere;
                                     color: var(--neko-popup-text-sub, #666);
                                     font-size: 12px; }
.session > .capsule { cursor: pointer; list-style: none; position: relative;
                         display: flex; flex-direction: column; align-items: stretch;
                         gap: 0; padding-right: 14px; }
.capsule-chevron { position: absolute; top: 1px; right: 3px; display: inline-block;
                   font-size: 11px; line-height: 1; pointer-events: none;
                   opacity: .65; color: var(--neko-popup-text-sub, #888); }
.capsule-toggle { position: absolute; inset: 0; width: 100%; height: 100%;
                  padding: 0; border: 0; background: transparent; cursor: pointer; }
.manage-menu.expanded > .capsule { margin-bottom: 4px; }
.session.run .badge.run { animation: deskmate-breathe 2.8s ease-in-out infinite; }
@keyframes deskmate-breathe {
  0%, 100% { opacity: .55; }
  50% { opacity: 1; }
}
@media (prefers-reduced-motion: reduce) {
  .session.run .badge.run { animation: none; }
}
.session.waiting { border-color: var(--neko-popup-accent, #2a7bc4); }
.session.error { border-color: var(--neko-popup-error, #dc2626); }
.session.complete { border-color: var(--neko-popup-success, #16a34a);
                   background: var(--neko-popup-complete-bg, rgba(22,163,74,.08)); }
.session.complete .capsule-chevron { color: var(--neko-popup-success, #16a34a); }
.session.stopped { border-style: dashed;
                   background: var(--neko-hud-subtle-bg, #f4f4f5); }
.who { font-weight: 600; margin: 0 0 2px; display: flex;
      align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0;
      max-width: 100%; overflow-wrap: anywhere; }
.pending { color: var(--neko-popup-text-sub, #666); font-size: 11px;
           font-weight: 400; }
.badge { display: inline-block; font-size: 10px; padding: 1px 6px;
         border-radius: 999px; vertical-align: middle;
         white-space: nowrap; flex-shrink: 0; }
.badge.run { background: var(--neko-popup-success-bg, #dcfce7);
             color: var(--neko-popup-success, #166534); }
.badge.wait { background: var(--neko-popup-accent-bg, #fef3c7);
              color: var(--neko-popup-accent, #92400e); }
.badge.err { background: var(--neko-popup-error-bg, #ffe4e6);
             color: var(--neko-popup-error, #9f1239); }
.badge.idle { background: var(--neko-hud-subtle-bg, #f4f4f5);
              color: var(--neko-popup-text-sub, #52525b); }
.badge.done { background: var(--neko-popup-accent-bg, #eef2ff);
              color: var(--neko-popup-accent, #3730a3); }
.badge.complete { background: var(--neko-popup-success-bg, #dcfce7);
                  color: var(--neko-popup-success, #166534); }
.badge.stopped { background: transparent;
                 border: 1px solid var(--neko-popup-border-color, #a1a1aa);
                 color: var(--neko-popup-text-sub, #71717a); }
.badge.risk { background: var(--neko-popup-error-bg, #fee2e2);
              color: var(--neko-popup-error, #991b1b); }
.risk-banner { background: var(--neko-popup-error-bg, rgba(220,38,38,.08));
               border: 1px solid var(--neko-popup-error-border, rgba(220,38,38,.2));
               color: var(--neko-popup-error, #dc2626);
               padding: 6px 8px; border-radius: 6px; margin: 4px 0 6px;
               max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }
.notice-banner { background: var(--neko-hud-subtle-bg, rgba(0,0,0,.05));
                 border: 1px solid var(--neko-popup-border-color, #e5e7eb);
                 color: var(--neko-popup-text-sub, #52525b);
                 padding: 6px 8px; border-radius: 6px; margin: 4px 0 6px;
                 max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }
.doing { color: var(--neko-popup-text, #3f3f46); font-size: 12px; margin: 0 0 2px;
        max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }
.meta { color: var(--neko-popup-text-sub, #71717a); font-size: 12px; margin: 0 0 6px;
       max-width: 100%; overflow-wrap: anywhere; word-break: break-word; }
.ask { background: var(--neko-hud-subtle-bg, rgba(0,0,0,.04));
       border-radius: 7px; padding: 7px 8px; margin: 6px 0 0;
       max-width: 100%; width: 100%; min-width: 0; box-sizing: border-box;
       overflow: hidden; }
.ask > p { margin: 0 0 4px; display: block; max-height: 3.6em; overflow: hidden;
           white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-all;
           max-width: 100%; }
.ask .dir, .dir { color: var(--neko-popup-text-sub, #71717a); font-size: 11px;
                 max-width: 100%; width: 100%; min-width: 0; box-sizing: border-box;
                 overflow: hidden; }
.dir-text { display: block; max-width: 100%; white-space: nowrap; overflow: hidden;
            text-overflow: ellipsis; }
.path-more { display: block; margin-left: 0; max-width: 100%; clear: both;
             overflow-wrap: anywhere; word-break: break-all; }
.path-more summary { cursor: pointer; color: var(--neko-popup-accent, #2a7bc4); }
.path-more code { display: block; margin-top: 4px; padding: 6px 8px;
                  border-radius: 6px; white-space: pre-wrap; word-break: break-all;
                  background: var(--neko-popup-bg, rgba(255,255,255,.9));
                  font: 11px/1.5 Consolas, Menlo, monospace; max-width: 100%;
                  overflow-wrap: anywhere; }
.row { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.row button { font-size: 12px; padding: 4px 10px; cursor: pointer;
              border-radius: 6px; border: 1px solid var(--neko-popup-accent, #2a7bc4);
              background: var(--neko-popup-bg, rgba(255,255,255,.9));
              color: var(--neko-popup-accent, #2a7bc4); }
.row button.once { background: var(--neko-popup-accent, #2a7bc4);
                   color: var(--neko-popup-bg, #fff); }
.row button.deny { border-color: var(--neko-popup-error, #dc2626);
                   color: var(--neko-popup-error, #dc2626);
                   background: transparent; }
.row button.explain { border: 0; background: transparent; padding-left: 0;
                      color: var(--neko-popup-accent, #2a7bc4); }
.manage button { border-radius: 999px; padding: 3px 9px; }
.manage .pending { flex-basis: 100%; }
.recovery { margin-top: 6px; color: var(--neko-popup-text-sub, #888);
            font-size: 11px; }
.recovery > summary { cursor: pointer; list-style: none; }
.recovery > summary::-webkit-details-marker { display: none; }
.recovery > summary::marker { content: ""; }
.recovery .row { margin-top: 4px; }
.ignored { margin-top: 8px; border: 1px solid var(--neko-popup-border-color, #e4e4e7);
           border-radius: 9px; padding: 4px 10px;
           background: var(--neko-hud-subtle-bg, #f4f4f5);
           color: var(--neko-popup-text-sub, #71717a); font-size: 12px; }
.ignored > summary { cursor: pointer; list-style: none; }
.ignored > summary::-webkit-details-marker { display: none; }
.ignored > summary::marker { content: ""; }
.ignored-item { border-top: 1px solid var(--neko-popup-border-color, #e4e4e7);
                padding: 6px 0 2px; margin-top: 4px; }
.ignored-item:first-of-type { border-top: 0; }
.ignored-item .who { font-size: 12px; }
.ignored-item .meta { margin-bottom: 2px; }
.input-guard {
  position: sticky; top: 0; z-index: 20;
  border: 2px solid var(--neko-popup-error, #dc2626);
  border-radius: 10px; padding: 9px 10px; margin: 0 0 8px;
  background: var(--neko-popup-error-bg, #fee2e2);
  color: var(--neko-popup-error, #991b1b);
  max-width: 100%; box-sizing: border-box;
  overflow-wrap: anywhere; word-break: break-word;
  box-shadow: 0 6px 18px rgba(127,29,29,.18);
}
.input-guard .guard-title { font-weight: 800; font-size: 14px; margin: 0 0 4px; }
.input-guard .guard-meta { font-size: 11px; margin: 0 0 4px; }
.input-guard .guard-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.input-guard .guard-actions button {
  font-size: 12px; padding: 4px 10px; cursor: pointer;
  border-radius: 6px; border: 1px solid currentColor;
  background: var(--neko-popup-bg, #fff); color: inherit;
}
.input-guard .guard-actions button.once {
  background: var(--neko-popup-error, #dc2626); color: #fff;
}
.input-guard.unconfirmed { border-style: dashed; }
@media (max-width: 420px) {
  section { padding: 6px; }
  .session.collapsed:not(details), .session.collapsed > summary { flex-wrap: wrap; }
}
.log { color: var(--neko-popup-text-sub, #52525b); font-size: 12px; margin: 8px 0 0; }
.log > summary { cursor: pointer; list-style: none; }
.log > summary::-webkit-details-marker { display: none; }
.log > summary::marker { content: ""; }
.log ul { margin: 4px 0 0; padding-left: 18px; }
.log li { margin: 0 0 2px; }
"""

WAITING_CSS += COMPACT_CARD_CSS

#: 四态灯 → 徽标文案与 class。**给用户看的是人话，不是枚举名**。
#:
#: ``done``（2026-11-29 加）= 真跑完过、现在安静了。**和 ``idle`` 不是一回事**：
#: ``idle`` 是"从没跑过东西"，``done`` 是"刚停下来"。用户看见「已停下来」
#: 知道控制权回到自己手上，看见「闲着」知道那是个空会话。原来的四态把两者混成一个，
#: 于是刚跑完的会话显示「闲着」——2026-11-27 真机上 Yui 就说错过
#: 「已经跑完闲着啦」，用户原话「不可能跑完一条你就死了」。
_STATUS = {
    "running": ("运行中", "run"),
    "waiting": ("等你回话", "wait"),
    "error": ("出事了", "err"),
    "idle": ("闲着", "idle"),
    "done": ("✓ 已停下来", "complete"),
    "stopped": ("已关闭", "stopped"),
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
    rule: str = ""
    #: **完整命令**的字数，不是摘要的字数。用户拿它判断"我看全了没有"。
    command_length: int = 0
    #: 这条已经等了多久。**不是会话的"最近动静"**——会话可能刚跑完一步，
    #: 而那张卡从一步之前就挂在那儿了。用户问的是"这事等了我多久"。
    wait_age: float = 0.0
    #: L0 判定的动作类别（``recoverable`` / ``irreversible``）。
    #: 与严重度独立：可恢复不等于低风险，横幅必须同时看这一维。
    action_class: str = ""
    uncertain: bool = False
    uncertainty_reasons: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    #: 检查时唯一目标不存在；只抑制红色风险外观，不放宽审批门控。
    target_missing: bool = False
    #: 只读预览与目标路径不确定：Hub 也要给出明确结论，不能套高风险模板。
    dry_run: bool = False
    opaque_target: bool = False
    tool_name: str = ""
    plan: str = ""

    @property
    def buttons(self) -> dict[str, dict[str, object]]:
        """Hub 给「允许这一次 / 拒绝 / 这是什么」。

        2026-12-01：恢复所有风险档的「允许这一次」。它只放行当前这一条，
        不写规则、不扩大授权；高风险横幅与「这是什么」仍在，用户要看全文
        可回聊天审批卡。此前按 80 字摘要撤掉允许，会让 Hub 变成只能拒绝。
        id 前缀 request_id，避免两条审批互相覆盖。
        """
        rid = self.request_id
        if self.tool_name == "ExitPlanMode":
            return {
                f"plan_accept_{rid}": {
                    "entry": "approval_decide",
                    "args": {"request_id": rid, "decision": "allow",
                             "option": "accept_edits"},
                    "label": "批准并自动接受编辑", "class": "once",
                },
                f"plan_manual_{rid}": {
                    "entry": "approval_decide",
                    "args": {"request_id": rid, "decision": "allow",
                             "option": "manual"},
                    "label": "批准并手动确认编辑", "class": "once",
                },
                f"plan_deny_{rid}": {
                    "entry": "approval_decide",
                    "args": {"request_id": rid, "decision": "deny",
                             "option": "deny"},
                    "label": "拒绝并继续规划", "class": "deny",
                },
                f"explain_{rid}": {"entry": "approval_explain",
                                   "args": {"request_id": rid},
                                   "label": "这是什么", "class": "explain"},
            }
        buttons = {
            f"once_{rid}": {
                "entry": "approval_decide",
                "args": {"request_id": rid, "decision": "allow",
                         "scope": "once"}},
            f"deny_{rid}": {"entry": "approval_decide",
                            "args": {"request_id": rid, "decision": "deny"}},
            f"explain_{rid}": {"entry": "approval_explain",
                               "args": {"request_id": rid}},
        }
        return buttons


def _is_real_action(row: ApprovalRow) -> bool:
    return not row.dry_run and not row.target_missing


def _is_irreversible(row: ApprovalRow) -> bool:
    return _is_real_action(row) and (
        row.action_class in IRREVERSIBLE_CLASSES or row.rule == "discard")


def _is_high_risk(row: ApprovalRow) -> bool:
    return _is_real_action(row) and (
        row.risk in ("critical", "high") or _is_irreversible(row))


@dataclass(frozen=True)
class SessionCard:
    """一个会话的一格。"""

    agent: str
    session: str
    status: str                 # running / waiting / error / idle / done / stopped
    elapsed: float
    summary: str                # 普通视图的一句确定状态；不含工具统计
    approvals: tuple[ApprovalRow, ...]
    workspace: str = ""
    session_title: str = ""
    intent_user_task: str = ""
    intent_agent_lead: str = ""
    stage_task: str = ""
    expected_task: str = ""
    stage_kind: str = ""
    current_tool: str = ""
    recent_behavior: str = ""
    continuous_seconds: int = 0
    intent_mode: str = "direction"
    tool_name_mode: str = "original"
    detail_options: tuple[str, ...] = DEFAULT_HUB_DETAIL_OPTIONS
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
    waiting_kind: str = ""
    close_cause: str = "unknown"
    background_status: str = BACKGROUND_UNOBSERVED
    background_stale: bool = False
    card_mode: str = "minimal"
    subagents: tuple[SubagentSummary, ...] = ()

    @property
    def waiting(self) -> bool:
        return bool(self.approvals)

    def activity_signature(self) -> tuple:
        """关闭卡片后用于识别新活动的签名；刻意不含年龄，避免每分钟自行恢复。"""
        return (self.agent, self.session, self.status,
                tuple((a.request_id, a.risk, a.rule, a.action_class,
                       a.command_length, a.uncertain, a.uncertainty_reasons,
                       a.actions, a.working_directory, a.target_missing,
                       a.dry_run, a.opaque_target, a.tool_name)
                      for a in self.approvals),
                tuple(a.text for a in self.approvals),
                self.summary, self.doing, self.resume, self.workspace,
                self.session_title, self.intent_user_task, self.intent_agent_lead,
                self.stage_task, self.expected_task, self.stage_kind,
                self.current_tool, self.recent_behavior,
                _age_bucket(self.continuous_seconds),
                self.intent_mode, self.tool_name_mode, self.detail_options,
                self.waiting_kind, self.close_cause, self.background_status,
                self.card_mode,
                tuple((row.agent_id, row.last_kind, row.failed, row.last_seen)
                      for row in self.subagents))

    def signature(self) -> tuple:
        # 年龄按分钟取整——每秒变的话就是每秒一次投递，而这个面板
        # 挂在审批 tick 上（见 ``_sync_waiting_view``）。
        return (self.activity_signature(), self.background_stale,
                _age_bucket(self.elapsed),
                tuple(_age_bucket(a.wait_age) for a in self.approvals))

    @property
    def manageable(self) -> bool:
        """待决审批与错误必须保持可见；其余卡片允许用户隐藏。"""
        return not self.waiting and self.status != "error"


def _has_irreversible(card: SessionCard) -> bool:
    return any(_is_irreversible(row) for row in card.approvals)


def _has_high_risk(card: SessionCard) -> bool:
    return any(_is_high_risk(row) for row in card.approvals)


@dataclass(frozen=True)
class InputGuardRow:
    """One persistent security banner; acknowledgement preserves the audit trail."""

    incident_id: str
    agent: str
    session: str
    state: str
    summary: str
    action: str
    target: str
    created_at: float
    updated_at: float
    expires_at: float = 0.0
    input_digest: str = ""
    cancel_result: str = ""

    def signature(self) -> tuple:
        return (
            self.incident_id, self.agent, self.session, self.state,
            self.summary, self.action, self.target,
            _age_bucket(self.created_at), _age_bucket(self.updated_at),
            _age_bucket(self.expires_at), self.input_digest, self.cancel_result,
        )


@dataclass(frozen=True)
class SecurityAlertRow:
    """One persistent security banner; acknowledgement is not authorization."""

    alert_id: str
    agent: str
    reason_code: str
    rule: str
    risk_tier: str
    count: int
    created_at: float
    updated_at: float
    version: int

    def signature(self) -> tuple:
        return (
            self.alert_id, self.agent, self.reason_code, self.rule,
            self.risk_tier, self.count, _age_bucket(self.created_at),
            _age_bucket(self.updated_at), self.version,
        )


@dataclass(frozen=True)
class WaitingState:
    """面板的一次快照。纯数据，便于单测。"""

    cards: tuple[SessionCard, ...]
    notices: tuple[str, ...]
    hidden_count: int = 0
    ignored: tuple[IgnoredCard, ...] = ()
    input_guard: tuple[InputGuardRow, ...] = ()
    security_alerts: tuple[SecurityAlertRow, ...] = ()
    # 用户显式展开 / 收起的卡片；刷新后保留，不重新折回。
    open_cards: tuple[tuple[str, str, bool], ...] = ()
    open_subs: tuple[tuple[str, str, bool], ...] = ()
    refreshed_at: float = 0.0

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
        return (self.count + len(self.input_guard) + len(self.security_alerts),
                tuple(c.signature() for c in self.cards),
                self.notices, self.hidden_count,
                tuple(card.signature() for card in self.ignored),
                tuple(row.signature() for row in self.input_guard),
                tuple(row.signature() for row in self.security_alerts),
                self.open_cards, self.open_subs)


@dataclass(frozen=True)
class IgnoredCard:
    """仍在活跃、但被限时忽视的卡片摘要；不包含命令或 transcript。"""

    agent: str
    session: str
    title: str
    status: str
    detail: str
    remaining_minutes: int

    def signature(self) -> tuple:
        return (self.agent, self.session, self.title, self.status,
                self.detail, self.remaining_minutes)


def ignored_card(card: SessionCard, until: float, now: float) -> IgnoredCard:
    title = _card_title(card.agent, card.session, card.session_title)
    status = _STATUS.get(card.status, _STATUS["idle"])[0]
    if card.status == "waiting":
        status = {"input": "等你输入", "plan_review": "计划待审阅",
                  "question": "等你回答"}.get(card.waiting_kind, status)
    if (not card.approvals and card.status not in {"error", "stopped"}
            and card.waiting_kind not in BLOCKING_WAITING_KINDS):
        status = {
            BACKGROUND_ACTIVE: "运行中",
            BACKGROUND_SCHEDULED: "定时唤醒中",
            BACKGROUND_UNKNOWN: "结束状态未确认",
        }.get(card.background_status, status)
    return IgnoredCard(
        agent=card.agent, session=card.session, title=title, status=status,
        detail=card.doing or card.summary,
        remaining_minutes=max(1, math.ceil((until - now) / 60.0)),
    )


@dataclass(frozen=True)
class HubDismissal:
    """一次纯展示层的关闭 / 忽视；不修改 tracker 或通知状态。"""

    mode: str                 # close / snooze
    activity: tuple
    until: float = 0.0        # close 为 0；snooze 为绝对到期时间


def hub_dismissal_hides(card: SessionCard, dismissal: HubDismissal,
                        now: float) -> bool:
    if not card.manageable:
        return False
    if dismissal.mode == "snooze":
        return now < dismissal.until
    if dismissal.mode == "close":
        return card.activity_signature() == dismissal.activity
    return False


def _card_action_id(card: SessionCard, mode: str) -> str:
    return _session_action_id(card.agent, card.session, mode)


def _session_action_id(agent: str, session: str, mode: str) -> str:
    raw = f"{agent}\0{session}".encode("utf-8")
    return f"hub_{mode}_{hashlib.sha256(raw).hexdigest()[:16]}"


# ── 纯函数层：快照 → 面板状态 ──────────────────────────────────────────

def session_cards(*, approvals: list[dict], sessions: list, now: float,
                  max_sessions: int | None = MAX_SESSIONS,
                  stopped_retention: dict[str, float] | None = None,
                  dismissals: dict[tuple[str, str], HubDismissal] | None = None,
                  background_silence_seconds: float = DEFAULT_BACKGROUND_SILENCE_SECONDS,
                  intent_mode: str = "direction",
                  tool_name_mode: str = "original",
                  detail_options: object = None,
                  show_recent_behavior: bool = False,
                  card_mode: str = "minimal",
) -> tuple[SessionCard, ...]:
    """审批快照 + tracker 会话状态 → 分组后的面板卡。

    ``approvals`` 是 ``ApprovalGateway.snapshot()``（已含已了结的，这里只取
    ``state == "pending"``）。``sessions`` 是 ``ProgressTracker.sessions()``。

    **两侧的会话都进来**：tracker 知道"谁在跑"，快照知道"谁在等"。
    只有一边有的照样显示——在跑但没待决的是大多数，只显示有待决的就把
    这个面板退化成了待办清单，而那正是我们第一版的问题。
    """
    retention = normalize_stopped_retention(stopped_retention)
    intent_mode = normalize_hub_intent_mode(intent_mode)
    tool_name_mode = normalize_hub_tool_name_mode(tool_name_mode)
    detail_options = normalize_hub_detail_options(detail_options)
    card_mode = normalize_hub_card_mode(card_mode)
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
            rule=str(row.get("rule") or ""),
            action_class=str(row.get("action_class") or ""),
            uncertain=bool(row.get("uncertain")),
            uncertainty_reasons=tuple(row.get("uncertainty_reasons") or ()),
            actions=tuple(row.get("actions") or ()),
            target_missing=bool(row.get("target_missing")),
            dry_run=bool(row.get("dry_run")),
            opaque_target=bool(row.get("opaque_target")),
            tool_name=str(row.get("tool_name") or ""),
            plan=str(row.get("plan") or ""),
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
            workspace = next((row.working_directory for row in rows
                              if row.working_directory), "")
            cards.append(SessionCard(agent=key[0], session=key[1],
                                     status="waiting", elapsed=0.0,
                                     summary="", approvals=rows,
                                     workspace=workspace,
                                     resume=_resume_command(key[0], key[1]),
                                     stage_task=waiting_stage("approval", has_approval=True).text,
                                     stage_kind="wait",
                                     waiting_kind="approval",
                                     card_mode=card_mode))
            continue
        background_status = str(
            getattr(state, "background_status", "") or BACKGROUND_UNOBSERVED)
        if background_status not in BACKGROUND_STATUSES:
            background_status = BACKGROUND_UNKNOWN
        background_stale = background_is_stale(
            background_status,
            float(getattr(state, "background_observed_at", 0) or 0),
            now, background_silence_seconds)
        if getattr(state, "waiting_kind", "") in {
            "plan_review", "question", "approval",
        }:
            background_stale = False
        elapsed = max(0.0, now - float(getattr(state, "last_event_at", 0) or 0))
        light = str(getattr(getattr(state, "light", ""), "value",
                            getattr(state, "light", "")) or "idle")
        if rows:
            status = "waiting"
        else:
            status = light if light in _STATUS else "idle"
            # **跑完过又安静 → 「已停下来」，不是「闲着」**（2026-11-29）。
            # 2026-11-27 真机：用户还在跑，Yui 说「已经跑完闲着啦」——
            # 因为每一轮结束灯都置 IDLE。用户原话「不可能跑完一条你就死了」。
            # 判据取 ``rounds > 0``：至少完整走过一轮，那才是"干完一波"；
            # 从没跑过的照样是「闲着」，两者对用户是不同的事。
            if (status == "idle" and int(getattr(state, "rounds", 0) or 0) > 0
                    and background_status in {
                        BACKGROUND_UNOBSERVED, BACKGROUND_CLEAR,
                    }):
                status = "done"
        # 没有工具动作的纯文字 end_turn 没有完成确认计时器，tracker 会一直
        # 停在 waiting_input。只让这张显示卡沿用完成 grace 期后退场，不改
        # tracker 状态，也不新增完成播报；审批/plan/question 等待不受影响。
        stale_text_waiting = (
            status == "waiting"
            and getattr(state, "waiting_kind", "") == "input"
            and getattr(state, "last_round", None) is None
            and background_status in {
                BACKGROUND_UNOBSERVED, BACKGROUND_CLEAR,
            }
            and elapsed > IDLE_AFTER_SECONDS
        )
        close_cause = str(getattr(state, "close_cause", "") or "unknown")
        if close_cause not in DEFAULT_STOPPED_RETENTION_SECONDS:
            close_cause = "unknown"
        stopped_at = getattr(state, "stopped_at", None)
        if stopped_at is None:
            stopped_at = float(getattr(state, "last_event_at", 0) or 0)
        # 没有可信停止时刻时宁可留着，不拿“年龄未知”当成“已经过期”。
        stopped_expired = bool(
            status == "stopped" and stopped_at and stopped_at > 0
            and now - float(stopped_at) > retention[close_cause])
        if not rows and (stopped_expired or stale_text_waiting
                         or (status == "idle"
                             and background_status in {
                                 BACKGROUND_UNOBSERVED, BACKGROUND_CLEAR,
                             }
                             and elapsed > IDLE_AFTER_SECONDS)):
            # 从没跑过的空闲会话不占版面；已停下来（done）保留到用户
            # 手动关闭，避免卡片在后端过期后宿主仍显示无法操作的旧视图。
            continue
        current_tool, continuous_seconds = _current_tool(state, now)
        session_title = str(getattr(state, "session_title", "") or "")
        stage_task = str(getattr(state, "stage_task", "") or "")
        expected_task = str(getattr(state, "expected_task", "") or "")
        stage_kind = str(getattr(state, "stage_kind", "") or "")
        if not stage_task:
            if status == "waiting":
                fallback_stage = waiting_stage(
                    str(getattr(state, "waiting_kind", "") or ""),
                    has_approval=bool(rows))
            elif status == "running":
                fallback_stage = stage_from_lead(
                    str(getattr(state, "intent_agent_lead", "") or ""))
                if fallback_stage is None:
                    open_actions = list((getattr(state, "open_actions", None) or {}).values())
                    recent_actions = list(getattr(state, "recent_actions", None) or ())
                    if open_actions:
                        for value in reversed(open_actions):
                            try:
                                tool_kind = value[0]
                            except (TypeError, IndexError):
                                continue
                            fallback_stage = stage_from_tool(tool_kind)
                            break
                    elif recent_actions:
                        fallback_stage = stage_from_tool(recent_actions[-1].kind)
            else:
                fallback_stage = None
            if fallback_stage is not None:
                stage_task = fallback_stage.text
                expected_task = fallback_stage.expected or expected_task
                stage_kind = fallback_stage.kind
        cards.append(SessionCard(
            agent=key[0], session=key[1], status=status, elapsed=elapsed,
            summary="", approvals=rows,
            workspace=str(getattr(state, "workspace", "") or ""),
            session_title=session_title,
            intent_user_task=str(getattr(state, "intent_user_task", "") or ""),
            intent_agent_lead=str(getattr(state, "intent_agent_lead", "") or ""),
            stage_task=stage_task,
            expected_task=expected_task,
            stage_kind=stage_kind,
            current_tool=format_tool_names(current_tool, tool_name_mode),
            recent_behavior=(_recent_behavior(state, now, tool_name_mode)
                             if show_recent_behavior else ""),
            continuous_seconds=continuous_seconds,
            intent_mode=intent_mode,
            tool_name_mode=tool_name_mode,
            detail_options=detail_options,
            doing=_doing_now(state),
            resume=_resume_command(key[0], key[1]),
            waiting_kind=str(getattr(state, "waiting_kind", "") or ""),
            close_cause=close_cause,
            background_status=background_status,
            background_stale=background_stale,
            card_mode=card_mode,
            subagents=(subagent_summaries(state)
                       if card_mode == "tree" else ()),
        ))

    hidden = 0
    if dismissals:
        visible: list[SessionCard] = []
        for card in cards:
            dismissal = dismissals.get((card.agent, card.session))
            if dismissal is not None and hub_dismissal_hides(card, dismissal, now):
                hidden += 1
            else:
                visible.append(card)
        cards = visible

    # 有待决的排前面；同一档里**风险最高的排最前**，再按等待时间。
    # 面板一次只展开第一张，所以这个顺序就是"先让你看最该看的那张"。
    risk_rank = {"critical": 0, "high": 1, "warn": 2, "notice": 3, "info": 4}

    def card_risk(card: SessionCard) -> tuple[int, int]:
        if not card.approvals:
            return (1, 99)
        irreversible = _has_irreversible(card)
        return (0 if irreversible else 1,
                min(4 if row.dry_run else
                    3 if row.target_missing else risk_rank.get(row.risk, 98)
                    for row in card.approvals))

    # 已关闭会话仍可见，但不能把仍运行/等待的会话挤出版面。
    dormant = {"idle", "done", "stopped"}
    cards.sort(key=lambda c: (c.status == "stopped", c.status in dormant,
                              not c.waiting, card_risk(c), -c.elapsed))
    return tuple(cards if max_sessions is None else cards[:max_sessions])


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
    if row.dry_run:
        return '<span class="badge done">只预览</span>'
    if row.target_missing:
        return '<span class="badge done">提交时不存在</span>'
    if row.opaque_target or row.uncertain:
        return '<span class="badge wait">待确认</span>'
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
# 超长时有 CSS 三行截断（见 WAITING_CSS 的 .ask > p），
# 而完整原文在「这是什么」里。少的只是一句元话，不是一条信息。


def _doing_now(state: object) -> str:
    """此刻正在执行什么。只显示人话活动，不显示原始工具名与数量。"""
    actions = getattr(state, "open_actions", None) or {}
    labels: set[str] = set()
    for value in actions.values():
        try:
            kind = str(value[0] or "")
        except (TypeError, IndexError):
            continue
        if kind:
            labels.add(activity_label(kind))
    if labels:
        return "正在" + "、".join(sorted(labels))
    # 没有未闭环调用时，具体活动未知。状态徽标已经表达“运行中”，
    # 不再用“正在处理当前任务”重复状态，也不借用历史类别冒充此刻动作。
    return ""


def _current_tool(state: object, now: float) -> tuple[str, int]:
    """Return direct tool names and the oldest still-open action's continuity."""
    actions = getattr(state, "open_actions", None) or {}
    names: list[str] = []
    oldest_since = 0.0
    for value in actions.values():
        try:
            kind, since = value
        except (TypeError, ValueError):
            continue
        name = str(kind or "").strip()
        if name and name not in names:
            names.append(name)
        try:
            started = float(since)
        except (TypeError, ValueError):
            continue
        if started > 0 and (not oldest_since or started < oldest_since):
            oldest_since = started
    if not names:
        return "", 0
    seconds = max(0, int(now - oldest_since)) if oldest_since else 0
    return "、".join(names[:3]), seconds


def _recent_behavior(state: object, now: float, tool_name_mode: str) -> str:
    """最近 2 分钟的直接工具结果；只含类别与成功/失败，不含任何正文。"""
    actions = getattr(state, "recent_actions", None) or ()
    cutoff = now - RECENT_ACTION_TTL_SECONDS
    completed = [item for item in actions
                 if float(getattr(item, "ended_at", 0) or 0) >= cutoff]
    parts: list[str] = []
    for item in completed[-RECENT_ACTION_DISPLAY_LIMIT:]:
        kind = str(getattr(item, "kind", "") or "").strip()
        if not kind:
            continue
        result = getattr(item, "ok", None)
        marker = " ✓" if result is True else " !" if result is False else ""
        parts.append(format_tool_names(kind, tool_name_mode) + marker)
    return _clip_detail("近期：" + " → ".join(parts), 80) if parts else ""


def _resume_command(agent: str, session: str) -> str:
    """回到这个会话的命令。

    **只对 Claude Code 给**：别的 Agent 的 resume 语法我们不知道，编一个
    比不给更糟（用户照着敲会报错，还以为是我们弄坏的）。将来接了 Codex
    之类的适配器，在这里按 agent 分岔，别在调用处写 if。

    印成可见文本而不是做成按钮：SDK 里没有剪贴板、也没有拉起外部程序的
    能力（11-27 树核过）。所以"点了跳前台"插件侧做不到，能做的是把命令
    摆出来让用户自己复制。
    """
    if not session or is_transport_session(session):
        return ""
    if "claude" not in (agent or "").lower():
        return ""
    return f"claude --resume {session}"


def _elapsed(seconds: float) -> str:
    total = max(0, int(seconds))
    if total < 60:
        return "不到 1 分钟"
    minutes = total // 60
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时 {minutes % 60} 分钟"


# ── 渲染 ──────────────────────────────────────────────────────────────

def _input_guard_html(row: InputGuardRow, now: float) -> str:
    labels = {
        "pending": "等待授权（旧版状态）",
        "active": "正在接管你的键鼠",
        "revoked": "已收权 · 停止状态未确认",
        "unconfirmed": "N.E.K.O 同桌猫 · 检测到键鼠相关调用（未阻断）",
        "expired": "授权等待已结束 · 插件未阻断",
    }
    title = labels.get(row.state, "键鼠接管防护")
    if row.state == "revoked" and row.cancel_result == "not_started":
        title = "已拒绝 · 未执行"
    remaining = max(0, int(row.expires_at - now)) if row.expires_at else 0
    meta = [row.agent, row.action]
    if row.target:
        meta.append(row.target)
    if row.state == "pending" and remaining:
        meta.append(f"{remaining} 秒后转为持续告警")
    if row.state in {"revoked", "unconfirmed"}:
        meta.append("插件只告警，不自动阻止；请手动确认已知晓")
    incident = html.escape(row.incident_id)
    digest = html.escape(row.input_digest)
    actions = ""
    if row.state == "unconfirmed":
        ack_id = f"input_guard_ack_{incident}"
        actions = (
            '<div class="guard-actions">'
            f'<button data-neko-action="{ack_id}">已知晓，收起警示</button>'
            '</div>'
        )
    elif row.state == "revoked" and row.cancel_result != "not_started":
        ack_id = f"input_guard_ack_{incident}"
        actions = (
            '<div class="guard-actions">'
            f'<button data-neko-action="{ack_id}">已知晓，收起警示</button>'
            '</div>'
        )
    css = "input-guard unconfirmed" if row.state in {"revoked", "unconfirmed"} else "input-guard"
    return (
        f'<aside class="{css}" role="alert" data-incident-id="{incident}" '
        f'data-input-digest="{digest}">'
        f'<p class="guard-title">{html.escape(title)}</p>'
        f'<p class="guard-meta">{html.escape(" · ".join(meta))}</p>'
        f'<p class="guard-meta">{html.escape(row.summary)}</p>'
        f'{actions}</aside>'
    )


def _security_alert_html(row: SecurityAlertRow) -> str:
    summary = security_alert_summary({
        "reason_code": row.reason_code,
        "rule": row.rule,
        "risk_tier": row.risk_tier,
    })
    count = f" · 共 {row.count} 条" if row.count > 1 else ""
    alert_id = html.escape(row.alert_id)
    version = int(row.version)
    action = f"security_alert_ack_{alert_id}"
    return (
        f'<aside class="input-guard security-alert" role="alert" '
        f'data-alert-id="{alert_id}" data-alert-version="{version}">'
        f'<p class="guard-title">安全告警 · 需你知晓{count}</p>'
        f'<p class="guard-meta">{html.escape(row.agent)}</p>'
        f'<p class="guard-meta">{html.escape(summary)}</p>'
        '<div class="guard-actions">'
        f'<button data-neko-action="{action}">已知晓</button>'
        '</div></aside>'
    )


def build_waiting_html(state: WaitingState) -> str:
    """面板正文。**动态内容全部转义**：工具摘要里有命令原文。"""
    now = time.time()
    if (not state.cards and not state.hidden_count
            and not state.input_guard and not state.security_alerts):
        return ("<section><p class=\"meta\">"
                "现在没有在跑的编码 Agent 会话。</p></section>")
    security_html = "".join(
        _security_alert_html(row) for row in state.security_alerts)
    guard_html = "".join(_input_guard_html(row, now) for row in state.input_guard)
    head = (f"{state.count} 个审批在等你"
            if state.count else "会话动态" if state.cards else "任务卡")
    if state.count and state.oldest_age:
        head += f" · 最久的已等 {_elapsed(state.oldest_age)}"
    open_states = _card_open_states(state)
    sub_states = _card_sub_states(state)
    body = "".join(
        _session_html(card, expanded=open_states[(card.agent, card.session)],
                      subs_open=sub_states[(card.agent, card.session)],
                      refreshed_at=state.refreshed_at)
        for card in state.cards
    )
    log = _log_html(state.notices)
    other_hidden = max(0, state.hidden_count - len(state.ignored))
    recovery = _recovery_html(other_hidden) if other_hidden else ""
    ignored = _ignored_html(state.ignored) if state.ignored else ""
    return (f"<section><p class=\"head\">{html.escape(head)}</p>"
            f"{security_html}{guard_html}{body}{log}{recovery}{ignored}</section>")


def _card_open_states(state: WaitingState) -> dict[tuple[str, str], bool]:
    """默认展开第一张待审批卡；用户显式开关优先，并跨刷新保留。"""
    first = state.cards[0] if state.cards else None
    default_open = bool(first and (first.waiting or (
        first.status == "waiting"
        and first.waiting_kind in INTERACTIVE_WAITING_KINDS)))
    overrides = {(agent, session): opened
                 for agent, session, opened in state.open_cards}
    return {
        (card.agent, card.session): overrides.get(
            (card.agent, card.session), default_open and index == 0)
        for index, card in enumerate(state.cards)
    }


def _card_sub_states(state: WaitingState) -> dict[tuple[str, str], bool]:
    overrides = {(agent, session): opened
                 for agent, session, opened in state.open_subs}
    return {
        (card.agent, card.session): overrides.get((card.agent, card.session), False)
        for card in state.cards
    }


def _cwd_html(path: str) -> str:
    """目录单行 + 原生展开；长路径不再把整张卡撑开。"""
    if not path:
        return ""
    compact = compact_path(path)
    if compact == path:
        return (f'<div class="dir"><span class="dir-text">在目录 '
                f'{html.escape(path)}</span></div>')
    return (
        f'<div class="dir"><span class="dir-text">在目录 {html.escape(compact)}</span>'
        '<details class="path-more"><summary>完整目录</summary>'
        f'<code>{html.escape(path)}</code></details></div>'
    )


def _workspace_name(path: str) -> str:
    normalized = str(path or "").replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1] if normalized else ""


def _card_title(agent: str, session: str, session_title: str = "",
                workspace: str = "") -> str:
    """官方标题优先；缺失时使用项目短名或 session 头。"""
    who = agent_display(agent)
    title = str(session_title or "").strip()
    if title:
        folded_who = who.casefold()
        folded_title = title.casefold()
        if folded_title == folded_who or folded_title.startswith(folded_who + " "):
            return title
        return f"{who} · {title}"
    project = _workspace_name(workspace)
    if project:
        return f"{who} · {project}"
    header = str(session or "").strip()
    return f"{who} · {header[:8]}" if header else who


def _title_html(card: SessionCard) -> str:
    title = _card_title(card.agent, card.session, card.session_title,
                        card.workspace)
    return html.escape(title).replace(" · ", "&nbsp;·&nbsp;")


def _identity_html(card: SessionCard) -> str:
    """Stable identity shown only in expanded details, outside the capsule."""
    session = str(card.session or "").strip()
    session_label = session[:8] if session else "无 session"
    return (f'<span class="identity">{html.escape(agent_display(card.agent))} · '
            f'会话 {html.escape(session_label)}</span>')


def _natural_intent(text: str) -> str:
    """Small deterministic phrasing cleanup; never adds facts or calls a model."""
    value = re.sub(r"\s+", " ", str(text or "")).strip().rstrip("。.!！")
    for prefix in ("我会", "我将", "让我", "接下来", "先"):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
            break
    verbs = (
        "定位", "检查", "读取", "修改", "写入", "编辑", "搜索", "运行",
        "执行", "修复", "验证", "对比", "分析", "整理", "更新", "创建",
        "删除", "测试", "编译", "打包", "安装", "配置", "排查", "确认",
        "收集", "转换", "生成", "部署", "加载", "重启", "连接", "调用",
        "等待", "准备", "继续",
    )
    if value and value.startswith(verbs) and not value.startswith("正在"):
        value = "正在" + value
    return _clip_detail(value, 80)


def _clip_detail(text: str, limit: int) -> str:
    value = str(text or "").strip()
    return value if len(value) <= limit else value[:limit - 1] + "…"


def _stage_detail(card: SessionCard) -> str:
    """Only state facts already present in the card; no inferred progress."""
    if card.status == "error":
        return "阻碍：上次操作失败，尚未收到恢复信号"
    if card.background_stale:
        return "阻碍：后台状态超过确认时间；不会自动判定结束"
    if card.background_status == BACKGROUND_ACTIVE:
        return "阶段：后台任务仍在运行"
    if card.background_status == BACKGROUND_SCHEDULED:
        return "阶段：会话正在等待定时唤醒"
    if card.background_status == BACKGROUND_UNKNOWN:
        return f"阶段：{agent_display(card.agent)} 未提供可确认的结束状态"
    if card.status == "waiting":
        if card.approvals:
            return "阶段：等待审批"
        if card.waiting_kind == "plan_review":
            return "阶段：计划待审阅"
        if card.waiting_kind == "question":
            return "阶段：等待你回答"
        return "阶段：等待你输入"
    return ""


def _without_detail_label(text: str) -> str:
    return text.split("：", 1)[1] if "：" in text else text


def _stage_task_detail(card: SessionCard, options: set[str]) -> str:
    """Render the selected stage axis; never fall back to the user prompt."""
    if "stage" not in options or not card.stage_task:
        return ""
    current = (_natural_intent(card.stage_task)
               if "natural" in options else card.stage_task)
    expected = (_natural_intent(card.expected_task)
                if "natural" in options and card.expected_task else card.expected_task)
    if card.intent_mode == "expected":
        return f"预期：{expected or '暂未明确'}"
    if card.intent_mode == "compare":
        line = f"当前：{current}"
        return f"{line} · 预期：{expected}" if expected else line
    return f"阶段：{current}"


def _capsule_detail(card: SessionCard) -> str:
    """Third line: current stage, with safety and waiting facts taking priority."""
    options = set(normalize_hub_detail_options(card.detail_options))
    status_stage = _stage_detail(card)
    background_fact = card.background_stale or card.background_status in {
        BACKGROUND_ACTIVE, BACKGROUND_SCHEDULED, BACKGROUND_UNKNOWN,
    }
    if status_stage and (card.status != "waiting" or background_fact
                         or not card.stage_task):
        stage = status_stage
    else:
        stage = _stage_task_detail(card, options)
    if "concise" in options:
        if stage:
            return _clip_detail(_without_detail_label(stage), 72)
    elif stage:
        return stage
    if card.status == "done":
        return f"最近动静 {_elapsed(card.elapsed)}前" if card.elapsed else "刚刚结束"
    if card.summary:
        return card.summary
    if card.waiting_kind == "plan_review":
        return "计划已写好 · 回到 Claude Code 审阅"
    if card.waiting_kind == "question":
        return "有问题 · 回到 Claude Code 回答"
    if card.approvals:
        return "打开任务卡查看审批选项"
    if card.background_stale:
        return "超过静默时限，后台状态未确认；不会自动判定结束"
    if card.background_status == BACKGROUND_ACTIVE:
        return "后台任务仍在运行"
    if card.background_status == BACKGROUND_SCHEDULED:
        return "会话正在等待定时唤醒"
    if card.background_status == BACKGROUND_UNKNOWN:
        return "Claude 未提供可确认的结束状态"
    if card.status == "error":
        return "需要查看错误详情"
    if card.status == "stopped":
        return "会话已关闭"
    if card.status == "idle":
        return "尚未开始任务"
    return ""


def _compact_risk_badge(card: SessionCard) -> str:
    if not card.approvals:
        return ""
    if _has_high_risk(card):
        text, tone = "建议拒绝", "danger"
    elif all(row.dry_run for row in card.approvals):
        text, tone = "只预览", "muted"
    elif all(row.target_missing for row in card.approvals):
        text, tone = "提交时不存在", "muted"
    elif any(row.opaque_target or row.uncertain for row in card.approvals):
        text, tone = "先确认", "warn"
    else:
        text, tone = "需确认", "warn"
    return f'<span class="dmh-risk {tone}">{text}</span>'


def _session_html(card: SessionCard, *, expanded: bool = False,
                  subs_open: bool = False, refreshed_at: float = 0.0) -> str:
    if not expanded:
        return render_compact_card(
            card, expanded=False, subs_open=subs_open, mode=card.card_mode,
            toggle_id=_card_action_id(card, "toggle"),
            subs_toggle_id=_card_action_id(card, "toggle_subagents"),
            now=time.time(), body_html="", manage_html="",
            risk_badge=_compact_risk_badge(card))

    guidance_html = ""
    if card.status == "waiting" and card.waiting_kind == "plan_review":
        if card.approvals:
            guidance_html = ('<p class="doing">请选择计划审核选项；'
                             '也可回到 Claude Code 继续规划。</p>')
        else:
            guidance_html = (
                f'<p class="doing">请回到 Claude Code 审阅计划：'
                f'<code>{html.escape(card.resume)}</code></p>'
                if card.resume else
                '<p class="doing">请回到 Claude Code 审阅计划</p>')
    elif card.status == "waiting" and card.waiting_kind == "question":
        guidance_html = (
            f'<p class="doing">请回到 Claude Code 回答问题：'
            f'<code>{html.escape(card.resume)}</code></p>'
            if card.resume else
            '<p class="doing">请回到 Claude Code 回答问题</p>')
    where_html = _cwd_html(card.workspace)
    diagnostics_html = (
        '<details class="path-more"><summary>诊断信息</summary>'
        f'<p>会话 {html.escape(card.session)}</p></details>'
        if card.session else "")
    asks = "".join(_ask_html(row) for row in card.approvals)
    real_high_risk = _has_high_risk(card)
    all_dry = bool(card.approvals) and all(row.dry_run for row in card.approvals)
    all_missing = bool(card.approvals) and all(row.target_missing for row in card.approvals)
    if real_high_risk:
        risk_html = '<div class="risk-banner">风险提示：建议先别执行</div>'
    elif all_dry:
        risk_html = '<div class="notice-banner">只预览，不删除。</div>'
    elif all_missing:
        risk_html = '<div class="notice-banner">提交时目标不存在。</div>'
    elif any(row.opaque_target or row.uncertain for row in card.approvals):
        risk_html = '<div class="notice-banner">目标或命令不确定，先确认。</div>'
    elif any(not row.dry_run and not row.target_missing for row in card.approvals):
        risk_html = '<div class="notice-banner">风险提示：请先确认。</div>'
    else:
        risk_html = ""
    identity_html = f'<p class="identity detail-identity">{_identity_html(card)}</p>'
    goal_html = (
        f'<p class="identity detail-identity">用户目标：'
        f'{html.escape(card.intent_user_task)}</p>'
        if card.intent_user_task else "")
    body = f"{risk_html}{guidance_html}{identity_html}{goal_html}{where_html}{diagnostics_html}{asks}"
    refresh_age = max(0, int(time.time() - refreshed_at)) if refreshed_at else 0
    body += f'<p class="identity detail-identity">刷新于 {refresh_age} 秒前</p>'
    return render_compact_card(
        card, expanded=True, subs_open=subs_open, mode=card.card_mode,
        toggle_id=_card_action_id(card, "toggle"),
        subs_toggle_id=_card_action_id(card, "toggle_subagents"),
        now=time.time(), body_html=body, manage_html=_manage_html(card),
        risk_badge=_compact_risk_badge(card))


def _manage_html(card: SessionCard) -> str:
    if not card.manageable:
        return ""
    close_id = _card_action_id(card, "close")
    snooze_id = _card_action_id(card, "snooze")
    confirm_html = (
        f'<button data-neko-action="{_card_action_id(card, "confirm_background_end")}">'
        '确认后台已结束</button>'
    ) if card.background_stale else ""
    note = ("确认只解除完成闸门；关闭 / 忽视只隐藏显示"
            if card.background_stale else "仅隐藏显示，不终止会话或抑制通知")
    return (
        '<div class="row manage">'
        f'{confirm_html}'
        f'<button data-neko-action="{close_id}">关闭卡片</button>'
        f'<button data-neko-action="{snooze_id}">忽视 {HUB_SNOOZE_SECONDS // 60} 分钟</button>'
        f'<span class="pending">{note}</span></div>'
    )


def _recovery_html(hidden_count: int) -> str:
    return (
        '<details class="recovery">'
        f'<summary>已关闭或忽视 {hidden_count} 张卡片</summary>'
        f'<div class="row"><button data-neko-action="{HUB_RESTORE_ACTION}">'
        '撤销并恢复</button></div></details>'
    )


def _ignored_html(cards: tuple[IgnoredCard, ...]) -> str:
    rows = []
    for card in cards:
        action_id = _session_action_id(card.agent, card.session, "restore")
        detail = (f'<p class="meta">{html.escape(card.detail)}</p>'
                  if card.detail else "")
        rows.append(
            '<div class="ignored-item">'
            f'<p class="who">{html.escape(card.title).replace(" · ", "&nbsp;·&nbsp;")}'
            f'<span class="badge idle">{html.escape(card.status)}</span>'
            f'<span class="pending">剩余 {card.remaining_minutes} 分钟</span></p>'
            f'{detail}<div class="row">'
            f'<button data-neko-action="{action_id}">恢复这张</button></div></div>'
        )
    return (
        f'<details class="ignored"><summary>已忽视但仍在运行 · {len(cards)} 张</summary>'
        + "".join(rows)
        + f'<div class="row"><button data-neko-action="{HUB_RESTORE_ACTION}">'
        '全部恢复</button></div></details>'
    )


def _ask_html(row: ApprovalRow) -> str:
    raw_line = "；".join(row.actions[:2]) if row.actions else row.text or "未知工具"
    line = html.escape(raw_line)
    line = line.replace("/", "/<wbr>").replace("\\", "\\<wbr>")
    if len(raw_line) > 180:
        line = html.escape(raw_line[:177] + "…").replace("/", "/<wbr>").replace("\\", "\\<wbr>")
    badge = _risk_badge(row)
    if row.uncertain:
        badge += '<span class="badge risk">解析不确定</span>'
    where = _cwd_html(row.working_directory)
    # 宽授权按钮从 hub 撤掉：这里只给当前这一次的允许/拒绝与解释；
    # 「始终允许 / 这件事里都允许」仍只能去聊天审批卡。
    labels = {
        "once": "允许这一次", "deny": "拒绝", "explain": "这是什么",
    }
    buttons = "".join(
        f'<button class="{html.escape(str(spec.get("class") or kind))}" '
        f'data-neko-action="{html.escape(action_id)}">'
        f'{html.escape(str(spec.get("label") or labels.get(kind, kind)))}</button>'
        for action_id, spec in row.buttons.items()
        for kind in [action_id.split("_", 1)[0]]
        if kind in labels or "label" in spec
    )
    return (f'<div class="ask"><p>{line}{badge}</p>{where}'
            f'<div class="row">{buttons}</div></div>')


def _log_html(notices: tuple[str, ...]) -> str:
    if not notices:
        return ""
    items = "".join(f"<li>{html.escape(line)}</li>" for line in notices)
    return (f'<details class="log"><summary>最近发生 · {len(notices)}</summary>'
            f'<ul>{items}</ul></details>')


def build_waiting_actions(state: WaitingState) -> dict[str, dict[str, object]]:
    """整个面板的按钮映射。**每个按钮带各自那条的 request_id。**"""
    out: dict[str, dict[str, object]] = {}
    for row in state.security_alerts:
        out[f"security_alert_ack_{row.alert_id}"] = {
            "entry": SECURITY_ALERT_ACK_ENTRY,
            "args": {"alert_id": row.alert_id, "version": row.version},
            "label": "已知晓",
        }
    for row in state.input_guard:
        incident = row.incident_id
        if row.state in {"revoked", "unconfirmed"} and row.cancel_result != "not_started":
            out[f"input_guard_ack_{incident}"] = {
                "entry": INPUT_GUARD_ACK_ENTRY,
                "args": {"incident_id": incident},
                "label": "已知晓，收起警示",
            }
    if state.hidden_count:
        out[HUB_RESTORE_ACTION] = {
            "entry": HUB_RESTORE_ACTION, "args": {}, "label": "撤销并恢复",
        }
    for card in state.ignored:
        out[_session_action_id(card.agent, card.session, "restore")] = {
            "entry": HUB_RESTORE_CARD_ENTRY,
            "args": {"agent": card.agent, "session": card.session},
            "label": "恢复这张",
        }
    open_states = _card_open_states(state)
    sub_states = _card_sub_states(state)
    for card in state.cards:
        toggle_id = _card_action_id(card, "toggle")
        out[toggle_id] = {
            "entry": HUB_TOGGLE_ENTRY,
            "args": {"agent": card.agent, "session": card.session,
                     "expanded": open_states[(card.agent, card.session)]},
            "label": "展开或收起任务卡",
        }
        if card.card_mode == "tree" and card.subagents:
            out[_card_action_id(card, "toggle_subagents")] = {
                "entry": HUB_TOGGLE_SUBS_ENTRY,
                "args": {"agent": card.agent, "session": card.session,
                         "expanded": sub_states[(card.agent, card.session)]},
                "label": "展开或收起子代理",
            }
        if not card.manageable:
            continue
        if card.background_stale:
            out[_card_action_id(card, "confirm_background_end")] = {
                "entry": HUB_CONFIRM_BACKGROUND_END_ENTRY,
                "args": {"agent": card.agent, "session": card.session},
                "label": "确认后台已结束",
            }
        for mode in ("close", "snooze"):
            out[_card_action_id(card, mode)] = {
                "entry": HUB_DISMISS_ENTRY,
                "args": {"agent": card.agent, "session": card.session, "mode": mode},
                "label": "关闭卡片" if mode == "close" else f"忽视 {HUB_SNOOZE_SECONDS // 60} 分钟",
            }
    if state.cards and state.cards[0].waiting:
        for row in state.cards[0].approvals:
            out.update(row.buttons)
    return out


def build_waiting_summary(state: WaitingState) -> str:
    """复制/导出用的那一行。"""
    if state.security_alerts:
        return f"安全告警：{len(state.security_alerts)} 条需你知晓"
    if state.input_guard:
        return f"键鼠接管防护：{len(state.input_guard)} 条未结束警示"
    if state.count:
        return (f"{state.count} 个审批在等你 · 最久的已等 "
                f"{_elapsed(state.oldest_age)}")
    if state.ignored and not state.cards:
        return f"{len(state.ignored)} 个已忽视会话仍在运行"
    if state.hidden_count and not state.cards:
        return f"{state.hidden_count} 张卡片已关闭或忽视"
    running = sum(card.status == "running" for card in state.cards)
    return f"{running} 个会话在跑" if running else "没有在跑的会话"
