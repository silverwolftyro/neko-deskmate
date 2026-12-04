"""Codex 侧装配：`~/.codex/hooks.json` 的读、认、同步。

## 这个模块为什么存在

CC 那条路的装配在 `hooksetup.py`（写 `~/.claude/settings.json`）。
Codex 这边**形状完全不同**：hooks.json 是 JSON、按事件分组、每个 handler 带
`command` + `commandWindows` 两个字段、而且上游对非 managed hook **要求授信**
（信任绑内容哈希，改一个字重新授信）。

所以这里不复用 `hooksetup.py` 的读写，只复用它的两条既有原语：
`RELAY_MARKER`（装配时写进去的识别凭据）与 `selfcheck`（验证脚本真能跑）。
**判据只有一份**，装配与启动自检都走这里。

## 一键装配并授信（2026-11-30）

`hooksetup.install_hook` 能直接写用户的 `~/.claude/settings.json`，是因为
command hook 的失败语义是安全的（插件没起来 → 输出空对象 → CC 回退原生弹窗）。
Codex 这边多一道**授信**：非 managed hook 要有一条与内容哈希匹配的
`[hooks.state]` 记录，否则不会执行。

授信算法已从 Codex 0.162.1 源码查明并在本机记录上验中（见
`hook_trust_hash`），所以面板可以提供「装配并授信」：用户在一个明确的确认框里
点击一次，插件写 `hooks.json` 和 `config.toml` 的授信记录。**这不是后台偷偷
改信任**——确认框明说会写授信记录，点确认就是用户做出同意。

唯一限制：运行中的 Codex engine 持有配置快照，直接写文件不会热重载；
授信在 Codex 下次启动时加载。面板会明说这件事，不假装当前进程立刻生效。

## 已知的上游坑（2026-11-29 本机实测）

`command` 是**必填**字段。只写 `commandWindows` 的话上游整份配置丢弃：

    warning: failed to parse hooks config ...: missing field `command`

Windows 上选的是 `command_windows.unwrap_or(command)`
（上游 `hooks/src/engine/discovery.rs:694-698`），但 `command` 仍然必须在场。
`write_config` 因此**两个字段都写**。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any

try:  # Python 3.11+ 才有；宿主是 3.11，但别为这个把插件搞成 import 即炸
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 老版本 Python 上没有
    tomllib = None  # type: ignore[assignment]

from .hooksetup import (
    RELAY_MARKER,
    atomic_write_bytes,
    atomic_write_json,
    parse_relay_command,
    relay_command_for,
    selfcheck,
)

#: 中继脚本在插件目录里的名字。与 `hook_relay.py` 并列——两者同目录，
#: 所以壳里那句 `import hook_relay` 才解析得到。
CODEX_RELAY_SCRIPT_NAME = "codex_hook_relay.py"
#: 壳要 import 的那个本体。**装配时必须一起同步**：只同步壳的话，
#: 从没装过 Claude Code hook 的用户（数据目录里没有这份）一跑就 ImportError。
# 2026-11-30 真机抓到——症状是面板上永远出不了 `ready`。
CC_RELAY_SCRIPT_NAME = "hook_relay.py"

#: 我们挂的那个事件名。上游 `protocol/src/hooks.rs:10-37` 的 14 个事件里，
#: 只有它跑在审批路径上（guardian 与用户审批 UI 之前）。
CODEX_HOOK_EVENT = "PermissionRequest"

#: `command`（POSIX 形态）里用的解释器。Windows 上不会用到它，
#: 但上游要求字段在场，所以给一个诚实的形式而不是留空。
POSIX_INTERPRETER = "python3"


def codex_home() -> Path:
    """CODEX_HOME，未设时用 `~/.codex`。

    **不猜别的路径**：上游 `hooks/src/engine/discovery.rs:397` 只认
    `<CODEX_HOME>/hooks.json` 与 `<CODEX_HOME>/config.toml` 的 `[hooks]`。
    """
    raw = os.environ.get("CODEX_HOME") or ""
    root = Path(raw).expanduser() if raw.strip() else Path.home() / ".codex"
    return root


def codex_hooks_path() -> Path:
    """用户级 hooks 配置文件。"""
    return codex_home() / "hooks.json"


def installed_codex_relay_path(data_dir: Any) -> Path:
    """装配进 hook 的那份中继——放在插件数据目录，理由同 `hooksetup`：

    宿主会清空并重建安装副本，源码目录在用户机器上不存在。
    数据目录归插件自己管，宿主不碰。
    """
    return Path(data_dir) / CODEX_RELAY_SCRIPT_NAME


def _command_for(script: Path, port: int) -> tuple[str, str]:
    """(POSIX command, commandWindows)。

    **两个都返回**：上游 `command` 必填，见模块 docstring。
    路径用绝对路径——hook 触发时的 cwd 是 codex 的工作目录，不是插件目录。
    """
    posix = relay_command_for(POSIX_INTERPRETER, script.as_posix(), port)
    windows = relay_command_for("python", str(script), port)
    return posix, windows


def build_config(*, script: Path, port: int) -> dict[str, Any]:
    """我们要写进 `hooks.json` 的那份配置。**纯函数**，便于单测。

    matcher 用 `*`：shell 类工具的规范 hook 名是 `Bash`、`apply_patch` 的别名是
    `Write`/`Edit`（上游 `core/src/tools/hook_names.rs`），认错工具名的代价是
    漏掉一条危险路径；多几张低危卡片的代价只是多点一次。风险定档归我们自己的
    规则层，matcher 只决定"要不要问我们"。

    `onFailure` 显式写 `continue`：上游默认确实是 Continue
    （`protocol/src/hooks.rs:216-217`），但不依赖默认值——`block` 会让中继没启动时
    把用户的活卡死，CC 那边 2026-11-21 实测过同一件事。
    """
    posix, windows = _command_for(Path(script), port)
    return {
        "hooks": {
            CODEX_HOOK_EVENT: [
                {
                    "matcher": "*",
                    "hooks": [
                        {
                            "type": "command",
                            "command": posix,
                            "commandWindows": windows,
                            "timeout": 600,
                            "onFailure": "continue",
                            "statusMessage": "同桌猫正在等你确认",
                        }
                    ],
                }
            ]
        }
    }


def _iter_our_commands(config: Any) -> list[tuple[str, Path]]:
    """配置里所有带着我们标记的 handler → [(commandWindows, 解析出的脚本路径)]。

    只认**标记**（`RELAY_MARKER`），不按事件名认、不按路径认：
    标记是装配时写进去的识别凭据，卸载与重复装配都靠它认"这是我的"。
    """
    found: list[tuple[str, Path]] = []
    if not isinstance(config, dict):
        return found
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return found
    for group in hooks.get(CODEX_HOOK_EVENT, []) or []:
        if not isinstance(group, dict):
            continue
        for handler in group.get("hooks", []) or []:
            if not isinstance(handler, dict):
                continue
            command = str(handler.get("commandWindows")
                          or handler.get("command") or "")
            if RELAY_MARKER not in command:
                continue
            found.append((command, _script_of(command)))
    return found


def _script_of(command: str) -> Path:
    """从一条 command 里取出脚本路径。取不到抛 ValueError——**不猜**。

    复用 Claude Code 的解析器，旧直接命令形状与 ``python -c`` fail-open
    形状都能认；解析不出路径仍是"装了但装歪了"，不能退化成没装。
    """
    script = parse_relay_command(command).get("script")
    if not script:
        raise ValueError("command 里没有可解析的脚本路径")
    return Path(script)


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非标准 JSON 常量：{value}")


def _strict_json_loads(text: str) -> Any:
    """Codex 用严格 JSON；Python 默认接受 NaN/Infinity，这里必须拒绝。"""
    return json.loads(text, parse_constant=_reject_json_constant)


def codex_relay_script(config_path: Any) -> Path | None:
    """读配置文件，返回它引用的中继脚本路径；没有我们的 hook 就返回 None。

    **文件不存在也返回 None**（没配 codex 观测源是本机常态）；
    **解析不出路径抛 ValueError**（装了但装歪了，与"没装"是两件事）。
    """
    path = Path(config_path)
    if not path.is_file():
        return None
    try:
        config = _strict_json_loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"不是合法 JSON：{exc}") from exc
    found = _iter_our_commands(config)
    if not found:
        return None
    return found[0][1]


def read_config(config_path: Any) -> dict[str, Any]:
    """读配置；不存在返回空壳。**只读**，不做任何写。"""
    path = Path(config_path)
    if not path.is_file():
        return {}
    try:
        config = _strict_json_loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return config if isinstance(config, dict) else {}


def _handler_is_ours(handler: Any) -> bool:
    if not isinstance(handler, dict):
        return False
    command = str(handler.get("command") or "")
    command_windows = str(handler.get("commandWindows") or "")
    return RELAY_MARKER in command or RELAY_MARKER in command_windows


def merge_config(existing: dict[str, Any], ours: dict[str, Any]) -> dict[str, Any]:
    """把我们的 hook **合并**进现有配置，别人的事件与 handler 原样保留。

    只替换带 ``RELAY_MARKER`` 的旧 handler；其他顶层键、其他事件、同事件的
    外来 group/handler 都不碰。重复装配不会多出一条，也不会把用户配置重置成
    我们这一小块。形状不合法就抛错——装配不能拿"覆盖"修坏配置。
    """
    if not isinstance(existing, dict) or not isinstance(ours, dict):
        raise ValueError("hooks 配置必须是 JSON 对象")
    merged = copy.deepcopy(existing)
    hooks = merged.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("hooks.json 的 hooks 必须是对象")
    our_hooks = ours.get("hooks")
    if not isinstance(our_hooks, dict):
        raise ValueError("待写入的 hooks 必须是对象")
    for event, our_groups in our_hooks.items():
        if not isinstance(our_groups, list):
            raise ValueError(f"hooks.json 的 {event} 必须是数组")
        current = hooks.get(event, [])
        if current is None:
            current = []
        if not isinstance(current, list):
            raise ValueError(f"hooks.json 的 {event} 必须是数组")
        cleaned: list[Any] = []
        installed = False
        for group in current:
            if not isinstance(group, dict):
                cleaned.append(group)
                continue
            handlers = group.get("hooks")
            if not isinstance(handlers, list):
                cleaned.append(group)
                continue
            foreign = [handler for handler in handlers
                       if not _handler_is_ours(handler)]
            has_ours = any(_handler_is_ours(handler) for handler in handlers)
            if not has_ours:
                cleaned.append(group)
                continue
            if foreign:
                # 混合 group 必须在原索引替换我们的 handler，不能删后再追加：
                # group/handler 索引是 Codex 授信 key 的一部分，挪位会让别人的
                # 已授信 hook 突然失效。多余重复项才删除。
                our_indices = [index for index, handler in enumerate(handlers)
                               if _handler_is_ours(handler)]
                new_group = copy.deepcopy(group)
                new_handlers = copy.deepcopy(handlers)
                our_handlers = our_groups[0].get("hooks", []) if our_groups else []
                if our_handlers:
                    new_handlers[our_indices[0]] = copy.deepcopy(our_handlers[0])
                for index in reversed(our_indices[1:]):
                    del new_handlers[index]
                new_group["hooks"] = new_handlers
                cleaned.append(new_group)
                installed = True
            else:
                # 整个 group 都是我们的：原位替换，group/handler 索引不变，
                # 旧授信 key 不会突然指向别人的 hook。
                if not installed:
                    cleaned.extend(copy.deepcopy(our_groups))
                    installed = True
        if not installed:
            cleaned.extend(copy.deepcopy(our_groups))
        hooks[event] = cleaned
    return merged


def _validate_hooks_config(config: dict[str, Any]) -> None:
    """写入前验证 Codex 最小 schema，避免把本来可用的配置配成整份不可解析。"""
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        raise ValueError("hooks.json 的 hooks 必须是对象")
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f"hooks.json 的 {event} 必须是数组")
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                raise ValueError(f"hooks.json 的 {event} group 必须带 hooks 数组")
            for handler in group["hooks"]:
                if not isinstance(handler, dict):
                    raise ValueError(f"hooks.json 的 {event} handler 必须是对象")
                if str(handler.get("type") or "command") == "command":
                    command = handler.get("command")
                    if not isinstance(command, str) or not command.strip():
                        raise ValueError(
                            f"hooks.json 的 {event} handler 缺 command；"
                            "Codex 会拒绝整份配置")


def write_config(config_path: Any, config: dict[str, Any],
                 backup_dir: Any = None) -> dict[str, Any]:
    """合并写入我们的 hook，幂等、备份、同目录临时文件原子替换。

    现有文件不是合法 JSON 时**拒绝覆盖**。写入失败不会留下半份配置：
    先写同目录临时文件并 ``fsync``，再用 ``os.replace`` 原子换上去。
    """
    path = Path(config_path)
    if path.is_symlink():
        return {"ok": False, "config_file": str(path), "backup": None,
                "reason": "hooks.json 是符号链接，拒绝替换；请先改为普通文件"}
    if path.exists() and path.stat().st_nlink > 1:
        return {"ok": False, "config_file": str(path), "backup": None,
                "reason": "hooks.json 有多个硬链接，拒绝原子替换；请先解除硬链接"}
    existing: dict[str, Any] = {}
    original_bytes: bytes | None = None
    if path.is_file():
        try:
            original_bytes = path.read_bytes()
            loaded = _strict_json_loads(original_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
            backup = (_backup(path, Path(backup_dir), original_bytes)
                      if original_bytes is not None and backup_dir is not None
                      else None)
            return {"ok": False, "config_file": str(path), "backup": backup,
                    "reason": f"现有 {path} 不是合法 JSON，拒绝覆盖（{exc}）"}
        if not isinstance(loaded, dict):
            backup = (_backup(path, Path(backup_dir), original_bytes)
                      if original_bytes is not None and backup_dir is not None
                      else None)
            return {"ok": False, "config_file": str(path), "backup": backup,
                    "reason": f"现有 {path} 不是 JSON 对象，拒绝覆盖"}
        existing = loaded
    try:
        merged = merge_config(existing, config)
        _validate_hooks_config(merged)
    except ValueError as exc:
        return {"ok": False, "config_file": str(path), "backup": None,
                "reason": str(exc)}
    backup = None
    if original_bytes is not None and backup_dir is not None:
        backup = _backup(path, Path(backup_dir), original_bytes)
        if backup is None:
            return {"ok": False, "config_file": str(path), "backup": None,
                    "reason": "备份失败，拒绝写入 hooks.json"}
    try:
        atomic_write_json(path, merged, expected_bytes=original_bytes)
    except (OSError, UnicodeEncodeError) as exc:
        return {"ok": False, "config_file": str(path), "backup": backup,
                "reason": f"写不进 {path}（{type(exc).__name__}）：{exc}"}
    return {"ok": True, "config_file": str(path), "backup": backup}


def _backup(path: Path, backup_dir: Path, content: bytes) -> str | None:
    """备份实际读到的旧配置字节。备份失败**不阻止写入**——那是用户的全局文件，
    为了留个副本把它整个写失败更糟。"""
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"{path.name}.{time.time_ns()}.bak"
        target.write_bytes(content)
        return str(target)
    except OSError:
        return None


def _display_path(path: Any) -> str:
    """Codex 的 key 用的路径形状：绝对化、去 Windows 设备前缀，但不 canonicalize。

    源码：``utils/absolute-path/src/lib.rs``。**不能 ``Path.resolve()``——
    它会解析 symlink，Codex 不解析，两边 key 会对不上。
    """
    text = os.path.abspath(os.path.expanduser(str(path)))
    if os.name == "nt" and text.startswith("\\\\?\\"):
        text = text[4:]
        if text.startswith("UNC\\"):
            text = "\\\\" + text[4:]
    return text


def _our_hook(config_path: Any) -> tuple[int, int, dict, dict]:
    """找到我们那条 PermissionRequest hook，返回 group/handler 索引与对象。"""
    config = read_config(config_path)
    groups = config.get("hooks", {}).get(CODEX_HOOK_EVENT, [])
    if not isinstance(groups, list):
        raise ValueError(f"hooks.json 的 {CODEX_HOOK_EVENT} 不是数组")
    for group_index, group in enumerate(groups):
        if not isinstance(group, dict):
            continue
        handlers = group.get("hooks", [])
        if not isinstance(handlers, list):
            continue
        for handler_index, handler in enumerate(handlers):
            if not isinstance(handler, dict):
                continue
            command = str(handler.get("command") or "")
            command_windows = str(handler.get("commandWindows") or "")
            if RELAY_MARKER in command or RELAY_MARKER in command_windows:
                return group_index, handler_index, group, handler
    raise ValueError("hooks.json 里没有带我们标记的那条 hook")


def _normalized_handler(handler: dict) -> dict:
    """Codex 的 ``NormalizedHookHandler``——只放参与信任哈希的字段。

    源码：``hooks/src/engine/discovery.rs:505-568,777-794``。
    Windows 选 ``commandWindows``；``async`` 默认 false 且**参与**哈希；
    ``onFailure`` / ``additionalContextLimit`` 等不参与。
    """
    command = (handler.get("commandWindows") if os.name == "nt"
               else handler.get("command"))
    if not command:
        command = handler.get("command") or handler.get("commandWindows")
    normalized = {
        "type": str(handler.get("type") or "command"),
        "async": bool(handler.get("async", False)),
        "command": str(command or ""),
    }
    for key in ("statusMessage", "timeout"):
        if key in handler and handler[key] is not None:
            normalized[key] = handler[key]
    return normalized


def hook_trust_hash(config_path: Any) -> str:
    """Codex 0.162.1 的 ``trusted_hash``——**不是文件字节的 sha256**。

    源码公式（``config/src/fingerprint.rs:54-65``）：先构造
    ``NormalizedHookIdentity{event_name, matcher?, hooks:[normalized_handler]}``，
    TOML→JSON、递归排序、compact JSON，再 sha256。

    2026-11-30 已在本机真实记录上验中；测试里的固定向量换成合成路径，
    避免把用户路径与哈希写进 git。
    """
    _group_index, _handler_index, group, handler = _our_hook(config_path)
    identity = {
        "event_name": "permission_request",
        "hooks": [_normalized_handler(handler)],
    }
    if group.get("matcher") is not None:
        identity["matcher"] = group["matcher"]
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def hook_trust_key(config_path: Any) -> str:
    """授信记录的 key：``<path>:permission_request:<group>:<handler>``，索引零基。"""
    group_index, handler_index, _group, _handler = _our_hook(config_path)
    return (f"{_display_path(config_path)}:permission_request:"
            f"{group_index}:{handler_index}")


def trust_state(config_path: Any, toml_path: Any = None) -> str:
    """当前这份 hook 授没授信：`trusted` / `untrusted` / `unknown`。

    2026-11-30 之前这里只判"有没有为我们这个文件授过信"——因为当时没复现
    哈希算法。现在算法已从源码查明并在本机记录上验中，所以改成**精确比较**：
    key 存在但 hash 不同 = `untrusted`（内容改过，Codex 会重新要求授信）。

    `unknown`：`config.toml` 不在 / 读不出 / `[hooks.state]` 形状不认识 /
    这台 Python 没有 `tomllib`。调用方不得把 unknown 渲染成"已授信"。
    """
    if tomllib is None:
        return "unknown"
    config = Path(toml_path) if toml_path is not None else codex_home() / "config.toml"
    if not config.is_file():
        return "unknown"
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return "unknown"
    state = data.get("hooks", {}).get("state", {})
    if not isinstance(state, dict):
        return "unknown"
    try:
        key = hook_trust_key(config_path)
        expected = hook_trust_hash(config_path)
    except (OSError, ValueError):
        return "untrusted"
    entry = state.get(key)
    if not isinstance(entry, dict):
        return "untrusted"
    return "trusted" if entry.get("trusted_hash") == expected else "untrusted"


def _toml_key(key: str) -> str:
    """把 key 写成 TOML 字符串。普通路径用 literal string，跟 Codex 自己一致。"""
    if "'" not in key and "\n" not in key and "\r" not in key:
        return f"'{key}'"
    return json.dumps(key, ensure_ascii=False)


def _trust_header_key(line: str) -> str | None:
    """解析 ``[hooks.state.'<key>']`` 表头；不是该形状返回 None。"""
    match = re.match(
        r'^\s*\[\s*hooks\.state\.(?:\'([^\']*)\'|"((?:\\.|[^"\\])*)")\s*\]\s*(?:#.*)?$',
        line.rstrip("\r\n"),
    )
    if not match:
        return None
    if match.group(1) is not None:
        return match.group(1)
    try:
        return json.loads('"' + match.group(2) + '"')
    except ValueError:
        return None


def _remove_trust_toml(text: str, key: str) -> tuple[str, bool]:
    """移除我们那张授信表，其他配置与注释保留。"""
    lines = text.splitlines(keepends=True)
    kept: list[str] = []
    skipping = False
    removed = False
    for line in lines:
        found = _trust_header_key(line)
        if found == key:
            skipping = True
            removed = True
            continue
        if skipping and re.match(r"^\s*\[", line.rstrip("\r\n")):
            skipping = False
        if skipping:
            # 注释可能属于后面的表，不能连同授信表一起删掉。
            if line.lstrip().startswith("#"):
                kept.append(line)
            continue
        kept.append(line)
    return "".join(kept), removed


def _patch_trust_toml(text: str, key: str, trusted_hash: str) -> str:
    """只改我们那一条授信记录，别的配置与注释原样保留。

    官方用 ``toml_edit::DocumentMut`` 写，保留注释；Python 标准库没有 TOML
    writer，所以这里做最小文本补丁：找到我们的表头就改那一行，找不到就
    在文件末尾追一张表。**先用 tomllib 解析验证**，不合法就不写。
    """
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        found_key = _trust_header_key(line)
        if found_key != key:
            continue
        end = index + 1
        while end < len(lines) and not re.match(r'^\s*\[', lines[end].rstrip("\r\n")):
            end += 1
        for pos in range(index + 1, end):
            code = lines[pos].rstrip("\r\n")
            if re.match(r'^\s*trusted_hash\s*=', code):
                comment = ""
                if "#" in code:
                    comment = "  #" + code.split("#", 1)[1]
                ending = newline if lines[pos].endswith(("\n", "\r")) else ""
                lines[pos] = f'trusted_hash = "{trusted_hash}"{comment}{ending}'
                return "".join(lines)
        ending = newline if lines[index].endswith(("\n", "\r")) else newline
        if not lines[index].endswith(("\n", "\r")):
            lines[index] += ending
        lines.insert(index + 1, f'trusted_hash = "{trusted_hash}"{newline}')
        return "".join(lines)
    if not text:
        prefix = ""
    elif text.endswith(newline + newline):
        prefix = ""
    elif text.endswith(newline):
        prefix = newline
    else:
        prefix = newline + newline
    return text + prefix + f"[hooks.state.{_toml_key(key)}]{newline}" + \
        f'trusted_hash = "{trusted_hash}"{newline}'


def _backup_bytes(path: Path, backup_dir: Path) -> str | None:
    """字节级备份——config.toml 是用户的全局文件，不能像 hooks.json 那样换行搬家。"""
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"{path.name}.{time.time_ns()}.bak"
        target.write_bytes(path.read_bytes())
        return str(target)
    except OSError:
        return None


def grant_trust(config_path: Any, *, toml_path: Any = None,
                backup_dir: Any = None) -> dict[str, Any]:
    """把这条 hook 写进 Codex 的授信记录——**装配并授信**的最后一步。

    这是用户在产品里明确点击「装配并授信」之后才调用的；不是后台偷偷改信任。
    写之前备份 ``config.toml``，写完用 ``tomllib`` 回读验证。

    **运行中的 Codex 不会立刻重载**：engine 持有配置快照，官方 `/hooks`
    走 ConfigManager 会 apply edits；我们直接写文件，所以下一次 Codex 启动
    才加载。返回值里的 ``requires_restart`` 就是为这件事设的。
    """
    path = Path(config_path)
    config = Path(toml_path) if toml_path is not None else codex_home() / "config.toml"
    try:
        key = hook_trust_key(path)
        trusted_hash = hook_trust_hash(path)
    except (OSError, ValueError) as exc:
        return {"ok": False, "config_file": str(config),
                "reason": f"算不出授信记录（{type(exc).__name__}）：{exc}"}
    try:
        original_bytes = config.read_bytes() if config.is_file() else None
        old_text = (original_bytes or b"").decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {"ok": False, "config_file": str(config),
                "reason": f"读不了 {config}（{type(exc).__name__}）：{exc}"}
    if old_text.strip():
        try:
            tomllib.loads(old_text)
        except (ValueError, tomllib.TOMLDecodeError) as exc:
            return {"ok": False, "config_file": str(config),
                    "reason": f"config.toml 不是合法 TOML，拒绝写入：{exc}"}
    new_text = _patch_trust_toml(old_text, key, trusted_hash)
    try:
        check = tomllib.loads(new_text)
        if check.get("hooks", {}).get("state", {}).get(key, {}).get("trusted_hash") != trusted_hash:
            raise ValueError("回读验证失败")
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        return {"ok": False, "config_file": str(config),
                "reason": f"写出来的 TOML 验证不过，拒绝落盘：{exc}"}
    backup = _backup_bytes(config, Path(backup_dir)) if config.is_file() and backup_dir else None
    if config.is_file() and backup_dir and backup is None:
        return {"ok": False, "config_file": str(config), "backup": None,
                "reason": "备份失败，拒绝写入 config.toml"}
    try:
        atomic_write_bytes(config, new_text.encode("utf-8"), expected_bytes=original_bytes)
    except OSError as exc:
        return {"ok": False, "config_file": str(config), "backup": backup,
                "reason": f"写不进 {config}（{type(exc).__name__}）：{exc}"}
    return {"ok": True, "config_file": str(config), "backup": backup,
            "key": key, "trusted_hash": trusted_hash,
            "requires_restart": True}


def _without_our_handlers(config: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """返回去掉我们 handler 的配置与移除数量；外来事件/group 原样保留。"""
    cleaned = copy.deepcopy(config)
    hooks = cleaned.get("hooks")
    if not isinstance(hooks, dict):
        return cleaned, 0
    removed = 0
    for event in list(hooks):
        groups = hooks[event]
        if not isinstance(groups, list):
            continue
        kept_groups: list[Any] = []
        event_removed = 0
        for group in groups:
            if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                kept_groups.append(group)
                continue
            handlers = group["hooks"]
            foreign = [handler for handler in handlers if not _handler_is_ours(handler)]
            event_removed += len(handlers) - len(foreign)
            removed += len(handlers) - len(foreign)
            if not foreign:
                continue
            if len(foreign) == len(handlers):
                kept_groups.append(group)
            else:
                new_group = copy.deepcopy(group)
                new_group["hooks"] = foreign
                kept_groups.append(new_group)
        if kept_groups:
            hooks[event] = kept_groups
        elif event_removed:
            del hooks[event]
    if not hooks:
        cleaned.pop("hooks", None)
    return cleaned, removed


def uninstall_config(config_path: Any, *, toml_path: Any = None,
                     backup_dir: Any = None) -> dict[str, Any]:
    """卸载 Codex 审批 hook，并移除这条 hook 对应的授信记录。

    只认 ``RELAY_MARKER``，不按路径认；别人的 hook 与授信表不动。两份
    全局配置都先备份。任何一份无法解析时拒绝覆盖，避免把用户配置写坏。
    """
    path = Path(config_path)
    config_toml = Path(toml_path) if toml_path is not None else codex_home() / "config.toml"
    if not path.is_file():
        return {"ok": True, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "note": "本来就没装，什么都不用做"}
    if path.is_symlink():
        return {"ok": False, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "reason": "hooks.json 是符号链接，拒绝替换；请先改为普通文件"}
    if path.stat().st_nlink > 1:
        return {"ok": False, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "reason": "hooks.json 有多个硬链接，拒绝原子替换；请先解除硬链接"}
    try:
        original_bytes = path.read_bytes()
        loaded = _strict_json_loads(original_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError, RecursionError) as exc:
        return {"ok": False, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "reason": f"现有 {path} 不是合法 JSON，拒绝覆盖（{exc}）"}
    if not isinstance(loaded, dict):
        return {"ok": False, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "reason": f"现有 {path} 不是 JSON 对象，拒绝覆盖"}

    cleaned, removed = _without_our_handlers(loaded)
    try:
        key = hook_trust_key(path)
    except (OSError, ValueError):
        key = None

    toml_original: bytes | None = None
    new_toml: bytes | None = None
    trust_removed = False
    if key and config_toml.is_file():
        try:
            toml_original = config_toml.read_bytes()
            old_text = toml_original.decode("utf-8")
            if tomllib is None:
                raise ValueError("当前 Python 没有 tomllib，无法安全清理授信记录")
            tomllib.loads(old_text)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": 0, "trust_removed": False,
                    "reason": f"config.toml 不是合法 TOML，拒绝覆盖：{exc}"}
        patched, trust_removed = _remove_trust_toml(old_text, key)
        try:
            tomllib.loads(patched)
        except ValueError as exc:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": 0, "trust_removed": False,
                    "reason": f"移除授信表后的 TOML 验证不过：{exc}"}
        if trust_removed:
            new_toml = patched.encode("utf-8")

    if removed == 0 and not trust_removed:
        return {"ok": True, "action": "uninstall", "config_file": str(path),
                "removed": 0, "trust_removed": False,
                "note": "没找到我们装的 hook 或授信记录"}

    hooks_backup = None
    if removed and backup_dir is not None:
        hooks_backup = _backup(path, Path(backup_dir), original_bytes)
        if hooks_backup is None:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": 0, "trust_removed": False,
                    "reason": "备份失败，拒绝修改 hooks.json"}
    trust_backup = None
    if new_toml is not None and backup_dir is not None:
        trust_backup = _backup_bytes(config_toml, Path(backup_dir))
        if trust_backup is None:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": 0, "trust_removed": False,
                    "reason": "备份失败，拒绝修改 config.toml"}

    if removed:
        try:
            atomic_write_json(path, cleaned, expected_bytes=original_bytes)
        except (OSError, UnicodeEncodeError) as exc:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": 0, "trust_removed": False, "backup": hooks_backup,
                    "reason": f"写不进 {path}（{type(exc).__name__}）：{exc}"}
    if new_toml is not None:
        try:
            atomic_write_bytes(config_toml, new_toml, expected_bytes=toml_original)
        except OSError as exc:
            return {"ok": False, "action": "uninstall", "config_file": str(path),
                    "removed": removed, "trust_removed": False,
                    "backup": hooks_backup, "trust_backup": trust_backup,
                    "reason": f"hook 已移除，但授信表写不进（{type(exc).__name__}）：{exc}"}
    return {
        "ok": True, "action": "uninstall", "config_file": str(path),
        "removed": removed, "trust_removed": trust_removed,
        "backup": hooks_backup, "trust_backup": trust_backup,
        "trust_config_file": str(config_toml) if trust_removed else None,
        "note": "已摘掉同桌猫的 Codex hook 与对应授信记录",
    }


def status(*, config_path: Any, data_dir: Any,
           plugin_dir: Any) -> dict[str, Any]:
    """只读体检：装没装、脚本在不在、版本一致不一致、授信没授信。

    **不写任何文件**——设置面板是消费者，修的事归启动自检。
    返回值里 `state` 的取值只有这几个，调用方按名字分支，不按数字：
    `not_configured` / `missing_script` / `outdated` / `ready`。

    `ready` 之外多带一个 `trust`（`trusted` / `untrusted` / `unknown`，
    见 `trust_state`）：**装好不等于能用**，Codex 对非 managed hook 还要求
    一条与内容哈希匹配的授信记录。面板的「装配并授信」会一次写好两样。
    """
    path = Path(config_path)
    if not path.is_file():
        return {"state": "not_configured", "config_file": str(path),
                "reason": "没有 ~/.codex/hooks.json，Codex 的审批不会走到我们这里"}
    try:
        script = codex_relay_script(path)
    except ValueError as exc:
        return {"state": "unreadable", "config_file": str(path),
                "reason": f"配置解析不出中继路径：{exc}"}
    if script is None:
        return {"state": "not_configured", "config_file": str(path),
                "reason": "hooks.json 里没有带我们标记的那条 hook"}
    if not script.is_file():
        return {"state": "missing_script", "config_file": str(path),
                "script": str(script),
                "reason": f"hook 指向的中继脚本不在：{script}"}
    source = Path(plugin_dir) / CODEX_RELAY_SCRIPT_NAME
    body_source = Path(plugin_dir) / CC_RELAY_SCRIPT_NAME
    body_script = script.with_name(CC_RELAY_SCRIPT_NAME)
    if not source.is_file():
        return {"state": "missing_source", "config_file": str(path),
                "script": str(script),
                "reason": f"插件目录里没有中继源码：{source}"}
    if not body_source.is_file():
        return {"state": "missing_source", "config_file": str(path),
                "script": str(script),
                "reason": f"插件目录里没有中继本体源码：{body_source}"}
    if not body_script.is_file():
        return {"state": "missing_script", "config_file": str(path),
                "script": str(script),
                "reason": f"hook 依赖的中继本体不在：{body_script}"}
    try:
        same = (source.read_bytes() == script.read_bytes()
                and body_source.read_bytes() == body_script.read_bytes())
    except OSError as exc:
        return {"state": "unreadable", "config_file": str(path),
                "script": str(script),
                "reason": f"读不了中继副本（{type(exc).__name__}）：{exc}"}
    if not same:
        return {"state": "outdated", "config_file": str(path),
                "script": str(script),
                "reason": "中继副本与插件里的版本不一致，下一次审批会用到旧协议"}
    ok, why = selfcheck(script)
    if not ok:
        return {"state": "selfcheck_failed", "config_file": str(path),
                "script": str(script), "reason": why}
    return {"state": "ready", "config_file": str(path), "script": str(script),
            "trust": trust_state(path)}


__all__ = [
    "CC_RELAY_SCRIPT_NAME",
    "CODEX_HOOK_EVENT",
    "CODEX_RELAY_SCRIPT_NAME",
    "build_config",
    "codex_home",
    "codex_hooks_path",
    "codex_relay_script",
    "grant_trust",
    "hook_trust_hash",
    "hook_trust_key",
    "installed_codex_relay_path",
    "read_config",
    "status",
    "trust_state",
    "write_config",
]
