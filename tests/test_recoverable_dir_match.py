"""「可恢复目录」按路径分量判，不按子串（2026-11-28，深审 C 条）。

## C 条是什么

``is_recoverable_target`` 原来是**子串**匹配：路径里出现 ``build`` / ``dist``
这些名字就算"删了重建得回来"。于是：

    rm -rf build/../../..            判 recoverable / notice
    rm -rf ~/Documents/rebuild-notes 判 recoverable / notice
    rm -rf .../dist-backup           判 recoverable / notice

第一条**绕过了 0.6.4 的 `../` 逃逸修复**——而同一个文件里的 ``_is_temp_path``
是明确拒绝带 `..` 的路径的。两处对"逃逸"给出不同答案，正是本项目要消灭的那类事。

影响面不止播报：卡片只挂小徽标、B11 可能把播报压掉、B9 放行门放行、
**还能建「始终允许」规则**（与 A 条叠加）。

## 修法

按**路径分量**判：``D:\\pkg\\node_modules\\a`` 仍算（``node_modules`` 是
一个完整分量），``rebuild-notes`` 不算（没有分量等于 ``build``）。
含 ``..`` 的一律不认——``..`` 自己是一个分量，它不等于任何标记。

## 刻意没做：containment 前置

深审建议"先做 containment，只有工作区内或已知家目录缓存才降档"。
**没做**，因为它会把 ``rm -rf ~/.npm`` / ``~/.cache`` / ``~/.m2``
从 recoverable 抬到 EXTREME（``_is_home_or_root`` 现在排在 recoverable 前面），
而那正是 0.6.22 以来一直在治的红字贬值。

现在的立场是：**"可恢复"是目标的属性，不是位置的属性。**
一个 ``node_modules`` 放在哪儿都重建得回来；而 B2 的"工作区外 → extreme"
本意是给**认不出来**的目标兜底，不是给认得出来的目标升档。
副作用记在案：``rm -rf D:/other/build``（别人项目的构建目录）仍是 notice。
要改的话，正确形状是给家目录缓存开一个显式例外，不是全局把 containment 提前。
"""

from __future__ import annotations

import pytest

from plugin.plugins.agent_deskmate.commands import (
    TIER_EXTREME,
    TIER_NORMAL,
    TIER_RECOVERABLE,
    TIER_SCOPE_UNKNOWN,
    _path_components,
    _tier_of_one,
    delete_targets,
    is_recoverable_target,
)

CWD = r"D:\work\proj"


def _tier(target: str, cwd: str | None = CWD) -> str:
    return _tier_of_one(target, cwd)


# ── 1. 分量判定保住原来想要的宽松 ──────────────────────────────────────

@pytest.mark.parametrize("target", [
    "node_modules",
    "D:/p/node_modules",
    r"D:\pkg\node_modules\a",        # 深路径里的一个分量，仍算
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".tox",
    ".cache",
    ".npm",
    ".nuget",
    ".gradle",
    ".m2",
    ".parcel-cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
    "./build",                       # 前导 . 不是分量
    "build/",                        # 尾部分隔符不产生空分量
    "D:\\proj\\build\\",             # 尾反斜杠同上（raw 串不能以 \ 收尾）
    r"d:\PROJ\NODE_MODULES",         # 大小写不敏感
])
def test_real_artifact_directories_stay_recoverable(target: str) -> None:
    assert is_recoverable_target(target) is True, target
    assert _tier(target) == TIER_RECOVERABLE, target


# ── 2. C 条的三个症状 ─────────────────────────────────────────────────

@pytest.mark.parametrize("target", [
    "build/../../..",                # 逃逸到盘根
    "../../..",
    "../..",
    "dist/../../../..",
    "build/../..",
])
def test_an_escaping_path_is_never_recoverable(target: str) -> None:
    """含 `..` 的一律不认——它自己是一个分量，不等于任何标记。

    第一条是 0.6.4 修过又被打穿的那个：子串匹配让 ``build`` 命中，
    于是逃逸路径拿到 notice，而 ``_is_temp_path`` 对同类路径是拒绝的。
    """
    assert is_recoverable_target(target) is False, target


@pytest.mark.parametrize("target", [
    "build/../../..",
    "../../..",
])
def test_an_escaping_path_is_extreme(target: str) -> None:
    """拿得到工作目录时，逃逸路径必须落到 EXTREME。

    解算走 ``_under``：``build/../../..`` 相对 ``D:\\work\\proj`` 是 ``D:\\``，
    不在工作区内。**这一条就是 C 条的回归**——修之前它是 notice。
    """
    assert _tier(target) == TIER_EXTREME, target


