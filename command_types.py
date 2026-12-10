"""命令事实与展示共用的叶子类型、常量。无 I/O、无模型、无宿主依赖。"""

from __future__ import annotations

import re
from dataclasses import dataclass

# 结论只准这三种写法（规格 P2）。**没有任何第四种**——
# "倾向"、"别放行"、"不建议"这类词一律禁止：快速扫读时会先看到"放行"，
# 把"倾向别放行"读成"放行"，那是会出事故的误读。
CONCLUSION_ALLOW = "建议允许"
CONCLUSION_DENY = "建议拒绝"
CONCLUSION_UNSURE = "无法判断，需要你决定"
CONCLUSIONS = (CONCLUSION_ALLOW, CONCLUSION_DENY, CONCLUSION_UNSURE)

# 模型的建议取值 → 结论行的三种写法。**只有这一处做这个翻译**：
# 模型返回的是 allow / deny / unsure 这种 token，直接印在卡片上就是
# "建议：allow"（2026-11-22 同族第二例，已修）。认不出的取值落最保守的
# 第三态——宁可说"需要你决定"，也不把一个来路不明的 token 印给用户。
_SUGGESTION_TO_CONCLUSION = {
    "allow": CONCLUSION_ALLOW,
    "deny": CONCLUSION_DENY,
    "unsure": CONCLUSION_UNSURE,
}


def conclusion_for(suggestion: str) -> str:
    return _SUGGESTION_TO_CONCLUSION.get(suggestion, CONCLUSION_UNSURE)

# 主卡禁用词（规格 P2）。出现在给用户看的文字里就算违规——
# 测试对整张卡的 HTML 逐个 grep。
BANNED_PHRASES = (
    "倾向", "别放行", "不建议", "最好不要", "可以但", "拒绝或允许都可以",
    "放行", "同意", "批准",
)
# 内部词：泄露到界面用户不知道那是什么（C5 的同类）。
BANNED_INTERNAL = (
    "critical", "delete", "L0", "L1", "L2", "hook", "PermissionRequest",
    "ai_judgement", "auto_decide", "api_key", "base_url", "irreversible",
    "recoverable", "notice", "warn",
)

# 后果行必须出现这几个词之一（规格 P3）：说不出最坏结果就等于没说。
RECOVERY_WORDS = ("不可恢复", "找不回来", "永久")

# 主卡上一行最多显示多少字命令内容。**超过就必须明说**（2026-11-22 A 批）：
# 风险判定读的是完整命令，卡片只显示这么长——一条 150 字的命令在末尾
# 挂 `&& rm -rf ~`，判定看得见、人看不见，那就是在请用户盲签。
# 所以超过这个上限时卡片上要多一行「尾部未显示」，全文进「这是什么」。
COMMAND_DISPLAY_MAX = 80

UNKNOWN_ACTION = "未识别的命令"
UNKNOWN_CONSEQUENCE = "看不出这一步最坏会怎样"

# 非删除安全动作的规则名。它们不是“删除/丢弃”，但同样不得进入 L2、
# 自动审查或“始终允许”规则表。集中在叶子模块，避免门控反向 import approval。
SAFETY_SENSITIVE_READ = "sensitive_read"
SAFETY_CREDENTIAL = "credential"
SAFETY_SELF_PROTECT = "self_protect"
SAFETY_SENSITIVE_WRITE = "sensitive_write"
SAFETY_EXFIL = "exfiltration"
SAFETY_FORCE_PUSH = "force_push"
SAFETY_SYSTEM = "system_change"
SAFETY_PROCESS = "process_control"
SAFETY_SCRIPT_EXEC = "script_execution"
SAFETY_INPUT_CONTROL = "input_control"
SAFETY_RULES = frozenset({
    SAFETY_SENSITIVE_READ, SAFETY_CREDENTIAL, SAFETY_SELF_PROTECT,
    SAFETY_SENSITIVE_WRITE, SAFETY_EXFIL, SAFETY_FORCE_PUSH,
    SAFETY_SYSTEM, SAFETY_PROCESS, SAFETY_SCRIPT_EXEC, SAFETY_INPUT_CONTROL,
})
SAFETY_READ_RULES = frozenset({SAFETY_SENSITIVE_READ, SAFETY_CREDENTIAL})

