"""审批卡片改版：主卡保留**简述**，同时显示有界的执行内容预览。

真机反馈的原话：「你那个只显示前 80 字有用吗？拉总结不是让你显示所有……
要看原始指令也不需要看这里，自己就回去他的 Agent 里面看这些指令了，
这里只要展示简述」。

于是主卡上删了两样东西：「命令共 N 字，只显示前 80 字」整句，以及认不出的
命令那几条**截断的原文**；补回来一样：目录行（照官方
``static/app/app-nekopower-ask.js`` 的 ``task-ask-cwd``——同一条命令在另一个
项目里做的是另一件事，所以目录必须挨着被批准的东西）。

**没被删的安全件**（这份测试真正守的东西）：

* 认不出的命令**既报数量也显示原文**，但明确标为暂未识别，
  数量就是 B3 的替身——不说"还有第二条"，用户就不知道有第二条；
* 认得的多段命令，动作行第一条与事实行重复所以收掉，**后面的留着**——
  那是 B3 的「没被描述的动作等于被默认批准」；
* ⚠️ 扫读标记、三个按钮、``<section>`` 开头，一个都不许丢。
"""

from __future__ import annotations

import re

from plugin.plugins.agent_deskmate.approval import (
    ACTION_APPROVE,
    ACTION_DENY,
    ACTION_EXPLAIN,
    build_card_html,
    build_explain_html,
    explain_request,
)

WD = r"D:\demo\proj"
_TAG_RE = re.compile(r"<[^>]+>")


def _visible(html: str) -> str:
    """剥掉标签后的可见文本——按钮文字、行文案都按这个断言。"""
    return _TAG_RE.sub("", html)


def _card(**overrides) -> str:
    """主卡 HTML。默认一条认得出来的删除命令，按需覆盖。"""
    base = dict(subject="claude-code", tool_summary="Bash: rm -rf ./build",
                session_id="800257f3", working_directory=WD,
                command="rm -rf ./build")
    base.update(overrides)
    return build_card_html(**base)


# ── 1. 「命令共 N 字」整句从主卡消失 ─────────────────────────────────────

def test_no_command_length_note_even_for_a_huge_command() -> None:
    """守「命令共 N 字，只显示前 80 字」整句不再回主卡。

    老实现摊的是我们的**显示限制**，不是这次操作，用户一眼就划过去；
    而它现在连前提都没了——主卡不再截断原文（认不得的只报数量），
    没有截断就没有这句话的必要。命令拉到 300 字也不许它回来。
    """
    long_command = "echo " + "x" * 300 + " && rm -rf a"
    html = _card(command=long_command)
    assert "命令共" not in html
    assert "尾部未显示" not in html
    # 长的那截原文也不在——它该整条待在「这是什么」里
    assert "x" * 300 not in html


def test_the_raw_text_is_visible_in_the_preview() -> None:
    """主卡必须让用户看见执行内容；未识别动作的事实不能被原文掩盖。"""
    html = _card(command="totally-unknown-tool --flag value")
    assert "totally-unknown-tool --flag value" in html
    assert "暂未识别出具体动作" in html


# ── 2. 认不出的命令：报数量，不摊原文 ───────────────────────────────────

def test_unknown_commands_are_reported_as_a_count_not_as_text() -> None:
    """两条都认不出 → 报数量、显示预览，并明确标为暂未识别。

    这句是 B3 的替身：数量必须报，不说"还有 2 条"，用户就不知道有第二条，
    而那第二条和他点的那一个"允许"绑在一起。
    """
    html = _card(command="foobar x && baz y")
    assert ("⚠️ 要运行 2 条命令，暂未识别出具体动作；"
            "先看下面要执行的内容，再点「这是什么」") in html
    assert 'class="act"' in html
    # 老实现的「未识别的命令：<原文>」整句不许回主卡
    assert "未识别的命令" not in html


def test_a_single_unknown_command_uses_the_singular() -> None:
    """N==1 时说「它」，不说「它们」——单复数别糊弄。"""
    html = _card(command="foobar x")
    assert ("⚠️ 要运行 1 条命令，暂未识别出具体动作；"
            "先看下面要执行的内容，再点「这是什么」") in html
    assert "要运行 2 条命令" not in html


def test_the_unknown_command_card_still_carries_the_scan_marker() -> None:
    """⚠️ 不许丢：它是"我们看不出这条要干什么"的扫读标记。

    换成纯文字句子，用户在按钮上方扫一眼时抓不到那个信号。
    """
    html = _card(command="foobar x && baz y")
    assert "⚠️" in html


