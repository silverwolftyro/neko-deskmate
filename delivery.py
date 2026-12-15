"""通知投递层：任务对象、语音决策与积压裁剪。

插件继续持有 ``_pending_pushes``、审查队列和水位事务；本模块只负责把已经
组装好的通知 / 规则命中变成可执行任务，并保持 SDK 投递与隐私边界。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from .agent_identity import with_agent_prefix
from .broadcast import (
    NOTICE_PRIORITY,
    _light_key,
    broadcast_notice,
    speak,
)
from .progress import ROLE_BOUNDARY, ROLE_OUTCOME, ROLE_WAITING, Light
from .tracker import Notice

# 聊天里显示的来源标签。红线 1：source 必须显式传，不能用默认空串。
SOURCE = "agent_deskmate"

def _speak_notice(push, notice, *, source: str, logger) -> tuple[str, str]:
    """把一条通知**让她念出来**（0.6.14 起：口播与聊天留底分离）。

    为什么不能给 ``broadcast_notice`` 传 ``ai_behavior="respond"`` 了事：
    那个函数把原文推上 chat（``visibility=["chat"]``）**同时**打 respond，
    形状是"让她评论一段已经显示出来的文字"——原文和她的回复各出现一次。
    ``speak()`` 才是"让她把这段念出来"：respond 指示配 ``visibility=[]``
    （指令不上屏），另发一条 blind 留底把精确文字留下。

    返回 ``sent`` / 留底那条的结果，**永不抛异常**（``speak`` 自己兜住）。

    **念的与留底的是两句不同的话**（2026-11-26 真机逼出来的）：

    - 念的用 ``notice.spoken``——短、能念、**没有路径没有 UUID**。
      她把整条原文念出来的那次，用户原话是「他把这句话读出来了，
      他真就读出来了」「特别是直接读路径，那个更不应该」。
    - 留底的用 ``notice.lines()``——完整精确记录，给人复制粘贴查的。
      语音只能算附赠，精确文字永远靠这条。
    """
    spoken = notice.spoken or notice.headline
    said, kept = speak(
        push, spoken,
        source=source, logger=logger,
        priority=NOTICE_PRIORITY.get(_light_key(notice.light), 5),
        tag=_light_key(notice.light),
        keep="\n".join(notice.lines()),
        log_content=getattr(notice, "log_content", True),
    )
    return said, kept

def _should_speak(notice: Notice) -> bool:
    """这条通知值不值得让 Yui 开口念一遍。纯函数，单测直接打表。

    2026-11-27 按 `06-随手笔记/待处理命题.md` §2 那张**已经定稿**的表落地。
    那张表的原则是「按值不值得打断人分，不按事件多少分」，只给三类：

    - **项目出节点**——这一轮跑完了（boundary）、出事了（outcome 失败）。
      问卷两条核心痛点「不知道进度」「出错发现晚」的直接兑现。
    - **要你动手**——它停下来等你了（waiting）。

    非审批等待已有事件源：``progress._ROLE_FOR_EVENT`` 映射
    ``waiting_input`` / ``waiting``，并区分 input 与 question 等等待原因。
    审批 / 计划审核由 tracker 在源头抑制 Notice，只保留卡片 / Hub / HUD
    状态；这里保留 WAITING 角色不会把审批等待带进聊天或语音。

    ``action`` **刻意不在里面**：每一步工具调用都念一句就是滴答式播报，
      问卷补充槽原话「被 review / CI 反复唤醒烧钱」。语音比卡片侵入性高
      一个量级，所以宁可漏一念，不可多一念。

    outcome 额外挡一道灯：今天 outcome 的通知**全是**失败（成功的 outcome
    不产通知，见 ``tracker._on_outcome``），但不靠这个隐含前提——哪天加了
    "成功也播一条"，它不该自动开始念。
    """
    if notice.role not in SPOKEN_ROLES:
        return False
    if notice.role == ROLE_OUTCOME and notice.light is not Light.ERROR:
        return False
    return True

SPOKEN_ROLES = frozenset({ROLE_BOUNDARY, ROLE_OUTCOME, ROLE_WAITING})

MAX_PENDING_PUSHES = 50

PUSH_JOB_TTL_SECONDS = 15.0

def _prune_pending_jobs(jobs: list[Callable[[], str]], now: float) -> list[Callable[[], str]]:
    """丢掉超过 TTL 的旧任务，避免恢复时集中释放。"""
    return [
        job for job in jobs
        if getattr(job, "persistent", False)
        or getattr(job, "event_id", "")
        or now - float(getattr(job, "created_at", now)) <= PUSH_JOB_TTL_SECONDS
    ]

@dataclass
class _PushJob:
    """带创建时间的推送任务；旧任务在恢复时直接过期。"""

    fn: Callable[[], str]
    created_at: float
    event_id: str = ""

    def __call__(self) -> str:
        return self.fn()

def _deliver_notice(plugin: Any, notice: Notice, *, voice_on: bool,
                    has_key: bool) -> str:
    """执行时才决定是否语音，并在真正发送成功后记入 Hub。"""
    broadcaster = plugin._broadcaster
    if broadcaster is None:
        return "dropped"
    speakable = (_should_speak(notice) and getattr(notice, "voice_allowed", True)
                 and has_key and voice_on and broadcaster.speak)
    reservation = previous = 0.0
    if speakable:
        reserve = getattr(broadcaster, "reserve_ai_behavior", None)
        if reserve is not None:
            behavior, reservation, previous = reserve()
        else:
            behavior = broadcaster.resolve_ai_behavior()
    else:
        behavior = "blind"
    if speakable and behavior == "respond":
        result = _speak_notice(
            plugin.push_message, notice,
            source=SOURCE, logger=plugin.logger)
        sent = (isinstance(result, tuple) and len(result) == 2
                and result[1] == "sent")
    else:
        result = broadcast_notice(
            plugin.push_message, notice,
            source=SOURCE, logger=plugin.logger,
            ai_behavior=behavior,
            log_content=getattr(notice, "log_content", True))
        sent = result == "sent"
    if behavior == "respond":
        audio_sent = (isinstance(result, tuple) and len(result) == 2
                      and result[0] == "sent")
        if audio_sent:
            broadcaster.mark_respond_sent()
        else:
            refund = getattr(broadcaster, "refund_respond_reservation", None)
            if refund is not None:
                refund(reservation, previous)
    if sent:
        # 完成摘要正文只留在 tracker 与本次投递链路，不进入 Hub 的最近
        # 播报记忆；附加解读的 headline 是固定标题，仍按原逻辑保留。
        if getattr(notice, "kind", "") != "completion_summary":
            display_headline = getattr(notice, "display_headline", None)
            if callable(display_headline):
                headline = display_headline()
            else:
                agent = str(getattr(notice, "agent", "") or "")
                headline = (with_agent_prefix(agent, notice.headline)
                            if agent else notice.headline)
            plugin._recent_notices.append(headline)
            records = getattr(plugin, "_recent_notice_records", None)
            if records is not None:
                key = (str(getattr(notice, "agent", "") or ""),
                       str(getattr(notice, "session", "") or ""))
                records.append((key, headline))
        return "sent"
    return "dropped"

class _NoticeJob:
    """执行时才决定是否语音；摘要正文只在本次投递链路短暂存在。"""

    def __init__(self, plugin: Any, notice: Notice, *,
                 created_at: float, voice_on: bool, has_key: bool,
                 event_id: str = "") -> None:
        self.plugin = plugin
        self.notice = notice
        self.created_at = created_at
        self.voice_on = voice_on
        self.has_key = has_key
        self.event_id = event_id
        self.persistent = notice.role in {ROLE_BOUNDARY, ROLE_WAITING}

    def __call__(self) -> str:
        return _deliver_notice(
            self.plugin, self.notice,
            voice_on=self.voice_on, has_key=self.has_key)

def job_sort_key(job: Callable[[], str]) -> tuple[int, int]:
    if isinstance(job, _NoticeJob):
        return (1, 0 if job.notice.role in {ROLE_BOUNDARY, ROLE_WAITING} else 1)
    return (0, 0)


def trim_pending_overflow(
    jobs: list[Callable[[], str]], *, logger: Any,
) -> list[Callable[[], str]]:
    """硬顶仍然有效；但带 event_id 的任务不丢，优先淘汰无归属的旧任务。"""
    if len(jobs) <= MAX_PENDING_PUSHES:
        return jobs
    event_jobs = [job for job in jobs if getattr(job, "event_id", "")]
    other_jobs = [job for job in jobs if not getattr(job, "event_id", "")]
    keep_other = max(0, MAX_PENDING_PUSHES - len(event_jobs))
    dropped = other_jobs[:max(0, len(other_jobs) - keep_other)]
    keep = {id(job) for job in event_jobs}
    keep.update(id(job) for job in other_jobs[-keep_other:] if keep_other)
    kept = [job for job in jobs if id(job) in keep]
    logger.warning(
        "积压推送 %d 条超过硬顶 %d 条，丢弃最旧的 %d 条（事件任务保留）",
        len(jobs), MAX_PENDING_PUSHES, len(dropped))
    return kept
