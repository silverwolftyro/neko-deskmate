"""``mine.roots`` 的归一化（`__init__._normalize_root`）。

2026-11-29 修的 bug：用户声明 ``C:\\`` 被静默存成 ``C:``，而
``os.path.abspath("C:")`` 的含义是"**进程当前所在驱动器上**的当前目录"，
不是 C 盘根——`events._under_any` 走的正是这条。于是同一份配置换个启动
目录就归到不同的盘里去：可能只匹配到一个子目录，也可能匹配整个 C:。

顺带 ``"/"`` 原来靠调用方的 ``or text`` 逃过归一化，原样存成 ``/``——
配置里于是有两种写法，正是这个函数要消灭的东西。
"""

from __future__ import annotations

import asyncio

from plugin.plugins.agent_deskmate import (
    MINE_ROOT_MAX_CHARS,
    MINE_ROOTS_MAX,
    AgentDeskmatePlugin,
    _normalize_root,
)


def test_a_drive_root_keeps_its_tail() -> None:
    """``C:\\`` 归一之后还是 ``C:\\``——去掉尾巴就换了含义。

    **不顺手改大小写**：这个函数只管分隔符，``c:\\`` 与 ``C:\\`` 是不是
    同一个根由 ``_under_any`` 那边的比较负责（Windows 路径大小写不敏感）。
    在这儿加一道 upper 就是把两件事搅在一起，将来改一头忘一头。
    """
    assert _normalize_root("C:\\") == "C:\\"
    assert _normalize_root("c:/") == "c:\\"
    assert _normalize_root("D:\\") == "D:\\"


def test_a_bare_slash_becomes_a_backslash() -> None:
    """"``/`` 与 ``\\`` 是同一个东西，存成一种，用户回来看不用猜。"""
    assert _normalize_root("/") == "\\"
    assert _normalize_root("\\") == "\\"


def test_forward_slashes_are_folded() -> None:
    assert _normalize_root("D:/projects/neko") == "D:\\projects\\neko"


def test_a_trailing_separator_on_a_real_path_is_dropped() -> None:
    """普通路径的尾巴照旧去掉——否则 ``D:\\a`` 与 ``D:\\a\\`` 是两条规则。"""
    assert _normalize_root("D:\\projects\\neko\\") == "D:\\projects\\neko"
    assert _normalize_root("D:\\projects\\neko\\\\") == "D:\\projects\\neko"


def test_a_relative_or_bare_name_is_untouched() -> None:
    """没有分隔符可折的，原样返回——不猜用户想表达什么。"""
    assert _normalize_root("neko") == "neko"
    assert _normalize_root("") == ""


class _Config:
    def __init__(self) -> None:
        self.values = {}

    async def set(self, key, value, timeout=0):
        self.values[key] = value


class _Logger:
    def info(self, message, *args):
        pass

    def error(self, message, *args):
        pass


def _host():
    host = object.__new__(AgentDeskmatePlugin)
    host.config = _Config()
    host.logger = _Logger()
    return host


def test_roots_entry_rejects_relative_and_non_list_values() -> None:
    host = _host()
    assert "绝对路径" in str(asyncio.run(host.settings_set_roots(["relative"])))
    assert "列表" in str(asyncio.run(host.settings_set_roots("D:\\demo")))
    assert host.config.values == {}


def test_roots_entry_enforces_count_and_length_limits(tmp_path) -> None:
    host = _host()
    too_many = [str(tmp_path / f"dir{index}") for index in range(MINE_ROOTS_MAX + 1)]
    assert "最多" in str(asyncio.run(host.settings_set_roots(too_many)))
    too_long = str(tmp_path / ("a" * MINE_ROOT_MAX_CHARS))
    assert "过长" in str(asyncio.run(host.settings_set_roots([too_long])))
    assert host.config.values == {}


def test_roots_entry_accepts_absolute_paths_and_normalizes(tmp_path) -> None:
    host = _host()
    result = asyncio.run(host.settings_set_roots([
        str(tmp_path / "demo") + "/", str(tmp_path / "demo"), "",
    ]))
    expected = _normalize_root(str(tmp_path / "demo"))
    assert host.config.values["agent_deskmate.mine.roots"] == [expected]
    assert "已保存" in str(result)
