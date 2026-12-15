"""同桌猫审批与状态中继：Claude Code 的 PermissionRequest / SessionEnd / Stop command hook。

**为什么是 command hook 而不是 http hook**（2026-11-21 真机实测后改）：

http hook 配 ``onFailure:"block"`` 时，插件没启动 = 连接被拒 = 宿主按 block
处理 = **用户所有权限请求全部卡死**。5a 实测确认了这一点：没人替用户装 hook，
而一旦按老方案装上，插件没开时的代价是彻底不能干活。

command hook 的失败语义正好是我们要的：命令退出码 0 且不给 decision →
**非阻断**，Claude Code 回退到它自己的原生权限弹窗（官方文档：command/http
默认 timeout 600s；非 2xx / 连接失败 / 超时默认非阻断，除非显式
``onFailure:"block"``）。所以这里刻意**不配** onFailure。

两种结局，都 exit 0：

* 插件活着（``/health`` 探通**并核对身份**，1s 超时）→ 把请求原样转发给
  ``/hook/permission``，**校验应答形状**后打出来。
* 插件死了 / 端口上住的是别的程序 / 转发失败 / 插件回 503 / 应答不合法
  → 打印空对象 ``{}``，交还 Claude Code 原生流程。

**校验是 2026-11-22 A 批补的第二道门**：第一道门只管"插件在不在"，
管不了"端口上是不是插件"。插件没启动时若别的进程占了 48921，中继会把
完整命令发给它，还会把它返回的任意内容转交 Claude Code。所以转发前核对
``/health`` 的服务标识与 token，转发后用 ``_valid_decision`` 验形状——
任何一条不过都按"没有决定"处理，**宁可多弹一次原生权限框**。

⚠️ **这两道门拦不住一个认真的伪装者，2026-11-29 才把这点写明。**
原来的措辞让人以为第二道门堵住了"把一个长得像 allow 的对象转交 Claude
Code"——它没有。``_valid_decision`` **只看形状**（三个字段对不对），
不看内容；而 ``_alive`` 的 token 只认**前缀** ``deskmate-approval-``，
那个字符串就写在本文件里，读得到源码的人都对得上。于是凑齐
``hookSpecificOutput`` + ``hookEventName`` + ``decision.behavior``
三字段的应答会被原样透传，``_forward`` 也不带任何自己的凭据，
``approval.py`` 的 ``do_POST`` 同样不校验——``_alive`` 与转发还是
**两次独立连接**，中途换绑端口无人发现。

**共享秘密已经落地**：``hooksetup`` 为每次安装生成随机 token，写进插件
数据目录的 ``.agent_deskmate-relay-token``；中继通过 ``X-Deskmate-Token``
在探活与转发时带上它。旧静态前缀 ``deskmate-approval-`` 只保留为兼容常量，
生产链路不再使用。没有令牌就拒绝转发并交还原生权限流程。

**所以这两道门的真实价值是"挡住意外与粗劣伪装"，不是"挡住攻击者"**：
拦得住回错形状的、拦得住服务标识不对的、拦得住插件自己回 503 的。
代价仍然是交还原生弹窗——用户多点一次，不会静默放行。

**上游进程链**（规格 §11）：转发前顺手从本进程的父进程往上爬
``UPSTREAM_DEPTH`` 层，把 ``[{name, path}]`` 塞进请求体的 ``upstream`` 字段。
理由：真实链路常常是 DSH 的 agent → 起 pwsh → 起 ``claude -p`` → 它调 Bash，
而卡片原来只写「claude-code 请求执行」，用户看不到"是谁拉起的 claude"。
中继自己就在这条链上，所以由它爬比插件爬准。**只上报事实，不给结论**——
爬不到就什么都不加，由插件显示「上游未知」，绝不猜一个发起者。
纯 shell 层由插件在展示时滤掉，这里一律照实上报（滤的事不在这里做：
中继只负责"看到什么报什么"）。

用法::

    python hook_relay.py <port>          # 正常模式，从 stdin 读 hook 载荷
    python hook_relay.py --selfcheck     # 自检：只验证解释器和本文件能跑

自检模式刻意不碰网络：装配时用它验证"这条 command 真的能跑起来"，
省得装完才发现 python 不在 PATH 上，然后每次权限请求都报一次错。
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

# 探活路径。必须与 approval.py 里的 HEALTH_PATH 一致——两边各写一份是因为
# 中继是独立脚本，不能 import 插件包（hook 触发时的 sys.path 里没有它）。
# 一致性由 test_hooksetup 里的一条测试盯着。
HEALTH_PATH = "/health"

# 探活超时。1s：插件在本机，活的话几十毫秒就应；慢了说明它卡住了，
# 那时交还原生流程比让用户干等好。
HEALTH_TIMEOUT = 1.0
# 转发超时。必须 ≥ 插件的到期时间（默认 570s），否则我们还没到期中继先断。
# 官方 command hook 默认 timeout 就是 600s，这里对齐。
FORWARD_TIMEOUT = 600.0

# ── 上游进程链（规格 §11：只展示，不参与任何决策）────────────────────────
# 往上爬几层。B5 从 3 提到 5：真实链路常常是
#   DSH agent → pwsh → node → claude -p → 又一层 shell → python(中继)
# 3 层就断在 `bash.exe ← bash.exe ← claude.exe`，看不到真正的发起者
# （真机实测）。多爬两层不花钱——纯 shell 层由插件在**展示时**滤掉，
# 爬过去才能找到更上面那个有意义的名字。
UPSTREAM_DEPTH = 5
# 快照里最多读多少个进程。工具枚举是全量的，理论上成千条；
# 我们只按 ppid 查几次，但给个上限防异常环境。
MAX_PROCESSES = 4096
# 进程链写进请求体的键名。**刻意带前缀**：这是中继与插件之间的私有协议，
# 而请求体本身是 Claude Code 的——将来它要是加了一个叫 ``upstream`` 的字段，
# 不带前缀的我们就会把它的内容当成自己爬的进程链显示给用户，那是错归因。
UPSTREAM_FIELD = "deskmate_upstream"

# Toolhelp32 的常量与结构。**零依赖**：只用 ctypes 调 kernel32，
# 不引 psutil / wmi 之类的东西（hook 在任何机器上都得能跑）。
_TH32CS_SNAPPROCESS = 0x00000002
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_MAX_PATH = 260
# (HANDLE)-1。快照失败时返回的就是它；``c_void_p`` 会把 -1 报成这个值。
_INVALID_HANDLE = (1 << 64) - 1


class _ProcessEntry32(ctypes.Structure):
    """PROCESSENTRY32W。字段顺序与宽度必须和 Win32 一致，错一位就全错。"""

    _fields_ = [
        ("dwSize", ctypes.c_ulong),
        ("cntUsage", ctypes.c_ulong),
        ("th32ProcessID", ctypes.c_ulong),
        ("th32DefaultHeapID", ctypes.c_void_p),
        ("th32ModuleID", ctypes.c_ulong),
        ("cntThreads", ctypes.c_ulong),
        ("th32ParentProcessID", ctypes.c_ulong),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_ulong),
        ("szExeFile", ctypes.c_wchar * _MAX_PATH),
    ]


def _kernel32() -> Any:
    """拿 kernel32，并把两个返回句柄的函数的返回类型说清楚。

    **不设 restype 的话默认按 ``c_int`` 截断成 32 位**，而句柄是 64 位的：
    截断之后 INVALID_HANDLE_VALUE 有可能变成 0，也可能把一个合法句柄
    误判成无效。这种事只会偶发，查起来能查一天，所以一开始就写对。
    """
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.OpenProcess.restype = ctypes.c_void_p
    return kernel32


def _process_table() -> dict[int, tuple[int, str]]:
    """``{pid: (ppid, exe 名)}``。任何失败都返回空表——上游是可选信息。"""
    kernel32 = _kernel32()
    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if not snapshot or int(snapshot) == _INVALID_HANDLE:
        return {}
    table: dict[int, tuple[int, str]] = {}
    try:
        entry = _ProcessEntry32()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok and len(table) < MAX_PROCESSES:
            table[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID), entry.szExeFile)
            entry = _ProcessEntry32()
            entry.dwSize = ctypes.sizeof(_ProcessEntry32)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return table


def _image_path(pid: int) -> str:
    """进程可执行文件的完整路径。拿不到就返回空串。"""
    kernel32 = _kernel32()
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(_MAX_PATH + 1)
        size = ctypes.c_ulong(_MAX_PATH + 1)
        # 2 == QueryFullProcessImageNameW（问路径，不问设备路径）
        if not kernel32.QueryFullProcessImageNameW(handle, 2, buffer,
                                                  ctypes.byref(size)):
            # 某些受保护的进程只给得出查询 0 的短形式，退一步再试。
            size = ctypes.c_ulong(_MAX_PATH + 1)
            kernel32.QueryFullProcessImageNameW(handle, 0, buffer,
                                                ctypes.byref(size))
        return buffer.value or ""
    finally:
        kernel32.CloseHandle(handle)


def _upstream() -> list[dict[str, str]]:
    """从父进程往上爬，返回 ``[{name, path}]``（从近到远）。

    任何一步失败都**就地停**，把已经拿到的返回——半条链比没有好，
    而编一段完整的比半条危险得多。非 Windows 直接返回空表。
    """
    if not hasattr(ctypes, "windll"):
        return []
    try:
        table = _process_table()
    except Exception:  # noqa: BLE001  归因是可选信息，任何异常都不该冒出去
        return []
    if not table:
        return []

    kernel32 = _kernel32()
    pid = int(kernel32.GetCurrentProcessId())
    seen = {pid}
    chain: list[dict[str, str]] = []
    for _ in range(UPSTREAM_DEPTH):
        row = table.get(pid)
        if row is None:
            break
        ppid = row[0]
        if ppid in seen or ppid <= 0:
            break
        seen.add(ppid)
        # **名字要查 ppid 那一行**：``table[pid]`` 里存的是 pid 自己的名字，
        # 拿它当父进程的名字会把"python.exe 的父亲是 python.exe"报上去
        # （第一版就这么错的，真机一看就露馅）。
        parent = table.get(ppid)
        chain.append({"name": (parent[1] if parent else "") or "",
                      "path": _image_path(ppid)})
        pid = ppid
    return chain

# ── 应答校验（A 批 A3） ────────────────────────────────────────────────────
# 为什么必须校验：**端口上住的不一定是我们的插件**。插件没启动时若别的进程
# 占了 48921，中继会把完整命令发给它，还会把它返回的任意内容（包括一个
# 长得像 allow 的对象）原样转交 Claude Code——那是把审批权交给一个来路不明
# 的对端。所以转发之前先探活核对身份，转发之后先校验应答形状。
#
# 校验失败一律按"没有决定"处理：输出空对象，交还原生权限流程。
# 宁可多弹一次原生权限框，不能把一个非法应答当成批准。

# 探活应答里的服务标识。必须与 approval.py 的 HEALTH_SERVICE 一致。
HEALTH_SERVICE = "agent_deskmate"
#: 本机安装令牌文件名；与 hooksetup.RELAY_TOKEN_FILENAME 一致。
HEALTH_TOKEN_FILE = ".agent_deskmate-relay-token"
HEALTH_TOKEN_HEADER = "X-Deskmate-Token"
#: 旧静态 token 只保留为兼容常量，生产链路不再使用。
HEALTH_TOKEN_PREFIX = "deskmate-approval-"
# 官方 hook 事件名。应答里它必须对得上，否则说明对面不知道自己在回什么。
HOOK_EVENT_NAME = "PermissionRequest"
# decision.behavior 只准这两个值。
DECISION_BEHAVIOURS = ("allow", "deny")
# 读应答的上限（1 MiB）。一个合法的 decision 只有几百字节；大到这个程度
# 只能说明对面在塞别的东西，那就别读下去。
MAX_RESPONSE_BYTES = 1024 * 1024
# 探活应答的读取上限。它只有一个身份对象，几十字节就够了。
MAX_HEALTH_BYTES = 64 * 1024


def _emit(payload: dict) -> None:
    """往 stdout 写一行 JSON。写不出去就只能当没有决定。

    **输出必须保持纯 ASCII**（``ensure_ascii=True``，中文变 ``\\uXXXX``）。
    2026-11-24 真机 P0'：这里原来写 ``ensure_ascii=False``，而这个 stdout
    的编码是跟着 locale 走的（中文 Windows = cp936/GBK），中文被写成 GBK
    字节；Claude Code 按 UTF-8 读，拒绝理由就变成
    ``ͬ��è���û���`` 这种乱码。后果不是"难看"：模型看不懂
    "不要换写法重试、停下来等用户"，转而自己排查宿主和插件内部
    （真机实录见 0.6.0 验收反馈 §2.4）。

    **本地测试为什么一次都没抓到**：开发机 shell 里有
    ``PYTHONIOENCODING=utf-8``，子进程的 stdout 就是 UTF-8，两种写法
    输出逐字节相同。剥掉那个变量才复现——所以回归测试也必须剥掉它，
    否则是一条永远绿的假测试（见 tests/test_hooksetup.py 的编码用例）。

    纯 ASCII 是对编码不敏感的最强形状：UTF-8 / GBK / latin-1 解同一串
    字节得到同一个字符串，不依赖写方 locale、也不依赖读方假设。
    """
    sys.stdout.write(json.dumps(payload, ensure_ascii=True))
    sys.stdout.flush()


def _read_stdin() -> bytes:
    try:
        return sys.stdin.buffer.read()
    except (OSError, ValueError, AttributeError) as exc:
        # **不能静默**：读失败和"本来就没载荷"在 main() 里长得一模一样，
        # 都是输出空对象、交还原生弹窗。不留痕迹的话，事后只剩
        # "怎么又弹原生框了"这一个症状，分不出是 hook 没给载荷还是 stdin 坏了。
        _warn(f"读 stdin 失败（{type(exc).__name__}）：{exc}")
        return b""


def _warn(message: str) -> None:
    """往 stderr 写一行诊断。**不往 stdout 写**——stdout 是给宿主的应答。"""
    sys.stderr.write(f"deskmate-relay: {message}\n")
    sys.stderr.flush()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """重定向一律不当成功（``redirect_request`` 返回 None → urllib 抛 HTTPError）。

    **为什么必须禁**：中继的整个威胁模型就是"端口上住的可能不是我们的插件"
    （``_alive`` 的 docstring 自己写的）。而 ``urlopen`` 用默认 opener，
    **会跟随 301/302/303/307/308**——于是占着 48921 的那个进程只要回一个
    ``302 Location: http://别处/``，"应答"就来自任意主机，甚至 ``file://``。
    那时这条 command hook 不再是"本地回环对话"，而是把完整命令与审批权
    交给一个能回 HTTP 的东西。宁可多弹一次原生权限框。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


