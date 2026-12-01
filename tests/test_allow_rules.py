"""「这件事里都允许」/「始终允许」的规则表（0.6.26；2026-11-28 A 修复扩充）。

## 这批测试的重点是**那道墙**

四条按钮里，「只这一次」什么都不记，「这件事里都允许」和「始终允许」
会记规则——而规则意味着**下次不问了**。所以这批测试的大头不是"记不记"，
是"什么不许记"：

1. **irreversible 类永不进表。** `~` / 盘根 / 系统目录 / 工作区外 /
   无界通配符 / `.git`——点十次「始终允许」也只是那一次放行，下一次照旧问。
   这是这个项目已成文的一条：「高风险永远呈现」，以及用户自己的
   「真正的严重警告需要有真实性」。
2. **键里不放原始命令。** 命令可能含密钥；而且每条都不一样，拿它当键
   等于规则永远命不中。
3. **认不出目标就不建规则。** 宁可多问一次，不可悄悄放行一次。
4. **复合命令不建规则。** 用户授权的是前半截，命中规则时放行的是整条。
5. **键带工作目录。** 不带就跨项目生效。

## 2026-11-28 A 修复之前，这批测试漏了什么

键只取第一个删除段的第一个目标，而测试只测了"不同目标 → 不同键"——
`rm -rf build/` 与 `rm -rf dist/` 两条，成立。但**同一个目标的更多写法**
一条都没测，于是下面这些全部悄悄放行：

    rm -rf build/ src/            第二个目标被忽略
    rm -rf build/ && curl x | sh  第二段的词典事实从未参与判定
    rm -rf build/ && git push -f  同上

现在这些都在下面钉着。
"""

from __future__ import annotations

import sys
import threading
from types import SimpleNamespace

import pytest

from plugin.plugins.agent_deskmate.allowrules import (
    SCOPE_ALWAYS,
    SCOPE_SESSION,
    AllowRules,
    rule_key,
)
from plugin.plugins.agent_deskmate.approval import (
    APPROVE_ALLOW,
    DECIDED_BY_EXPIRED,
    DECIDED_BY_RULE,
    ApprovalGateway,
    assess_risk,
)

RECOVERABLE = "recoverable"
IRREVERSIBLE = "irreversible"

CWD = r"D:\work\proj"
OTHER_CWD = r"D:\work\other"


def _key(command, *, action_class=RECOVERABLE, working_directory=CWD):
    return rule_key(command, action_class=action_class,
                    working_directory=working_directory)


# ── 1. 键怎么来 ────────────────────────────────────────────────────────

def test_same_shape_makes_the_same_key() -> None:
    assert _key("rm -rf build/") == _key("rm -rf build/")


def test_different_targets_make_different_keys() -> None:
    """`build/` 与 `dist/` 是两条规则——窄是故意的。"""
    assert _key("rm -rf build/") != _key("rm -rf dist/")


def test_the_key_holds_no_raw_command() -> None:
    """键里不许有原始命令：可能含密钥，而且每条都不一样，当键等于命不中。"""
    key = _key("rm -rf build/")
    assert "rm -rf" not in repr(key)
    # 目标在，那是它该有的信息。注意是**归一化后**的形式（尾部分隔符被
    # ``_norm`` 折掉了）——所以 `rm -rf build/` 与 `rm -rf build` 是同一
    # 条规则，那是同一个目录，不是变宽。
    assert "build" in repr(key)


def test_a_key_that_cannot_be_built_is_none() -> None:
    """认不出要动什么 → 建不出规则 → 调用方按"要问"处理。

    宁可多问一次，不可悄悄放行一次。
    """
    assert _key("git status") is None


@pytest.mark.parametrize("command", [
    'rm -rf "build',
    'rm -rf build"',
    "rm -rf `build",
])
def test_unclosed_syntax_never_creates_an_allow_rule(command: str) -> None:
    assert _key(command) is None


# ── 2. 那道墙：irreversible 永不进表 ─────────────────────────────────

