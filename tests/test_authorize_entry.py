"""``approval_authorize`` 的两处与设计不符（2026-11-29 修）。

授权是整个插件里**唯一**能打开 L1/L2 的路径，所以这一层的默认值必须站窄：

1. **空 ``scopes`` 原来等于"授全部三档"**（``wanted = AUTH_SCOPES``），
   而同一个函数几行之上就写着"不许默认放成全部，那是静默扩权"——
   那条只挡住了"传了但不合法"，没挡住"什么都没传"。
2. ``confirm=True`` 时不校验调用来自哪里，而 docstring 声称
   "只能由用户在卡片上点按钮触发"。

第 1 条硬修（空 scopes → 报错）；第 2 条改成打警告——
这台宿主上卡片调用是否百分之百带 ``card_id`` 没能证死，
堵错了的代价是授权功能整个不能用，比现状糟。
"""

from __future__ import annotations

import asyncio

from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.sdk.plugin import Err, Ok


class _Logger:
    def __init__(self) -> None:
        self.lines: list[str] = []

    def _keep(self, fmt: str, args: tuple) -> None:
        try:
            self.lines.append(str(fmt).format(*args))
        except Exception:  # noqa: BLE001  测试桩不该因为格式串抛
            self.lines.append(str(fmt))

    def info(self, fmt: str, *args) -> None:
        self._keep(fmt, args)

    def warning(self, fmt: str, *args) -> None:
        self._keep(fmt, args)

    def error(self, fmt: str, *args) -> None:
        self._keep(fmt, args)


class _Approval:
    """只提供授权路要用的那几个方法。"""

    def __init__(self) -> None:
        self.granted: tuple[str, ...] | None = None

    def grant_authorization(self, scopes: tuple[str, ...]):
        self.granted = scopes

        class _Record:
            pass

        record = _Record()
        record.scopes = scopes
        record.version = 1
        return record

    def authorization_snapshot(self) -> dict:
        return {"text": "授权文案", "headline": "标题"}


def _plugin(approval: _Approval, logger: _Logger) -> AgentDeskmatePlugin:
    """**不过构造器**：只装配这个方法碰得到的属性。

    走真构造器要 ctx / config / SDK 句柄一大套，而这个入口在走到
    授权逻辑之前只碰 ``_approval``、``logger``、``ctx``。
    """
    host = AgentDeskmatePlugin.__new__(AgentDeskmatePlugin)
    host._approval = approval
    host.logger = logger
    host.ctx = None          # 空 scopes 那条在碰 ctx 之前就返回了
    return host


def test_an_empty_scopes_string_is_not_a_grant_all() -> None:
    """什么都不授 ≠ 全都授。

    这是**静默扩权**：调用方忘了传 scopes，用户以为自己只授了一样，
    实际上 ai_judgement + auto_decide + auto_review 三档一起出去了。
    """
    approval, log = _Approval(), _Logger()
    # ``confirm=True`` 直抵签字，不经过弹卡——这样万一回归，
    # 失败形态是 ``granted is None`` 那条断言，而不是弹卡路上的 AttributeError。
    result = asyncio.run(_plugin(approval, log).approval_authorize(
        scopes="", confirm=True))
    assert isinstance(result, Err), result
    assert approval.granted is None, "空 scopes 竟然授出了东西"


def test_an_all_invalid_scopes_string_is_still_not_a_grant_all() -> None:
    """传了但不合法：这条原来的代码就拦着，别让它退化。"""
    approval, log = _Approval(), _Logger()
    result = asyncio.run(
        _plugin(approval, log).approval_authorize(scopes="nonsense"))
    assert isinstance(result, Err), result
    assert approval.granted is None

def test_explicit_scopes_still_grant() -> None:
    """卡片路不受影响：它的按钮总是带显式 scopes。"""
    approval, log = _Approval(), _Logger()
    result = asyncio.run(_plugin(approval, log).approval_authorize(
        scopes="auto_decide", confirm=True))
    assert isinstance(result, Ok), result
    assert approval.granted == ("auto_decide",)


def test_a_signature_without_a_card_leaves_a_trace() -> None:
    """``confirm=True`` 而不是从卡片上来的 → 日志里必须留痕。

    没硬拒：这台宿主上卡片调用是否百分之百带 ``card_id`` 没能证死，
    堵错了授权就整个不能用。但**静默的签字查不出来**，所以至少要喊一声。
    """
    approval, log = _Approval(), _Logger()
    result = asyncio.run(_plugin(approval, log).approval_authorize(
        scopes="auto_decide", confirm=True))
    assert isinstance(result, Ok), result
    warned = [line for line in log.lines if "不是从卡片上来的" in line]
    assert warned, f"非卡片签字没有留下任何痕迹：{log.lines}"
