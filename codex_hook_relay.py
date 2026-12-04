"""同桌猫审批中继 · Codex 侧：Codex 的 ``PermissionRequest`` hook → 同一个插件端点。

## 为什么是另一个文件而不是给 ``hook_relay`` 加个参数

``hook_relay.py`` 是 Claude Code 那条路，**已经在真机上跑通几个月**，
它的每一处措辞（探活、形状校验、纯 ASCII 输出、交还原生流程）都对应一次
真实事故。给它加分支的代价是：改一处忘一处，而忘的那处正是拒绝理由出去的
唯一通道。所以这里只做**壳**：真正跑的那几段（探活 / 转发 / 形状校验 /
输出）全部 import ``hook_relay``，一份实现两家用。

两个文件在同一个目录，``python codex_hook_relay.py <port>`` 启动时
``sys.path[0]`` 就是这个目录，所以 import 一定找得到——和插件包无关
（hook 触发时的 ``sys.path`` 里没有 ``plugin``）。

## 两家的 hook 长得有多像

| | Claude Code | Codex |
| --- | --- | --- |
| 事件名 | ``PermissionRequest`` | ``PermissionRequest``（const） |
| stdin 字段 | ``tool_name`` / ``tool_input`` / ``cwd`` / ``session_id`` | 同名四个 + ``turn_id`` / ``permission_mode`` / ``transcript_path`` |
| stdout 形状 | ``{"hookSpecificOutput":{"hookEventName":…,"decision":{"behavior":…}}}`` | 同外壳；deny 需去掉 Claude 专属字段 |
| 退出码 2 + stderr | deny | deny |

所以要做的事有两件：**在请求体里写上来源**（``deskmate_agent = "codex"``），
让插件把卡片上的「Claude Code 请求执行」换成「Codex 请求执行」；
以及在**应答边界**去掉 Claude 专属的 ``updatedInput`` / ``updatedPermissions`` /
``interrupt``。Codex 的 PermissionRequest schema 看到前两个字段会判 hook 失败，
于是插件明明已经拒绝，桌面端仍回退到原生审批条（2026-12-05 有头真机复现）。
归因写错的代价是用户按"这是 Claude Code 的那一步"去判断要不要放行。

（字段对照来源：`06-随手笔记/Codex适配-联网侦查-2026-11-29/审批与hooks.md` §4，
上游 main ``codex-rs/hooks/src/events/permission_request.rs``。）

## Codex 侧怎么装（不在这份代码里做）

``~/.codex/hooks.json``（或 ``config.toml`` 的 ``[hooks]``）::

    {"hooks": {"PermissionRequest": [{"matcher": "shell",
      "hooks": [{"type": "command",
                 "commandWindows": "python C:\\\\...\\\\codex_hook_relay.py 48921"}]}]}}

``commandWindows`` 是上游专为 Windows 给的字段，不用绕 ``sh``。
``hooks`` 本机实测是 **stable 且默认开**（``codex features list``），
所以零配置即可生效；首次要授信（信任绑内容哈希，改一个字重新授信），
或 ``--dangerously-bypass-hook-trust`` 单次绕过。

⚠️ **托管层 ``requirements.toml`` 的 ``allow_managed_hooks_only`` 一开，
用户级 hook 全部不出声**——那时这条中继静默不跑，而 Codex 会自己弹窗。
所以装之前先确认那项没开。

## 与 ``hook_relay`` 共用同一条失败语义

插件不在 / 端口被占 / 转发失败 / 插件回 503 / 应答形状不对 → 打空对象
``{}`` 交还原生流程。**宁可多弹一次 Codex 自己的权限框，不静默放行。**
这段逻辑一行都没重写，全在 ``hook_relay`` 里。

用法::

    python codex_hook_relay.py <port>          # 正常模式，从 stdin 读 hook 载荷
    python codex_hook_relay.py --selfcheck     # 自检：解释器 + 依赖能跑
"""

from __future__ import annotations

import sys

# 同一目录下的中继本体。**不 import 插件包**（hook 触发时 sys.path 里没有它），
# 所以这里借的是脚本，不是模块化的插件代码。
import hook_relay

#: 写进请求体的来源标识。必须与 ``approval.AGENT_FIELD`` 一致——
#: 两边各写一份是因为中继不能 import 插件；一致性由测试盯着。
AGENT_FIELD = "deskmate_agent"

#: 本中继服务的来源 id。与 ``adapters.codex.AGENT_CODEX`` 取同一个值：
#: 不一样的话 ``ProgressTracker`` 的 (agent, session) 桶会把同一个会话
#: 劈成两半（2026-11-24 修过同一类事故，见 events.py 的别名表说明）。
AGENT_ID = "codex"


def _tag(body: bytes) -> bytes:
    """给请求体写上来源。**写不进去就原样转发**——归因是可选信息，
    为了一个展示字段把整个审批请求搞坏，是本末倒置（同 ``_with_upstream``）。
    """
    try:
        payload = hook_relay.json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    payload[AGENT_FIELD] = AGENT_ID
    try:
        return hook_relay.json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


def _codex_decision(payload: dict) -> dict:
    """裁成 Codex PermissionRequest 接受的 decision 形状。

    插件端点服务两家，Claude 的 deny 会带 updatedInput/updatedPermissions；
    Codex 明确拒绝这些字段，出现即判 hook 失败并交还原生审批 UI。
    这里只删字段，不改 behavior/message——决定权仍在用户点击的卡片。
    """
    output = payload.get("hookSpecificOutput")
    if not isinstance(output, dict):
        return payload
    decision = output.get("decision")
    if not isinstance(decision, dict):
        return payload
    for key in ("updatedInput", "updatedPermissions", "interrupt"):
        decision.pop(key, None)
    return payload


def main(argv: list[str]) -> int:
    if "--selfcheck" in argv:
        # 自检顺带确认本体 import 得到：装配时用它验证"这条 command 真的能跑"，
        # 省得装完才发现少一个文件，然后每次权限请求都报一次错。
        hook_relay._emit({"ok": True, "script": __file__,
                          "relay": getattr(hook_relay, "__file__", ""),
                          "agent": AGENT_ID})
        return 0

    # ``--marker <值>`` 是装配方写进来的识别凭据（Windows 的 cmd 不把 ``#``
    # 当注释，所以不能用注释）。它对脚本没有意义，连值一起丢掉。
    args: list[str] = []
    skip_next = False
    for item in argv:
        if skip_next:
            skip_next = False
            continue
        if item == "--marker":
            skip_next = True
            continue
        args.append(item)

    positional = [item for item in args if not item.startswith("--")]
    if not positional:
        # 没给端口：什么都不做，交还原生流程。**不猜端口**。
        hook_relay._emit({})
        return 0

    port = positional[0]
    body = hook_relay._read_stdin()
    if not body.strip():
        hook_relay._emit({})
        return 0
    token = hook_relay._relay_token()
    if not hook_relay._alive(port, token):
        hook_relay._emit({})
        return 0
    hook_relay._forward(port, _tag(body), token,
                       decision_transform=_codex_decision)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
