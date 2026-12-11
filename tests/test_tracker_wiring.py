"""C 批 §三：tracker 接进插件之后的**接线**测试。

状态机本身的逻辑在 ``test_tracker.py``，这里只测接下去之后的那条路：
  事件 → Signal → tracker → Notice → push_text → SDK

这条路上每一环都可能悄悄断掉，而断掉的表现是"什么都没发生"——
没有任何异常、没有任何日志，只是真机上永远不说话。那是最难发现的故障，
所以每一环都要有一个"它会响"的测试。

四组：
  A. ``push_text`` —— 红线 1 的唯一出口（显式 source / blind / 永不抛）
  B. ``broadcast_notice`` —— Notice 变成聊天窗里的两行
  C. 配置进状态机 —— 五个阈值真被读、真能换、坏值不崩
  D. ``_poll_once`` 端到端 —— 事件进、通知出；条数上限只推迟不丢弃
"""

from __future__ import annotations

import queue
import time
from collections import OrderedDict, deque
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import plugin.plugins.agent_deskmate as plugin_module
import pytest
from plugin.plugins.agent_deskmate import (
    MAX_BROADCAST_PER_TICK,
    MAX_PENDING_PUSHES,
    REVIEW_LOG_LIMIT,
    SOURCE,
    AgentDeskmatePlugin,
    _has_model_key,
    _tracker_config,
    _tracker_section,
)
from plugin.plugins.agent_deskmate.broadcast import (
    NOTICE_MERGE_SECONDS,
    NOTICE_PRIORITY,
    Broadcaster,
    NoticeMerger,
    _light_key,
    broadcast_notice,
    push_text,
)
from plugin.plugins.agent_deskmate.events import (
    EVENT_TOOL_RESULT,
    EVENT_TOOL_USE,
    EVENT_TURN_END,
    EVENT_WAITING,
    UnifiedEvent,
)
from plugin.plugins.agent_deskmate.final_reply import FinalReplyManager
from plugin.plugins.agent_deskmate.gated import GatedFailureLog
from plugin.plugins.agent_deskmate.progress import ROLE_BOUNDARY, Light, Role
from plugin.plugins.agent_deskmate.tracker import (
    Notice,
    ProgressTracker,
    TrackerConfig,
)

AGENT = "claude-code"


def _now() -> float:
    return time.time()