@pytest.mark.parametrize("target", [
    "~/Documents/rebuild-notes",     # 含 build，但是用户的笔记目录
    "rebuild-notes",
    "mybuild",
    "building",
    "targets",                       # 含 target
    "dist-backup",
    "dist.bak",
    "src/TempStorage",
    "D:/p/dist-backup/x",
])
def test_a_name_that_merely_contains_a_marker_is_not_recoverable(
        target: str) -> None:
    """子串匹配把这些全判成可恢复；分量匹配不会。"""
    assert is_recoverable_target(target) is False, target


def test_the_reported_incident_paths_end_to_end() -> None:
    """C 条原文点名的三条，端到端复现。"""
    assert _tier("build/../../..") == TIER_EXTREME
    assert _tier("~/Documents/rebuild-notes") == TIER_EXTREME
    # `.../dist-backup` 在工作区内，所以是 normal/warn 而不是 notice。
    # 修之前它是 notice——那正是"把备份目录当构建产物"的那一档。
    assert _tier(".../dist-backup") == TIER_NORMAL


# ── 3. 已知代价（记在案，别当回归修掉） ────────────────────────────────

def test_a_dotdot_that_resolves_back_inside_loses_the_downgrade() -> None:
    """``build/../dist`` 其实就等于 ``dist``，但现在拿不到降档。

    这是**故意的**：折叠 `..` 会把逃逸意图抹掉（``build/../../..`` 折完是
    盘根，那时候正确的答案是"这不是可恢复的"）。宁可多报一次，
    不可把"写得让人看不清"的路径降档。
    """
    assert is_recoverable_target("build/../dist") is False
    assert _tier("build/../dist") == TIER_NORMAL


def test_an_artifact_directory_outside_the_workspace_stays_recoverable() -> None:
    """``D:/other/build`` 仍是 notice——**这是刻意的立场，不是漏改**。

    "可恢复"是目标的属性，不是位置的属性：一个 node_modules 放在哪儿
    都重建得回来。B2 的"工作区外 → extreme"本意是给认不出来目标兜底。
    要改成位置优先，得先给 ``~/.npm`` / ``~/.cache`` / ``~/.m2`` 开显式例外，
    否则它们会被 ``_is_home_or_root`` 抬到 EXTREME——那是红字贬值。
    """
    assert is_recoverable_target("D:/other/build") is True
    assert _tier("D:/other/build") == TIER_RECOVERABLE


# ── 4. 拿不到工作目录时不猜 ────────────────────────────────────────────

def test_without_a_working_directory_the_tier_is_scope_unknown() -> None:
    """B8：知道要删什么、不知道在不在工作区外 → scope_unknown，不猜最坏。

    **可恢复目标不受影响**：``node_modules`` 重建得回来这件事不需要知道
    工作目录（与"可恢复是目标的属性"同一条立场）。拿不到 cwd 时
    只有那些要靠位置说话的目标落到 scope_unknown。
    """
    assert _tier("build", None) == TIER_RECOVERABLE
    assert _tier("node_modules", None) == TIER_RECOVERABLE
    assert _tier("build/../../..", None) == TIER_SCOPE_UNKNOWN
    assert _tier("src", None) == TIER_SCOPE_UNKNOWN
    # 家目录根不靠 cwd 也判得出来
    assert _tier("~", None) == TIER_EXTREME
    assert _tier("~/Documents/rebuild-notes", None) == TIER_EXTREME


# ── 5. _path_components 本身 ──────────────────────────────────────────

@pytest.mark.parametrize("path,expected", [
    ("build", ["build"]),
    ("build/", ["build"]),
    (r"D:\pkg\build", ["d:", "pkg", "build"]),
    ("D:/pkg/build", ["d:", "pkg", "build"]),     # 两种分隔符一视同仁
    ("./build", ["build"]),                        # `.` 不是分量
    ("a//b", ["a", "b"]),                          # 连续分隔符不产生空分量
    ("build/../dist", ["build", "..", "dist"]),    # **不折叠**
    ("", []),
    ("   ", []),
    (None, []),
])
def test_path_components(path, expected) -> None:
    assert _path_components(path) == expected


def test_components_do_not_fold_dotdot() -> None:
    """这一条是整套修法的前提：折叠了就看不到逃逸意图。"""
    assert ".." in _path_components("build/../../..")
    assert _path_components("build/../../..") != _path_components("D:/")


