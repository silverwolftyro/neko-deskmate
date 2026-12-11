"""命令解析兼容门面。

实现已拆成四个边界清楚的模块：

* ``command_types``：事实类型与共用常量；
* ``shell_syntax``：纯 shell 词法状态机；
* ``command_facts``：词典、删除判据、目标档位与统一分析；
* ``command_cards``：人话动作与卡片摘要。

本文件保留既有 import 路径，调用方不需要随拆分改代码。私有名字通过
``__getattr__`` 继续兼容旧测试与内部探针；公开名字由 ``__all__`` 重导出。
"""

from __future__ import annotations

from . import command_cards as _cards
from . import command_facts as _facts
from . import command_types as _types
from . import shell_syntax as _syntax
from .command_cards import (
    MAX_CARD_ACTIONS,
    NON_SPECIFIC_SCOPES,
    action_phrase,
    all_action_phrases,
    all_action_phrases_from_analysis,
    card_action_split,
    card_action_split_from_analysis,
    card_actions,
    card_lines,
    command_display_note,
    command_length,
    consequence_is_specific,
    fact_line,
    first_banned,
    scope_is_specific,
    scope_line,
)
from .command_facts import (
    absolute_target,
    analyze_command,
    credible_delete_segment,
    delete_command_bodies,
    delete_segment_texts,
    delete_targets,
    delete_tier_for_command,
    destroys_irreversible_state,
    discard_facts,
    has_unreadable_code,
    is_delete_command,
    is_recoverable_target,
    is_single_action,
    match_delete_token,
    opacity_is_the_only_reason,
    path_is_under,
    severity_for_tier,
    target_tier,
    target_unparseable,
    tier_for_command,
    translate,
    translate_segments,
)
from .command_types import (
    ACTION_CLASS_IRREVERSIBLE,
    BANNED_INTERNAL,
    BANNED_PHRASES,
    COMMAND_DISPLAY_MAX,
    CONCLUSION_ALLOW,
    CONCLUSION_DENY,
    CONCLUSION_UNSURE,
    CONCLUSIONS,
    RECOVERY_WORDS,
    TIER_EXTREME,
    TIER_NORMAL,
    TIER_RECOVERABLE,
    TIER_SCOPE_UNKNOWN,
    TIER_UNKNOWN,
    TIERS,
    UNKNOWN_ACTION,
    UNKNOWN_CONSEQUENCE,
    CommandAnalysis,
    CommandFacts,
    conclusion_for,
)
from .shell_syntax import (
    DELETE_PAIRS,
    DELETE_TOKENS,
    HELP_FLAGS,
    INVALID_COMMAND,
    PRINT_ONLY_COMMANDS,
    action_units,
    basename,
    command_body_unknown,
    command_from_argv,
    has_dangerous_assignment,
    has_leading_assignment,
    has_redirect,
    is_assignment,
    is_help_only,
    normalise_token,
    parse_uncertainty,
    simple_commands,
    strip_heredocs,
    tokens,
)

