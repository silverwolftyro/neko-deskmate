"""Model connectivity test runtime.

The plugin entry point keeps UI/plugin decorators and resolves advisor construction
and result helpers per call.  This function only reuses or builds an advisor and
calls ping; it never sends commands, context, or approval data and never changes
configuration or authorization state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class ModelTestDeps:
    """Entry-point globals resolved once per model connectivity test."""

    advisor_from_config: Callable[[dict[str, Any]], Any]
    asyncio: Any
    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]


async def test_model(host: Any, deps: ModelTestDeps):
    """「测试连接」。只验证连通性，不碰任何审批状态。

    刻意不发命令、不发上下文——连通性测试不需要那些，少发一点是一点。
    """
    advisor = host._advisor
    if advisor is None:
        advisor = deps.advisor_from_config(await host._plugin_config())
    result = await deps.asyncio.get_running_loop().run_in_executor(
        host._advice_pool, advisor.ping)
    # api_key 一律不进返回值：日志、返回值、卡片都不该出现它。
    host.logger.info(
        "模型连接测试：ok={} state={} model={} 耗时={}ms",
        result.get("ok"), result.get("state"), result.get("model") or "-",
        result.get("elapsed_ms"),
    )
    if not result.get("ok"):
        # 只回原因，不把内部档位名（state）拼进去——那是调试用的，
        # 已经单独进日志。用户要看的是一句能照着做的话。
        return deps.err(deps.sdk_error(str(result.get("reason") or "调用失败")))
    return deps.ok({
        "connected": True,
        "model": result.get("model"),
        "elapsed_ms": result.get("elapsed_ms"),
        "reply": result.get("reply"),
        "message": "连通正常。模型只给建议，永不代你决定。",
    })
