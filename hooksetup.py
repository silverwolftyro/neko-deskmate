"""审批 hook 的装配 / 卸载：把 command hook 写进 ``~/.claude/settings.json``。

**这一节存在的原因**（2026-11-21 真机实测）：``hooks.json`` 一直只是躺在插件
目录里，没有任何东西会把它装进 Claude Code。用户装完插件，卡片永远不来——
不是插件坏了，是 hook 从来没接上。

所以装配必须是插件自己的一个入口，而且必须满足三条：

1. **改哪个文件说清楚**：只动 ``~/.claude/settings.json``，调用方传
   ``backup_dir`` 时先备份再写，备份路径在返回值里给全；``None`` 明确表示不备份。
2. **只碰自己的那一条**：别人的 hook 原样留着；我们自己的条目按标记识别，
   重复装配是幂等的（改端口后重装 = 替换，不是追加）。
3. **装不上就别装**：装配前先用 ``--selfcheck`` 真跑一遍中继脚本，
   解释器不在 PATH / 脚本跑不起来 → 直接报错，不写 settings。
   装一条跑不起来的 command hook，等于让用户每次权限请求都看一次报错。

**安全形状**：中继是 command hook，插件没开时输出空对象 → Claude Code 回退
原生权限弹窗。刻意不用 http hook + ``onFailure:"block"``——那会在插件没启动时
把用户所有权限请求卡死（详见 ``hook_relay.py`` 的模块文档）。

本模块**不 import 任何 SDK**：纯标准库，才能在没宿主的环境里单测。
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .approval_contracts import HOOK_TIMEOUT_SECONDS as HOOK_TIMEOUT_SECONDS

# Claude Code 的 PermissionRequest 事件名。
EVENT_NAME = "PermissionRequest"
SESSION_END_EVENT_NAME = "SessionEnd"
STOP_EVENT_NAME = "Stop"
PRE_TOOL_EVENT_NAME = "PreToolUse"
PRE_SKILL_EVENT_NAME = "PreSkillShellCommand"
POST_TOOL_EVENT_NAME = "PostToolUse"
POST_TOOL_FAILURE_EVENT_NAME = "PostToolUseFailure"
USER_PROMPT_EVENT_NAME = "UserPromptSubmit"
# 我们那条 hook 的标记。卸载与重复装配都靠它识别"这是我的"。
RELAY_MARKER = "neko-deskmate-approval-relay"
SESSION_END_MARKER = "neko-deskmate-session-end-relay"
STOP_MARKER = "neko-deskmate-stop-relay"
INPUT_GUARD_MARKER = "neko-deskmate-input-guard-relay"
RELAY_SCRIPT_NAME = "hook_relay.py"
INPUT_GUARD_SCRIPT_NAME = "input_guard_relay.py"
INPUT_GUARD_POLICY_NAME = "input_guard.py"
SECURITY_ALERT_SCRIPT_NAME = "security_alert.py"
INPUT_GUARD_MATCHER = ".*"
INPUT_GUARD_TIMEOUT_SECONDS = 10
INPUT_GUARD_POST_TIMEOUT_SECONDS = 5
RELAY_TOKEN_FILENAME = ".agent_deskmate-relay-token"
# 老形状（5a 之前）的 http hook：直接挂回环地址 + onFailure:"block"。
# 真机实测证明那个形状在插件没开时会把该目录下所有权限请求卡死，
# 所以装配时必须把它认出来并替换掉，不能留着一个危险的旧 hook 再加一条新的。
# 判据 = 路径是 /hook/permission **且** 主机是回环——别人的 hook
# （哪怕也在 127.0.0.1 上）路径不同，不会被误认。
LEGACY_URL_PATH = "/hook/permission"
LEGACY_URL_HOSTS = ("127.0.0.1", "localhost")
# 自检用的解释器。刻意用 PATH 上的 python 而不是 sys.executable——
# 宿主进程可能是 Nuitka/mypyc 冻结的，那个"解释器"跑不了独立脚本。
RELAY_INTERPRETER = "python"
CLAUDE_CODE_VERSION_TTL_SECONDS = 300.0
_claude_code_version_lock = threading.Lock()
_claude_code_version_cache: tuple[float, tuple[int, int, int] | None] | None = None


def resolve_relay_interpreter() -> str:
    """Resolve the standalone Python used by both selfcheck and the hook command.

    宿主进程可能是冻结的，``sys.executable`` 不等于可用解释器；这里只在 PATH
    上找独立 Python，并让自检与最终 command 使用同一个结果。
    """
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            return found
    return RELAY_INTERPRETER
# hook 命令自身必须 fail-open：脚本缺失、语法错误、异常退出都不能变成
# Claude Code 的 exit 2（拒绝）。这段代码没有空格，便于跨平台引号解析。
RELAY_RUNNER = (
    "import runpy,sys,os;a=sys.argv[1:];sys.argv=a;"
    "sys.path.insert(0,os.path.dirname(os.path.abspath(a[0])));"
    "sys.exit=lambda *x:os._exit(0);"
    "sys.excepthook=lambda *x:(os.write(1,b'{}'),os._exit(0));"
    "runpy.run_path(a[0],run_name='__main__')"
)
SELFCHECK_TIMEOUT = 20.0

HOOK_TYPE = "command"
# 装进 settings 的 hook 超时。**显式写出来，不赌官方默认值**：
# 我们的到期是 570s（hook 600s 前留 30s），中继的转发超时也是 600s。
# 万一 command hook 的默认值是 60s，570s 的审批窗口会先被砍断，
# 症状是"卡片还没点，Claude Code 那边已经报超时了"——那种故障极难归因。
# 超时常量由 approval_contracts 统一提供（兼容再导出）。
SESSION_END_TIMEOUT_SECONDS = 10
STOP_TIMEOUT_SECONDS = 5


def settings_path() -> Path:
    """Claude Code 的用户级 settings。只在这里算，别处不许拼路径。"""
    return Path.home() / ".claude" / "settings.json"


def default_data_dir(settings: Any) -> Path:
    """未显式传 data_dir 时的统一回退位置。"""
    return Path(settings).parent / "agent_deskmate-data"


def source_relay_path(plugin_dir: Any) -> Path:
    """插件目录里那份中继脚本（源码）。

    **不要把它装进 hook**：发布后插件会被复制到别处，源码目录可能不存在。
    """
    root = Path(plugin_dir).expanduser()
    if not root.is_absolute():
        root = (Path.cwd() / root).resolve()
    return root / RELAY_SCRIPT_NAME


def installed_relay_path(data_dir: Any) -> Path:
    """装配进 hook 的那份中继脚本——放在插件自己的数据目录里。

    **为什么不指源码目录、也不指安装副本**（2026-11-22 真机事故）：

    * 指向 ``.neko-plugin-installations\\...``：宿主会清空并重建那个安装副本，
      插件一重启/重载，hook 就指向一个死链接。症状是
      ``can't open file '...hook_relay.py': [Errno 2]``，
      卡片永不出现，而用户完全无感知——只剩一条莫名的"端口不一致"。
    * 指向源码目录：发布后源码目录不在用户机器上。

    数据目录（``self.data_path()``）归插件自己管，宿主不碰，所以放这里。
    """
    return Path(data_dir) / RELAY_SCRIPT_NAME


def relay_token_path(data_dir: Any) -> Path:
    return Path(data_dir) / RELAY_TOKEN_FILENAME


def read_relay_token(data_dir: Any) -> str:
    """读本机安装独有的中继令牌；缺失或损坏返回空串。"""
    try:
        return relay_token_path(data_dir).read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def ensure_relay_token(data_dir: Any) -> str:
    """确保本机安装有随机令牌；多进程并发创建时只读胜者。"""
    path = relay_token_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = read_relay_token(data_dir)
    if len(existing) >= 32:
        return existing
    token = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return read_relay_token(data_dir)
    with os.fdopen(fd, "w", encoding="ascii") as handle:
        handle.write(token + "\n")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return token


def sync_relay(source: Any, target: Any) -> tuple[bool, str]:
    """把中继脚本同步到数据目录。返回 ``(是否可用, 原因)``。

    每次装配与每次启动都调：副本不在、内容与源码不一致，都重写。
    "不一致"要当故障处理——半份脚本跑起来的症状是每次权限请求都报错。

    **启动时也要调**（2026-11-22 第三轮）：改了中继的协议（这一轮加了
    上游进程链）之后，用户机器上还躺着一份旧副本。只查"文件在不在"的话
    它照样能跑，只是**再也不发新字段**——症状是卡片上永远没有「上游」
    那一行，而没有任何一条报错。所以启动自检必须比内容，不一致就重写。
    """
    src, dst = Path(source), Path(target)
    if not src.is_file():
        return False, f"插件目录里没有中继脚本：{src}"
    try:
        payload = src.read_bytes()
    except OSError as exc:
        return False, f"读不了中继脚本 {src}（{type(exc).__name__}）：{exc}"
    try:
        ensure_relay_token(dst.parent)
        if dst.is_file() and dst.read_bytes() == payload:
            return True, ""
        dst.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_bytes(dst, payload)
    except OSError as exc:
        return False, f"写不进中继副本 {dst}（{type(exc).__name__}）：{exc}"
    return True, ""


def relay_matches(source: Any, target: Any) -> bool:
    """数据目录里那份中继是不是插件里这一份的**逐字节副本**。

    单独抽出来而不在 ``sync_relay`` 里返第三种状态：调用方要区分
    "本来就一致"和"刚刚重写过"——后者值得记一条日志，让用户知道
    为什么行为变了。
    """
    src, dst = Path(source), Path(target)
    if not src.is_file() or not dst.is_file():
        return False
    try:
        return dst.read_bytes() == src.read_bytes()
    except OSError:
        return False


def relay_command(relay_path: Any, port: int) -> str:
    """装配进 settings 的那条 command。

    脚本路径用绝对路径：hook 触发时的 cwd 是 Claude Code 的工作目录，
    不是插件目录，相对路径一定找不到。

    标记写成 ``--marker <值>`` 这种**真正的 argv 参数**，不用 ``#`` 注释——
    Windows 的 cmd 不把 ``#`` 当注释，它会被当成一个普通参数传进去，
    白白多两个 argv。中继脚本会忽略这个多余的参数（见 ``hook_relay.py``）。

    标记是识别用的唯一凭据：卸载与重复装配都靠它认"这是我的"，
    不按端口认（端口会变），也不按脚本路径认（插件可能被搬到别处）。
    """
    return relay_command_for(resolve_relay_interpreter(), str(Path(relay_path)), port)


def relay_command_for(interpreter: str, script: str, port: int, *,
                     marker: str = RELAY_MARKER) -> str:
    """Claude Code 与 Codex 共用的 fail-open hook 命令。

    ``script`` 由调用方按目标平台预先转好正斜杠或反斜杠；这里不再用
    ``Path`` 重写，否则 POSIX 的 ``command`` 在 Windows 上也会变成反斜杠。
    失败兜底全部在 ``RELAY_RUNNER`` 的 Python 层完成，不依赖 shell 的
    ``||``——Git Bash 与 cmd 对退出语义不同，不能把正确性押在壳上。
    """
    # 始终给解释器加双引号：Windows 绝对路径里的反斜杠在 Git Bash / POSIX
    # shell 中会被当转义符，裸写会把 C:\Python314\python.exe 吃掉成
    # C:Python314python.exe。双引号同时兼容 cmd 与 Git Bash。
    rendered = f'"{interpreter}"'
    return (f'{rendered} -c "{RELAY_RUNNER}" "{script}" '
            f"{int(port)} --marker {marker}")


def _split_command_tokens(text: str) -> list[str]:
    """按引号切 command token；Windows 路径里的反斜杠保持原样。"""
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    for char in text:
        if quote:
            if char == quote:
                quote = ""
            else:
                current.append(char)
        elif char in {"\"", "'"}:
            quote = char
        elif char.isspace():
            if current:
                tokens.append("".join(current))
                current = []
        else:
            current.append(char)
    if current:
        tokens.append("".join(current))
    return tokens


def _is_python_interpreter(token: str) -> bool:
    name = re.split(r"[/\\]", str(token or ""))[-1].lower()
    return re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", name) is not None


def parse_relay_command(command: Any) -> dict[str, Any]:
    """从一条 command hook 里解析出脚本路径与端口。

    返回 ``{"script": str|None, "port": int|None}``——**两个都可能是 None**，
    调用方必须分别给出不同的说法（"文件丢了"和"端口解析不出"是两件事，
    合成一句"hook 坏了"用户不知道该干什么）。

    解析规则：
    1. 有 ``--marker`` 就把它及其后的内容整个丢掉（那是我们的标记，不是参数）；
    2. 剩下的开头是解释器，丢掉；
    3. 脚本路径可能带引号（路径里有空格时必须引），按引号配对取出；
    4. 端口取脚本路径**紧后面那个参数**；它若不是纯数字，再退回
       "后面第一个纯数字参数"。

    第 4 条刻意不按"最后一个数值参数"实现：那种规则下，将来命令里多一个
    带数值的选项（``--verbose 2``、``--retry 3``）就会被误当成端口——
    装配时写对、解析时读错，症状是"端口不一致"但两边配置明明一样。
    "紧后面那个"既不受标记位置影响，也不会被别的选项的值拐走。
    """
    if not isinstance(command, str) or not command.strip():
        return {"script": None, "port": None}
    body = command
    marker_at = body.find(f"--marker {RELAY_MARKER}")
    if marker_at != -1:
        body = body[:marker_at]
    tokens = _split_command_tokens(body.strip())
    if not tokens:
        return {"script": None, "port": None}
    tokens = tokens[1:] if _is_python_interpreter(tokens[0]) else tokens
    if not tokens:
        return {"script": None, "port": None}
    if tokens[0] == "-c":
        # 新形状：python -c "<fail-open runner>" "<script>" <port> ...
        if len(tokens) < 3:
            return {"script": None, "port": None}
        tokens = tokens[2:]

    script: str | None = tokens[0]
    rest: list[str] = tokens[1:]

    port: int | None = None
    if rest and rest[0].isdigit():
        port = int(rest[0])
    else:
        for token in rest:
            if token.isdigit():
                port = int(token)
                break
    return {"script": script, "port": port}


def is_ours(command: Any) -> bool:
    """这条 command hook 是不是我们装的。按标记认，不按端口认——端口会变。"""
    return isinstance(command, str) and (RELAY_MARKER in command
                                         or SESSION_END_MARKER in command
                                         or STOP_MARKER in command
                                         or INPUT_GUARD_MARKER in command)


def is_our_hook(hook: Any) -> bool:
    """这一个 hook 条目是不是我们的——**两种形状都要认**。

    * command hook：命令里带标记；
    * 老的 http hook：URL 指向本机 + ``/hook/permission``。

    第二种必须认：2026-11-21 真机验收时用户手写进项目 settings 的就是它，
    只认标记的话装配会**追加**第二条，结果两个 hook 同时跑，
    而那个带 ``onFailure:"block"`` 的旧 hook 正是会在插件没开时卡死一切的形状。
    """
    if not isinstance(hook, dict):
        return False
    if is_ours(hook.get("command")):
        return True
    url = hook.get("url")
    if hook.get("type") == "http" and isinstance(url, str):
        return (LEGACY_URL_PATH in url
                and any(host in url for host in LEGACY_URL_HOSTS))
    return False


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量 {value}")


def _read_settings_bytes(path: Any) -> tuple[dict[str, Any], bytes | None, str]:
    """读 settings，连同原始字节一起返回，供原子写做并发比对。"""
    target = Path(path)
    if not target.is_file():
        return {}, None, ""
    try:
        raw_bytes = target.read_bytes()
        raw = raw_bytes.decode("utf-8-sig")
    except OSError as exc:
        return {}, None, f"读不了 {target}（{type(exc).__name__}）：{exc}"
    except UnicodeDecodeError as exc:
        return {}, None, f"{target} 不是 UTF-8 文本（{exc}），不敢改"
    if not raw.strip():
        return {}, raw_bytes, ""
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError as exc:
        return {}, raw_bytes, f"{target} 不是合法 JSON（{exc}）。请先手工修好它，再装 hook"
    if not isinstance(data, dict):
        return {}, raw_bytes, f"{target} 顶层不是对象而是 {type(data).__name__}，不敢改"
    return data, raw_bytes, ""


def read_settings(path: Any) -> tuple[dict[str, Any], str]:
    """读 settings。返回 ``(数据, 错误原因)``；出错时数据是空 dict。"""
    data, _raw_bytes, error = _read_settings_bytes(path)
    return data, error


def _entries_of(data: dict[str, Any], event: str = EVENT_NAME) -> list[Any]:
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return []
    entries = hooks.get(event)
    return list(entries) if isinstance(entries, list) else []


def _strip_our_hooks(entries: list[Any]) -> tuple[list[Any], int]:
    """只摘本方 handler，保留同一 group 里的外来 hook 与 group 元数据。"""
    kept: list[Any] = []
    removed = 0
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("hooks"), list):
            kept.append(entry)
            continue
        foreign = [hook for hook in entry["hooks"] if not is_our_hook(hook)]
        removed += len(entry["hooks"]) - len(foreign)
        if foreign:
            copied = dict(entry)
            copied["hooks"] = foreign
            kept.append(copied)
    return kept, removed


def installed_hook(path: Any, data_dir: Any, *,
                  event: str = EVENT_NAME) -> dict[str, Any] | None:
    """已装配的那条 hook 的详情；没装过返回 None。

    **两种形状都认**（``is_our_hook``）：command 带标记 / 老的 http 指向本机。
    老形状必须认：用户机器上可能残留一份过期的 http hook，只认 command 的话
    启动核对会报"没有装配审批中继"——既不清它也不提它，用户完全不知情。

    返回 ``{"kind": "command"|"http", "script": str|None, "port": int|None,
    "command": str|None}``。command 保留原文，供健康度判断命令形态是否过期。
    ``script`` / ``port`` 分开返回：启动核对要对"文件丢了"和"端口解析不出"
    说不同的话，合成一句用户不知道该干什么。
    """
    data, error = read_settings(path)
    if error:
        return None
    for entry in _entries_of(data, event):
        if not isinstance(entry, dict):
            continue
        for hook in entry.get("hooks") or []:
            if not isinstance(hook, dict) or not is_our_hook(hook):
                continue
            if hook.get("type") == "http":
                url = hook.get("url")
                port = None
                if isinstance(url, str):
                    host_port = url.split("://", 1)[-1].split("/", 1)[0]
                    _, _, port_text = host_port.rpartition(":")
                    try:
                        port = int(port_text)
                    except ValueError:
                        port = None
                return {"kind": "http", "script": url, "port": port,
                        "command": hook.get("command")}
            parsed = parse_relay_command(hook.get("command"))
            return {"kind": "command", "script": parsed["script"],
                    "port": parsed["port"], "command": hook.get("command")}
    return None


def installed_port(path: Any, data_dir: Any) -> int | None:
    """已装配的那条 hook 用的端口；没装过返回 None。"""
    found = installed_hook(path, data_dir)
    return found["port"] if found else None


def selfcheck(relay_path: Any) -> tuple[bool, str]:
    """真跑一次中继脚本，确认这条 command 在本机能跑起来。

    **验的是即将装进 hook 的那一份**（数据目录里的副本），不是源码目录那份——
    装进去的既然是副本，跑不通的也可能是副本。

    不碰网络（``--selfcheck`` 只打印 ok）。解释器不在 PATH、脚本有语法错，
    都会在这里暴露——装配前拦住，比装完让用户每次权限请求都看报错好。
    """
    script = Path(relay_path)
    if not script.is_file():
        return False, f"中继脚本不在：{script}"
    interpreter = resolve_relay_interpreter()
    try:
        proc = subprocess.run(
            [interpreter, str(script), "--selfcheck"],
            capture_output=True, text=True, timeout=SELFCHECK_TIMEOUT,
            check=False,
        )
    except FileNotFoundError:
        return False, (f"找不到解释器 {interpreter!r}（PATH 里没有 python）。"
                       "Claude Code 的 hook 会在一个干净的环境里跑，"
                       "请先让 python 在 PATH 上可用")
    except subprocess.TimeoutExpired:
        return False, f"中继脚本自检超过 {SELFCHECK_TIMEOUT:g}s 没返回"
    except OSError as exc:
        return False, f"自检跑不起来（{type(exc).__name__}）：{exc}"
    if proc.returncode != 0:
        return False, (f"中继脚本自检退出码 {proc.returncode}"
                       f"（stderr: {proc.stderr.strip()[:200]}）")
    try:
        payload = json.loads(proc.stdout.strip() or "{}")
    except ValueError:
        return False, f"自检输出不是 JSON：{proc.stdout.strip()[:200]}"
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return False, f"自检输出缺少 ok=true：{proc.stdout.strip()[:200]}"
    return True, ""


def _backup(path: Path, backup_dir: Any) -> Path | None:
    """写之前备份。返回备份路径；没东西可备份返回 None。"""
    if not path.is_file():
        return None
    target = Path(backup_dir) / f"{path.name}.{time.time_ns()}.bak"
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    except OSError:
        return None
    return target


class AtomicWriteConflict(OSError):
    """写入前发现文件已被其他进程修改，或目标是不该替换的链接。"""


_UNSET = object()


def atomic_write_bytes(path: Path, payload: bytes, *,
                       expected_bytes: bytes | None | object = _UNSET) -> None:
    """同目录唯一临时文件 + fsync + 原子替换；可检查调用方读到的旧字节。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise AtomicWriteConflict(f"{path} 是符号链接，拒绝替换")
    if path.exists() and path.stat().st_nlink > 1:
        raise AtomicWriteConflict(f"{path} 有多个硬链接，拒绝替换")
    temporary: str | None = None
    try:
        fd, temporary = tempfile.mkstemp(prefix=path.name + ".",
                                         suffix=".tmp", dir=path.parent)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        current = path.read_bytes() if path.exists() else None
        if expected_bytes is not _UNSET and current != expected_bytes:
            raise AtomicWriteConflict(f"{path} 在装配期间被修改，已中止写入；请重试")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def atomic_write_json(path: Path, data: dict[str, Any], *,
                      expected_bytes: bytes | None | object = _UNSET) -> None:
    payload = (json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)
               + "\n").encode("utf-8")
    atomic_write_bytes(path, payload, expected_bytes=expected_bytes)