@pytest.mark.parametrize("command", [
    "rm -rf ~",
    "rm -rf $HOME",
    "rm -rf /",
    "rm -rf D:/",
    "rm -rf C:/Windows/System32",
    "rm -rf ../*",
    "rm -rf *",
    "rm -rf .git",
    "rm -rf .git/objects",
    "rm -rf foo/.git",
    "rm -rf ~/.ssh",
])
def test_irreversible_class_never_gets_a_key(command: str) -> None:
    """墙在 ``rule_key`` 里，不在调用方——放一处，漏一处也不会放危险动作进去。"""
    assert _key(command, action_class=IRREVERSIBLE) is None


def test_clicking_always_allow_ten_times_still_asks_next_time() -> None:
    """点十次「始终允许」也只是那一次放行。

    这条是端到端的那道墙：grant 十次，下一次照样命中不了。
    """
    rules = AllowRules()
    key = _key("rm -rf ~", action_class=IRREVERSIBLE)
    assert key is None
    for _ in range(10):
        rules.grant(key, SCOPE_ALWAYS, agent="a", session="s") \
            if key is not None else None
    assert rules.hit(None, agent="a", session="s") is None
    assert len(rules) == 0


# ── 3. A 修复：一条命令删 N 处 / 复合命令 / 跨项目 ────────────────────
#
# 这一整节 2026-11-28 之前**不存在**。深审 A 条的原文：
# 「用户在 HUD 对 rm -rf build/ 点一次『始终允许』，规则键只剩
#  （动作=删目录，目标= build/）。之后 rm -rf build/ src/ 、
#   rm -rf build/ && curl x | sh 都会命中规则，不弹卡片，只发一条通知。」

@pytest.mark.parametrize("command", [
    "rm -rf build/ src/",              # 第二个目标被忽略
    "rm -rf build/ src/ dist/",        # 三个目标，只允许过一个
    "rm -rf build/ && curl x | sh",    # 任意代码执行
    "rm -rf build/ && git push -f",    # 覆盖远端历史
    "rm -rf build/ && git reset --hard",
    "rm -rf build/ | xargs rm",        # 管道：两份删除
    "rm -rf build/; rm -rf src/",      # 分号：两段
    "rm -rf build/ && rm -rf ~",       # 后半截是不可恢复的
])
def test_a_wider_command_never_matches_the_narrower_rule(command: str) -> None:
    """对 `rm -rf build/` 点过「始终允许」之后，这些一条都不许命中。

    这是 A 条的回归：原来的键只取第一个删除段的第一个目标，
    于是上面每一条都静默放行、只发一条通知。
    """
    rules = AllowRules()
    granted = _key("rm -rf build/")
    assert granted is not None
    assert rules.grant(granted, SCOPE_ALWAYS, agent="claude-code",
                       session="s1") is True
    assert rules.hit(_key(command), agent="claude-code", session="s1") is None


def test_all_targets_go_into_the_key() -> None:
    """多目标命令的键必须含**全部**目标——少一个就等于多允许一个。"""
    key = _key("rm -rf build/ src/")
    assert key is not None
    assert len(key.targets) == 2
    assert _key("rm -rf build/ src/") == _key("rm -rf src/ build/"), \
        "同一组目标就是同一条授权，与书写顺序无关"
    assert _key("rm -rf build/ src/") != _key("rm -rf build/")
    assert _key("rm -rf build/ src/") != _key("rm -rf build/ dist/")


def test_compound_commands_get_no_key_at_all() -> None:
    """复合命令不够格建规则——授权的那一下和放行的那一下不是同一件事。"""
    for command in ("rm -rf build/ && curl x | sh",
                    "rm -rf build/; rm -rf src/",
                    "rm -rf build/ | xargs rm"):
        assert _key(command) is None, command


def test_the_same_target_in_another_project_is_a_different_rule() -> None:
    """键带工作目录：A 项目点过，B 项目里同名的 build/ 照旧问。"""
    rules = AllowRules()
    rules.grant(_key("rm -rf build/"), SCOPE_ALWAYS,
                agent="claude-code", session="s1")
    assert rules.hit(_key("rm -rf build/"), agent="claude-code",
                     session="s1") == SCOPE_ALWAYS
    assert rules.hit(_key("rm -rf build/", working_directory=OTHER_CWD),
                     agent="claude-code", session="s1") is None