#: 探活与转发共用：不跟重定向，且 127.0.0.1 不过任何代理。
#: 代理那条是顺带——``ProxyHandler`` 默认读环境变量，本机回环不该走出去。
_OPENER = urllib.request.build_opener(
    _NoRedirect,
    urllib.request.ProxyHandler({}),
)


def _relay_token() -> str:
    """读与本机插件共享的随机令牌；测试可用环境变量注入。"""
    override = os.environ.get("DESKMATE_RELAY_TOKEN", "")
    if override:
        return override
    try:
        return (Path(__file__).with_name(HEALTH_TOKEN_FILE)
                .read_text(encoding="ascii").strip())
    except (OSError, UnicodeDecodeError):
        return ""


def _alive(port: str, token: str) -> bool:
    """探活，并用共享令牌证明对面是本机安装的这一份插件。"""
    if not token:
        _warn("缺少本机中继令牌，拒绝转发")
        return False
    try:
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}{HEALTH_PATH}",
            headers={HEALTH_TOKEN_HEADER: token},
        )
        with _OPENER.open(request, timeout=HEALTH_TIMEOUT) as response:
            if response.status != 200:
                return False
            raw = response.read(MAX_HEALTH_BYTES)
        payload = json.loads(raw.decode("utf-8"))
    except Exception:  # noqa: BLE001  探活失败的原因不影响下一步：交还原生流程
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("service") != HEALTH_SERVICE:
        _warn(f"端口 {port} 上的服务不是同桌猫（{payload.get('service')!r}），不转发")
        return False
    return True


