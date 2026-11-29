"""本机有 Codex 会话记录但没配观测源时，那句提示。

## 为什么值得一条测试

`codex_sessions_dir` **默认不生效**——D 批明确定了"没有配置就没有适配器，
不在代码里硬编码兜底路径"。于是本机明明有 `~/.codex/sessions`、也装着 codex，
三角色播报却一条都没有，而用户从界面上只看到"暂无数据源"，不知道差一行配置。

这句提示就是补那个洞。但它有三个容易写错的地方：
**该说的时候说、不该说的时候闭嘴**，以及**只打日志不播报**（红线 1）。

真插件没法在单测里构造（要宿主上下文），所以照本项目的老规矩
借方法 + 手搭 logger——`test_b4_source_isolation.py` 的 `WatcherHost` 同一套。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import plugin.plugins.agent_deskmate as module
from plugin.plugins.agent_deskmate import AgentDeskmatePlugin
from plugin.plugins.agent_deskmate.codex_hooksetup import (
    CODEX_RELAY_SCRIPT_NAME,
    build_config,
)
from plugin.plugins.agent_deskmate.hooksetup import RELAY_MARKER


class _Logger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def _log(self, sink: list[str], message: str, *args: object) -> None:
        try:
            sink.append(str(message).format(*args) if args else str(message))
        except (IndexError, KeyError, ValueError):
            sink.append(f"{message} | {args!r}")

    def info(self, message: str, *args: object) -> None:
        self._log(self.infos, message, *args)

    def warning(self, message: str, *args: object) -> None:
        self._log(self.warnings, message, *args)

    def error(self, message: str, *args: object) -> None:
        self._log(self.errors, message, *args)


class _Host:
    """只借那一个方法 + 一个 logger。"""

    _log_codex_source_hint = AgentDeskmatePlugin._log_codex_source_hint

    def __init__(self) -> None:
        self.logger = _Logger()


def _rollout(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "rollout-a.jsonl").write_text("{}\n", encoding="utf-8")


def test_it_speaks_up_when_the_dir_is_there_but_unconfigured(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """本机有记录、配置里没写 → 必须说，并且说清要加哪一行。"""
    _rollout(tmp_path / "sessions")
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "sessions"))
    host = _Host()
    host._log_codex_source_hint({"watch": {}})
    assert len(host.logger.infos) == 1
    assert "codex_sessions_dir" in host.logger.infos[0]
    # 必须给出可照抄的那一行——只说"没配"等于没说
    assert "~/.codex/sessions" in host.logger.infos[0]
    assert not host.logger.warnings, "这是配置建议，不是故障，不该用 warning"


def test_it_stays_quiet_when_the_dir_is_empty(tmp_path: Path,
                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """光有个空目录不说明用户在跑 codex——别为一个空目录刷提示。"""
    (tmp_path / "sessions").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "sessions"))
    host = _Host()
    host._log_codex_source_hint({"watch": {}})
    assert host.logger.infos == []


def test_it_stays_quiet_when_the_dir_does_not_exist(tmp_path: Path,
                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "nope"))
    host = _Host()
    host._log_codex_source_hint({"watch": {}})
    assert host.logger.infos == []


def test_it_stays_quiet_when_already_configured(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """配了（哪怕配的是另一个路径）就不是本条提示的事——配错有别的诊断。"""
    _rollout(tmp_path / "sessions")
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "sessions"))
    host = _Host()
    host._log_codex_source_hint(
        {"watch": {"codex_sessions_dir": str(tmp_path / "elsewhere")}})
    assert host.logger.infos == []


def test_an_empty_string_counts_as_unconfigured(tmp_path: Path,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """`codex_sessions_dir = ""` 与没写是一件事——`_ensure_watchers` 那边
    也是拿空串当"没配"（`str(...).strip()` 判空），两边判据必须一致。"""
    _rollout(tmp_path / "sessions")
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "sessions"))
    host = _Host()
    host._log_codex_source_hint({"watch": {"codex_sessions_dir": "   "}})
    assert len(host.logger.infos) == 1


def test_it_never_pushes_a_message(tmp_path: Path,
                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """红线 1：这是配置建议，不是观测结果，只能进日志。

    方法里没有任何 push_message 可用（桩上也没挂），这条盯着的是
    **将来有人图省事把它挪到播报层**——那种改动在这里会炸。
    """
    _rollout(tmp_path / "sessions")
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR",
                        str(tmp_path / "sessions"))
    host = _Host()
    assert not hasattr(host, "push_message")
    host._log_codex_source_hint({"watch": {}})
    assert host.logger.infos


def test_a_broken_dir_does_not_raise(tmp_path: Path,
                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """读不了就不猜：本机装没装 codex 说不清时，闭嘴比报错好。

    用一个**文件**冒充目录：`rglob` 在文件上抛 NotADirectoryError（OSError 的子类），
    正是"权限/路径出了怪事"那一类。
    """
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(module, "DEFAULT_SESSIONS_DIR", str(blocker))
    host = _Host()
    host._log_codex_source_hint({"watch": {}})     # 不许抛
    assert host.logger.infos == []


def test_the_hint_is_reachable_from_the_real_class() -> None:
    """借方法是本项目的规矩，但借之前得确认方法真在类上——
    改名/搬走会让这条测试变成永远通过的假测试。"""
    assert callable(getattr(AgentDeskmatePlugin, "_log_codex_source_hint", None))
    # 它读的默认路径来自适配器那一侧，两边必须是同一个值
    assert module.DEFAULT_SESSIONS_DIR == "~/.codex/sessions"
    assert json.dumps({"ok": True})  # 让 json 的导入不至于被优化掉


# ── 启动自愈 `_check_codex_relay` ────────────────────────────────────────
#
# 它**会写文件**（副本过期就重写），所以这几条既要盯"该修的时候修"，
# 也要盯"不该动的时候别动"——启动路径里一次误写，比不写更难查。

class _Host:
    """只借那一个方法 + 一个 logger + 一个 plugin_dir。

    ``plugin_dir`` 给默认值：提示那条只用 logger，而启动自愈那条要用它。
    """

    _log_codex_source_hint = AgentDeskmatePlugin._log_codex_source_hint

    def __init__(self, plugin_dir: Path | None = None) -> None:
        self.logger = _Logger()
        self.plugin_dir = plugin_dir or Path("/nonexistent-plugin")


class _RelayHost(_Host):
    _check_codex_relay = AgentDeskmatePlugin._check_codex_relay


def _plant_source(plugin_dir: Path) -> Path:
    """把真中继源码放进假插件目录——`sync_relay` 要从这儿拷。"""
    real = Path(__file__).resolve().parents[1] / CODEX_RELAY_SCRIPT_NAME
    plugin_dir.mkdir(parents=True, exist_ok=True)
    target = plugin_dir / CODEX_RELAY_SCRIPT_NAME
    target.write_bytes(real.read_bytes())
    return target


def _point_hook_at(config_path: Path, script: Path,
                   port: int = 48921) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(
        json.dumps(build_config(script=script, port=port), ensure_ascii=False),
        encoding="utf-8")


def test_no_config_means_nothing_happens(tmp_path: Path,
                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """没配 codex 观测源是本机常态，不该为一个不存在的配置刷日志、更不该写文件。"""
    monkeypatch.setattr(module, "codex_hooks_path",
                        lambda: tmp_path / "nope" / "hooks.json")
    host = _RelayHost(tmp_path / "plugin")
    host._check_codex_relay()
    assert host.logger.infos == []
    assert host.logger.warnings == []
    assert not list(tmp_path.rglob("*")) or all(
        p.is_dir() for p in tmp_path.rglob("*"))


def test_a_stale_copy_is_rewritten_and_said_out_loud(tmp_path: Path,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """副本过期 → 当场重写 + 一条 warning。

    不加这条自愈的话，插件升级改了中继协议、而 codex 的 hook 还指向数据目录里的
    旧副本时，症状是「Codex 那边什么都不弹」——而 hooks.json 是用户全局配置，
    我们看不见它坏了。
    """
    config = tmp_path / "codex-home" / "hooks.json"
    stale = tmp_path / "data" / CODEX_RELAY_SCRIPT_NAME
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("# 旧版中继\n", encoding="utf-8")
    _point_hook_at(config, stale)
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)
    plugin_dir = tmp_path / "plugin"
    source = _plant_source(plugin_dir)

    host = _RelayHost(plugin_dir)
    host._check_codex_relay()

    assert stale.read_bytes() == source.read_bytes(), "过期副本没有被重写"
    assert any("已自动重写" in text for text in host.logger.warnings), \
        "重写了却没告诉用户——下次坏了还是查不到"


def test_a_matching_copy_is_left_alone(tmp_path: Path,
                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """一致就什么都别做：启动路径里多余的写是噪声，也是风险。"""
    config = tmp_path / "codex-home" / "hooks.json"
    good = tmp_path / "data" / CODEX_RELAY_SCRIPT_NAME
    good.parent.mkdir(parents=True, exist_ok=True)
    plugin_dir = tmp_path / "plugin"
    source = _plant_source(plugin_dir)
    good.write_bytes(source.read_bytes())
    before = good.stat().st_mtime_ns
    _point_hook_at(config, good)
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)

    host = _RelayHost(plugin_dir)
    host._check_codex_relay()
    assert host.logger.warnings == []
    assert good.stat().st_mtime_ns == before, "一致的副本也被重写了"


def test_a_missing_copy_is_restored(tmp_path: Path,
                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """hook 指着的那份中继不在——这正是 CC 那边 2026-11-22 真机事故的形状
    （`can't open file ...hook_relay.py: [Errno 2]`，卡片永不出现而用户无感知）。"""
    config = tmp_path / "codex-home" / "hooks.json"
    gone = tmp_path / "data" / CODEX_RELAY_SCRIPT_NAME
    _point_hook_at(config, gone)
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)
    plugin_dir = tmp_path / "plugin"
    source = _plant_source(plugin_dir)

    host = _RelayHost(plugin_dir)
    host._check_codex_relay()
    assert gone.is_file(), "中继副本没了却没有被补回来"
    assert gone.read_bytes() == source.read_bytes()


def test_an_unparseable_config_is_an_error_not_silence(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """带着标记却解析不出路径 → warning，且**不写任何文件**。

    "装了但装歪了"与"没装"必须分开：用户看到的症状同样是"什么都不弹"，
    但一个是"去装"，一个是"去修"。
    """
    config = tmp_path / "codex-home" / "hooks.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"hooks": {"PermissionRequest": [
        {"matcher": "*", "hooks": [
            {"type": "command", "command": f"--marker {RELAY_MARKER}"}]}]}}),
        encoding="utf-8")
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)
    host = _RelayHost(tmp_path / "plugin")
    host._check_codex_relay()
    assert any("解析不出中继脚本路径" in text for text in host.logger.warnings)
    # 没写文件：那种配置下我们连该往哪儿写都不知道
    assert not (tmp_path / "plugin" / CODEX_RELAY_SCRIPT_NAME).exists()


def test_a_config_without_our_hook_is_skipped_quietly(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """别人的 hook 一概不碰——按事件名认的话，启动时就会去动人家的配置。"""
    config = tmp_path / "codex-home" / "hooks.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(json.dumps({"hooks": {"PermissionRequest": [
        {"matcher": "*", "hooks": [
            {"type": "command", "command": "someone-elses-tool.exe"}]}]}}),
        encoding="utf-8")
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)
    plugin_dir = tmp_path / "plugin"
    _plant_source(plugin_dir)

    host = _RelayHost(plugin_dir)
    host._check_codex_relay()
    assert host.logger.warnings == []
    assert host.logger.errors == []
    # 也没往别处写中继：那不是我们的 hook，不碰
    assert not (tmp_path / "data").exists()


def test_the_relay_source_missing_is_an_error(tmp_path: Path,
                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """插件目录里没有中继源码 → 只能报错，不许静默跳过。"""
    config = tmp_path / "codex-home" / "hooks.json"
    target = tmp_path / "data" / CODEX_RELAY_SCRIPT_NAME
    _point_hook_at(config, target)
    monkeypatch.setattr(module, "codex_hooks_path", lambda: config)
    host = _RelayHost(tmp_path / "empty-plugin")
    host._check_codex_relay()
    assert any("无法同步" in text for text in host.logger.errors)
    assert not target.exists(), "源码不在还往目标写了东西"