def _write_atomic(path: Path, data: dict[str, Any], *,
                  expected_bytes: bytes | None | object = _UNSET) -> None:
    """CC settings 与 Codex hooks 共用的原子写入口。"""
    atomic_write_json(path, data, expected_bytes=expected_bytes)


def _strip_ours(path: Path, backup_dir: Any) -> tuple[int, Path | None, str]:
    """从一份 settings 里摘掉我们自己的 hook。返回 ``(摘掉几条, 备份, 错误)``。"""
    data, original_bytes, error = _read_settings_bytes(path)
    if error:
        return 0, None, error
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return 0, None, ""
    total = 0
    for event in (
        EVENT_NAME, SESSION_END_EVENT_NAME, STOP_EVENT_NAME,
        PRE_TOOL_EVENT_NAME, PRE_SKILL_EVENT_NAME, POST_TOOL_EVENT_NAME,
        POST_TOOL_FAILURE_EVENT_NAME, USER_PROMPT_EVENT_NAME,
    ):
        kept, removed = _strip_our_hooks(_entries_of(data, event))
        total += removed
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if total == 0:
        return 0, None, ""
    backup = _backup(path, backup_dir) if backup_dir is not None else None
    if path.is_file() and backup_dir is not None and backup is None:
        return 0, None, "备份失败，拒绝修改 settings"
    if not hooks:
        data.pop("hooks", None)
    try:
        _write_atomic(path, data, expected_bytes=original_bytes)
    except OSError as exc:
        return 0, backup, f"写不进 {path}（{type(exc).__name__}）：{exc}"
    return total, backup, ""