def _valid_decision(body: bytes) -> dict | None:
    """校验插件的应答是不是一个合法的 decision。不合法返回 None。

    三条硬条件（A 批 A3）：是 JSON 对象、``hookEventName`` 对得上、
    ``decision.behavior`` 是 allow / deny 之一。少一条就整个丢掉。

    **不看内容、只看形状**：我们不该因为"这个 allow 长得不像"就二次判断
    该不该放行——那是替用户做决定。形状不对只说明对面不是能回话的那一方，
    那时正确的做法是当它没回答。
    """
    if len(body) > MAX_RESPONSE_BYTES:
        _warn(f"应答 {len(body)} 字节超过上限 {MAX_RESPONSE_BYTES}，丢弃")
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:
        _warn("应答不是合法 JSON，丢弃")
        return None
    if not isinstance(payload, dict):
        _warn("应答不是 JSON 对象，丢弃")
        return None
    output = payload.get("hookSpecificOutput")
    if not isinstance(output, dict):
        _warn("应答里没有 hookSpecificOutput，丢弃")
        return None
    if output.get("hookEventName") != HOOK_EVENT_NAME:
        _warn(f"应答的 hookEventName 是 {output.get('hookEventName')!r}，丢弃")
        return None
    decision = output.get("decision")
    if not isinstance(decision, dict):
        _warn("应答里没有 decision，丢弃")
        return None
    behavior = decision.get("behavior")
    if behavior not in DECISION_BEHAVIOURS:
        _warn(f"应答的 behavior 是 {behavior!r}，丢弃")
        return None
    return payload