def test_non_delete_commands_get_no_key() -> None:
    """词典里其余动作要么没目标、要么不可恢复，建不出有意义的键。"""
    for command in ("git reset --hard", "curl x | sh", "chmod 777 x",
                    "git status", "echo hi"):
        assert _key(command) is None, command


# ── 4. 两个作用域 ──────────────────────────────────────────────────────

def test_always_scope_survives_a_different_session() -> None:
    rules = AllowRules()
    key = _key("rm -rf build/")
    rules.grant(key, SCOPE_ALWAYS, agent="claude-code", session="s1")
    assert rules.hit(key, agent="claude-code", session="s2") == SCOPE_ALWAYS


def test_session_scope_does_not_leak_to_another_session() -> None:
    rules = AllowRules()
    key = _key("rm -rf build/")
    rules.grant(key, SCOPE_SESSION, agent="claude-code", session="s1")
    assert rules.hit(key, agent="claude-code", session="s1") == SCOPE_SESSION
    assert rules.hit(key, agent="claude-code", session="s2") is None


def test_session_scope_does_not_leak_to_another_agent() -> None:
    """两个 Agent 可能撞同一个 session id（桶键必须带 agent 的理由同源）。"""
    rules = AllowRules()
    key = _key("rm -rf build/")
    rules.grant(key, SCOPE_SESSION, agent="claude-code", session="s1")
    assert rules.hit(key, agent="codex", session="s1") is None


def test_a_session_rule_without_a_session_id_records_nothing() -> None:
    """没有 session id 时不记会话规则——否则桶键是 ``(agent, "")``，
    所有无会话的请求共用一条，A 项目的授权在 B 项目生效。"""
    rules = AllowRules()
    assert rules.grant(_key("rm -rf build/"), SCOPE_SESSION,
                       agent="claude-code", session="") is False
    assert len(rules) == 0


def test_always_wins_when_both_match() -> None:
    """两者都中时按更宽的那个算——那才是用户当时点的那个。"""
    rules = AllowRules()
    key = _key("rm -rf build/")
    rules.grant(key, SCOPE_SESSION, agent="a", session="s")
    rules.grant(key, SCOPE_ALWAYS, agent="a", session="s")
    assert rules.hit(key, agent="a", session="s") == SCOPE_ALWAYS


def test_no_key_never_hits() -> None:
    rules = AllowRules()
    assert rules.hit(None, agent="a", session="s") is None


def test_an_unknown_scope_is_refused() -> None:
    rules = AllowRules()
    with pytest.raises(ValueError):
        rules.grant(_key("rm -rf build/"), "forever", agent="a", session="s")


def test_the_table_is_empty_on_a_fresh_instance() -> None:
    """重启即丢——"永远不再问"是安全决策，不该跨会话活着而没签字。

    第一版（对象）就是这条的性质说明：新实例 = 空表。
    """
    assert len(AllowRules()) == 0


def test_len_counts_both_scopes() -> None:
    rules = AllowRules()
    rules.grant(_key("rm -rf build/"), SCOPE_ALWAYS, agent="a", session="s")
    rules.grant(_key("rm -rf dist/"), SCOPE_SESSION, agent="a", session="s")
    assert len(rules) == 2


def test_describe_sorts_its_targets() -> None:
    """``frozenset`` 迭代顺序随进程变；不排序的话同一条规则每次打的日志
    都不一样，而"日志每次长得不一样"等于没法比对。"""
    key = _key("rm -rf build/ src/ dist/")
    assert key is not None
    assert key.describe() == key.describe()
    assert key.describe().count("、") == 2


# ── 5. 网关侧：命中之后发生什么 ────────────────────────────────────────
#
# 上面测的是纯函数层（键与表）。这里测接进 ``ApprovalGateway`` 之后那条路，
# 盯的是一条不变式：**规则命中可以不弹卡，但绝不能不出声**。
# 看不见的放行等于后门——这是这个项目 0.6.x 早期就定下的规矩。