def test_the_promised_raw_command_really_is_in_the_explain_card() -> None:
    """主卡说「原文在『这是什么』里」——这句承诺必须为真。

    不然就是把用户指去一个什么都没有的地方；复合命令的每个未知动作
    都要在 ``explain_request`` 的 ``does`` 字段里。
    """
    command = "foobar x && baz y"
    html = _card(command=command)
    assert "foobar x &amp;&amp; baz y" in html
    explain = explain_request(tool_name="Bash",
                              tool_summary=f"Bash: {command}",
                              working_directory=WD, rule="some_rule",
                              severity="warn", command=command,
                              session_id="800257f3", subject="claude-code")
    assert "foobar x" in explain["does"]
    assert "baz y" in explain["does"]
    assert "这条命令包含多个动作" in explain["does"]
    assert "foobar x &amp;&amp; baz y" in build_explain_html(explain)


# ── 3. 认得出的命令：一句人话简述 ───────────────────────────────────────

def test_a_known_command_gets_one_plain_language_fact_line() -> None:
    """认得出来的命令给一句人话简述（``class="fact"`` 那一行）。

    `rm -rf ./build` → 「删除目录及其全部内容：./build（…）」——
    用户要决策的是"这个删了要不要紧"，所以第一行是事实，不是档位名。
    """
    html = _card()
    assert 'class="fact"' in html
    assert "删除目录及其全部内容：./build" in _visible(html)
    # 简述里不出现内部词（档位名、规则名、L0 这类）
    for internal in ("critical", "warn", "L0", "L2", "RULE_"):
        assert internal not in html


# ── 4. 目录行回来了 ─────────────────────────────────────────────────────

def test_the_working_directory_line_is_back_on_the_card() -> None:
    """传了 ``working_directory`` 就一定有目录行，class 是 ``cwd``。

    照官方 ``task-ask-cwd``：同一条命令在另一个项目里做的是另一件事，
    所以目录是决策依据，必须挨着被批准的东西说。
    """
    html = _card()
    assert 'class="cwd"' in html
    assert f"在目录 {WD}" in _visible(html)


def test_no_working_directory_means_no_cwd_line() -> None:
    """传 None 就不编一行——空字段不占位（B7 原则，目录行照旧遵守）。"""
    html = _card(working_directory=None)
    assert 'class="cwd"' not in html
    assert "在目录" not in _visible(html)


# ── 5. 多段命令：重复的第一条收掉，后面的留着（B3 安全件） ──────────────

def test_later_actions_survive_but_the_duplicated_first_one_is_dropped() -> None:
    """`rm -rf a && git reset --hard`：留着「丢弃所有未提交的改动」，
    收掉与事实行重复的「删除目录及其全部内容 a」。

    事实行说的就是最危险那一段，所以动作行第一条是它的复读；老实现只在
    "只有一条动作"时收，于是多段命令卡上永远有一行是复读。但**后面的
    几条必须留着**——那是 B3 的「没被描述的动作等于被默认批准」，
    收掉它就等于把第二个动作偷偷批了。
    """
    html = _card(command="rm -rf a && git reset --hard")
    visible = _visible(html)
    assert "共 2 个动作" in visible
    assert "它要删除目录及其全部内容 a" in visible
    assert "它要丢弃所有未提交的改动" in visible


def test_a_single_segment_command_has_no_action_line_at_all() -> None:
    """单段命令时动作行整条不存在——事实行已经把它说完了。

    再列一条就是同一句话说两遍，正是 2026-11-30 要除掉的那种拥挤。
    """
    html = _card(command="git push --force origin main")
    assert 'class="act"' not in html
    assert 'class="fact"' in html


# ── 6. 结构与按钮：一个都不能少 ────────────────────────────────────────

def test_the_three_decision_buttons_are_all_present() -> None:
    """允许 / 拒绝 / 这是什么，三个按钮一个不能少。

    少一个就不是审批卡了——用户没有第三条路可走。
    """
    html = _card()
    assert f'data-neko-action="{ACTION_APPROVE}"' in html
    assert f'data-neko-action="{ACTION_DENY}"' in html
    assert f'data-neko-action="{ACTION_EXPLAIN}"' in html
    visible = _visible(html)
    for label in ("允许", "拒绝", "这是什么"):
        assert label in visible


def test_the_card_still_starts_with_a_section_tag() -> None:
    """卡片仍以 ``<section>`` 开头——CARD_CSS 靠 ``section`` 选样式。"""
    assert _card().startswith("<section>")