def _iso(at: float) -> str:
    """epoch → tracker 认的 ISO8601 UTC（毫秒 + Z）。"""
    moment = datetime.fromtimestamp(at, tz=timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _step(at: float, *, event: str, is_error: bool | None,
          session: str = "sess-1", action_id: str = "tu_1", kind: str = "Bash",
          working_directory: str | None = None) -> UnifiedEvent:
    """一步的统一事件。``is_error=None`` 表示推不出成败（会被契约层丢掉）。

    参数名就叫 ``is_error``，**不叫 ``ok``**：2026-11-27 发现这里原来叫
    ``ok`` 而值直接填进 ``UnifiedEvent.is_error``，于是
    ``_failed_step`` 写 ``ok=True``、``_ok_step`` 写 ``ok=False``——
    两个 helper 产出的事件其实是对的，但每个读它的人都要在脑子里转一次
    否定。安全测试里多一层否定，就是多一个看错的机会。
    """
    return UnifiedEvent(
        agent=AGENT, session=session, event=event, tool=kind,
        summary="工具执行失败" if is_error else "工具执行完成",
        ts=_iso(at), tool_use_id=action_id, is_error=is_error, command=f"{kind} x",
        working_directory=working_directory,
    )


def _failed_step(at: float, **kwargs) -> UnifiedEvent:
    """一次失败：``is_error=True``。"""
    return _step(at, event=EVENT_TOOL_RESULT, is_error=True, **kwargs)


def _ok_step(at: float, **kwargs) -> UnifiedEvent:
    """一次成功：``is_error=False``。"""
    return _step(at, event=EVENT_TOOL_RESULT, is_error=False, **kwargs)


def _action_step(at: float, **kwargs) -> UnifiedEvent:
    return _step(at, event=EVENT_TOOL_USE, is_error=None, **kwargs)


class _ListLogger:
    """把日志收进列表：断言"它真的说了"比断言返回值可靠。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def _log(self, level: str, message: str, *args: object) -> None:
        """插件 logger 用 ``{}`` 占位（``logging`` 的 ``str.format`` 风格），
        不是 ``%``。占位符数量对不上时保留原文——日志断言不该因为
        一条写得马虎的日志就整个测试失败。"""
        try:
            text = message.format(*args) if args else message
        except (IndexError, KeyError, ValueError):
            text = message
        self.lines.append(text)

    def info(self, message, *args): self._log("info", message, *args)   # noqa: E704
    def warning(self, message, *args): self._log("warning", message, *args)  # noqa: E704
    def error(self, message, *args): self._log("error", message, *args)  # noqa: E704
    def debug(self, message, *args): self._log("debug", message, *args)  # noqa: E704


class _StubSource:
    """假观测源：第一次 poll 吐出准备好的事件，之后永远空。"""

    def __init__(self, events) -> None:
        self._events = list(events)

    def poll(self):
        out, self._events = self._events, []
        return out


class _Recorder:
    """一个会记账的推送任务，用来测积压队列。"""

    def __init__(self, tag: str, sink: list[str]) -> None:
        self.tag = tag
        self._sink = sink

    def __call__(self) -> str:
        self._sink.append(self.tag)
        return "sent"


class _TaggingBroadcaster:
    """假规则层播报器：只记"我被叫过几次"，不真播。"""

    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def broadcast(self, hit) -> str:
        self._sink.append(f"rule:{hit}")
        return "sent"

    def resolve_ai_behavior(self, now=None, *, force=False, reserve=True) -> str:
        # 真 Broadcaster 才有冷却；桩只需要别让调用方炸。
        return "blind"


class _Host:
    """只借 ``AgentDeskmatePlugin`` 的那几个方法，其余手搭。

    不构造真插件：那需要宿主上下文。借方法而不是抄一遍，
    改动会立刻反映到测试上（``_poll_once`` 加一行它就多一行）。
    """

    _ensure_watchers = AgentDeskmatePlugin._ensure_watchers
    _detail_card_for_hit = AgentDeskmatePlugin._detail_card_for_hit
    _poll_source = AgentDeskmatePlugin._poll_source
    _poll_once = AgentDeskmatePlugin._poll_once
    _event_key = AgentDeskmatePlugin._event_key
    _remember_event = AgentDeskmatePlugin._remember_event
    _flush_event_outbox = AgentDeskmatePlugin._flush_event_outbox
    _job_sort_key = AgentDeskmatePlugin._job_sort_key
    _trim_pending_overflow = AgentDeskmatePlugin._trim_pending_overflow

    def _restore_pending_completions(self, config):
        return None
    _drain_session_ends = AgentDeskmatePlugin._drain_session_ends
    _drain_stop_events = AgentDeskmatePlugin._drain_stop_events
    _sync_tracker_config = AgentDeskmatePlugin._sync_tracker_config
    _sync_merge_window = AgentDeskmatePlugin._sync_merge_window
    _final_reply_capture_enabled = AgentDeskmatePlugin._final_reply_capture_enabled
    _final_reply_completion_enabled = AgentDeskmatePlugin._final_reply_completion_enabled
    _feed_tracker = AgentDeskmatePlugin._feed_tracker
    _approval_blocked_sessions = AgentDeskmatePlugin._approval_blocked_sessions
    _released_gate_sessions = AgentDeskmatePlugin._released_gate_sessions
    _record_gate_stopped = AgentDeskmatePlugin._record_gate_stopped
    _is_gate_caused = AgentDeskmatePlugin._is_gate_caused
    # B11：播报压制审查。真插件 _reset_watch_state 建状态，这里手搭一份。
    _drain_review_survivors = AgentDeskmatePlugin._drain_review_survivors
    _maybe_submit_review = AgentDeskmatePlugin._maybe_submit_review
    _run_review_batch = AgentDeskmatePlugin._run_review_batch

    def __init__(self, events=(), progress=None, model=None, speak=None) -> None:
        self.logger = _ListLogger()
        self.pushed: list[dict] = []
        self.push_message = self._push
        self._transcript_adapter = _StubSource(events)
        self._gateway_adapter = None
        # D 批：Codex 是第三源。桩不给就是 None（不开 codex），
        # _poll_once 会跳过它——别让桩漏一个属性就 AttributeError。
        self._codex_adapter = None
        # F 批：opencode 是第四源。同上，桩不给就是 None，
        # _poll_once 会跳过它——别让桩漏一个属性就 AttributeError。
        self._opencode_adapter = None
        self._source_error_at: dict[str, float] = {}
        self._source_state: dict[str, str] = {}
        # 「让猫娘说一说」总开关（``[agent_deskmate.approval].broadcast_speak``）。
        # **默认跟着 key 走**：给了 key 的测试要的是语音那条路，而 2026-11-28
        # 之前那条路是靠 ``resolve_ai_behavior(force=…)`` 绕过这个开关的。
        # 绕过删掉之后，开关必须显式开——所以这里按"有没有 key"推，
        # 真插件那一侧是用户在面板上开的。
        # 要单独测开关本身，传 ``speak=False``。
        if speak is None:
            speak = bool(model)
        self._broadcaster = Broadcaster(self.push_message, self.logger,
                                        source=SOURCE, coalescer=None,
                                        speak=speak)
        self._tracker = ProgressTracker()
        self._tracker_cfg: TrackerConfig | None = None
        self._final_reply_manager = FinalReplyManager()
        self._pending_pushes: list = []
        self._event_ledger = OrderedDict()
        self._event_outbox = {}
        self._session_end_queue = queue.SimpleQueue()
        self._stop_queue = queue.SimpleQueue()
        # 0.6.26 任务卡的"最近发生"流水。真插件 __init__ 建它，
        # 这里手搭一份——少一个属性就是 27 个测试一起红。
        self._recent_notices: deque = deque(maxlen=5)
        self._progress = progress
        # 「跑完」要不要让她开口，唯一门槛是有没有 key（红线 3）。
        self._model = model
        # 审批在等人的会话。None = 审批网关没起来（真插件 _approval 的初值），
        # 走 "没有阻塞" 分支——这条路径本身也要被测到。
        self._approval = None
        # P1c：自伤失败登记簿。真插件 _reset_watch_state 建，这里手搭一份。
        self._gated = GatedFailureLog()
        # P1b：已经释放过的审批 request_id。同上，真插件建、这里手搭。
        self._gate_released: dict[str, float] = {}
        # P1c(b)：同目录通知的跨批次合并器。默认窗口 20s 会把通知压到下一轮，
        # 所以**除 §H 之外的所有测试都通过 config() 关掉它**——那些测试要断言
        # 的是别的东西（状态机、闸门、静音），不该被合并窗口拖着。
        self._merger = NoticeMerger()
        self._merge_window = NOTICE_MERGE_SECONDS
        # B11：三个容器 + 三个计数器。真插件建在 _reset_watch_state 里。
        self._review_queue: list = []
        self._review_future = None
        self._review_survivors = queue.SimpleQueue()
        self._review_submitted = 0
        self._review_suppressed = 0
        self._review_failed = 0
        self._review_attempts = 0
        # B11 压掉了什么的痕迹。真插件 _reset_watch_state 建，这里手搭一份。
        self._review_log: deque = deque(maxlen=REVIEW_LOG_LIMIT)
        # 这些测试不送审：没有 reviewer（_broadcast_reviewer 返回 None），
        # 所以 _maybe_submit_review 直接返回。_advice_pool 留着 None 即可。
        self._advice_pool = None

    def _push(self, **kwargs):
        self.pushed.append(kwargs)
        return {"submitted": True}

    def config(self) -> dict:
        section = {} if self._progress is None else dict(self._progress)
        # 不显式关掉跨批合并的话，通知会被压一个窗口（默认 20s），
        # 当轮就看不到它了。想测合并窗口自己的，传 progress 时覆盖这个键。
        section.setdefault("notice_merge_seconds", 0)
        cfg = {"progress": section}
        if self._model is not None:
            cfg["model"] = dict(self._model)
        return cfg

    def poll(self, times: int = 1) -> list[str]:
        outcomes: list[str] = []
        for _ in range(times):
            outcomes.extend(self._poll_once(self.config()))
        return outcomes


# ── A. push_text：红线 1 的唯一出口 ───────────────────────────────────────

def test_push_text_names_the_source_and_stays_blind() -> None:
    """红线 1：source 显式传、纯播报必须 blind、渠道只走 chat。"""
    calls: list[dict] = []
    outcome = push_text(lambda **kw: calls.append(kw) or {"submitted": True},
                        "第一行\n第二行", source=SOURCE, priority=7,
                        logger=_ListLogger())
    assert outcome == "sent"
    assert len(calls) == 1
    call = calls[0]
    assert call["source"] == SOURCE
    assert call["ai_behavior"] == "blind"
    assert call["visibility"] == ["chat"]
    assert call["parts"] == [{"type": "text", "text": "第一行\n第二行"}]
    assert call["priority"] == 7


def test_push_text_never_raises_even_when_the_host_blows_up() -> None:
    """真机上见过 ``object Ok can't be used in 'await' expression``——
    await 一个入队即返回的 future 就会这样。播报失败绝不能炸掉观测循环。"""

    def boom(**kwargs):
        raise TypeError("object Ok can't be used in 'await' expression")

    assert push_text(boom, "x", source=SOURCE, priority=5,
                     logger=_ListLogger()) == "exception"


@pytest.mark.parametrize("reason", ["backpressure", "transport_error",
                                    "transport_unavailable", "payload_too_large"])
def test_a_refused_push_is_a_normal_branch_not_a_crash(reason: str) -> None:
    """``submitted=False`` 是正常分支：记日志、返回原因，不抛异常。"""
    assert push_text(lambda **kw: {"submitted": False, "reason": reason},
                     "x", source=SOURCE, priority=5,
                     logger=_ListLogger()) == reason


def test_a_non_dict_result_is_reported_rather_than_swallowed() -> None:
    assert push_text(lambda **kw: "nope", "x", source=SOURCE, priority=5,
                     logger=_ListLogger()) == "unexpected"


# ── B. broadcast_notice：Notice → 聊天窗 ──────────────────────────────────

def _notice(light, *, headline="项目 出事了",
            detail="Bash 执行失败，它没自己恢复") -> Notice:
    return Notice(role=Role.OUTCOME, light=light, agent=AGENT, session="sess-1",
                  who="D:/work", headline=headline, detail=detail,
                  at=0.0, fingerprint="fp")


def test_a_notice_reaches_the_chat_as_exactly_two_lines() -> None:
    """B12 P0-2：通知固定两行。多一行就是把最该被看见的那行往下推。"""
    calls: list[dict] = []
    outcome = broadcast_notice(lambda **kw: calls.append(kw) or {"submitted": True},
                               _notice(Light.ERROR), source=SOURCE,
                               logger=_ListLogger())
    assert outcome == "sent"
    assert calls[0]["parts"][0]["text"] == "项目 出事了\nBash 执行失败，它没自己恢复"
    assert calls[0]["source"] == SOURCE
    assert calls[0]["ai_behavior"] == "blind"


def test_the_light_decides_the_priority() -> None:
    """出事的优先级必须高于在等你——一个是它坏了，一个是它在等。"""
    assert NOTICE_PRIORITY[Light.ERROR.value] > NOTICE_PRIORITY[Light.WAITING.value]


@pytest.mark.parametrize("light,expected", [
    (Light.ERROR, "error"),
    (Light.WAITING, "waiting"),
    (Light.RUNNING, "running"),
    ("error", "error"),          # 别处传来的裸字符串
    ("waiting", "waiting"),
])
def test_the_light_key_does_not_gamble_on_the_python_version(light, expected) -> None:
    """``str(Light.ERROR)`` 在不同版本可能是 "error" 也可能是 "Light.ERROR"
    （``__str__`` 的 MRO 在 str 与 Enum 之间争位）。所以取 ``.value``。

    这个坑在本项目付过一次学费：``notify_enabled`` 曾用 ``is`` 比较
    ``str`` 混血 Enum，配置传来的裸字符串永远匹配不上。
    """
    assert _light_key(light) == expected


def test_a_notice_that_cannot_be_pushed_does_not_raise() -> None:
    def boom(**kwargs):
        raise RuntimeError("host gone")

    assert broadcast_notice(boom, _notice(Light.ERROR), source=SOURCE,
                            logger=_ListLogger()) == "exception"


# ── C. 配置进状态机 ───────────────────────────────────────────────────────

def test_all_six_thresholds_are_read_from_the_config() -> None:
    """config.example.toml 的约定：每个键都必须被代码真正读取。

    比较式里带 ``extra_notify_roles``：产品默认把「这一轮跑完了」开着
    （2026-11-26），所以解析结果不再等于数据类的中立默认。
    """
    section = {"wait_escalate_seconds": 11, "unclosed_action_seconds": 22,
               "boundary_round_seconds": 33, "completion_quiet_seconds": 34,
               "fail_coalesce_seconds": 44, "failure_confirm_seconds": 55}
    assert _tracker_config(_tracker_section({"progress": section})) == TrackerConfig(
        wait_escalate_seconds=11.0, unclosed_action_seconds=22.0,
        boundary_round_seconds=33.0, completion_quiet_seconds=34.0,
        fail_coalesce_seconds=44.0, failure_confirm_seconds=55.0,
        extra_notify_roles=frozenset({ROLE_BOUNDARY}))


def test_no_config_at_all_gives_the_measured_defaults() -> None:
    """没有配置段时，阈值取实测默认，而「跑完了」按产品默认开着。"""
    assert _tracker_config(_tracker_section({})) == TrackerConfig(
        extra_notify_roles=frozenset({ROLE_BOUNDARY}))


def test_a_bad_value_falls_back_to_the_default_instead_of_crashing() -> None:
    host = _Host(progress={"failure_confirm_seconds": "半小时",
                           "unclosed_action_seconds": None})
    host._sync_tracker_config(host.config())          # noqa: SLF001
    assert host._tracker_cfg == TrackerConfig(        # noqa: SLF001
        extra_notify_roles=frozenset({ROLE_BOUNDARY}))


def test_the_same_config_does_not_swap_the_tracker() -> None:
    """配置没变就别换实例——换了就丢掉在途的未回包与待确认失败。"""
    host = _Host()
    host._sync_tracker_config({})                     # noqa: SLF001
    first = host._tracker
    host._sync_tracker_config({})                     # noqa: SLF001
    assert host._tracker is first                     # noqa: SLF001


def test_a_changed_config_swaps_the_tracker() -> None:
    host = _Host()
    host._sync_tracker_config({})                     # noqa: SLF001
    first = host._tracker
    host._sync_tracker_config({"progress": {"failure_confirm_seconds": 1}})
    assert host._tracker is not first                 # noqa: SLF001


def test_the_config_is_logged_once_when_it_lands() -> None:
    """阈值换一次记一条：用户改了配置却没生效，日志里要能看见用了哪套值。"""
    host = _Host(progress={"failure_confirm_seconds": 30})
    host._sync_tracker_config(host.config())          # noqa: SLF001
    assert any("进度状态机阈值就绪" in line for line in host.logger.lines)


# ── D. _poll_once 端到端 ─────────────────────────────────────────────────

def test_a_failure_that_never_recovers_reaches_the_chat() -> None:
    """端到端：一条 is_error 的 tool_result → Signal → 状态机 → SDK。"""
    host = _Host([_failed_step(_now() - 300)])
    host.poll()
    assert len(host.pushed) == 1
    call = host.pushed[0]
    assert call["source"] == SOURCE
    assert call["ai_behavior"] == "blind"
    assert call["visibility"] == ["chat"]
    text = call["parts"][0]["text"]
    assert "出事" in text
    assert "Bash" in text


def test_a_failure_that_recovers_in_time_says_nothing() -> None:
    """它自己好了——这是 85/93 的那种。精度原则要求闭嘴。"""
    at = _now() - 300
    host = _Host([_failed_step(at, action_id="tu_1"),
                  _ok_step(at + 5, action_id="tu_2")])
    host.poll()
    assert host.pushed == []


def test_the_default_window_stays_quiet_for_a_fresh_failure() -> None:
    """刚失败 5 秒：灯已经红了，但通知要等确认窗口（120s）。"""
    host = _Host([_failed_step(_now() - 5)])
    host.poll()
    assert host.pushed == []


def test_zeroing_the_confirmation_window_announces_at_once() -> None:
    """这一条同时证明配置真的被读到了：默认 120 秒时同一批事件什么都不播。"""
    host = _Host([_failed_step(_now() - 5)], progress={"failure_confirm_seconds": 0})
    host.poll()
    assert len(host.pushed) == 1


def test_an_event_the_contract_layer_drops_finds_no_tracker_state() -> None:
    """推不出成败的 outcome（is_error=None）必须被契约层丢掉——
    猜 True 压掉真失败，猜 False 造假警报，两条都不如丢。"""
    host = _Host([_step(_now() - 300, event=EVENT_TOOL_RESULT, is_error=None)])
    host.poll()
    assert host.pushed == []
    # counts() 恒返回四盏灯，全 0 才算"这个会话根本没进状态机"
    assert set(host._tracker.counts().values()) == {0}   # noqa: SLF001


def test_an_action_that_never_comes_back_is_reported() -> None:
    """发了动作、没等到结果，超过 unclosed_action_seconds 就说它没回包。"""
    host = _Host([_action_step(_now() - 400)])
    host.poll()
    assert len(host.pushed) == 1
    text = host.pushed[0]["parts"][0]["text"]
    assert "没有回包" in text
    assert "卡住" in text
    # 指名：没有工作目录时就报 agent，不报 UUID
    assert text.startswith("claude-code")


def test_a_round_that_ends_clears_the_orphans() -> None:
    """一轮结束后还没闭环的动作不许变成"未回包"假警报——那一轮已经翻篇了。

    对照 ``test_an_action_that_never_comes_back_is_reported``：同一个动作，
    没有那条 turn_end 就会响，有了它就不响。两条放在一起才证明"清空"真发生了。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1"), _boundary(at + 700)])
    host.poll()
    assert host._tracker.state_of(AGENT, "sess-1").open_actions == {}  # noqa: SLF001


def test_a_round_that_ends_announces_itself() -> None:
    """一轮结束默认播报状态，文字只带项目、agent 与耗时。

    契约默认是关（progress.NOTIFY_DEFAULTS），产品默认由
    ``boundary_notify`` 传 ``extra_notify_roles`` 进来。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash"),
                  _boundary(at + 700)])
    host.poll()
    assert len(host.pushed) == 1
    text = host.pushed[0]["parts"][0]["text"]
    lines = text.splitlines()
    assert lines[0] == "claude-code 停下来了，等你继续"
    assert lines[1].startswith("跑了 ")
    assert "Bash" not in text and "共" not in text and "会话 " not in text


def _boundary(at: float, session: str = "sess-1"):
    """一轮结束信号（turn_end）。"""
    return UnifiedEvent(agent=AGENT, session=session, event=EVENT_TURN_END,
                        summary="一轮结束", ts=_iso(at))


# ── D2. 条数上限：只推迟，不丢弃 ─────────────────────────────────────────

def test_a_burst_is_deferred_to_the_next_round_not_dropped() -> None:
    """0.3.2 在这里直接 ``return``，而适配器的 offset 在那之前已经推进过了——
    日志写"余下留待下一轮"，实际那条通知**永久消失**。
    规则层丢的就是一条删除播报。这一条钉死修好之后的行为：一条都不许丢。
    """
    at = _now() - 300
    events = [_failed_step(at, session=f"sess-{i}", action_id=f"tu_{i}")
              for i in range(MAX_BROADCAST_PER_TICK + 3)]
    host = _Host(events)
    host.poll()
    assert len(host.pushed) == MAX_BROADCAST_PER_TICK
    assert len(host._pending_pushes) == 3              # noqa: SLF001
    host.poll()                                        # 源已空，只剩队列
    assert len(host.pushed) == MAX_BROADCAST_PER_TICK + 3


def test_the_overflow_queue_has_a_hard_ceiling_and_says_so() -> None:
    """队列不能无限长——那本身就是一种 OOM。超顶丢最旧的，并且要说出来。"""
    sink: list[str] = []
    host = _Host()
    host._pending_pushes = [_Recorder(str(i), sink)             # noqa: SLF001
                            for i in range(MAX_PENDING_PUSHES + 10)]
    host.poll()
    assert len(sink) == MAX_BROADCAST_PER_TICK
    assert len(host._pending_pushes) == MAX_PENDING_PUSHES       # noqa: SLF001
    assert any("超过硬顶" in line for line in host.logger.lines)


class _FakeHit:
    """长得像 RuleHit 的桩，只带 ``merge_multi_delete`` 会碰的三个字段。

    ``__str__`` 返回 ``"hit"`` 是为了让 ``_TaggingBroadcaster`` 的
    ``f"rule:{hit}"`` 保持原样——这个测试要断言的是**条数与顺序**，
    不是 RuleHit 的形状。``command`` 各不同，免得被合并成一条
    （那就测不到条数上限了）。
    """

    def __init__(self, index: int) -> None:
        self.rule = "delete"
        self.severity = "warn"
        self.command = f"rm -rf x{index}"

    def __str__(self) -> str:
        return "hit"


def test_rule_hits_go_out_before_progress_notices(monkeypatch) -> None:
    """撞上条数上限时，该被推迟的是进度播报，不是"它刚删了文件"。"""
    sink: list[str] = []
    host = _Host([_failed_step(_now() - 300)])
    host._broadcaster = _TaggingBroadcaster(sink)                # noqa: SLF001
    monkeypatch.setattr(plugin_module, "_hits_for_event",
                        lambda event, roots: [
                            _FakeHit(i) for i in range(MAX_BROADCAST_PER_TICK)])
    host.poll()
    assert sink == ["rule:hit"] * MAX_BROADCAST_PER_TICK
    assert host.pushed == []                                      # 通知整批推迟
    host.poll()
    assert len(host.pushed) == 1                                  # 下一轮补上，没丢


# ── E. P1b：审批挂起的会话不进「未回包」评估 ─────────────────────────────
#
# 2026-11-24 真机：三张审批卡挂着等人，300 秒后连发三条
# 「有一步没有回包 / 它可能卡住了」。Agent 是被 hook 阻塞，不是卡死。
#
# 关键在"跳过评估"而不是"过滤通知"——评估跑过一次，
# action_id 就进 ``unclosed_reported``，从此永远不再报。
# 这一组同时钉住接线两头的形状：``_approval_blocked_sessions`` 的产出
# 必须正好是 tracker 认的 ``(agent, session)`` 桶键。


class _FakeApproval:
    """只实现 ``snapshot()``——``_approval_blocked_sessions`` 与
    ``_record_gate_stopped`` 都只调它。"""

    def __init__(self, rows: list[dict], scopes: tuple[str, ...] = ()) -> None:
        self._rows = rows
        self._scopes = set(scopes)
        self.terminal_outcomes: list[tuple[str, str, str]] = []

    def authorized_scopes(self) -> set[str]:
        return set(self._scopes)

    def snapshot(self) -> list[dict]:
        return self._rows

    def note_terminal_outcome(self, tool_use_id: str, *, agent: str = "",
                              session: str = "") -> bool:
        self.terminal_outcomes.append((tool_use_id, agent, session))
        return True


def _pending(session: str, agent: str = AGENT) -> dict:
    return {"session_id": session, "agent": agent, "state": "pending"}


def _settled(session: str, agent: str = AGENT) -> dict:
    return {"session_id": session, "agent": agent, "state": "settled"}


def _gate_stopped(session: str, *, tool_use_id: str = "tu_1",
                  tool_name: str = "Bash", request_id: str = "") -> dict:
    """一条「工具没跑成」的已了结审批（到期 / 拒绝 / 回填断开）。"""
    return {"request_id": request_id or f"req-{session}",
            "session_id": session, "agent": AGENT, "state": "settled",
            "tool_use_id": tool_use_id, "tool_did_not_run": True,
            "tool_name": tool_name}


def _gate_allowed(session: str, *, tool_use_id: str = "tu_1") -> dict:
    """一条放行了、工具真的跑了的审批。它的失败是真实失败。"""
    return {"session_id": session, "agent": AGENT, "state": "settled",
            "tool_use_id": tool_use_id, "tool_did_not_run": False,
            "tool_name": "Bash"}


def test_no_approval_gateway_blocks_nothing() -> None:
    """插件刚起来、审批中继还没建 → 空集合。不是异常，是正常路径。"""
    host = _Host()
    assert host._approval is None                    # noqa: SLF001
    assert host._approval_blocked_sessions() == set()   # noqa: SLF001


def test_only_pending_approvals_block() -> None:
    """已了结的（允许/拒绝/过期）不阻塞——它已经不再拦着 Agent 了。"""
    host = _Host()
    host._approval = _FakeApproval([_pending("s1"), _settled("s2")])  # noqa: SLF001
    assert host._approval_blocked_sessions() == {(AGENT, "s1")}       # noqa: SLF001


def test_a_row_without_a_session_id_is_skipped() -> None:
    """没有 session_id 就对不上桶。硬塞一个空串进去会屏蔽掉一个假会话，
    更糟的是形状漂移之后没人发现。"""
    host = _Host()
    host._approval = _FakeApproval([_pending("")])                    # noqa: SLF001
    assert host._approval_blocked_sessions() == set()                 # noqa: SLF001


def test_an_empty_agent_falls_back_to_claude_code() -> None:
    """hook 负载没带 agent 时的兜底。与 ``ApprovalRequest.agent`` 的默认值
    同源，不是两处各写一个字符串。"""
    host = _Host()
    host._approval = _FakeApproval([_pending("s1", agent="")])        # noqa: SLF001
    assert host._approval_blocked_sessions() == {("claude-code", "s1")}  # noqa: SLF001


def test_tool_result_notifies_approval_gateway_of_terminal_completion() -> None:
    at = _now() - 400
    host = _Host([_ok_step(at, session="s1", action_id="tu_terminal")])
    host._approval = _FakeApproval([_pending("s1")])  # noqa: SLF001
    host.poll()
    assert host._approval.terminal_outcomes == [  # noqa: SLF001
        ("tu_terminal", AGENT, "s1")]


def test_the_blocked_set_reaches_the_tracker_as_bucket_keys() -> None:
    """端到端：挂着审批的会话不播「没有回包」，另一个会话照播。

    ``SessionState.key()`` 是 ``(agent, session)`` 二元组；接线断了
    （比如传了裸 session id）表现是"什么都没发生"——没有任何异常，
    只是假警报照旧。所以这条必须存在。
    """
    at = _now() - 400
    host = _Host([_action_step(at, session="s1", action_id="tu_1"),
                  _action_step(at, session="s2", action_id="tu_2")])
    host._approval = _FakeApproval([_pending("s1")])                  # noqa: SLF001
    host.poll()
    assert len(host.pushed) == 1
    assert "没有回包" in host.pushed[0]["parts"][0]["text"]
    # 指名落到没被屏蔽的那个会话上
    assert host.pushed[0]["parts"][0]["text"].startswith(AGENT)


def test_pending_plan_review_never_reaches_chat_or_voice() -> None:
    """转录里的 ExitPlanMode 不得借通用 WAITING 通道绕进聊天 / 语音。"""
    at = _now() - 400
    host = _Host([_step(at, event=EVENT_WAITING, is_error=None,
                        session="s1", kind="ExitPlanMode")],
                 progress={"wait_escalate_seconds": 0}, model={"api_key": "k"})
    host._approval = _FakeApproval([_pending("s1")])  # noqa: SLF001
    assert host.poll(times=2) == []
    assert host.pushed == []
    state = host._tracker.state_of(AGENT, "s1")  # noqa: SLF001
    assert state is not None
    assert state.light.value == "waiting"
    assert state.waiting_kind == "plan_review"
    assert host._approval_blocked_sessions() == {(AGENT, "s1")}  # noqa: SLF001


def test_the_action_survives_the_block_and_reports_afterwards() -> None:
    """**P1b 的核心不变量。** 审批挂着的那几分钟不许把 action 烧掉。

    用户点完卡、Agent 真的卡死了 → 该报的那一次必须还能报。
    否则"等审批"被误判成"卡死"之后，真卡死反而不报了。
    """
    at = _now() - 400
    host = _Host([_action_step(at, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_pending("s1")])                  # noqa: SLF001

    host.poll()                                   # 屏蔽中：什么都不该播
    assert host.pushed == []
    for _ in range(3):                            # 再转几圈，模拟等了 15 秒
        assert host.poll() == []
        assert host.pushed == []

    host._approval = None                          # noqa: SLF001  用户点完卡
    host.poll()
    assert len(host.pushed) == 1
    assert "没有回包" in host.pushed[0]["parts"][0]["text"]


# ── E2. P1b 收尾：挂起解除时作废被扣住的动作 ─────────────────────────────
#
# 2026-11-24 真机（0.6.0 验收 §3）：卡片 12:33 弹出、12:42:53 到期，
# 12:44:09 宿主张口就是一条「有一步没有回包 / Bash 执行了 10 分 46 秒」。
# 那个动作 12:33 就发出去了，没有结果是因为**插件扣着它等审批**。
# 而到期按设计不回填（approval.DECIDED_BY_EXPIRED），那个 outcome
# 永远不会来——**每一张没人点的卡，到期后都必然产出这么一条假警报**。
#
# 上面 E 组钉的是"挂着的时候别评估"；这一组钉的是"解除的那一秒"——
# 挂起标记一消失，早就过了 300s 的旧动作立刻被判成"它可能卡住了"，
# 还把耗时写成一个夸大的数字。用户越忙没点，通知越多、越像 Agent 坏了。


def test_an_expired_card_does_not_become_a_stuck_action_report() -> None:
    """到期不回填 → 那个动作作废，不翻旧账。

    这条同时钉住**顺序**：如果 ``release_gate`` 排在 ``tick`` 后面，
    假警报这一轮就已经进 jobs 了，作废再来是马后炮。
    """
    at = _now() - 700
    host = _Host([_action_step(at, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_gate_stopped("s1")])             # noqa: SLF001
    host.poll()
    assert host.pushed == [], "到期把旧动作翻成「未回包」了"


def test_an_allowed_gate_releases_nothing() -> None:
    """工具真的跑了 → 它的结果在路上，不许作废。

    判据就是 ``tool_did_not_run``，和 ``_record_gate_stopped`` 同一条：
    允许之后工具跑了，它的失败是**真实**失败。
    """
    host = _Host()
    host._approval = _FakeApproval([_gate_allowed("s1")])             # noqa: SLF001
    assert host._released_gate_sessions(set()) == set()               # noqa: SLF001


def test_a_session_still_holding_another_card_is_not_released() -> None:
    """它还挂着另一张卡 → 那个动作确实正当被扣着，等那张了结再释放。

    提前作废会把第二张卡放行的工具结果也一起作废掉。
    """
    host = _Host()
    host._approval = _FakeApproval([_gate_stopped("s1"), _pending("s1")])  # noqa: SLF001
    still = host._approval_blocked_sessions()                         # noqa: SLF001
    assert still == {(AGENT, "s1")}
    assert host._released_gate_sessions(still) == set()               # noqa: SLF001


def test_the_same_card_is_only_released_once() -> None:
    """幂等靠 request_id：snapshot 会留着已了结记录一小时。

    不记账的话同一会话每分钟又被"释放"一次，每次都白扫一遍
    open_actions——功能上没错，但日志会吵，而且那是没设计的重复。
    """
    host = _Host()
    rows = [_gate_stopped("s1", request_id="req-1")]
    host._approval = _FakeApproval(rows)                              # noqa: SLF001
    assert host._released_gate_sessions(set()) == {(AGENT, "s1")}     # noqa: SLF001
    assert host._released_gate_sessions(set()) == set()               # noqa: SLF001
    assert list(host._gate_released) == ["req-1"]                     # noqa: SLF001


def test_a_row_without_a_request_id_is_not_released() -> None:
    """没有 request_id 就无法判重，宁可不释放也不每分钟释放一次。"""
    host = _Host()
    row = _gate_stopped("s1")
    del row["request_id"]
    host._approval = _FakeApproval([row])                             # noqa: SLF001
    assert host._released_gate_sessions(set()) == set()               # noqa: SLF001


def test_the_release_leaves_a_log_line() -> None:
    """"少播了一条"必须有痕迹。

    静默的抑制等于没有抑制：真机上出了一次"该报的没报"，
    排查时唯一能依靠的就是这一行。
    """
    at = _now() - 700
    host = _Host([_action_step(at, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_gate_stopped("s1")])             # noqa: SLF001
    host.poll()
    assert any("作废" in line for line in host.logger.lines), host.logger.lines


# ── F. P1c：闸门造成的失败不点亮 🔴 ─────────────────────────────────────
#
# 2026-11-24 真机：审批 570s 到期 → tool_result is_error=true → 120 秒后
# 连发三条「出事了 / 它没自己恢复」。失败是插件的闸门造成的，
# 却被报成 Agent 故障。用户越忙没点卡，通知越多、越像 Agent 坏了。

def test_no_approval_gateway_records_nothing() -> None:
    """审批中继没起来 → 簿子空着。"没有自伤失败"正是没有审批时的正确表现。"""
    host = _Host()
    host._record_gate_stopped()                       # noqa: SLF001
    assert len(host._gated) == 0                       # noqa: SLF001


def test_a_pending_approval_records_nothing() -> None:
    """还挂着等的记录着么子——工具还没被拒，谈不上一自伤。"""
    host = _Host()
    host._approval = _FakeApproval([_pending("s1")])   # noqa: SLF001
    host._record_gate_stopped()                        # noqa: SLF001
    assert len(host._gated) == 0                       # noqa: SLF001


def test_an_allowed_approval_records_nothing() -> None:
    """放行了、工具真的跑了 → 它的失败是真实失败，不许被静音。"""
    host = _Host()
    host._approval = _FakeApproval([_gate_allowed("s1")])  # noqa: SLF001
    host._record_gate_stopped()                        # noqa: SLF001
    assert len(host._gated) == 0                       # noqa: SLF001


def test_an_expired_approval_is_recorded() -> None:
    host = _Host()
    host._approval = _FakeApproval([_gate_stopped("s1")])  # noqa: SLF001
    host._record_gate_stopped()                        # noqa: SLF001
    assert len(host._gated) == 1                       # noqa: SLF001


def test_recording_twice_keeps_one_entry() -> None:
    """轮询每 3 秒全扫一遍，不幂等的话 ``at`` 会被不断刷新、窗口永不过期。"""
    host = _Host()
    host._approval = _FakeApproval([_gate_stopped("s1")])  # noqa: SLF001
    for _ in range(5):
        host._record_gate_stopped()                    # noqa: SLF001
    assert len(host._gated) == 1                       # noqa: SLF001


def test_the_gate_caused_tool_result_never_reaches_the_chat() -> None:
    """**P1c 的核心。** 到期后那条 is_error 只闭环、不记账：
    既不进 pending_failures（没有「出事了」），也不留成孤儿 action
    （没有「有一步没有回包」）。"""
    at = _now() - 400
    host = _Host([_action_step(at, session="s1", action_id="tu_1"),
                  _failed_step(at + 1, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_gate_stopped("s1")])  # noqa: SLF001
    host.poll()
    assert host.pushed == []
    # action 真的闭环了：留成孤儿的话 300 秒后会变成"未回包"
    assert host._tracker.state_of(AGENT, "s1").open_actions == {}  # noqa: SLF001
    for _ in range(3):
        assert host.poll() == []


def test_a_real_failure_in_the_same_session_still_speaks() -> None:
    """同会话里另一次调用失败了，不能因为"刚过期过一条审批"就一起静音。"""
    at = _now() - 400
    host = _Host([_action_step(at, session="s1", action_id="tu_1"),
                  _failed_step(at + 1, session="s1", action_id="tu_1"),
                  _failed_step(at + 2, session="s1", action_id="tu_2")])
    host._approval = _FakeApproval([_gate_stopped("s1")])  # noqa: SLF001
    host.poll()
    assert len(host.pushed) == 1
    assert "出事了" in host.pushed[0]["parts"][0]["text"]


def test_a_failure_in_another_session_still_speaks() -> None:
    at = _now() - 400
    host = _Host([_failed_step(at, session="s2", action_id="tu_9")])
    host._approval = _FakeApproval([_gate_stopped("s1")])  # noqa: SLF001
    host.poll()
    assert len(host.pushed) == 1


def test_an_allowed_tool_that_fails_is_a_real_failure() -> None:
    """反向钉死：审批放行了、工具跑了、它失败了——那必须报。"""
    at = _now() - 400
    host = _Host([_action_step(at, session="s1", action_id="tu_1"),
                  _failed_step(at + 1, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_gate_allowed("s1")])  # noqa: SLF001
    host.poll()
    assert len(host.pushed) == 1
    assert "出事了" in host.pushed[0]["parts"][0]["text"]


def test_a_successful_tool_result_is_never_gate_caused() -> None:
    """只对 is_error 问这个问题。成功的 outcome 走 ok=True 分支，
    压根不进失败记账。"""
    host = _Host()
    assert host._is_gate_caused(                        # noqa: SLF001
        _ok_step(_now(), session="s1", action_id="tu_1")) is False


def test_the_degraded_path_is_logged_every_time() -> None:
    """拿不到 tool_use_id 时的降级必须留痕——静默的降级等于没有降级，
    真机上出了一次"该报的没报"，排查时唯一能依靠的就是这一行。"""
    at = _now() - 400
    host = _Host([_failed_step(at, session="s1", action_id="tu_1")])
    host._approval = _FakeApproval([_gate_stopped("s1", tool_use_id="")])  # noqa: SLF001
    host.poll()
    assert host.pushed == []
    assert any("降级规则静音" in line for line in host.logger.lines)


def test_the_degraded_path_only_saves_one_failure() -> None:
    """降级是"两边都没有 id"时的办法，一次审批只免一次。"""
    at = _now() - 400
    host = _Host([_failed_step(at, session="s1", action_id="tu_1"),
                  _failed_step(at + 1, session="s1", action_id="tu_2")])
    host._approval = _FakeApproval([_gate_stopped("s1", tool_use_id="")])  # noqa: SLF001
    host.poll()
    assert len(host.pushed) == 1, "降级路径把第二次失败也静音了"


# ── G. P1c(b)：同工作目录的重复通知合成一条 ─────────────────────────────

def test_three_sessions_in_one_directory_send_one_notice() -> None:
    """2026-11-24 真机：同目录三会话一字不差的三条 → 一条带数量的。"""
    at = _now() - 300
    events = [_failed_step(at, session=f"s{index}", action_id=f"tu_{index}",
                           working_directory=r"D:\proj")
              for index in range(3)]
    host = _Host(events)
    host.poll()
    assert len(host.pushed) == 1
    text = host.pushed[0]["parts"][0]["text"]
    assert "同目录另有 2 个会话" in text
    assert text.startswith("proj ")


def test_two_directories_stay_two_notices() -> None:
    """合并不是为了少说话，是为了不说重复的话。"""
    at = _now() - 300
    events = [_failed_step(at, session="s1", action_id="tu_1",
                           working_directory=r"D:\proj"),
              _failed_step(at, session="s2", action_id="tu_2",
                           working_directory=r"D:\other")]
    host = _Host(events)
    host.poll()
    assert len(host.pushed) == 2


def test_sessions_without_a_directory_are_not_merged() -> None:
    """``who`` 会退回 agent 名，而那是所有无目录会话的共同值。
    按它合并等于把互不相干的会话揉成一条。"""
    at = _now() - 300
    events = [_failed_step(at, session=f"s{index}", action_id=f"tu_{index}")
              for index in range(3)]
    host = _Host(events)
    host.poll()
    assert len(host.pushed) == 3


# ── H. P1c(b)：跨批次合并的接线 ─────────────────────────────────────────
#
# §G 证明"同一轮里合得好"。真机验收（2026-11-24 测试 8）证明这不够：
# 6 个会话 3 秒内失败，通知时间各自 +120s，跨过 3 秒轮询相位就分成 3 条。
# 这里证明合并器真的接在了 _poll_once 上、而且跨轮询仍然合。

class _FakeClock:
    """假时钟，替换 ``plugin_module.time``。

    ``offer`` 的 ``now`` 是判断的唯一依据，不可注入就等于没法测"窗口过了"。
    除了 ``time()`` 还要给 ``monotonic()``——``_poll_source`` 的限频用它。
    """

    def __init__(self, start: float) -> None:
        self.now = start
        self._mono = start

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self._mono

    def advance(self, seconds: float) -> None:
        self.now += seconds
        self._mono += seconds


def _wired(events, *, window: float) -> tuple[_Host, _FakeClock]:
    """一个跑真 ``_poll_once`` 的宿主 + 假时钟。"""
    host = _Host(events, progress={"notice_merge_seconds": window})
    clock = _FakeClock(_now())
    host._merger = NoticeMerger(window=window)
    host._merge_window = window
    return host, clock


def test_two_sessions_failing_in_different_polls_send_one_notice(monkeypatch) -> None:
    """**真机测试 8 的直接复现。** 两个会话的失败落在不同轮询批次
    （间隔 3 秒 = 轮询周期），也必须合成一条。"""
    at = _now() - 300
    events = [_failed_step(at, session="s1", action_id="tu_1",
                           working_directory=r"D:\proj")]
    host, clock = _wired(events, window=20.0)
    monkeypatch.setattr(plugin_module, "time", clock)

    host._poll_once(host.config())                    # 第一轮：s1 失败
    assert host.pushed == []                          # 压着，窗口没到
    clock.advance(3.0)                                # 下一轮轮询

    # 第二个会话此时才失败（源吐新事件）
    host._transcript_adapter = _StubSource(
        [_failed_step(at, session="s2", action_id="tu_2",
                      working_directory=r"D:\proj")])
    host._poll_once(host.config())
    assert host.pushed == []                          # 还在同一个窗口里，继续压

    clock.advance(17.0)                               # 窗口到期
    host._poll_once(host.config())
    assert len(host.pushed) == 1, "跨批次没有合并——这正是真机测试 8 的根因"
    text = host.pushed[0]["parts"][0]["text"]
    assert text.startswith("proj ")
    assert "（同目录另有 1 个会话）" in text


def test_the_merger_survives_across_polls(monkeypatch) -> None:
    """合并器不能每轮重建——重建了就退回"只合同一轮"，也就是真机测试 8
    不过的那个状态。这是接线最容易被"优化"坏的一处：把
    ``NoticeMerger()`` 挪进 ``_poll_once`` 里看着更干净，功能却没了，
    而且没有任何测试会因此红（除了这一条）。"""
    host, clock = _wired([], window=20.0)
    monkeypatch.setattr(plugin_module, "time", clock)
    before = host._merger                                 # noqa: SLF001
    host._poll_once(host.config())
    clock.advance(3.0)
    host._poll_once(host.config())
    assert host._merger is before                         # noqa: SLF001


def test_the_window_comes_from_the_config(monkeypatch) -> None:
    """notice_merge_seconds 真的被读、真的能改。"""
    host = _Host()
    host._sync_merge_window({"notice_merge_seconds": 45})
    assert host._merge_window == 45                    # noqa: SLF001
    assert any("跨批合并窗口就绪" in line for line in host.logger.lines)
    # 坏值退回默认，不让观测循环崩
    host._sync_merge_window({"notice_merge_seconds": "半小时"})
    assert host._merge_window == NOTICE_MERGE_SECONDS   # noqa: SLF001


def test_the_merge_window_is_logged_separately() -> None:
    """**刻意不并进「进度状态机阈值就绪」那一行**：那一行是真机验收的
    主通过信号，任务包要求它一字不差。"""
    host = _Host()
    host._sync_merge_window({"notice_merge_seconds": 30})
    signal_lines = [line for line in host.logger.lines if "进度状态机阈值就绪" in line]
    assert signal_lines == []                          # 没被污染
    assert any("窗口=30s" in line for line in host.logger.lines)


def test_closing_the_window_releases_what_is_held(monkeypatch) -> None:
    """用户把窗口调成 0，压在手里的通知要立刻发出去——
    不然改个配置反而让几条通知永远消失。"""
    at = _now() - 300
    host, clock = _wired([_failed_step(at, session="s1", action_id="tu_1",
                                       working_directory=r"D:\proj")],
                         window=20.0)
    monkeypatch.setattr(plugin_module, "time", clock)
    host._poll_once(host.config())
    assert host.pushed == []

    host._sync_merge_window({"notice_merge_seconds": 0})
    host._poll_once(host.config())
    assert len(host.pushed) == 1


# ── 「这一轮跑完了」的产品默认 ──────────────────────────────────────────


def test_boundary_notify_defaults_on() -> None:
    """产品默认开口。契约默认是关，这里反回去——见 tracker.TrackerConfig 注释。"""
    cfg = _tracker_config({})
    assert ROLE_BOUNDARY in cfg.extra_notify_roles


def test_boundary_notify_can_be_turned_off() -> None:
    """一行配置就能关掉，不用改代码。"""
    cfg = _tracker_config({"boundary_notify": False})
    assert ROLE_BOUNDARY not in cfg.extra_notify_roles


def test_boundary_notify_accepts_string_false() -> None:
    """TOML 里可能写成字符串；``_to_bool`` 管这个。"""
    cfg = _tracker_config({"boundary_notify": "false"})
    assert ROLE_BOUNDARY not in cfg.extra_notify_roles


def test_a_bad_boundary_notify_value_falls_back_to_on() -> None:
    """坏值不许让观测循环崩，也不该静默关掉一个明确要的功能。"""
    cfg = _tracker_config({"boundary_notify": "大概吧"})
    assert ROLE_BOUNDARY in cfg.extra_notify_roles


def test_has_model_key_reads_model_then_approval() -> None:
    """读取顺序必须与 ``_advisor_from_config`` 一致。

    不一致的后果是"审查那边用得上、语音这边说没 key"——同一份事实两个答案。
    """
    assert _has_model_key({"model": {"api_key": "k"}}) is True
    assert _has_model_key({"approval": {"api_key": "k"}}) is True
    assert _has_model_key({"model": {"api_key": "  "}}) is False
    assert _has_model_key({}) is False


# ── 「跑完」要她开口：有没有 key 是唯一门槛 ─────────────────────────────


def test_a_finished_round_speaks_when_a_key_is_set() -> None:
    """填了 key → 走 ``speak()``：respond 指示 + 一条 blind 留底。

    有 key 时仍只播报确定状态，不调用模型生成完成总结。

    **两条不是重复**：``speak()`` 的形状是 respond 指示配 ``visibility=[]``
    （指令不上屏，用户只听到她说话），另发一条 blind 把精确文字留下。
    给 ``broadcast_notice`` 直接传 respond 是错的形状——原文会推上 chat，
    "她说的"和"原文"各出现一次（0.6.13 真机：没有结束播报，一半因为这个）。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash"),
                  _boundary(at + 700)], model={"api_key": "k"})
    host.poll()
    spoken = [p for p in host.pushed if p["ai_behavior"] == "respond"]
    kept = [p for p in host.pushed if p["ai_behavior"] == "blind"]
    assert len(spoken) == 1
    assert spoken[0]["visibility"] == []          # 指令不上屏
    assert len(kept) == 1                          # 精确文字留底
    text = kept[0]["parts"][0]["text"]
    lines = text.splitlines()
    assert lines[0] == "claude-code 停下来了，等你继续"
    assert lines[1].startswith("跑了 ")
    assert "自然语言" not in text and "Bash" not in text
    assert "会话 " not in text