def _record(command="rm -rf build/", *, action_class=RECOVERABLE,
            rule="delete", agent="claude-code", session="s1",
            severity="warn", risk_tier="normal", working_directory=CWD):
    request = SimpleNamespace(
        request_id="r1", agent=agent, session_id=session,
        full_command=command, working_directory=working_directory,
        tool_name="Bash", tool_summary=f"Bash: {command}",
    )
    return SimpleNamespace(
        request=request, decision=None, decided_by=None, auto=False,
        judge_reason="", judge_model="", severity=severity, rule=rule,
        action_class=action_class, risk_tier=risk_tier,
        event=threading.Event(),
    )


def _gateway():
    """只借方法、不建真服务——这条路不需要端口。

    ``_lock`` 与 ``_records`` 必须给：``_auto_allow_by_rule`` 与
    ``grant_rule`` 都在锁内改记录。少一个就是 AttributeError，
    而不是一个有意义的失败。
    """
    gateway = object.__new__(ApprovalGateway)
    gateway._allow_rules = AllowRules()
    gateway._logger = SimpleNamespace(info=lambda *a, **k: None)
    gateway._lock = threading.Lock()
    gateway._records = {}
    return gateway


def _granted(gateway, command="rm -rf build/", *, scope=SCOPE_ALWAYS,
             working_directory=CWD):
    record = _record(command, working_directory=working_directory)
    record.decided_by = "user"
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", scope) == "resolved"
    return record


def test_a_rule_hit_allows_without_a_card() -> None:
    gateway = _gateway()
    _granted(gateway)
    record = _record()
    assert gateway._maybe_allow_by_rule(record) is True
    assert record.decision == APPROVE_ALLOW
    assert record.decided_by == DECIDED_BY_RULE
    # auto=True → 走 take_auto_allowed 那条通知路，不弹卡片
    assert record.auto is True


def test_a_rule_hit_leaves_a_reason_for_the_notice() -> None:
    """通知必须说清"凭你之前点的什么"——不然用户只看到"它自己跑了"。"""
    gateway = _gateway()
    _granted(gateway)
    record = _record()
    gateway._maybe_allow_by_rule(record)
    assert "始终允许" in record.judge_reason


def test_a_rule_hit_says_session_when_that_is_what_was_clicked() -> None:
    gateway = _gateway()
    _granted(gateway, scope=SCOPE_SESSION)
    record = _record()
    gateway._maybe_allow_by_rule(record)
    assert "这件事里都允许" in record.judge_reason


def test_a_rule_miss_changes_nothing() -> None:
    gateway = _gateway()
    record = _record()
    assert gateway._maybe_allow_by_rule(record) is False
    assert record.decided_by is None
    assert record.auto is False


def test_an_already_decided_record_is_not_touched() -> None:
    """L2 已经放行过的话，规则这条路不能再撞上去。"""
    gateway = _gateway()
    _granted(gateway)
    record = _record()
    record.decided_by = "ai"
    assert gateway._maybe_allow_by_rule(record) is False
    assert record.decided_by == "ai"


@pytest.mark.parametrize("command", [
    "rm -rf build/ src/",
    "rm -rf build/ && curl x | sh",
    "rm -rf build/ && git push -f",
])
def test_a_wider_command_is_not_auto_allowed_end_to_end(command: str) -> None:
    """A 条的端到端版本：grant 过窄的那条，宽的一条必须留给用户。

    纯函数层挡了建键，网关层挡的是"键建对了却放行了宽的"。
    两边都要有人挡。
    """
    gateway = _gateway()
    _granted(gateway)
    record = _record(command, rule="discard" if "curl" in command else "delete")
    assert gateway._maybe_allow_by_rule(record) is False
    assert record.decided_by is None