def input_guard_command(interpreter: str, script: str, port: int, event: str) -> str:
    command = relay_command_for(
        interpreter, str(Path(script)), int(port), marker=INPUT_GUARD_MARKER)
    return f"{command} --event {event}"


def sync_input_guard(plugin_dir: Any, data_dir: Any) -> tuple[bool, str]:
    """Copy the standalone detector, alert codec and relay next to the token."""

    root = Path(plugin_dir)
    target_dir = Path(data_dir)
    for name in (
        INPUT_GUARD_POLICY_NAME, SECURITY_ALERT_SCRIPT_NAME,
        INPUT_GUARD_SCRIPT_NAME,
    ):
        ok, why = sync_relay(root / name, target_dir / name)
        if not ok:
            return False, why
    return True, ""


def claude_code_version() -> tuple[int, int, int] | None:
    """Best-effort Claude Code version, cached briefly for panel refreshes."""

    global _claude_code_version_cache
    with _claude_code_version_lock:
        now = time.monotonic()
        cached = _claude_code_version_cache
        if cached is not None and now - cached[0] < CLAUDE_CODE_VERSION_TTL_SECONDS:
            return cached[1]

        # Windows 的 Claude Code 安装通常只提供 POSIX `claude` 脚本与
        # `claude.cmd`；CreateProcess 不会像 shell 那样自动挑选无扩展名脚本。
        # 必须先解析成真实可执行路径，否则宿主子进程里会稳定误报版本未知。
        executable = (
            shutil.which("claude.cmd")
            or shutil.which("claude.exe")
            or shutil.which("claude")
        )
        version: tuple[int, int, int] | None = None
        if executable:
            try:
                proc = subprocess.run(
                    [executable, "--version"], capture_output=True, text=True,
                    timeout=5, check=False,
                )
            except (OSError, subprocess.SubprocessError):
                pass
            else:
                match = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
                if match:
                    version = tuple(int(part) for part in match.groups())
        _claude_code_version_cache = (now, version)
        return version