def _with_upstream(body: bytes) -> bytes:
    """把上游进程链塞进请求体。**塞不进去就原样转发**——归因是可选信息。

    体不是 JSON、或者带上 ``upstream`` 之后序列化失败，都按原样发：
    为了一个展示字段把整个审批请求搞坏，是本末倒置。
    """
    chain = _upstream()
    if not chain:
        return body
    try:
        payload = json.loads(body.decode("utf-8"))
    except ValueError:
        return body
    if not isinstance(payload, dict):
        return body
    payload[UPSTREAM_FIELD] = chain
    try:
        return json.dumps(payload, ensure_ascii=False).encode("utf-8")
    except (TypeError, ValueError):
        return body


def _forward(port: str, body: bytes, token: str, *,
            decision_transform: Callable[[dict], dict] | None = None) -> None:
    """转发给插件，并把它的应答交给 Claude Code——**先验形状，再转交**。

    HTTP 200 + 合法 decision → 原样透传；调用方可用 ``decision_transform``
    做协议边界裁剪（Codex 不接受 Claude 专属的 updatedInput/updatedPermissions）。
    其它一切（503 = 插件没有决定 / 连接断 / 超时 / 应答不合法）→ 空对象，
    交还原生流程。原样透传的只能是通过 ``_valid_decision`` 的那一份。
    """
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/hook/permission",
        data=_with_upstream(body),
        headers={"Content-Type": "application/json",
                 HEALTH_TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=FORWARD_TIMEOUT) as response:
            if response.status != 200:
                _emit({})
                return
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError:
        # 503 = 到期无人决定。这不是错误，是插件明确的"我没有决定"，
        # 交还原生流程正是规格要的行为。
        _emit({})
        return
    except Exception as exc:  # noqa: BLE001  转发失败不能把 hook 变成阻断性错误
        _warn(f"转发失败（{type(exc).__name__}）：{exc}")
        _emit({})
        return

    decision = _valid_decision(raw)
    if decision is None:
        # 已经打过 warning 了。**不把原始应答交出去**——那正是要防的那件事。
        _emit({})
        return
    # 走 ``_emit`` 而不是自己写 stdout：那段"必须纯 ASCII"的理由
    # （0.6.0 真机 P0'，locale=GBK 把拒绝理由写成乱码，模型转而自己
    # 排查宿主内部）写在 ``_emit`` 的 docstring 里。写成两处实现的话，
    # 改一处漏一处，而漏的那处正是拒绝理由出去的唯一通道。
    if decision_transform is not None:
        decision = decision_transform(decision)
    _emit(decision)


