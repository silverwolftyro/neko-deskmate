"""Codex 侧装配：hooks.json 的读、认、同步。

## 守什么

`codex_hooksetup.py` 与 CC 那边的 `hooksetup.py` 形状完全不同（JSON vs TOML、
按事件分组、`command` + `commandWindows` 双字段、上游要求授信），所以这里盯四件：

1. **`command` 必填**——本机实测只写 `commandWindows` 会让上游整份配置丢弃
   （`missing field 'command'`），一个 hook 都不注册。`build_config` 两个字段都写。
2. **只认标记、不认路径**——卸载与重复装配靠 `RELAY_MARKER` 认"这是我的"。
   按路径认的后果是插件被搬到别处之后就认不出自己的 hook 了。
3. **"没装"与"装歪了"是两件事**——文件不存在返回 None（没配 codex 观测源是常态），
   解析不出路径抛 ValueError（装了但装歪了，用户看到的症状同样是"什么都不弹"）。
4. **status 的四个状态按名字分支**，不按数字级别。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugin.plugins.agent_deskmate.codex_hooksetup import (
    CC_RELAY_SCRIPT_NAME,
    CODEX_HOOK_EVENT,
    CODEX_RELAY_SCRIPT_NAME,
    build_config,
    codex_home,
    codex_hooks_path,
    codex_relay_script,
    installed_codex_relay_path,
    read_config,
    status,
    write_config,
)
from plugin.plugins.agent_deskmate.hooksetup import RELAY_MARKER

PORT = 48921
SCRIPT = Path("C:/tools/agent_deskmate/codex_hook_relay.py")


# ── 1. command 必填（本机实测的那个坑） ─────────────────────────────────

def test_both_command_fields_are_written() -> None:
    """只写 `commandWindows` 上游整份丢弃：`missing field 'command'`。

    上游 `protocol/src/hooks.rs:154` 的 `command: String` 没有 `#[serde(default)]`；
    Windows 上选的是 `command_windows.unwrap_or(command)`
    （`hooks/src/engine/discovery.rs:694-698`）——两个都得在。
    """
    config = build_config(script=SCRIPT, port=PORT)
    handler = config["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    assert handler["command"].strip(), "command 是必填字段，留空等于整份配置被丢弃"
    assert handler["commandWindows"].strip()
    # Windows 那条必须是 Windows 形状（反斜杠 + python，不是 python3 + 正斜杠）
    assert "\\" in handler["commandWindows"]
    assert handler["commandWindows"].startswith("python ")
    assert handler["command"].startswith("python3 ")


def test_the_config_carries_the_marker_and_the_port() -> None:
    config = build_config(script=SCRIPT, port=PORT)
    handler = config["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    for field in ("command", "commandWindows"):
        assert RELAY_MARKER in handler[field]
        assert str(PORT) in handler[field]
    # Windows 那条用反斜杠（`str(Path)` 在 Windows 上的形状），
    # POSIX 那条用正斜杠——两边都必须是**同一个**脚本路径
    assert str(SCRIPT) in handler["commandWindows"]
    assert SCRIPT.as_posix() in handler["command"]


def test_the_failure_policy_is_continue_not_block() -> None:
    """`block` 会让中继没启动时把用户的活卡死（CC 那边 2026-11-21 实测过）。"""
    handler = build_config(script=SCRIPT, port=PORT)["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    assert handler["onFailure"] == "continue"
    # 超时必须 ≥ 插件的到期时间（570s），否则我们还没到期宿主先断
    assert handler["timeout"] >= 570


def test_the_matcher_is_star_not_shell() -> None:
    """shell 类工具的规范 hook 名是 `Bash`（上游 `hook_names.rs:54-56`），
    写 `shell` 永远匹配不中。"""
    group = build_config(script=SCRIPT, port=PORT)["hooks"][CODEX_HOOK_EVENT][0]
    assert group["matcher"] == "*"


# ── 2. 只认标记 ────────────────────────────────────────────────────────

def _write_config(path: Path, config: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")


def test_a_foreign_hook_is_not_mistaken_for_ours(tmp_path: Path) -> None:
    """别人的 hook 一概不碰——按事件名认的话，卸载时会拆掉人家的东西。"""
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {CODEX_HOOK_EVENT: [
        {"matcher": "*", "hooks": [
            {"type": "command", "command": "someone-elses-tool.exe"}]}]}})
    assert codex_relay_script(path) is None


def test_our_hook_is_recognised_by_marker_not_path(tmp_path: Path) -> None:
    """插件被搬到别处之后，还得认得出自己的 hook。"""
    path = tmp_path / "hooks.json"
    _write_config(path, build_config(script=SCRIPT, port=PORT))
    assert codex_relay_script(path) == SCRIPT


def test_a_broken_command_is_an_error_not_silence(tmp_path: Path) -> None:
    """带着标记却解析不出路径 → 抛异常。

    "装了但装歪了"与"没装"必须分开：用户看到的症状同样是"Codex 那边什么都不弹"，
    但一个是"去装"，一个是"去修"。

    这条用例的形状是"只有标记、没有解释器和脚本"——被 `--marker` 连带丢掉之后
    什么都不剩，正是**解析不出**的那种坏。
    """
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {CODEX_HOOK_EVENT: [
        {"matcher": "*", "hooks": [
            {"type": "command",
             "command": f"--marker {RELAY_MARKER}"}]}]}})
    with pytest.raises(ValueError):
        codex_relay_script(path)


def test_a_file_that_is_not_json_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("{ 这不是 json", encoding="utf-8")
    with pytest.raises(ValueError):
        codex_relay_script(path)


def test_a_missing_file_is_not_an_error(tmp_path: Path) -> None:
    """没配 codex 观测源是本机常态，不该抛。"""
    assert codex_relay_script(tmp_path / "nope.json") is None
    assert read_config(tmp_path / "nope.json") == {}


# ── 3. status 的四个状态 ───────────────────────────────────────────────

def test_status_not_configured_when_there_is_no_file(tmp_path: Path) -> None:
    result = status(config_path=tmp_path / "hooks.json",
                    data_dir=tmp_path / "data",
                    plugin_dir=tmp_path / "plugin")
    assert result["state"] == "not_configured"


def test_status_missing_script_when_the_relay_is_gone(tmp_path: Path) -> None:
    """hook 指着的那份中继不在——这正是 CC 那边 2026-11-22 真机事故的形状。"""
    path = tmp_path / "hooks.json"
    _write_config(path, build_config(script=tmp_path / "vanished.py", port=PORT))
    result = status(config_path=path, data_dir=tmp_path / "data",
                    plugin_dir=tmp_path / "plugin")
    assert result["state"] == "missing_script"
    assert "vanished.py" in result["reason"]


def test_status_outdated_when_the_copy_differs(tmp_path: Path) -> None:
    script = tmp_path / "data" / CODEX_RELAY_SCRIPT_NAME
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# 旧版\n", encoding="utf-8")
    source_dir = tmp_path / "plugin"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / CODEX_RELAY_SCRIPT_NAME).write_text("# 新版\n", encoding="utf-8")
    path = tmp_path / "hooks.json"
    _write_config(path, build_config(script=script, port=PORT))
    result = status(config_path=path, data_dir=tmp_path / "data",
                    plugin_dir=source_dir)
    assert result["state"] == "outdated"


def test_status_ready_when_everything_matches(tmp_path: Path) -> None:
    """一致的副本 + 自检通过 → ready。自检真的跑一遍脚本，不是比字节数。

    **按字节复制**（`write_bytes(read_bytes())`）而不是 read_text/write_text：
    后者在 Windows 上会把 `\n` 写成 `\r\n`，于是两边永远"不一致"——
    那是测试自己的假故障，不是被测代码的。真实的 `sync_relay` 用
    `shutil.copy2`，逐字节相同。
    """
    plugin_dir = Path(__file__).resolve().parents[1]
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    script = installed_codex_relay_path(data_dir)
    # **两份都要放**：`codex_hook_relay.py` 是个壳，它 `import hook_relay`
    # 拿探活/转发/形状校验那一套。只放壳的话自检跑起来就 ImportError，
    # `status` 会报 selfcheck_failed——2026-11-30 真机就是这么栽的
    # （装配入口当时也只同步壳，从没装过 CC hook 的用户永远出不了 ready）。
    # 按字节复制而不是 read_text/write_text：后者在 Windows 上会把 `\n`
    # 写成 `\r\n`，于是两边永远"不一致"——那是测试自己的假故障。
    for name in (CODEX_RELAY_SCRIPT_NAME, CC_RELAY_SCRIPT_NAME):
        (data_dir / name).write_bytes((plugin_dir / name).read_bytes())
    path = tmp_path / "hooks.json"
    _write_config(path, build_config(script=script, port=PORT))
    result = status(config_path=path, data_dir=data_dir, plugin_dir=plugin_dir)
    assert result["state"] == "ready", result
    assert result["script"] == str(script)


# ── 4. 写：幂等 + 备份 ────────────────────────────────────────────────

def test_write_is_idempotent_and_backs_up(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {"SessionStart": [{"hooks": []}]}})
    backups = tmp_path / "hook-backups"

    first = write_config(path, build_config(script=SCRIPT, port=PORT),
                         backup_dir=backups)
    assert first["ok"] is True
    assert first["backup"] is not None
    assert Path(first["backup"]).is_file()
    # 别人的配置被留底了（不是被静默丢掉）
    assert "SessionStart" in Path(first["backup"]).read_text(encoding="utf-8")

    second = write_config(path, build_config(script=SCRIPT, port=PORT),
                          backup_dir=backups)
    assert second["ok"] is True
    # 再写一遍不会多出一条 hook
    written = json.loads(path.read_text(encoding="utf-8"))
    assert len(written["hooks"][CODEX_HOOK_EVENT]) == 1
    assert len(written["hooks"][CODEX_HOOK_EVENT][0]["hooks"]) == 1
    # 而它认得回来
    assert codex_relay_script(path) == SCRIPT


def test_write_into_a_directory_that_does_not_exist_yet(tmp_path: Path) -> None:
    """`~/.codex/` 理论上可能不在（没装过 codex）。写的时候建起来。"""
    path = tmp_path / "fresh" / "hooks.json"
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is True, result
    assert path.is_file()


# ── CODEX_HOME ────────────────────────────────────────────────────────

def test_codex_home_follows_the_env_var(tmp_path: Path,
                                        monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "mycodex"))
    assert codex_home() == tmp_path / "mycodex"
    assert codex_hooks_path() == tmp_path / "mycodex" / "hooks.json"


def test_codex_home_defaults_to_dot_codex(tmp_path: Path,
                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert codex_home() == Path.home() / ".codex"