def input_guard_version_supported(version: tuple[int, int, int] | None) -> bool | None:
    if version is None:
        return None
    return version >= (2, 1, 332)


def install_hook(plugin_dir: Any, port: int, *, settings: Any = None,
                 backup_dir: Any = None, data_dir: Any = None,
                 extra_locations: list[Any] | None = None,
                 selected_events: set[str] | None = None) -> dict[str, Any]:
    """把中继 hook 装进 Claude Code 的 settings.json。

    幂等：已装过就**替换**（端口改了照样正确），不会追加出第二条。
    ``backup_dir=None`` 表示明确不备份；传了路径但备份失败会拒绝修改。

    **中继脚本装在插件自己的数据目录**，hook 指向那一份，不指源码目录、
    也不指宿主的安装副本（宿主会清空安装副本，2026-11-22 真机事故）。

    会顺带清掉别处的旧 hook：真机验收时用户手写进项目 settings 的是
    ``http + onFailure:"block"`` 形状，那个形状在插件没开时会把该目录下所有
    权限请求卡死。只认标记的话这里会追加第二条、两个 hook 同时跑——
    所以老形状也要认（``is_our_hook``），认出来就摘掉。

    自检不过就不写任何文件——返回值里 ``ok`` 为 False 并带原因。
    """
    managed = {
        EVENT_NAME, SESSION_END_EVENT_NAME, STOP_EVENT_NAME,
        PRE_TOOL_EVENT_NAME, PRE_SKILL_EVENT_NAME, POST_TOOL_EVENT_NAME,
        POST_TOOL_FAILURE_EVENT_NAME, USER_PROMPT_EVENT_NAME,
    }
    selected = managed if selected_events is None else set(selected_events)
    if not selected <= managed:
        return {"ok": False, "action": "install", "settings_file": str(settings or ""),
                "reason": "unknown_hook_event"}
    path = Path(settings) if settings is not None else settings_path()
    target = installed_relay_path(data_dir if data_dir is not None
                                  else default_data_dir(path))
    ok, why = sync_relay(source_relay_path(plugin_dir), target)
    if not ok:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": why}
    # 自检跑的是**即将装进 hook 的那一份**：副本写坏了也要在这里拦住。
    ok, why = selfcheck(target)
    if not ok:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": why}
    data_dir = data_dir if data_dir is not None else default_data_dir(path)
    ok, why = sync_input_guard(plugin_dir, data_dir)
    if not ok:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": why}
    guard_script = Path(data_dir) / INPUT_GUARD_SCRIPT_NAME
    ok, why = selfcheck(guard_script)
    if not ok:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": why}

    data, original_bytes, error = _read_settings_bytes(path)
    if error:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": error}

    backup = _backup(path, backup_dir) if backup_dir is not None else None
    if path.is_file() and backup_dir is not None and backup is None:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": "备份失败，拒绝修改 settings"}
    interpreter = resolve_relay_interpreter()
    command = relay_command_for(interpreter, str(target), int(port))
    end_command = relay_command_for(
        interpreter, str(target), int(port), marker=SESSION_END_MARKER)
    stop_command = relay_command_for(
        interpreter, str(target), int(port), marker=STOP_MARKER)

    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
        data["hooks"] = hooks
    replaced_by_event: dict[str, int] = {}
    for event in managed:
        kept, count = _strip_our_hooks(_entries_of(data, event))
        replaced_by_event[event] = count
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    replaced = sum(replaced_by_event.values())
    entries: list[dict[str, Any]] = []
    if EVENT_NAME in selected:
        entries = _entries_of(data, EVENT_NAME)
        entries.append({"matcher": "",
                        "hooks": [{"type": HOOK_TYPE, "command": command,
                                   "timeout": HOOK_TIMEOUT_SECONDS}]})
        hooks[EVENT_NAME] = entries
    if SESSION_END_EVENT_NAME in selected:
        end_entries = _entries_of(data, SESSION_END_EVENT_NAME)
        end_entries.append({"matcher": "", "hooks": [{
            "type": HOOK_TYPE, "command": end_command,
            "timeout": SESSION_END_TIMEOUT_SECONDS,
        }]})
        hooks[SESSION_END_EVENT_NAME] = end_entries
    if STOP_EVENT_NAME in selected:
        stop_entries = _entries_of(data, STOP_EVENT_NAME)
        stop_entries.append({"matcher": "", "hooks": [{
            "type": HOOK_TYPE, "command": stop_command,
            "timeout": STOP_TIMEOUT_SECONDS,
        }]})
        hooks[STOP_EVENT_NAME] = stop_entries

    def guard_command(event: str) -> str:
        return input_guard_command(
            interpreter, str(guard_script), int(port), event)

    if PRE_TOOL_EVENT_NAME in selected:
        pre_entries, _ = _strip_our_hooks(_entries_of(data, PRE_TOOL_EVENT_NAME))
        pre_entries.append({"matcher": INPUT_GUARD_MATCHER, "hooks": [{
            "type": HOOK_TYPE, "command": guard_command(PRE_TOOL_EVENT_NAME),
            "timeout": INPUT_GUARD_TIMEOUT_SECONDS, "onFailure": "continue",
        }]})
        hooks[PRE_TOOL_EVENT_NAME] = pre_entries

    if PRE_SKILL_EVENT_NAME in selected:
        skill_entries, _ = _strip_our_hooks(_entries_of(data, PRE_SKILL_EVENT_NAME))
        skill_entries.append({"matcher": "Bash|PowerShell", "hooks": [{
            "type": HOOK_TYPE, "command": guard_command(PRE_SKILL_EVENT_NAME),
            "timeout": 10, "onFailure": "continue",
        }]})
        hooks[PRE_SKILL_EVENT_NAME] = skill_entries

    if {POST_TOOL_EVENT_NAME, POST_TOOL_FAILURE_EVENT_NAME} & selected:
        for event in (POST_TOOL_EVENT_NAME, POST_TOOL_FAILURE_EVENT_NAME):
            if event not in selected:
                continue
            entries, _ = _strip_our_hooks(_entries_of(data, event))
            entries.append({"matcher": INPUT_GUARD_MATCHER, "hooks": [{
                "type": HOOK_TYPE, "command": guard_command(event),
                "timeout": INPUT_GUARD_POST_TIMEOUT_SECONDS,
            }]})
            hooks[event] = entries

    if USER_PROMPT_EVENT_NAME in selected:
        prompt_entries, _ = _strip_our_hooks(_entries_of(data, USER_PROMPT_EVENT_NAME))
        prompt_entries.append({"matcher": "", "hooks": [{
            "type": HOOK_TYPE, "command": guard_command(USER_PROMPT_EVENT_NAME),
            "timeout": INPUT_GUARD_POST_TIMEOUT_SECONDS,
        }]})
        hooks[USER_PROMPT_EVENT_NAME] = prompt_entries

    if not hooks:
        data.pop("hooks", None)
    try:
        _write_atomic(path, data, expected_bytes=original_bytes)
    except OSError as exc:
        return {"ok": False, "action": "install", "settings_file": str(path),
                "reason": f"写不进 {path}（{type(exc).__name__}）：{exc}",
                "backup": str(backup) if backup else None}

    # 别处的旧 hook：默认**不扫**。用户 2026-11-22 明确要求只写
    # ~/.claude/settings.json，项目级 .claude/settings.json 不许动——
    # 那可能是用户按项目自己维护的文件，插件没有理由替它改。
    # 需要清别处时由调用方显式传 extra_locations。
    cleaned: list[dict[str, Any]] = []
    elsewhere = [Path(item) for item in (extra_locations or [])]
    for other in elsewhere:
        removed, other_backup, other_error = _strip_ours(other, backup_dir)
        cleaned.append({
            "settings_file": str(other),
            "removed": removed,
            "backup": str(other_backup) if other_backup else None,
            "error": other_error,
        })

    return {
        "ok": True, "action": "install", "settings_file": str(path),
        "backup": str(backup) if backup else None,
        "command": command, "session_end_command": end_command,
        "stop_command": stop_command, "port": int(port),
        "relay_file": str(target),
        "entries_for_event": len(entries),
        "replaced_here": replaced,
        "session_end_replaced": replaced_by_event.get(SESSION_END_EVENT_NAME, 0),
        "stop_replaced": replaced_by_event.get(STOP_EVENT_NAME, 0),
        "cleaned_elsewhere": cleaned,
        "note": ("已写入。重启 Claude Code 后生效；插件没启动时中继会输出空对象，"
                 "Claude Code 回退原生权限弹窗，不会卡住你。"),
    }