# ── 目标档位（B2：按删除目标分档）───────────────────────────────────────
# 老口径只有一条："命令里出现删除 token"就判 critical，其余一律 notice。
# 后果是删 `node_modules` 和删 `~` 顶同一根红条——用户见到红条就点确认，
# 闸门就是这么贬值的。改成**先解析目标路径集合，再按目标所在位置分档**。
#
# 目标档位（B2 表 + B8 的「范围未知」档）：
TIER_RECOVERABLE = "recoverable"   # 删了重建得回来：依赖 / 构建产物 / 缓存
#: 动作类别：不可恢复。**定义在这儿而不是 approval.py**——规则表（``allowrules``）
#: 也要读它，而那个模块不能 import approval（会成环）。放叶子模块，两个消费方
#: 拿同一个值，不会各写一份字面量然后漂移。
ACTION_CLASS_IRREVERSIBLE = "irreversible"
TIER_NORMAL = "normal"             # 工作区内的其他路径
TIER_EXTREME = "extreme"           # 工作区外 / 家目录 / 盘根 / 系统目录 / 目标不可解析
TIER_UNKNOWN = "unknown"           # 解析不出目标、效果说不清（删除类会再抬到极高危）
# B8 新增：**目标解析得出来，但拿不到工作目录**——知道要删什么，
# 不知道它在不在工作区外。这与"解析不出目标"是两件事，不能混成一档：
# 后者是真不知道要删什么（按最坏的猜 → 极高危），前者是知道删什么、
# 只是说不清位置（→ warn，文案明说）。老实现把两者都按最坏的猜，
# 于是转录里每条缺 cwd 的删除都顶【严重】。
TIER_SCOPE_UNKNOWN = "scope_unknown"
TIERS = (TIER_RECOVERABLE, TIER_NORMAL, TIER_EXTREME, TIER_UNKNOWN,
         TIER_SCOPE_UNKNOWN)
# 从坏到好：多目标取最坏的一档时按这个顺序找。
_WORST_FIRST = (TIER_EXTREME, TIER_SCOPE_UNKNOWN, TIER_NORMAL, TIER_RECOVERABLE)



@dataclass(frozen=True)
class CommandFacts:
    """一条命令的人话描述。"""

    action: str                     # 它要做什么
    consequence: str                # 最坏结果
    targets: tuple[str, ...] = ()   # 从命令里抽出来的路径/目标（**已截到展示上限**）
    known: bool = False             # 词典认不认这条命令
    irreversible: bool = False      # 词典认定它不可恢复（事实，不是结论）
    scope: str = ""                 # 影响面；空 = 由 scope_line 从目标推
    #: **没截过的**目标。``targets`` 给人看，``raw_targets`` 给要碰磁盘的
    #: 调用方（``approval.file_facts`` 的 stat）。
    #:
    #: 2026-11-29 加：``targets`` 被 ``_clean_target`` 截到
    #: ``COMMAND_DISPLAY_MAX`` 字（80），而 Windows 上一条 79 字以上的路径
    #: 遍地都是（``C:\\Users\\<名>\\AppData\\Local\\Temp\\...``）。拿截过的
    #: 路径去 stat，结果必然是"目标不存在"——于是卡片第一行会说出
    #: **「这个目标现在不存在，真跑起来也删不掉东西」**，而文件明明在。
    #: 那不是排版问题，是在一张高危审批卡上给用户假安慰。
    raw_targets: tuple[str, ...] = ()
    #: 未经展示截断的原始命令段。安全过滤必须看全文，不能看 80 字摘要。
    raw_command: str = ""
    #: 非删除安全动作的规则与严重度。空串表示普通事实；分类层消费这两个字段，
    #: 不再按动词名另写一套判断。
    safety_rule: str = ""
    safety_severity: str = ""


@dataclass(frozen=True)
class CommandAnalysis:
    """一条命令的统一事实快照：分类、卡片、Hub 与模型复核共用。"""

    actions: tuple[CommandFacts, ...] = ()
    discard_actions: tuple[CommandFacts, ...] = ()
    delete_segments: tuple[str, ...] = ()
    tier: str = TIER_UNKNOWN
    certain: bool = True
    reasons: tuple[str, ...] = ()
    #: 整条命令是否为无副作用的 Git clean 预览。仅描述执行方式。
    dry_run: bool = False

    @property
    def has_delete(self) -> bool:
        return bool(self.delete_segments)


@dataclass(frozen=True)
class _Rule:
    name: str
    pattern: re.Pattern[str]
    action: str
    consequence: str
    irreversible: bool = True
    # 这一条的"范围"行。词典只描述事实，所以这里写影响面，不写结论。
    scope: str = "影响范围不止一个文件"
    safety_rule: str = ""
    safety_severity: str = ""
