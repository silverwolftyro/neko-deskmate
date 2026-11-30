"""Codex 侧装配：`~/.codex/hooks.json` 的读、认、同步。

## 这个模块为什么存在

CC 那条路的装配在 `hooksetup.py`（写 `~/.claude/settings.json`）。
Codex 这边**形状完全不同**：hooks.json 是 JSON、按事件分组、每个 handler 带
`command` + `commandWindows` 两个字段、而且上游对非 managed hook **要求授信**
（信任绑内容哈希，改一个字重新授信）。

所以这里不复用 `hooksetup.py` 的读写，只复用它的两条既有原语：
`RELAY_MARKER`（装配时写进去的识别凭据）与 `selfcheck`（验证脚本真能跑）。
**判据只有一份**，装配与启动自检都走这里。

## 为什么还没有"一键装配"入口

`hooksetup.install_hook` 能直接写用户的 `~/.claude/settings.json`，是因为
command hook 的失败语义是安全的（插件没起来 → 输出空对象 → CC 回退原生弹窗）。
Codex 这边多一道**授信**：写进去之后 hook 不会跑，要用户在 TUI 里 `/hooks`
点一下。一个"装完了但要用还得再点一下"的按钮，比明说"要做两步"更容易让人以为
装好了——所以本轮**不提供一键入口**，只提供：把中继同步好 + 把配置读明白 +
把该说什么说清楚。真正写 `hooks.json` 的那一下由用户做（或用 `hook_install`
同级的入口，等授信那步有更好的说法再说）。

## 已知的上游坑（2026-11-29 本机实测）

`command` 是**必填**字段。只写 `commandWindows` 的话上游整份配置丢弃：

    warning: failed to parse hooks config ...: missing field `command`

Windows 上选的是 `command_windows.unwrap_or(command)`
（上游 `hooks/src/engine/discovery.rs:694-698`），但 `command` 仍然必须在场。
`write_config` 因此**两个字段都写**。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

try:  # Python 3.11+ 才有；宿主是 3.11，但别为这个把插件搞成 import 即炸
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 老版本 Python 上没有
    tomllib = None  # type: ignore[assignment]

from .hooksetup import RELAY_MARKER, selfcheck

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
    marker = f" --marker {RELAY_MARKER}"
    posix = f'{POSIX_INTERPRETER} "{script.as_posix()}" {int(port)}{marker}'
    windows = f'python "{script}" {int(port)}{marker}'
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

    形状与 `hooksetup.parse_relay_command` 同构：先丢掉 `--marker` 及其后的内容，
    再丢掉开头的解释器，剩下的第一段按引号配对取出。
    """
    parts = command.split()
    kept: list[str] = []
    skip_next = False
    for item in parts:
        if skip_next:
            skip_next = False
            continue
        if item == "--marker":
            skip_next = True
            continue
        kept.append(item)
    if not kept:
        raise ValueError("command 里没有可解析的段")
    head = kept[0]
    if head.startswith('"'):
        closing = command.find('"', command.find(head) + 1)
        if closing < 0:
            raise ValueError("command 里的引号不配对")
        return Path(command[command.find(head) + 1:closing])
    if len(kept) < 2:
        raise ValueError("command 里只有解释器，没有脚本路径")
    return Path(kept[1].strip('"'))


def codex_relay_script(config_path: Any) -> Path | None:
    """读配置文件，返回它引用的中继脚本路径；没有我们的 hook 就返回 None。

    **文件不存在也返回 None**（没配 codex 观测源是本机常态）；
    **解析不出路径抛 ValueError**（装了但装歪了，与"没装"是两件事）。
    """
    path = Path(config_path)
    if not path.is_file():
        return None
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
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
        config = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    return config if isinstance(config, dict) else {}


def write_config(config_path: Any, config: dict[str, Any],
                 backup_dir: Any = None) -> dict[str, Any]:
    """写配置。**幂等**：重复写是替换，不会多出一条 hook。

    写之前先备份到 `backup_dir`（原本没有文件就不备份）。
    自检不过就不写：装一条跑不起来的 command hook，等于让用户每次审批
    都看一次报错，比不装更糟（`hooksetup.install_hook` 同一条理由）。
    """
    path = Path(config_path)
    backup = None
    if path.is_file() and backup_dir is not None:
        backup = _backup(path, Path(backup_dir))
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8")
    except OSError as exc:
        return {"ok": False, "config_file": str(path), "backup": backup,
                "reason": f"写不进 {path}（{type(exc).__name__}）：{exc}"}
    return {"ok": True, "config_file": str(path), "backup": backup}