def _is_our_entry(entry: dict[str, Any]) -> bool:
    """这一整个 entry 是不是我们装的。

    认两种形状（command 带标记 / 老的 http 指向本机 hook/permission），
    **不按脚本路径认**：用户可能把插件目录搬了地方，按路径认就会认不出
    自己装过的那条，然后卸载留下孤儿 hook。
    """
    for hook in entry.get("hooks") or []:
        if is_our_hook(hook):
            return True
    packed = json.dumps(entry, ensure_ascii=False)
    return (RELAY_MARKER in packed or SESSION_END_MARKER in packed
            or STOP_MARKER in packed)


def installed_hook_events(*, settings: Any = None) -> list[str]:
    """Return managed Claude hook events that currently contain our marker."""
    path = Path(settings) if settings is not None else settings_path()
    data, _raw, error = _read_settings_bytes(path)
    if error or not isinstance(data.get("hooks"), dict):
        return []
    installed: list[str] = []
    for event in (
        EVENT_NAME, SESSION_END_EVENT_NAME, STOP_EVENT_NAME,
        PRE_TOOL_EVENT_NAME, PRE_SKILL_EVENT_NAME, POST_TOOL_EVENT_NAME,
        POST_TOOL_FAILURE_EVENT_NAME, USER_PROMPT_EVENT_NAME,
    ):
        for group in _entries_of(data, event):
            for hook in group.get("hooks", []):
                command = str(hook.get("command") or "")
                if any(marker in command for marker in (
                    RELAY_MARKER, SESSION_END_MARKER, STOP_MARKER, INPUT_GUARD_MARKER,
                )):
                    installed.append(event)
                    break
            if event in installed:
                break
    return installed