# ── 6. 与 A 条叠加：逃逸路径建不出「始终允许」规则 ────────────────────

def test_an_escaping_delete_gets_no_allow_rule() -> None:
    """C 修好之后，逃逸路径的档位是 EXTREME → action_class 是 irreversible
    → ``allowrules.rule_key`` 第一道墙就把它挡掉。

    A 条修的是"键太窄"，C 条修的是"档位判低"——两条叠在一起才闭环：
    修 C 之前，``rm -rf build/../../..`` 是 notice，用户点一次「始终允许」
    就真的能建出一条规则来。
    """
    from plugin.plugins.agent_deskmate.allowrules import rule_key

    target = "build/../../.."
    assert delete_targets(f"rm -rf {target}") == (target,)
    assert _tier(target) == TIER_EXTREME
    assert rule_key(f"rm -rf {target}", action_class="irreversible",
                    working_directory=CWD) is None


# ── 7. 深路径与家目录缓存：C 条那三点不许把合法的降档弄丢 ────────────
#
# 2026-11-28 用户定调 C 条的范围：「不用整个前置。报告原话是『在工作区内，
# 或属于已知家目录缓存才降档』，~/.npm、~/.cache 走显式白名单照样是低档。
# 真正要改的只有三点：先归一化、带 .. 的不认、按路径分量精确匹配，别用子串。
# 这样 build/../.. 和 rebuild-notes 堵上了，红字也不会涨。」
#
# 这一节钉的是**那三点的另一面**：判据改窄了，不能顺手把
# ``D:\pkg\node_modules\a`` 这种合法深路径一起弄丢——那是误报，
# 而误报会训练用户无脑点确认，最后闸门真的失效。

#: 标记在中间某一级的深路径。子串那版靠"路径里出现这些名字"蒙对了，
#: 改成分量判定之后它必须**仍然**对。
DEEP_RECOVERABLE = [
    "D:\\pkg\\node_modules\\a",
    "D:/p/node_modules",                  # 正斜杠写法
    "D:\\proj\\build\\",                  # 尾反斜杠
    "D:\\proj\\dist\\app\\bundle",        # 标记不在最后一级
    "D:\\pkg\\.venv\\lib\\site-packages",
]

#: 家目录缓存。它们在家目录底下，而 ``_is_home_or_root`` 对 ``~\`` 开头
#: 一律给 EXTREME——现在落在 recoverable 档，是因为分量匹配排在 home/root
#: **之前**。这个顺序是刻意的，也正是"红字不会涨"那句话成立的原因。
HOME_CACHES = ["~/.npm", "~/.cache", "~/.m2", "~/.gradle", "~/.nuget"]


@pytest.mark.parametrize("target", DEEP_RECOVERABLE)
def test_a_marker_in_the_middle_of_a_deep_path_still_counts(target: str) -> None:
    assert is_recoverable_target(target) is True, target
    assert _tier(target) == TIER_RECOVERABLE, target


@pytest.mark.parametrize("target", HOME_CACHES)
def test_home_directory_caches_stay_low_tier(target: str) -> None:
    assert is_recoverable_target(target) is True, target
    assert _tier(target) == TIER_RECOVERABLE, target


def test_the_three_points_hold_together() -> None:
    """C 条那三点一次说完：归一化 / 不认 .. / 分量精确匹配。

    这条是给下一轮的说明书——谁想改 ``is_recoverable_target``，
    先让这条还绿着。
    """
    # ① 先归一化：写法不影响答案
    for spelling in ("./build", "build/", "build/.", "D://proj//build",
                     "D:\\PROJ\\BUILD"):
        assert is_recoverable_target(spelling) is True, spelling
    # ② 带 .. 的一律不认
    for escape in ("build/../..", "../../..", "build/../dist", "../x"):
        assert is_recoverable_target(escape) is False, escape
    # ③ 分量精确匹配：含标记但不是整个分量的不算
    for lookalike in ("rebuild-notes", "mybuild", "targets", "dist-backup",
                      "src/TempStorage"):
        assert is_recoverable_target(lookalike) is False, lookalike


def test_the_three_symptoms_from_the_report_are_all_fixed() -> None:
    """深审 C 条原文点名的三条，端到端复现。"""
    assert _tier("build/../../..") == TIER_EXTREME
    assert _tier("~/Documents/rebuild-notes") == TIER_EXTREME
    assert _tier(".../dist-backup") == TIER_NORMAL