__all__ = [
    'ACTION_CLASS_IRREVERSIBLE',
    'BANNED_INTERNAL',
    'BANNED_PHRASES',
    'COMMAND_DISPLAY_MAX',
    'CONCLUSIONS',
    'CONCLUSION_ALLOW',
    'CONCLUSION_DENY',
    'CONCLUSION_UNSURE',
    'CommandAnalysis',
    'CommandFacts',
    'DELETE_PAIRS',
    'DELETE_TOKENS',
    'HELP_FLAGS',
    'INVALID_COMMAND',
    'MAX_CARD_ACTIONS',
    'NON_SPECIFIC_SCOPES',
    'PRINT_ONLY_COMMANDS',
    'RECOVERY_WORDS',
    'TIERS',
    'TIER_EXTREME',
    'TIER_NORMAL',
    'TIER_RECOVERABLE',
    'TIER_SCOPE_UNKNOWN',
    'TIER_UNKNOWN',
    'UNKNOWN_ACTION',
    'UNKNOWN_CONSEQUENCE',
    'absolute_target',
    'action_phrase',
    'action_units',
    'all_action_phrases',
    'all_action_phrases_from_analysis',
    'analyze_command',
    'basename',
    'card_action_split',
    'card_action_split_from_analysis',
    'card_actions',
    'card_lines',
    'command_body_unknown',
    'command_display_note',
    'command_from_argv',
    'command_length',
    'conclusion_for',
    'consequence_is_specific',
    'credible_delete_segment',
    'delete_command_bodies',
    'delete_segment_texts',
    'delete_targets',
    'delete_tier_for_command',
    'destroys_irreversible_state',
    'discard_facts',
    'fact_line',
    'first_banned',
    'has_dangerous_assignment',
    'has_leading_assignment',
    'has_redirect',
    'has_unreadable_code',
    'is_assignment',
    'is_delete_command',
    'is_help_only',
    'is_recoverable_target',
    'is_single_action',
    'match_delete_token',
    'normalise_token',
    'opacity_is_the_only_reason',
    'parse_uncertainty',
    'path_is_under',
    'scope_is_specific',
    'scope_line',
    'severity_for_tier',
    'simple_commands',
    'strip_heredocs',
    'target_tier',
    'target_unparseable',
    'tier_for_command',
    'tokens',
    'translate',
    'translate_segments',
]

_MODULES = (_types, _syntax, _facts, _cards)


def __getattr__(name: str):
    if name.startswith("_"):
        for module in _MODULES:
            if hasattr(module, name):
                return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ── 审批与卡片共用的动作 / 风险 / 规则常量 ──────────────────────────────
# ── 动作类别：不可恢复 vs 可恢复 ────────────────────────────────────────────
# 闸门的排除判据是**动作类别**，不是规则名（规格 §16.3 C3）。
#
# 为什么不能按规则名排：规则名会随规则库增删而变——C1 之后"删除类"很可能拆成
# disk_root / system_dir / shadow_copy 好几条。靠 `rule == "delete"` 排除，
# 就等于每加一条规则都得回来改一遍门控；漏改的那条，配上
# `auto_decide_max_severity = "critical"` 就被 L2 自动放行了。按类别排，
# 新规则只要声明自己"不可恢复"就自动继承排除，不需要有人记得改门控。
ACTION_CLASS_RECOVERABLE = "recoverable"      # 可恢复：删了重建得回来
# 不可恢复类。**定义在 commands.py**——allowrules 也要读它，而那个模块
# 不能 import 本模块（会成环）。放叶子模块两个消费方拿同一个值。
# 只列"不可恢复"这一类。**未判定时按可恢复算**——宁可漏，不可错杀，
# 与闸门"精度优先"同向；这也意味着将来新规则要显式声明自己不可恢复。
IRREVERSIBLE_CLASSES = frozenset({ACTION_CLASS_IRREVERSIBLE})
DEFAULT_ACTION_CLASS = ACTION_CLASS_RECOVERABLE

# 严重度阶梯。与 rules.py 的取值一致，这里只用来比大小。
SEVERITY_ORDER = {"info": 0, "notice": 1, "warn": 2, "critical": 3}
# B1/B2 的兜底档：归一化之后仍看不懂的命令、以及解析不出目标的删除，
# 一律落到 warn——"没见过的默认待定"，绝不进低风险。
SEVERITY_WARN = "warn"
SEVERITY_CRITICAL = "critical"

# 风险判定用的默认档：L0 规则没命中就当低风险。
DEFAULT_RISK_SEVERITY = "notice"

# 审计里的规则名。**都是 Plain words，不许出现内部术语**——审计行会经
# audit_list 显示给用户看，`irreversible` / `action_class` 这种词上过
# A 批的禁用词清单，不能从后门绕回来。
RULE_DELETE = "delete"        # 删除类（rm / del / rmdir / git clean …）
RULE_DISCARD = "discard"      # 词典认得的不可恢复动作（git reset --hard …）
RULE_UNCLEAR = "unclear"      # 归一化之后仍看不懂这条命令
