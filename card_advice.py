"""Approval card model advice.

The plugin entry point resolves model, mapping, and safety patch seams per call.
This module only fills card advice; it never creates cards or writes decisions.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class CardAdviceDeps:
    """Entry-point globals resolved once per card advice request."""

    advice_state_fallback: str
    command_of: Callable[[Any], str]
    command_length: Callable[[str], int]
    command_display_max: int
    asyncio: Any
    display_state_for_outcome: dict[str, str]
    conclusion_unsure: str
    safe_conclusion: Callable[..., tuple[str, str]]
    state_ok: str


async def advice_for_card(host: Any, pending: Any, deps: CardAdviceDeps) -> dict[str, str]:
    """给卡片取「建议 + 理由 + 依据」。**只填卡片，不参与任何回填。**

    规格 §8：模型只给建议，永不代决。所以这里的产出全部流进
    ``build_card_html`` 的建议块，没有任何一条路通向 ``hook_response``。
    L2 自动放行仍然要用户签字 + 门控全过 + 有判断后端，那条路不接这个类。

    **这里是「调用结果码 → 卡片展示状态」的唯一翻译点。**
    ``model_advice.STATE_*`` 与 ``approval.ADVICE_STATES`` 是两套词，
    曾经有人把前者直接当后者传，模型一成功就 ``ADVICE_TEXT["ok"]``
    KeyError，整张卡片崩掉（真机实测：第一次真实请求卡片根本没弹出来）。
    所以这里显式映射，并且**翻译结果必须落进 ADVICE_STATES**，
    落不进去就按未知状态兜底——宁可没有建议，不能没有卡片。

    调用放在线程池里：模型是阻塞 IO，最坏等 15s，不能卡住审批 timer
    （timer 一轮还要建别的卡、推 HUD）。
    """
    advisor = host._advisor
    if advisor is None or not advisor.enabled:
        return host._degraded_advice(host._approval.advice_state())
    # 没签字 → 不给建议。授权是 L1 的前提，不是可选项。
    if "ai_judgement" not in host._approval.authorized_scopes():
        return host._degraded_advice(deps.advice_state_fallback,
                                     reason_override="unauthorized")
    gap = advisor.missing()
    if gap:
        host.logger.info("模型建议降级：{}", gap)
        return host._degraded_advice("no_key")

    request = pending.request
    command = deps.command_of(request)
    # 命令超过卡片展示上限时（A 批 A1 第 5 条）：**结论强制「无法判断」**。
    # 理由：用户只看得到前 80 字，此时任何"建议允许"都是在信息不全的
    # 情况下替他省掉最不该省的那一步。模型照样调用（它的 prompt 里带头
    # 尾全文），理由仍进「这是什么」——但结论行必须是第三态。
    # 字数走 commands.command_length（B5：与播报、审计同一个数）。
    total_chars = deps.command_length(command)
    over_limit = total_chars > deps.command_display_max
    if over_limit:
        host.logger.info(
            "请求 {} 的命令 {} 字超过展示上限 {}，建议结论按无法判断呈现",
            request.request_id, total_chars, deps.command_display_max,
        )
    loop = deps.asyncio.get_running_loop()
    try:
        advice = await loop.run_in_executor(
            host._advice_pool, lambda: advisor.suggest(
                tool_name=request.tool_name,
                command=command,
                cwd=request.working_directory or "",
                risk=(f"{pending.severity}；执行方式：dry-run，只预览，不删除"
                      if getattr(pending.analysis, "dry_run", False)
                      else pending.severity),
            ))
    except Exception as exc:  # noqa: BLE001  建议失败不能炸掉建卡
        host.logger.warning("模型建议调用异常（{}）：{}", type(exc).__name__, exc)
        return host._degraded_advice(deps.advice_state_fallback)

    if not advice.ok:
        host.logger.info("模型建议降级：state={} detail={}",
                         advice.state, advice.detail)
        degraded = host._degraded_advice(deps.display_state_for_outcome.get(
            advice.state, deps.advice_state_fallback))
        # 没有模型结论时，结论行落最保守的第三态——那正是"该有人决定"的
        # 时刻，插件不替用户判断（规格 §8）。
        degraded["conclusion"] = deps.conclusion_unsure
        return degraded

    # **高风险不显示「建议允许」**（A 批 A2 第 3 条，规格 §2 硬规则 3）：
    # critical / 不可恢复的请求上，模型硬说 allow 也压成"无法判断"，
    # 并把这次冲突写进审计。卡片上只看得到结果，看不到"模型本来想放行"，
    # 而事后复盘时这两件事的差别很大。
    conclusion, conflict = deps.safe_conclusion(
        advice.suggestion, risk=pending.severity,
        action_class=pending.action_class, rule=pending.rule)
    if over_limit or getattr(pending, "uncertain", False):
        # 看不全或解析不确定时不给"建议允许"。
        conclusion = deps.conclusion_unsure
    if conflict:
        host.logger.warning(
            "请求 {}：{}（模型说 {}，风险 {}，类别 {}）",
            request.request_id, conflict, advice.suggestion,
            pending.severity, pending.action_class,
        )

    basis = (f"工具 {request.tool_name or '未知'}；"
             f"工作目录 {request.working_directory or '未知'}；"
             f"本地规则风险档 {pending.severity}"
             f"（{pending.rule or '未命中'}）；模型 {advice.model}")
    # 结论行只准三种写法（规格 P2）：建议允许 / 建议拒绝 /
    # 无法判断，需要你决定。模型的 allow / deny / unsure token 在这里
    # 翻译成人话，绝不上卡片。理由与依据不进主卡（规格 P3：折叠进
    # 「这是什么」），但它们要留在记录上，解释卡用。
    return {"state": deps.display_state_for_outcome[deps.state_ok],
            "conclusion": conclusion,
            "reason": advice.reason, "basis": basis,
            "conflict": conflict}
