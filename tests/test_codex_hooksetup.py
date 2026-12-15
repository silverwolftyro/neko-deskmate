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
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from plugin.plugins.agent_deskmate import codex_hooksetup
from plugin.plugins.agent_deskmate.codex_hooksetup import (
    CC_RELAY_SCRIPT_NAME,
    CODEX_HOOK_EVENT,
    CODEX_RELAY_SCRIPT_NAME,
    build_config,
    codex_home,
    codex_hooks_path,
    codex_relay_script,
    grant_trust,
    hook_trust_hash,
    hook_trust_key,
    installed_codex_relay_path,
    read_config,
    status,
    trust_state,
    uninstall_config,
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
    # Windows 那条必须是 Windows 形状（反斜杠 + python，不是 python3 + 正斜杠）。
    # POSIX 上 Path 仍生成合法命令，只是分隔符保持正斜杠。
    if os.name == "nt":
        assert "\\" in handler["commandWindows"]
    assert handler["commandWindows"].startswith('"python" ')
    assert handler["command"].startswith('"python3" ')
    assert " -c " in handler["commandWindows"]
    assert " -c " in handler["command"]
    assert "||" not in handler["commandWindows"]
    assert "||" not in handler["command"]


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


def test_generated_commands_round_trip_a_script_path_with_spaces(
        tmp_path: Path) -> None:
    script = tmp_path / "my plugins" / "codex_hook_relay.py"
    config = build_config(script=script, port=PORT)
    handler = config["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    path = tmp_path / "hooks.json"
    _write_config(path, config)
    assert codex_relay_script(path) == script
    for field in ("command", "commandWindows"):
        assert str(script) in handler[field] or script.as_posix() in handler[field]


@pytest.mark.parametrize("broken", ["missing", "syntax"])
@pytest.mark.parametrize("shell", ["cmd", "bash"])
def test_generated_codex_command_fails_open(
        tmp_path: Path, broken: str, shell: str) -> None:
    """脚本缺失或语法错误在 cmd 与 Git Bash 下都必须退出 0、输出空对象。"""
    script = tmp_path / ("missing.py" if broken == "missing" else "broken.py")
    if broken == "syntax":
        script.write_text("def broken(:\n", encoding="utf-8")
    handler = build_config(script=script, port=PORT)["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    command = handler["commandWindows"]
    if shell == "cmd":
        if os.name != "nt":
            pytest.skip("cmd.exe is only available on Windows")
        proc = subprocess.run(
            command, shell=True,
            executable=os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
            input=b"{}", capture_output=True, timeout=15, check=False,
        )
    else:
        bash = shutil.which("bash")
        if not bash:
            pytest.skip("Git Bash 不在 PATH")
        proc = subprocess.run(
            [bash, "--noprofile", "--norc", "-c", command],
            input=b"{}", capture_output=True, timeout=15, check=False,
        )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert json.loads(proc.stdout.decode("utf-8")) == {}


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe is only available on Windows")
def test_generated_codex_command_selfcheck_from_unrelated_cwd(tmp_path: Path) -> None:
    """A2356：生成命令必须能从任意 cwd import 同目录 relay。"""
    data = tmp_path / "data"
    data.mkdir()
    source = Path(codex_hooksetup.__file__).parent
    for name in (CC_RELAY_SCRIPT_NAME, CODEX_RELAY_SCRIPT_NAME):
        shutil.copy2(source / name, data / name)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    handler = build_config(
        script=data / CODEX_RELAY_SCRIPT_NAME, port=PORT,
    )["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    env = {key: value for key, value in os.environ.items() if key != "PYTHONIOENCODING"}
    proc = subprocess.run(
        handler["commandWindows"] + " --selfcheck",
        shell=True, executable=os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
        cwd=unrelated, input=b"{}", capture_output=True, timeout=15, env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    payload = json.loads(proc.stdout.decode("utf-8"))
    assert payload["ok"] is True
    assert payload["agent"] == "codex"
    assert Path(payload["relay"]).resolve() == (data / CC_RELAY_SCRIPT_NAME).resolve()


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe is only available on Windows")
def test_generated_codex_command_normal_path_fails_open_from_unrelated_cwd(
        tmp_path: Path) -> None:
    """正常路径也不能因为 cwd 变化静默丢失；死端口回退为空对象。"""
    data = tmp_path / "data"
    data.mkdir()
    source = Path(codex_hooksetup.__file__).parent
    for name in (CC_RELAY_SCRIPT_NAME, CODEX_RELAY_SCRIPT_NAME):
        shutil.copy2(source / name, data / name)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    handler = build_config(
        script=data / CODEX_RELAY_SCRIPT_NAME, port=1,
    )["hooks"][CODEX_HOOK_EVENT][0]["hooks"][0]
    env = {key: value for key, value in os.environ.items() if key != "PYTHONIOENCODING"}
    proc = subprocess.run(
        handler["commandWindows"], shell=True,
        executable=os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
        cwd=unrelated, input=b"{}", capture_output=True, timeout=15, env=env, check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert json.loads(proc.stdout.decode("utf-8")) == {}


def test_legacy_direct_codex_command_is_still_recognised(tmp_path: Path) -> None:
    """升级替换不能只认新 runner 形状；旧装配也要能被卸载/替换。"""
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {CODEX_HOOK_EVENT: [
        {"matcher": "*", "hooks": [{
            "type": "command",
            "command": f'python3 "{SCRIPT.as_posix()}" {PORT} --marker {RELAY_MARKER}',
            "commandWindows": f'python "{SCRIPT}" {PORT} --marker {RELAY_MARKER}',
        }]},
    ]}})
    assert codex_relay_script(path) == SCRIPT


def test_uninstall_removes_only_our_handler_and_trust_record(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    ours = build_config(script=SCRIPT, port=PORT)["hooks"][CODEX_HOOK_EVENT][0]
    foreign = {"type": "command", "command": "echo foreign"}
    mixed = {"matcher": "*", "hooks": [foreign, ours["hooks"][0]]}
    _write_config(hooks, {"hooks": {CODEX_HOOK_EVENT: [mixed]}})
    _config(home, body=(
        "# keep this comment\n[tui]\nwhatever = 1\n"
        "[hooks.state.'C:/foreign/hooks.json:permission_request:0:0']\n"
        'trusted_hash = "sha256:foreign"\n'))
    assert grant_trust(hooks)["ok"] is True
    key = hook_trust_key(hooks)

    result = uninstall_config(hooks, backup_dir=tmp_path / "backups")

    assert result["ok"] is True, result
    assert result["removed"] == 1
    assert result["trust_removed"] is True
    data = json.loads(hooks.read_text(encoding="utf-8"))
    handlers = data["hooks"][CODEX_HOOK_EVENT][0]["hooks"]
    assert handlers == [foreign]
    toml = (home / "config.toml").read_text(encoding="utf-8")
    assert key not in toml
    assert "sha256:foreign" in toml
    assert "# keep this comment" in toml
    assert "[tui]" in toml
    assert Path(result["backup"]).is_file()
    assert Path(result["trust_backup"]).is_file()

    again = uninstall_config(hooks, backup_dir=tmp_path / "backups")
    assert again["ok"] is True
    assert again["removed"] == 0


def test_uninstall_drops_empty_hooks_object(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    result = uninstall_config(hooks)
    assert result["ok"] is True
    assert json.loads(hooks.read_text(encoding="utf-8")) == {}


def test_uninstall_refuses_invalid_toml_without_touching_hooks(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks.json"
    toml = tmp_path / "config.toml"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    original = hooks.read_bytes()
    toml.write_text("[hooks.state\n这不是 toml", encoding="utf-8")
    result = uninstall_config(hooks, toml_path=toml)
    assert result["ok"] is False
    assert "不是合法 TOML" in result["reason"]
    assert hooks.read_bytes() == original


def test_uninstall_preserves_unrelated_empty_events(tmp_path: Path) -> None:
    hooks = tmp_path / "hooks.json"
    config = build_config(script=SCRIPT, port=PORT)
    config["hooks"]["SessionStart"] = []
    _write_config(hooks, config)
    result = uninstall_config(hooks)
    assert result["ok"] is True
    data = json.loads(hooks.read_text(encoding="utf-8"))
    assert data["hooks"]["SessionStart"] == []


def test_uninstall_missing_file_is_a_noop(tmp_path: Path) -> None:
    result = uninstall_config(tmp_path / "missing.json")
    assert result["ok"] is True
    assert result["removed"] == 0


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


def test_bom_prefixed_json_is_read_without_losing_our_hook(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    payload = json.dumps(build_config(script=SCRIPT, port=PORT), ensure_ascii=False)
    path.write_bytes(b"\xef\xbb\xbf" + payload.encode("utf-8"))

    assert read_config(path)["hooks"][CODEX_HOOK_EVENT]
    assert codex_relay_script(path) == SCRIPT


def test_write_accepts_bom_json_and_backs_up_original_bytes(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    original = {"hooks": {"SessionStart": [{"hooks": []}]}}
    payload = json.dumps(original, ensure_ascii=False).encode("utf-8")
    path.write_bytes(b"\xef\xbb\xbf" + payload)
    backups = tmp_path / "hook-backups"

    result = write_config(path, build_config(script=SCRIPT, port=PORT),
                          backup_dir=backups)

    assert result["ok"] is True
    assert Path(result["backup"]).read_bytes().startswith(b"\xef\xbb\xbf")
    written = json.loads(path.read_text(encoding="utf-8"))
    assert "SessionStart" in written["hooks"]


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
    script.with_name(CC_RELAY_SCRIPT_NAME).write_text("# 旧本体\n", encoding="utf-8")
    source_dir = tmp_path / "plugin"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / CODEX_RELAY_SCRIPT_NAME).write_text("# 新版\n", encoding="utf-8")
    (source_dir / CC_RELAY_SCRIPT_NAME).write_text("# 新本体\n", encoding="utf-8")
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

    # 别人的配置不只在备份里，合并后也必须留在原文件
    written_after_first = json.loads(path.read_text(encoding="utf-8"))
    assert "SessionStart" in written_after_first["hooks"]

    second = write_config(path, build_config(script=SCRIPT, port=PORT),
                          backup_dir=backups)
    assert second["ok"] is True
    # 再写一遍不会多出一条 hook
    written = json.loads(path.read_text(encoding="utf-8"))
    assert len(written["hooks"][CODEX_HOOK_EVENT]) == 1
    assert len(written["hooks"][CODEX_HOOK_EVENT][0]["hooks"]) == 1
    assert "SessionStart" in written["hooks"]
    # 而它认得回来
    assert codex_relay_script(path) == SCRIPT


def test_write_merges_foreign_permission_request_handlers(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    foreign = {
        "type": "command",
        "command": "someone-elses-tool.exe",
        "commandWindows": "someone-elses-tool.exe",
    }
    original = {
        "version": 7,
        "hooks": {
            CODEX_HOOK_EVENT: [
                {"matcher": "Bash", "hooks": [foreign]},
            ],
            "SessionStart": [{"hooks": []}],
        },
    }
    _write_config(path, original)

    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is True, result
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["version"] == 7
    assert written["hooks"]["SessionStart"] == original["hooks"]["SessionStart"]
    groups = written["hooks"][CODEX_HOOK_EVENT]
    assert any(group.get("matcher") == "Bash" and group["hooks"] == [foreign]
               for group in groups)
    assert codex_relay_script(path) == SCRIPT


def test_write_keeps_our_group_index_stable(tmp_path: Path) -> None:
    """授信 key 含 group/handler 索引；更新不能把旧 key 挪到别人的 hook 上。"""
    path = tmp_path / "hooks.json"
    old = build_config(script=Path("C:/tools/old/codex_hook_relay.py"), port=PORT)
    foreign_group = {"matcher": "Bash", "hooks": [
        {"type": "command", "command": "foreign-tool.exe"}]}
    old["hooks"][CODEX_HOOK_EVENT].append(foreign_group)
    _write_config(path, old)
    before = hook_trust_key(path)

    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is True, result
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["hooks"][CODEX_HOOK_EVENT][1] == foreign_group
    assert hook_trust_key(path) == before
    assert codex_relay_script(path) == SCRIPT


def test_mixed_group_keeps_foreign_and_trust_indices(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    foreign = {"type": "command", "command": "foreign-tool.exe"}
    old = build_config(script=Path("C:/tools/old/codex_hook_relay.py"), port=PORT)
    mixed = old["hooks"][CODEX_HOOK_EVENT][0]
    mixed["hooks"].insert(0, foreign)
    later = {"matcher": "Bash", "hooks": [foreign]}
    old["hooks"][CODEX_HOOK_EVENT].append(later)
    _write_config(path, old)
    before = hook_trust_key(path)

    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is True, result
    written = json.loads(path.read_text(encoding="utf-8"))
    groups = written["hooks"][CODEX_HOOK_EVENT]
    assert len(groups) == 2
    assert groups[0]["hooks"][0] == foreign
    assert groups[1] == later
    assert hook_trust_key(path) == before


def test_write_rejects_nonstandard_json_constants(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text('{"hooks": {}, "x": NaN}', encoding="utf-8")
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is False
    assert "非标准 JSON" in result["reason"]
    assert path.read_text(encoding="utf-8") == '{"hooks": {}, "x": NaN}'


def test_write_rejects_foreign_handler_without_command(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {CODEX_HOOK_EVENT: [
        {"matcher": "*", "hooks": [
            {"type": "command", "commandWindows": "foreign.exe"}]}]}})
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is False
    assert "缺 command" in result["reason"]


def test_write_aborts_when_backup_fails(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {}})
    monkeypatch.setattr(codex_hooksetup, "_backup", lambda *_args: None)
    result = write_config(path, build_config(script=SCRIPT, port=PORT),
                          backup_dir=tmp_path / "backups")
    assert result["ok"] is False
    assert "备份失败" in result["reason"]
    assert json.loads(path.read_text(encoding="utf-8")) == {"hooks": {}}


def test_i18n_codex_hook_description_matches_merge_behavior() -> None:
    root = Path(__file__).resolve().parents[1]
    zh = json.loads((root / "i18n" / "zh-CN.json").read_text(encoding="utf-8"))
    en = json.loads((root / "i18n" / "en.json").read_text(encoding="utf-8"))
    assert "合并" in zh["entry.codex_hook_install.description"]
    assert "保留其他 hook" in zh["entry.codex_hook_install.description"]
    assert "Merges" in en["entry.codex_hook_install.description"]
    assert "preserving other hooks" in en["entry.codex_hook_install.description"]


def test_write_aborts_if_file_changes_during_install(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "hooks.json"
    _write_config(path, {"hooks": {"SessionStart": [{"hooks": []}]}})
    changed = '{"hooks": {}}  # changed by user during install\n'
    real_fsync = os.fsync

    def fsync_then_change(fd: int) -> None:
        real_fsync(fd)
        path.write_text(changed, encoding="utf-8")

    monkeypatch.setattr(os, "fsync", fsync_then_change)
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is False
    assert "装配期间被修改" in result["reason"]
    assert path.read_text(encoding="utf-8") == changed


def test_write_refuses_to_overwrite_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("{ 这不是 json", encoding="utf-8")
    backups = tmp_path / "backups"
    result = write_config(path, build_config(script=SCRIPT, port=PORT),
                          backup_dir=backups)
    assert result["ok"] is False
    assert "拒绝覆盖" in result["reason"]
    assert result["backup"] is not None
    assert Path(result["backup"]).read_text(encoding="utf-8") == "{ 这不是 json"
    assert path.read_text(encoding="utf-8") == "{ 这不是 json"


def test_write_handles_pathological_json_without_crashing(tmp_path: Path) -> None:
    path = tmp_path / "hooks.json"
    path.write_text("[" * 2000 + "]" * 2000, encoding="utf-8")
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is False

    path.write_text('{"hooks": {}, "x": "\\ud800"}', encoding="utf-8")
    result = write_config(path, build_config(script=SCRIPT, port=PORT))
    assert result["ok"] is False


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


# ── 5. 授信探测（2026-11-30） ─────────────────────────────────────────
#
# 授信记录在 `~/.codex/config.toml` 的 `[hooks.state]` 下，键形如
# `<hooks.json 路径>:<事件>:<matcher 序号>:<handler 序号>`，值带
# `trusted_hash = "sha256:…"`。本机实测形状：
#
#     [hooks.state.'C:\fixture\codex\hooks.json:permission_request:0:0']
#     trusted_hash = "sha256:deadbeef…"
#
# 2026-11-30：算法已从 Codex 0.162.1 源码查明并在本机记录上验中，
# 所以这里精确比较 key + hash，不再只判"有没有为我们这个文件授过信"。
# 这条同时钉住一键授信：用户点「装配并授信」后，插件自己写对这条记录。


def _config(home: Path, *, body: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(body, encoding="utf-8")


def test_trust_is_untrusted_when_nothing_was_ever_granted(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    _config(home, body="[tui]\nwhatever = 1\n")
    assert trust_state(hooks) == "untrusted", (
        "config.toml 在、但 [hooks.state] 一条都没有——明确是没授信")

    _config(home, body="[hooks.state]\n")
    assert trust_state(hooks) == "untrusted"


def test_trust_is_trusted_when_our_file_is_recorded(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    # 键的第一段就是 hooks.json 的路径（本机实测的形状）。
    # **Windows 路径自带冒号**（`C:\…`），所以这条同时也是那个坑的回归：
    # 第一版按 `":"` 切第一段，只会得到 `"C"`，于是 Windows 上永远 untrusted。
    _config(home, body=(
        "[hooks.state]\n"
        f"[hooks.state.'{hook_trust_key(hooks)}']\n"
        f'trusted_hash = "{hook_trust_hash(hooks)}"\n'))
    assert trust_state(hooks) == "trusted"


def test_trust_does_not_match_a_path_that_only_starts_the_same(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    r"""`…\hooks.json.bak` 授过信不算 `…\hooks.json` 授过信。

    前缀匹配必须要求紧随其后就是那个分隔冒号，否则一个备份文件的授信
    会让真正的配置文件显示"已授信"——用户漏掉按 `t`，审批静默不走我们。
    """
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    _config(home, body=(
        "[hooks.state]\n"
        f"[hooks.state.'{hooks}.bak:permission_request:0:0']\n"
        'trusted_hash = "sha256:deadbeef"\n'))
    assert trust_state(hooks) == "untrusted"


def test_trust_ignores_entries_for_other_files(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """别人授过信不算我们的——按键的路径段认，不按键在不在。"""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    _config(home, body=(
        "[hooks.state]\n"
        "[hooks.state.'C:/somewhere/else/hooks.json:"
        "permission_request:0:0']\n"
        'trusted_hash = "sha256:deadbeef"\n'))
    assert trust_state(hooks) == "untrusted"


def test_trust_key_is_case_sensitive_like_codex(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Codex 的 key 比较大小写敏感——Windows 文件系统不敏感，但它的记录敏感。

    源码 ``hooks/src/lib.rs`` 明确不做大小写折叠。我们若擅自折叠，
    用户手改过大小写的记录会被误判成已授信。
    """
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    text = str(hooks)
    flipped = text[:1].lower() + text[1:] if text[:1].isalpha() else text
    _config(home, body=(
        "[hooks.state]\n"
        f"[hooks.state.'{flipped}:permission_request:0:0']\n"
        'trusted_hash = "sha256:deadbeef"\n'))
    assert trust_state(hooks) == "untrusted"


def test_trust_is_unknown_when_the_config_cannot_be_read(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """读不出就是不知道——**不许渲染成"已授信"**。

    unknown 与 untrusted 是两件事：前者是"没有证据"，后者是"有证据说没有"。
    把前者当成后者会多劝人按一次 t（可接受），反过来会让人漏掉那一步。
    """
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))

    # 没有 config.toml
    assert trust_state(hooks) == "unknown"
    # 有，但不是合法 TOML
    _config(home, body="[hooks.state\n这不是 toml")
    assert trust_state(hooks) == "unknown"
    # 有、合法，但 [hooks.state] 不是表
    _config(home, body="[hooks]\nstate = 42\n")
    assert trust_state(hooks) == "unknown"


def test_status_carries_the_probed_trust(tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """`ready` 之外要带 `trust`——装好不等于能用。"""
    home = tmp_path / "codex"
    hooks = home / "hooks.json"
    plugin_dir = Path(__file__).resolve().parents[1]
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    script = installed_codex_relay_path(data_dir)
    for name in (CODEX_RELAY_SCRIPT_NAME, CC_RELAY_SCRIPT_NAME):
        (data_dir / name).write_bytes((plugin_dir / name).read_bytes())
    _write_config(hooks, build_config(script=script, port=PORT))
    # 有一份 config.toml、但没为我们授信 → untrusted。
    # （没有 config.toml 是 unknown，那是"没有证据"，与"有证据说没有"两回事。）
    _config(home, body="[tui]\nwhatever = 1\n")
    monkeypatch.setenv("CODEX_HOME", str(home))

    result = status(config_path=hooks, data_dir=data_dir,
                    plugin_dir=plugin_dir)
    assert result["state"] == "ready", result
    assert result["trust"] == "untrusted"


# ── 6. 一键授信（2026-11-30） ─────────────────────────────────────────

def test_hook_trust_hash_matches_a_fixed_codex_vector(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """固定合成向量：算法必须逐字复现 Codex 0.162.1 的哈希。"""
    import os
    if os.name != "nt":
        pytest.skip("这条向量是 Windows commandWindows 形状")
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    config = {
        "hooks": {
            "PermissionRequest": [{
                "matcher": "*",
                "hooks": [{
                    "type": "command",
                    "command": "python3 fake",
                    "commandWindows": 'python "C:\\fixture\\codex\\hooks\\codex_hook_relay.py" 48921 --marker neko-deskmate-approval-relay',
                    "timeout": 600,
                    "onFailure": "continue",
                    "statusMessage": "fixture",
                }],
            }],
        },
    }
    _write_config(hooks, config)
    assert hook_trust_hash(hooks) == (
        "sha256:f59a7159082ad9f4bf86ce81888a61145310a777cf472a87de8e2ed05272d8c0")
    assert hook_trust_key(hooks).endswith(":permission_request:0:0")


def test_grant_trust_appends_a_record_and_preserves_comments(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """没有记录就追加；用户别的配置与注释一个字不动。"""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    original = "# keep this comment\n[tui]\nwhatever = 1\n"
    _config(home, body=original)
    backups = tmp_path / "backups"

    result = grant_trust(hooks, backup_dir=backups)
    assert result["ok"] is True, result
    assert result["requires_restart"] is True
    assert Path(result["backup"]).read_text(encoding="utf-8") == original
    written = (home / "config.toml").read_text(encoding="utf-8")
    assert written.startswith(original)
    assert hook_trust_key(hooks) in written
    assert hook_trust_hash(hooks) in written
    assert trust_state(hooks) == "trusted"


def test_grant_trust_updates_an_existing_record_in_place(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """记录已存在但 hash 旧了 → 改那一行，不新增第二张表。"""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    key = hook_trust_key(hooks)
    _config(home, body=(
        "# before\n[hooks.state]\n"
        f"[hooks.state.'{key}']\n"
        'trusted_hash = "sha256:old"  # keep inline\n'
        "[tui]\nwhatever = 1\n"))
    result = grant_trust(hooks)
    assert result["ok"] is True, result
    written = (home / "config.toml").read_text(encoding="utf-8")
    assert written.count(f"[hooks.state.'{key}']") == 1
    assert hook_trust_hash(hooks) in written
    assert "# keep inline" in written
    assert "[tui]\nwhatever = 1" in written
    assert trust_state(hooks) == "trusted"


def test_grant_trust_is_idempotent(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    _config(home, body="[tui]\nwhatever = 1\n")
    first = grant_trust(hooks)
    once = (home / "config.toml").read_bytes()
    second = grant_trust(hooks)
    twice = (home / "config.toml").read_bytes()
    assert first["ok"] and second["ok"]
    assert once == twice, "第二次授信不该改文件"
    assert trust_state(hooks) == "trusted"


def test_grant_trust_refuses_invalid_toml(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """用户的 config.toml 已经坏了 → 拒绝写入，不能越写越坏。"""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    broken = "[hooks.state\n这不是 toml"
    _config(home, body=broken)
    result = grant_trust(hooks)
    assert result["ok"] is False
    assert "不是合法 TOML" in result["reason"]
    assert (home / "config.toml").read_text(encoding="utf-8") == broken


def test_trust_becomes_untrusted_after_the_hook_content_changes(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """授信绑内容：改一个参与哈希的字段就从 trusted 变 untrusted。"""
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    hooks = home / "hooks.json"
    _write_config(hooks, build_config(script=SCRIPT, port=PORT))
    assert grant_trust(hooks)["ok"] is True
    assert trust_state(hooks) == "trusted"
    config = build_config(script=SCRIPT, port=PORT + 1)
    _write_config(hooks, config)
    assert trust_state(hooks) == "untrusted"