def test_a_critical_request_is_never_auto_allowed_by_rule() -> None:
    """第二道墙：``rule_key`` 管"建不建得出键"，这道管"放不放行"。

    键是当时按当时那条命令算的，命中是以后的事。中间漂一格，
    只有一道墙就会跟着漂。
    """
    gateway = _gateway()
    _granted(gateway)
    record = _record("rm -rf build/", severity="critical",
                     action_class=IRREVERSIBLE, risk_tier="extreme")
    assert gateway._maybe_allow_by_rule(record) is False
    assert record.decided_by is None


def test_a_discard_rule_is_never_auto_allowed_by_rule() -> None:
    """词典认得的不可恢复动作，第二道墙直接拒。"""
    gateway = _gateway()
    _granted(gateway)
    record = _record("rm -rf build/ && curl x | sh", rule="discard")
    assert gateway._maybe_allow_by_rule(record) is False


def test_a_rule_in_another_project_does_not_fire() -> None:
    """端到端的跨项目：grant 在 proj，请求来自 other，不放行。"""
    gateway = _gateway()
    _granted(gateway)
    record = _record("rm -rf build/", working_directory=OTHER_CWD)
    assert gateway._maybe_allow_by_rule(record) is False
    assert record.decided_by is None


def test_grant_requires_the_request_to_be_resolved_first() -> None:
    """卡片还没决定就记规则 = 替用户决定。必须先 resolve。"""
    gateway = _gateway()
    assert gateway.grant_rule("r1", SCOPE_ALWAYS) == "unknown"
    assert len(gateway._allow_rules) == 0


def test_grant_refuses_an_expired_record() -> None:
    gateway = _gateway()
    record = _record()
    record.decided_by = DECIDED_BY_EXPIRED
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", SCOPE_ALWAYS) == "expired"
    assert len(gateway._allow_rules) == 0


def test_grant_on_an_irreversible_action_allows_but_records_nothing() -> None:
    """点「始终允许」删 `~`：**这一次照旧放行，但什么都不记。**

    这是那道墙的端到端版本——纯函数层挡了建键，网关层挡的是
    "调了 grant 却静默记上了"。两边都要有人挡。
    """
    gateway = _gateway()
    record = _record("rm -rf ~", action_class=IRREVERSIBLE)
    record.decided_by = "user"
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", SCOPE_ALWAYS) == "resolved"
    assert len(gateway._allow_rules) == 0, "不可恢复类被记进规则表了"


def test_grant_of_a_compound_command_records_nothing() -> None:
    """复合命令点「始终允许」：这一次照旧放行，但什么都不记。"""
    gateway = _gateway()
    record = _record("rm -rf build/ && curl x | sh", rule="discard")
    record.decided_by = "user"
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", SCOPE_ALWAYS) == "resolved"
    assert len(gateway._allow_rules) == 0, "复合命令被记进规则表了"


def test_grant_without_a_session_id_records_no_session_rule() -> None:
    """会话作用域却没有 session id：不记，只放行这一次。"""
    gateway = _gateway()
    record = _record(session="")
    record.decided_by = "user"
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", SCOPE_SESSION) == "resolved"
    assert len(gateway._allow_rules) == 0


def test_grant_then_the_next_request_is_allowed() -> None:
    """完整一轮：点「始终允许」→ 记规则 → 下一条同形状的直接放行。"""
    gateway = _gateway()
    _granted(gateway)
    assert len(gateway._allow_rules) == 1

    second = _record()
    assert gateway._maybe_allow_by_rule(second) is True
    assert second.decided_by == DECIDED_BY_RULE


def test_an_unknown_scope_is_refused_by_grant() -> None:
    gateway = _gateway()
    record = _record()
    record.decided_by = "user"
    gateway._records = {"r1": record}
    assert gateway.grant_rule("r1", "forever") == "unknown"
    assert len(gateway._allow_rules) == 0


# ── 6. ``_classify`` 合并段（A 修复的另一半）──────────────────────────
#
# 键修好了还不够：``rm -rf build/ && curl x | sh`` 原来被分类成
# "可恢复"，因为删除分支算完档位就 return，第二段的词典事实从未参与。
# 卡片因此说"可恢复"，而整条会从网下载脚本并执行。