def _forward_session_end(port: str, body: bytes, token: str) -> None:
    """SessionEnd 不需要决定；任何结果都输出空对象并退出 0。"""
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/hook/session-end",
        data=body,
        headers={"Content-Type": "application/json",
                 HEALTH_TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=2.0) as response:
            response.read(MAX_HEALTH_BYTES)
    except Exception:  # noqa: BLE001  会话关闭通知绝不能阻断 Claude 退出
        pass
    _emit({})


def _stop_observation_body(body: bytes) -> bytes | None:
    """把 Stop payload 裁成状态判断所需的最小白名单。

    原输入还带最终回复、任务描述、shell 命令与 cron prompt；这些对判断
    “有没有后台工作”无用，不能因为走本地 loopback 就整份转发。
    """
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    minimal = {
        key: payload[key]
        for key in ("session_id", "hook_event_name")
        if key in payload
    }
    if "cwd" in payload:
        minimal["cwd"] = payload["cwd"]
    for key in ("background_tasks", "session_crons"):
        if key not in payload:
            continue
        value = payload[key]
        minimal[key] = [{} for _ in value] if isinstance(value, list) else None
    return json.dumps(minimal, ensure_ascii=True).encode("utf-8")


def _forward_stop(port: str, body: bytes, token: str) -> None:
    """Stop 只上报后台任务快照；任何结果都输出空对象，绝不阻止 Claude 停下。"""
    observed = _stop_observation_body(body)
    if observed is None:
        _emit({})
        return
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/hook/stop",
        data=observed,
        headers={"Content-Type": "application/json",
                 HEALTH_TOKEN_HEADER: token},
        method="POST",
    )
    try:
        with _OPENER.open(request, timeout=2.0) as response:
            response.read(MAX_HEALTH_BYTES)
    except Exception:  # noqa: BLE001  观测 hook 不能改变 Claude 的控制流
        pass
    _emit({})