def test_a_finished_round_is_text_only_without_a_key() -> None:
    """没填 key → ``blind``，只出文字（红线 3：零 key 只跑 L0）。

    这正是用户要的"没填 key 就提供最简单的信息"——谁的哪个会话跑完了。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash"),
                  _boundary(at + 700)])
    host.poll()
    assert len(host.pushed) == 1
    assert host.pushed[0]["ai_behavior"] == "blind"


def test_the_master_speak_switch_actually_stops_her() -> None:
    """总开关关着 → 一个字都不念，**没有例外**。

    2026-11-28 之前这条是反的（``test_a_finished_round_speaks_even_with_
    broadcast_speak_off``）：那时用 ``resolve_ai_behavior(force=…)`` 绕过它，
    于是用户在面板上关掉「让猫娘说一说」，她照旧在跑完时开口，
    而面板文案承诺的是「切换播报是只出文字，还是让猫娘复述一遍」。

    删掉绕过的代价写在下面：**不配面板那一项的话，这三类只出文字**。
    这不是回归——开关的含义一直写在面板上，只是以前代码没照它做。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash"),
                  _boundary(at + 700)], model={"api_key": "k"}, speak=False)
    assert host._broadcaster.speak is False          # noqa: SLF001 总开关确实关着
    host.poll()
    # 文字照旧留底（她只是不开口），一条 blind
    assert len(host.pushed) == 1
    assert host.pushed[0]["ai_behavior"] == "blind"
    text = host.pushed[0]["parts"][0]["text"]
    assert text.startswith("claude-code 停下来了，等你继续")
    assert "这一阶段" not in text and "这一轮跑完了" not in text