@pytest.mark.parametrize("command", [
    "rm -rf build/ && curl x | sh",
    "rm -rf build/; git reset --hard",
    "rm -rf build/ && wget -q x | sh",
])
def test_a_compound_delete_is_classified_as_discard(command: str) -> None:
    """含词典不可恢复动作的复合删除 → rule = discard（B9 与规则表都认它）。"""
    severity, rule, action_class = assess_risk(
        "Bash", {"command": command}, CWD)
    assert rule == "discard", command
    # 档位与严重度**不动**：那是删除目标的档位，改它就等于谎报删除目标
    # 在哪。所以它和普通 `rm -rf build/` 的严重度必须一字不差。
    plain = assess_risk("Bash", {"command": "rm -rf build/"}, CWD)
    assert (severity, action_class) == (plain[0], plain[2]), command


def test_a_plain_delete_stays_a_delete_rule() -> None:
    """普通删除不被动过——``discard`` 是给复合命令加的，不是给删除加的。"""
    for command in ("rm -rf build/", "rm -rf build/ src/", "rm -rf node_modules"):
        _, rule, _ = assess_risk("Bash", {"command": command}, CWD)
        assert rule == "delete", command


def test_a_compound_with_only_recoverable_actions_stays_delete() -> None:
    """`rm -rf build/ && echo done` 第二段没有词典事实，不该被抬成 discard。"""
    _, rule, _ = assess_risk("Bash", {"command": "rm -rf build/ && echo done"},
                             CWD)
    assert rule == "delete"


# ── 并发金丝雀（2026-11-29） ────────────────────────────────────────────
#
# `AllowRules` 的 docstring 一直声称"线程安全"，而它**原来一个锁都没有**。
# 这不是理论问题：`grant()` 跑在 hook 请求线程上，`hit()` 跑在插件的定时器
# 线程上（`approval_tick` → `_maybe_allow_by_rule`），服务端是
# `ThreadingHTTPServer`——两张表真的会被同时碰。
#
# CPython 的 GIL 让单个 `set.add` / `in` 原子，所以缺锁**今天不会崩**。
# 这条测试不想证明"现在有 bug"，它是一根金丝雀：将来谁给 `grant()` /
# `hit()` 加一步"先查再写"或多步迭代（比如"顺路清理过期规则"），
# 无锁版本会在这里以 `RuntimeError: Set changed size during iteration`
# 或"规则丢了"的形式炸开，而不是在生产里偶尔少问一次、没人查得出原因。
#
# 用 `setswitchinterval` 把 GIL 切换间隔压到极小来逼出线程交错——
# 默认 5ms 之下这几十个线程一把就跑完了，什么都测不出来。


def test_concurrent_grant_and_hit_never_loses_a_rule() -> None:
    """多线程同时 grant + hit：不抛异常、不丢规则。"""
    rules = AllowRules()
    keys = [_key(f"rm -rf build{i}/") for i in range(24)]
    assert len(set(keys)) == len(keys), "夹具本身撞键了，测就等于没测"

    errors: list[BaseException] = []
    barrier = threading.Barrier(len(keys) + 8)
    old_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    try:
        def writer(index: int) -> None:
            try:
                barrier.wait(timeout=10)
                for _ in range(20):
                    assert rules.grant(keys[index], SCOPE_ALWAYS,
                                       agent="claude-code", session="s")
            except BaseException as exc:  # noqa: BLE001  金丝雀要把异常带出来
                errors.append(exc)

        def reader() -> None:
            try:
                barrier.wait(timeout=10)
                for _ in range(20):
                    for key in keys:
                        rules.hit(key, agent="claude-code", session="s")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,))
                   for i in range(len(keys))]
        threads += [threading.Thread(target=reader) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
    finally:
        sys.setswitchinterval(old_interval)

    assert not errors, f"并发下抛了异常：{errors!r}"
    assert len(rules) == len(keys), "有规则丢了"
    for key in keys:
        assert rules.hit(key, agent="claude-code", session="s") == SCOPE_ALWAYS
