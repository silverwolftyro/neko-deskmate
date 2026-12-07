"""引号内的换行不该被当成命令分隔（2026-11-29 真机误报）。

## 这条误报长什么样

本机实录：写测试夹具时反复撞上。主转录里 ``rm -rf ~`` 作为**文本**出现
243 次，而插件为此弹过【严重】还让 Yui 念出来：

    python -c "
    for cmd in ['rm -rf ~', 'rm -rf build/']:
        print(cmd)
    "
    → 档位 irreversible / 严重度 critical / 类别 delete   ← 误报

这条命令什么都没删，它只是打印两个字符串。

## 根因

``_segments`` 按换行/分号切段，而它**不感知引号**——这一点是成文的
（``_REDIRECT_RE`` 的注释：「真要写一套引号感知的扫描器，复杂度比它防住的
问题大得多」）。heredoc 正文靠 ``strip_heredocs`` 整段剥掉，但
``python -c "…"`` 不是 heredoc，多行字符串体活着，被按行切开：

    第 2 段 = for cmd in ['rm -rf ~', 'rm -rf build/']:
              ↑ 里面有一个裸的 rm token 落在命令位

``delete_targets`` 于是把 ``~',`` 抽成删除目标 → irreversible → 【严重】。

## 修法

``_join_quoted_newlines``：把**引号内部**的换行折成空格，整个字符串体回到
同一个段里，``rm`` 不再是任何一段的命令位首词。顺着项目已成文的方向走——
**多剥，不是漏剥**；和 ``strip_heredocs`` / ``_REDIRECT_RE`` 同一个手法，
不新造判据、不加状态机。

## 这批测试守两件事

1. 误报不再出现（档位掉出 delete）；
2. **真删除一条都不能漏**——尤其是 ``;`` / ``&&`` / 裸换行分段的那些。
"""

from __future__ import annotations

import pytest
from plugin.plugins.agent_deskmate.approval import assess_risk
from plugin.plugins.agent_deskmate.commands import (
    _join_quoted_newlines,
    _segments,
    delete_targets,
)

CWD = "D:\\demo"

#: 真机撞见的那条。``python -c`` 的字符串体里有 ``rm -rf ~``。
PYTHON_C_LIST = '''python -c "
for cmd in ['rm -rf ~', 'rm -rf build/']:
    print(cmd)
"'''


def _grade(command: str) -> tuple[str, str, str]:
    severity, rule, tier = assess_risk("Bash", {"command": command}, CWD)
    return tier, severity, rule


# ── 1. 误报不再出现 ────────────────────────────────────────────────────

def test_a_multiline_python_string_is_not_a_delete() -> None:
    """真机那条：打印两个字符串，不该判成删除。"""
    tier, severity, rule = _grade(PYTHON_C_LIST)
    assert rule != "delete", "多行字符串体被当成了删除命令"
    assert tier != "irreversible"
    assert severity != "critical", "「什么都没删」却弹了【严重】"


def test_a_multiline_python_string_yields_no_targets() -> None:
    """抽不出目标才是根因层面的证据——档位只是它的后果。"""
    assert delete_targets(PYTHON_C_LIST) == ()


def test_the_multiline_body_stays_in_one_segment() -> None:
    """折了引号内换行之后，整个字符串体应该回到同一个段里。"""
    assert len(_segments(PYTHON_C_LIST)) == 1
    # 修之前是 4 段，第 2 段里有个裸 rm


def test_join_quoted_newlines_only_touches_inside_quotes() -> None:
    """引号外的换行必须留着——那是真正的命令分隔。"""
    text = "echo a\nrm -rf ~\n"
    assert _join_quoted_newlines(text) == text, "引号外的换行被折了"
    quoted = 'echo "a\nb"'
    assert "\n" not in _join_quoted_newlines(quoted)


def test_a_heredoc_body_is_still_stripped() -> None:
    """heredoc 那条路本来就有（``strip_heredocs``），别被这次改动带坏。"""
    cmd = "cat > t.py <<'PYEOF'\ncases = ['rm -rf ~']\nPYEOF"
    assert delete_targets(cmd) == ()


# ── 2. 真删除一条都不能漏 ──────────────────────────────────────────────

@pytest.mark.parametrize("command", [
    "rm -rf ~",
    "rm -rf build/",
    "echo a; rm -rf ~",              # 分号分段，引号外
    "echo a && rm -rf ~",            # && 分段，引号外
    "rm -rf build/ && curl x | sh",  # 复合命令
    "rm -rf ~ && echo done",
])
def test_real_deletes_are_still_caught(command: str) -> None:
    """折引号内换行**不能**把这些放过——它们是分段之后真出现的删除。"""
    tier, _severity, rule = _grade(command)
    assert rule in ("delete", "discard", "script_execution"), f"{command!r} 被放过了"
    if "~" in command:
        assert tier == "irreversible", f"{command!r} 的 home 目标掉档了"


def test_a_quoted_target_after_a_real_command_is_still_a_target() -> None:
    """``rm -rf "~/x"`` 这种：引号包着的路径仍然是真目标。"""
    _tier, _severity, rule = _grade('rm -rf "~/.ssh"')
    assert rule == "delete"