def main(argv: list[str]) -> int:
    if "--selfcheck" in argv:
        _emit({"ok": True, "script": __file__})
        return 0

    # ``--marker <值>`` 是装配方写进来的识别凭据（Windows 的 cmd 不把 ``#``
    # 当注释，所以不能用注释）。Stop 在 JSON 损坏时仍靠 marker 路由，避免把
    # 状态观测误送成审批请求；其余事件不依赖 marker。
    args: list[str] = []
    marker = ""
    index = 0
    while index < len(argv):
        item = argv[index]
        if item == "--marker":
            if index + 1 < len(argv):
                marker = argv[index + 1]
            index += 2
            continue
        args.append(item)
        index += 1

    positional = [item for item in args if not item.startswith("--")]
    if not positional:
        # 没给端口：什么都不做，交还原生流程。不猜端口。
        _emit({})
        return 0

    port = positional[0]
    body = _read_stdin()
    if not body.strip():
        _emit({})
        return 0
    token = _relay_token()
    if not _alive(port, token):
        _emit({})
        return 0
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        payload = {}
    if isinstance(payload, dict) and payload.get("hook_event_name") == "SessionEnd":
        _forward_session_end(port, body, token)
    elif (marker == "neko-deskmate-stop-relay"
          or (isinstance(payload, dict)
              and payload.get("hook_event_name") == "Stop")):
        _forward_stop(port, body, token)
    else:
        _forward(port, body, token)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
