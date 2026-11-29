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


class _Logger:
    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warnings: list[str] = []

    def info(self, message: str, *args: object) -> None:
        try:
            self.infos.append(str(message).format(*args) if args else str(message))
        except (IndexError, KeyError, ValueError):
            self.infos.append(f"{message} | {args!r}")

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(str(message).format(*args) if args else str(message))

    def error(self, message: str, *args: object) -> None:
        pass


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