def test_a_duplicate_turn_end_produces_nothing() -> None:
    """已经报过"跑完了"，再喂一条 turn_end（中间没有新动作）不该再报。

    2026-11-27 改了触发条件之后这条才成立：通知由「会话安静下来」发，
    发完灯就按灭，而 ``_settle_finished_round`` 只在灯还亮着时过渡。
    同一个回合重复的 turn_end 不是新的一轮。

    冷却本身还在（``broadcast.resolve_ai_behavior`` 的 30 秒窗），
    由 test_broadcast.py::test_force_skips_the_speak_switch_but_not_the_cooldown
    直接覆盖——那条不依赖这条路径。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash"),
                  _boundary(at + 700)], model={"api_key": "k"})
    host.poll()
    first = list(host.pushed)
    assert len(first) == 2, first          # respond 指示 + blind 留底

    host._transcript_adapter._events.append(_boundary(at + 1400))  # noqa: SLF001
    host.poll()
    assert host.pushed == first, "重复的 turn_end 又报了一次"


def test_a_confirmed_failure_speaks_too() -> None:
    """出事也要念——2026-11-27 起语音线覆盖三类，不只「跑完」。

    问卷两条核心痛点是「出错发现晚」和「不知道进度」。跑完那条 0.6.14
    就做了，出事这条一直只出文字——痛点只兑现了一半，这里补上。

    **时间必须是 -300 不是 -10**：失败要过确认窗口（默认 120 秒）才播，
    而 ``poll(times=N)`` 只是连着跑 N 轮、**不推进时钟**。时间不够的话
    这条断言会在一个空集合上通过——0.6.20 及之前那条
    ``test_other_notices_do_not_get_the_forced_voice`` 正是这么空的，
    它声称"失败类不 force"，其实一条失败通知都没采到。
    """
    at = _now() - 300
    host = _Host([_failed_step(at)], model={"api_key": "k"})
    host.poll()
    assert len(host.pushed) == 2, host.pushed      # speak() 的一对
    assert host.pushed[0]["ai_behavior"] == "respond"
    assert "出事" in host.pushed[0]["parts"][0]["text"] \
        or "出事" in host.pushed[1]["parts"][0]["text"]


def test_voice_disallowed_notice_is_pushed_blind() -> None:
    """同一 incident 的后续升级只出文字，不预留或调用语音。"""
    notice = replace(_notice(Light.ERROR), voice_allowed=False)
    host = _Host(model={"api_key": "k"})
    host._broadcaster.reserve_ai_behavior = lambda *_a, **_kw: pytest.fail(  # noqa: SLF001
        "voice_disallowed notice must not reserve speech"
    )
    host._broadcaster.speak = lambda *_a, **_kw: pytest.fail(  # noqa: SLF001
        "voice_disallowed notice must not speak"
    )

    result = plugin_module._deliver_notice(  # noqa: SLF001
        host, notice, voice_on=True, has_key=True)
    assert result == "sent"
    assert len(host.pushed) == 1
    assert host.pushed[0]["ai_behavior"] == "blind"


def test_voice_off_silences_every_spoken_role() -> None:
    """``[agent_deskmate.progress].voice = false`` 一票让语音全闭嘴。

    这是唯一的总开关。`06-随手笔记/待处理命题.md` §2 明写：
    「语音最容易造成麻痹——一旦无法静音/无法分级，用户会直接关掉整个功能」。
    跑完 / 出事 / 在等三条都 bypass 了 ``broadcast_speak``，所以必须另有
    一个能一并关掉它们的口子，否则"能关"是假的。
    """
    at = _now() - 300
    host = _Host([_failed_step(at), _boundary(at + 700)],
                 model={"api_key": "k"}, progress={"voice": False})
    host.poll()
    assert host.pushed, "关的是语音，不是通知——文字照旧要出"
    for call in host.pushed:
        assert call["ai_behavior"] == "blind", call["parts"][0]["text"][:40]


def test_voice_off_still_writes_the_text() -> None:
    """关语音只关嘴，不关播报——用户要的是"别念"，不是"别告诉我"。"""
    at = _now() - 300
    host = _Host([_failed_step(at)], progress={"voice": False})
    host.poll()
    assert len(host.pushed) == 1
    assert "出事" in host.pushed[0]["parts"][0]["text"]


def test_voice_defaults_to_on() -> None:
    """默认开。拿一个默认关的开关卡一个明确要的功能，
    结果是功能看着装了、其实不响——0.6.14 已经踩过一遍。"""
    at = _now() - 300
    host = _Host([_failed_step(at)], model={"api_key": "k"})
    host.poll()
    assert host.pushed[0]["ai_behavior"] == "respond"


# ── 一条命令多个删除：没有审查时才合成 ─────────────────────────────────
#
# 用户原话：「如果这个事情真的是有危险，或者被自动审查判断为不是遵从
# prompt 的情况下，他应该独立报告。」
#
# 所以合成只发生在**没有审查**的路上。有审查时每条各自送审——模型对哪条
# 不点头，哪条自己播；先合成再送审会把那个"不"稀释成一句"删了 3 处"。


class _DeleteHost(_Host):
    """喂一条转录删除命令的 _Host。"""

    def __init__(self, command) -> None:
        super().__init__([_delete_step(_now() - 10, command)])


class _StubReviewer:
    """不发起网络的审查客户端：一律 low+allow（全部压掉）。"""

    def review_batch(self, *, items):
        return [False] * len(items), "", 1


def _delete_step(at: float, command: str) -> UnifiedEvent:
    return UnifiedEvent(agent=AGENT, session="sess-1", event=EVENT_TOOL_USE,
                        tool="Bash", command=command, summary=command,
                        ts=_iso(at))


def _no_reviewer(config):
    return None


def _stub_reviewer(config):
    return _StubReviewer()


def test_three_deletes_without_a_reviewer_become_one_line(monkeypatch) -> None:
    """没审查（没 key / 没开）→ 一条命令删了 N 处合成一条。"""
    monkeypatch.setattr(plugin_module, "_broadcast_reviewer", _no_reviewer)
    host = _DeleteHost("rm -rf a; rm -rf b; rm -rf c")
    host.poll()
    assert len(host.pushed) == 1
    assert "删了 3 处" in host.pushed[0]["parts"][0]["text"]


def test_three_deletes_with_a_reviewer_stay_separate(monkeypatch) -> None:
    """有审查 → **不合成**。三条各自送审，各自被压掉或各自播。"""
    monkeypatch.setattr(plugin_module, "_broadcast_reviewer", _stub_reviewer)
    host = _DeleteHost("rm -rf a; rm -rf b; rm -rf c")
    host._advice_pool = _StubPool()               # noqa: SLF001
    host.poll(times=3)
    # 桩审查一律 low+allow → 三条全压掉，一条都不播
    assert host.pushed == []
    assert host._review_submitted == 3            # noqa: SLF001 三条都送了审


def test_a_critical_segment_is_never_sent_for_review(monkeypatch) -> None:
    """``critical`` 永不递减——它连审查都不进，直接自己播。"""
    monkeypatch.setattr(plugin_module, "_broadcast_reviewer", _stub_reviewer)
    host = _DeleteHost("rm -rf a; rm -rf ~/Documents")
    host._advice_pool = _StubPool()               # noqa: SLF001
    host.poll(times=3)
    texts = [p["parts"][0]["text"] for p in host.pushed]
    assert any("~/Documents" in t for t in texts)
    assert host._review_submitted == 1            # noqa: SLF001 只有 a 送了审
    assert host._review_suppressed == 1           # noqa: SLF001


class _StubPool:
    """立刻跑完的假线程池。"""

    def submit(self, fn, *args):
        fn(*args)
        return _Done()


class _Done:
    def done(self) -> bool:
        return True


def test_finished_round_never_uses_a_model_summary() -> None:
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash",
                               working_directory=r"D:\work\proj"),
                  _boundary(at + 700)], model={"api_key": "k"})
    host._advisor = SimpleNamespace()  # noqa: SLF001
    host._advice_pool = SimpleNamespace(  # noqa: SLF001
        submit=lambda *_args, **_kwargs: pytest.fail("完成播报不得提交模型任务"))

    host.poll()

    spoken = [p for p in host.pushed if p["ai_behavior"] == "respond"]
    kept = [p for p in host.pushed if p["ai_behavior"] == "blind"]
    assert len(spoken) == 1 and len(kept) == 1
    assert "claude-code 停下来了，等你看看。" in spoken[0]["parts"][0]["text"]
    text = kept[0]["parts"][0]["text"]
    assert text.startswith("proj · claude-code 停下来了，等你继续\n跑了 ")
    for banned in ("Bash", "共", "次", "轮", "会话 ", "自然语言", r"D:\work"):
        assert banned not in text


def test_the_spoken_line_and_the_record_are_different_texts() -> None:
    r"""念的与留底的必须是两句不同的话。

    语音只带 agent 与状态；文字另带项目短名和客观耗时，但不带路径、
    工具名、次数、轮次或会话 ID。
    """
    at = _now() - 1400
    host = _Host([_action_step(at, action_id="tu_1", kind="Bash",
                               working_directory=r"D:\work\proj"),
                  _boundary(at + 700)], model={"api_key": "k"})
    host.poll()
    directive = [p for p in host.pushed if p["ai_behavior"] == "respond"][0]
    record = [p for p in host.pushed
              if p["ai_behavior"] == "blind"][-1]
    said = directive["parts"][0]["text"]
    kept = record["parts"][0]["text"]

    assert "claude-code 停下来了，等你看看。" in said
    assert "\\" not in said and r"D:\work" not in said
    assert "Bash" not in said and len(said) < 120
    assert kept.startswith("proj · claude-code 停下来了，等你继续\n跑了 ")
    for banned in (r"D:\work", "Bash", "共", "次", "会话 "):
        assert banned not in kept
    assert said != kept


def test_failure_profile_is_read_and_bad_values_fall_back_to_light() -> None:
    assert _tracker_config({"failure_profile": "medium"}).failure_profile == "medium"
    assert _tracker_config({"failure_profile": "heavy"}).failure_profile == "heavy"
    assert _tracker_config({"failure_profile": "loud"}).failure_profile == "light"


# ── I. _drain_session_ends 把队列 reason 传给 tracker.stop ─────────────────


def test_drain_session_ends_passes_reason_to_tracker() -> None:
    """端到端：HTTP 线程塞进队列的 reason 原样传到 tracker.stop。"""
    host = _Host()
    at = _now()
    host._session_end_queue.put(("claude-code", "s1", "logout", at))   # noqa: SLF001
    host._drain_session_ends()                                         # noqa: SLF001
    order = plugin_module._event_order_buffer(host)
    for item in order.ready(at + 1, force=True):
        host._tracker.stop(item.payload[0], item.payload[1], item.payload[3],
                             reason=item.payload[2])
        order.resolve(item)
    state = host._tracker.state_of("claude-code", "s1")               # noqa: SLF001
    assert state is not None
    assert state.light is Light.STOPPED
    assert state.stopped_at == at
    assert state.close_cause == "user_exit"


def test_drain_session_ends_handles_unknown_reason() -> None:
    """unknown / 缺失 / 空白都能安全穿过队列，不炸 poll 线程。"""
    host = _Host()
    host._session_end_queue.put(("claude-code", "s1", "other", _now()))   # noqa: SLF001
    host._session_end_queue.put(("claude-code", "s2", "", _now()))        # noqa: SLF001
    host._session_end_queue.put(("claude-code", "s3", None, _now()))      # noqa: SLF001
    host._drain_session_ends()                                            # noqa: SLF001
    order = plugin_module._event_order_buffer(host)
    for item in order.ready(time.time() + 1, force=True):
        host._tracker.stop(item.payload[0], item.payload[1], item.payload[3],
                             reason=item.payload[2])
        order.resolve(item)
    for sid, expected_cause in [("s1", "unknown"), ("s2", "unknown"),
                                 ("s3", "unknown")]:
        s = host._tracker.state_of("claude-code", sid)                    # noqa: SLF001
        assert s is not None
        assert s.close_cause == expected_cause
        assert s.light is Light.STOPPED


def test_drain_session_ends_empty_queue_is_a_noop() -> None:
    """空队列直接返回，不建任何状态。"""
    host = _Host()
    host._drain_session_ends()                                         # noqa: SLF001
    assert host._tracker.counts()["stopped"] == 0                      # noqa: SLF001


@pytest.mark.parametrize("mode,key,scopes,expected", [
    ("off", True, ("final_reply_cloud",), False),
    ("privacy", True, ("final_reply_cloud",), False),
    ("info", False, ("final_reply_cloud",), False),
    ("info", True, (), False),
    ("info", True, ("auto_review",), False),
    ("info", True, ("final_reply_cloud",), True),
])
def test_final_reply_capture_requires_mode_key_and_independent_scope(
        mode, key, scopes, expected) -> None:
    host = _Host(progress={"final_reply_mode": mode},
                 model={"api_key": "k"} if key else None)
    host._approval = _FakeApproval([], scopes)
    assert host._final_reply_capture_enabled(host.config()) is expected


def test_turn_end_passes_completion_opt_in_to_final_reply_manager() -> None:
    at = _now() - 1400
    host = _Host(
        [_action_step(at, action_id="tu_1"), _boundary(at + 700)],
        progress={"final_reply_mode": "info", "final_reply_completion": True},
        model={"api_key": "k"},
    )
    host._approval = _FakeApproval([], ("final_reply_cloud",))
    calls: list[bool] = []

    def activate(_event_id, _event, _tracker, _quiet, *, completion=False):
        calls.append(completion)

    host._final_reply_manager.activate = activate
    host.poll()
    assert calls == [True]