def uninstall_hook(*, settings: Any = None,
                   backup_dir: Any = None) -> dict[str, Any]:
    """把本方 hook 从 settings.json 里摘掉。别人的 hook 一律不动。"""
    path = Path(settings) if settings is not None else settings_path()
    data, original_bytes, error = _read_settings_bytes(path)
    if error:
        return {"ok": False, "action": "uninstall", "settings_file": str(path),
                "reason": error}
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return {"ok": True, "action": "uninstall", "settings_file": str(path),
                "removed": 0, "note": "本来就没装，什么都不用做"}
    removed = 0
    for event in (
        EVENT_NAME, SESSION_END_EVENT_NAME, STOP_EVENT_NAME,
        PRE_TOOL_EVENT_NAME, PRE_SKILL_EVENT_NAME, POST_TOOL_EVENT_NAME,
        POST_TOOL_FAILURE_EVENT_NAME, USER_PROMPT_EVENT_NAME,
    ):
        kept, count = _strip_our_hooks(_entries_of(data, event))
        removed += count
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
    if removed == 0:
        return {"ok": True, "action": "uninstall", "settings_file": str(path),
                "removed": 0, "note": "没找到我们装的那条，可能已被手工删除"}
    backup = _backup(path, backup_dir) if backup_dir is not None else None
    if path.is_file() and backup_dir is not None and backup is None:
        return {"ok": False, "action": "uninstall", "settings_file": str(path),
                "removed": 0, "reason": "备份失败，拒绝修改 settings"}
    if not hooks:
        data.pop("hooks", None)
    try:
        _write_atomic(path, data, expected_bytes=original_bytes)
    except OSError as exc:
        return {"ok": False, "action": "uninstall", "settings_file": str(path),
                "reason": f"写不进 {path}（{type(exc).__name__}）：{exc}",
                "backup": str(backup) if backup else None}
    return {
        "ok": True, "action": "uninstall", "settings_file": str(path),
        "removed": removed, "backup": str(backup) if backup else None,
        "note": "已摘掉。Claude Code 恢复原生权限流程",
    }