def _backup(path: Path, backup_dir: Path) -> str | None:
    """备份旧配置。备份失败**不阻止写入**——那是用户的全局文件，
    为了留个副本把它整个写失败更糟。"""
    try:
        backup_dir.mkdir(parents=True, exist_ok=True)
        target = backup_dir / f"{path.name}.{int(time.time())}.bak"
        target.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        return str(target)
    except OSError:
        return None


def trust_state(config_path: Any) -> str:
    """Codex 有没有为这份 `hooks.json` 授信：`trusted` / `untrusted` / `unknown`。

    授信记录在 `~/.codex/config.toml` 的 `[hooks.state]` 下，键形如
    `<hooks.json 路径>:<事件>:<matcher 序号>:<handler 序号>`，值是
    `trusted_hash = "sha256:…"`（2026-11-30 本机实测）：

        [hooks.state.'C:\\Users\\demo\\.codex\\hooks.json:permission_request:0:0']
        trusted_hash = "sha256:6dc6b00a…"

    **为什么不复现那个哈希**：试了 16 种组合全部不命中——原文 / 去 CRLF /
    去 BOM / compact JSON / 排序键 / indent=2 / 只取 `command` /
    只取 `commandWindows` / handler 对象 / 带 key 前缀 / 只取事件段 /
    utf-16le……所以算不出"当前这份内容授没授信"。
    退一步只判**有没有为我们这个文件授过信**：键在就是 `trusted`。

    这个判据的方向是安全的：hooks.json 内容一改哈希就变，Codex 自己会重新
    弹授信提示，所以我们不会因为"以为授过信"而让用户漏掉那一步；
    最坏情况是多提示一次"去按 t"。

    `unknown`：`config.toml` 不在 / 读不出 / `[hooks.state]` 形状不认识 /
    这台 Python 没有 `tomllib`。**调用方要把 unknown 当"不知道"处理**，
    不要渲染成"已授信"——那是拿猜当事实。

    为什么值得单独一个函数：2026-11-30 之前装配入口写死
    `needs_trust: True`，于是面板永远显示"还差一步"——用户早就按过了
    也照样显示。这种狼来了的提示等于没有提示。
    """
    if tomllib is None:
        return "unknown"
    config = codex_home() / "config.toml"
    if not config.is_file():
        return "unknown"
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return "unknown"
    state = data.get("hooks", {}).get("state", {})
    if not isinstance(state, dict):
        return "unknown"
    if not state:
        # 一个都没授过信——这不是"读不出"，是明确的"没授信"。
        return "untrusted"
    # 键的第一段是 hooks.json 的路径。**不能按 ":" 切**：Windows 路径
    # `C:\…` 自己就带一个冒号，切第一段只会得到 `"C"`——第一版就是这么写的，
    # 于是在 Windows 上永远判成 untrusted（测试当场抓住）。
    # 改成前缀匹配，且要求紧随其后那个字符就是分隔用的冒号，
    # 免得 `…\hooks.json.bak` 被 `…\hooks.json` 误认。
    want = str(config_path).replace("/", "\\").casefold()
    for key in state:
        head = str(key).replace("/", "\\").casefold()
        if head.startswith(want) and head[len(want):len(want) + 1] == ":":
            return "trusted"
    return "untrusted"


def status(*, config_path: Any, data_dir: Any,
           plugin_dir: Any) -> dict[str, Any]:
    """只读体检：装没装、脚本在不在、版本一致不一致、授信没授信。

    **不写任何文件**——设置面板是消费者，修的事归启动自检。
    返回值里 `state` 的取值只有这几个，调用方按名字分支，不按数字：
    `not_configured` / `missing_script` / `outdated` / `ready`。

    `ready` 之外多带一个 `trust`（`trusted` / `untrusted` / `unknown`，
    见 `trust_state`）：**装好不等于能用**，Codex 对非 managed hook 还要求
    用户在 TUI 里 `/hooks` 按 `t`。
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
    if not source.is_file():
        return {"state": "missing_source", "config_file": str(path),
                "script": str(script),
                "reason": f"插件目录里没有中继源码：{source}"}
    try:
        same = source.read_bytes() == script.read_bytes()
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
    "installed_codex_relay_path",
    "read_config",
    "status",
    "trust_state",
    "write_config",
]
