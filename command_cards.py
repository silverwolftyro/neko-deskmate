"""命令事实到人话卡片/摘要的展示层。只读事实，不做审批判断。"""

from __future__ import annotations

from typing import Any

from .command_facts import (
    _is_absolute,
    _is_system_path,
    _under,
    translate,
    translate_segments,
)
from .command_types import (
    BANNED_INTERNAL,
    BANNED_PHRASES,
    COMMAND_DISPLAY_MAX,
    UNKNOWN_CONSEQUENCE,
    CommandAnalysis,
    CommandFacts,
)
from .shell_syntax import _INTERNAL_MARKERS

MAX_CARD_ACTIONS = 2

_SHELL_CONTROL_WORDS = frozenset({
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
    "done", "case", "esac", "in", "function",
})
_SHELL_SAFE_BUILTINS = frozenset({
    "printf", "exit", "return", "true", "false", "ls", "stat", "file",
    "echo", "test", "[", "[[", "]",
})


def _is_shell_noise(fact: CommandFacts) -> bool:
    """shell 关键字与只读内建不算“未识别的危险动作”。

    只过滤控制词后面的安全内建；``then rm ...`` 这类仍保留为未知动作，
    不能因为开头是 ``then`` 就把真正的删除藏掉。
    """
    if fact.known:
        return False
    text = str(fact.action or "").strip()
    prefix = "未识别的命令："
    if not text.startswith(prefix):
        return False
    # fact.action 是展示摘要，可能只保留前 80 字。噪音判断是安全件，
    # 必须检查完整命令段，否则长 printf 后面的重定向/管道会被漏掉。
    safety_text = str(fact.raw_command or text)
    if any(token in safety_text for token in ("|", ">", "<", ";", "&", "$(", "`")):
        # 管道、重定向、复合控制或命令替换都可能带来额外动作；不能只凭
        # 第一个单词是 printf/echo 就把整段当安全噪音。
        return False
    words = text[len(prefix):].strip().split()
    while words and words[0].lower() in _SHELL_CONTROL_WORDS:
        words.pop(0)
    if not words:
        return True
    return words[0].lower() in _SHELL_SAFE_BUILTINS


def _public_fragment(text: str) -> str:
    """内部替换哨兵不能出现在用户卡片上。"""
    value = str(text or "")
    for marker in _INTERNAL_MARKERS:
        value = value.replace(marker, "目标路径不确定")
    return value


def action_phrase(fact: CommandFacts) -> str:
    """一条事实的动作短语（含目标，如「删除目录及其全部内容 a」）。"""
    action = _public_fragment(fact.action)
    targets = [_public_fragment(target) for target in fact.targets]
    if len(targets) > 1:
        shown = "、".join(targets[:3])
        if len(targets) > 3:
            shown += f" 等 {len(targets)} 个目标"
        action = f"{action} {shown}"
    elif targets:
        target = targets[0]
        action = f"{action} {target}" if target not in action else action
    return f"⚠️ 它要{action}" if fact.known else f"⚠️ {action}"


def card_actions(command: str, *, working_directory: str | None = None,
                 limit: int = MAX_CARD_ACTIONS) -> list[str]:
    """主卡上要列的动作短语：最危险的最多 ``limit`` 条（B3）。"""
    return [action_phrase(fact)
            for fact in translate_segments(command,
                                           working_directory=working_directory)[:limit]]


def card_action_split(command: str, *, working_directory: str | None = None,
                      limit: int = MAX_CARD_ACTIONS) -> tuple[list[str], int]:
    """主卡动作行怎么排：``(认得的那几条, 认不出的段数)``。

    2026-11-30 真机反馈后加的。用户原话：「拉总结不是让你显示所有……
    这里只要展示简述」。而老实现对认不出的命令把**截到 80 字的原文**摊在
    主卡上，一条命令能占两三行，把真正决策要用的那行挤到看不见。

    所以分两类处理：

    * **认得的那部分照旧逐条列**。它的"短语"是人话（「删除目录及其全部内容
      X」），短，而且是 B3 的安全件——「没被描述的动作等于被默认批准」。
      认得出的时候我们本来就能说人话，没有理由收起。
    * **认不出的那部分只报数量**。它的"短语"只能是截断的原文，摊开就是噪声。
      但**数量必须报**：不说"还有 2 条"，用户就不知道有第二条，
      那正是 B3 要防的那件事。原文一条不少地在「这是什么」里
      （``full_command`` + ``all_actions``）。

    认得的那几条**不因为位置靠后被 limit 切掉**：先过滤再取 limit，
    否则最危险的两段恰好认不出时，认得的那段会被连带藏起来。
    """
    facts = translate_segments(command, working_directory=working_directory)
    unknown = sum(1 for fact in facts if not fact.known and not _is_shell_noise(fact))
    known = [action_phrase(fact) for fact in facts if fact.known][:limit]
    return known, unknown


def card_action_split_from_analysis(analysis: CommandAnalysis,
                                    limit: int = MAX_CARD_ACTIONS) -> tuple[list[str], int]:
    facts = analysis.actions
    unknown = sum(1 for fact in facts if not fact.known and not _is_shell_noise(fact))
    known = [action_phrase(fact) for fact in facts if fact.known][:limit]
    return known, unknown


def unknown_actions_are_shell_noise(analysis: CommandAnalysis) -> bool:
    """分类器与卡片共用：所有未识别动作都只是 shell 噪音时为真。

    ``if ...; fi`` 会留下一个空段，``command_body_unknown`` 因此报“看不懂”；
    卡片侧早已把 ``if/then/printf/exit`` 过滤为噪音。分类层不能再把同一份
    事实判成 ``unclear/warn``。
    """
    return bool(analysis.actions) and all(
        fact.known or _is_shell_noise(fact) for fact in analysis.actions)


def all_action_phrases(command: str,
                       working_directory: str | None = None) -> list[str]:
    """**全部**动作短语，一条不省。「这是什么」用——主卡装不下的得有地方看。"""
    return [action_phrase(fact)
            for fact in translate_segments(command,
                                           working_directory=working_directory)]


def all_action_phrases_from_analysis(analysis: CommandAnalysis) -> list[str]:
    return [action_phrase(fact) for fact in analysis.actions]

# B7：这两句是"说不出具体内容"时的占位。它们不许出现在卡片上——
# 用户读到的是没有信息量的一句话，而它占的位置本可以放有用的东西。
# 真正影响判定的那句（"这个文件在它的工作目录之外"）**不算**占位，照常显示。
NON_SPECIFIC_SCOPES = frozenset({
    "看不出它会影响哪些文件",
    "影响范围不止一个文件",
})

def scope_is_specific(scope: str) -> bool:
    """这一行范围说得清具体内容吗。空话不算。"""
    text = str(scope or "").strip()
    return bool(text) and text not in NON_SPECIFIC_SCOPES


def consequence_is_specific(consequence: str) -> bool:
    """这一行后果说得清最坏结果吗。

    门槛是"比占位句长"：``UNKNOWN_CONSEQUENCE`` 与它的任何缩写都不算。
    """
    text = str(consequence or "").strip()
    if not text or text == UNKNOWN_CONSEQUENCE:
        return False
    return len(text) > len("后果：") + 4


def scope_line(facts: CommandFacts, working_directory: str | None) -> str:
    """影响面。**判据用没截过的目标**（``raw_targets``）。

    2026-11-29：这里原来拿 ``targets[0]``，而它是被截到
    ``COMMAND_DISPLAY_MAX``（80 字）的展示版。拿截过的路径判
    「在不在工作目录内」「是不是系统目录」，两条都会判错，而方向都是
    往松的方向错：

    * ``_under`` 判成"之外" → 档位抬到极高危（这条是往严的方向错，
      但卡片上会写着"它不在你的项目里"，而它明明在——**假的严重**）；
    * ``_is_system_path`` 判不出来 → 一条 79 字以上的
      ``C:\\Windows\\...`` 不再顶极高危，红条变黄条（**真的漏**）。

    截断是展示层的决定，判据要的是真路径，所以分开。
    """
    if not facts.known:
        return "看不出它会影响哪些文件"
    targets = tuple(facts.raw_targets or facts.targets)
    if len(targets) > 1:
        if any(_is_system_path(target) for target in targets):
            return "目标包含系统目录，改坏了系统起不来"
        if working_directory:
            outside = any(
                _is_absolute(target) and not _under(target, working_directory)
                for target in targets
            )
            uncertain = any(
                not _is_absolute(target)
                and (".." in target.replace("\\", "/").split("/") or "$" in target or "!" in target)
                for target in targets
            )
            if outside:
                return "至少一个目标在工作目录之外"
            if uncertain:
                return "影响范围包含工作目录外或不确定目标"
        return "影响多个目标，范围不止一个文件"
    target = targets[0] if targets else ""
    if not target:
        return facts.scope or "影响范围不止一个文件"
    if _is_system_path(target):
        return "这是系统目录，改坏了系统起不来"
    if not working_directory:
        return "不知道它的工作目录，说不清在不在范围内"
    if not _is_absolute(target):
        if ".." in target.replace("\\", "/").split("/"):
            return "这个目标在工作目录之外或范围不确定"
        # 普通相对路径：相对于会话的工作目录，所以算在内
        return "在它的工作目录之内，含它下面的所有内容" \
            if "目录" in facts.action else "在它的工作目录之内"
    inside = _under(target, working_directory)
    where = "在它的工作目录之内" if inside else "这个文件在它的工作目录之外"
    # 递归删除时补一句"含子目录"——影响面和单文件不一样
    return (f"{where}，含它下面的所有内容"
            if "目录" in facts.action else where)


# ── 事实摘要行（2026-11-24 真机验收 §5.1）────────────────────────────────
#
# 用户原话：第一行必须是能扫读的事实摘要，不是「建议拒绝 / 属于高风险」。
# 理由：用户要决策的是「这个文件删了要不要紧」，不是「这条被标了什么档」。
#
# 形态：``删除文件：<目标>（本会话工作目录内 · 不递归 · 13 B · 未被 git 跟踪）``
# 括号里是**这条请求独有**的判据；每张卡都重复的那句话（"高风险"）不放这里。
#
# **只描述能从命令本身推出来的事实，不碰文件系统**：本模块是纯函数层，
# 测试跑几百次不该去 stat 真实路径。文件大小/在不在由调用方（审批卡片）
# 用 ``file_facts`` 传进来，它那边有 try/except 兜着。

def fact_line(*, command: str, working_directory: str | None,
              file_facts: str = "") -> str:
    """主卡第一行：能扫读的事实摘要。

    ``file_facts`` 由调用方从文件系统读来（大小 / 在不在），
    **本函数不碰磁盘**——纯函数层的理由见上面的注释。
    """
    facts = translate_segments(command, working_directory=working_directory)
    top = facts[0] if facts else translate(command)
    action = top.action
    target = top.targets[0] if top.targets else ""
    # 目标不存在是比“删除 / 不可恢复”更强的事实：先把它顶到第一行，
    # 不再用风险限定语把它挤到截断的括号末尾。
    if "目标不存在" in file_facts:
        return f"目标当前不存在：{target}" if target else "目标当前不存在"
    head = f"{action}：{target}" if target and target not in action else action

    qualifiers: list[str] = []
    scope = scope_line(top, working_directory)
    qualifiers.extend(_compact_qualifiers(top, scope, working_directory))
    if file_facts:
        qualifiers.append(file_facts)
    body = " · ".join(part for part in qualifiers if part)
    return f"{head}（{body}）" if body else head


def _compact_qualifiers(facts: CommandFacts, scope: str,
                        working_directory: str | None) -> list[str]:
    """把 ``scope_line`` 的长句压成能并排读的短语。

    **不新造判据**：每个短语都从既有事实推（在不在工作目录内、递不递归、
    认不认得这条命令）。推不出来就不填——空一项比填错一项好。
    """
    out: list[str] = []
    if not facts.known:
        out.append("看不出它会影响什么")
        return out
    if "系统目录" in scope:
        out.append("系统目录")
    elif working_directory:
        out.append("本会话工作目录内" if "之内" in scope else "工作目录之外")
    # 递不递归只对删除类有意义（用户示例：`删 1 个文件 · 不递归`——
    # 那是在说"只动这一个，不殃及里面"）。非删除动作提它是句废话。
    if "删除" in facts.action:
        out.append("递归" if "含它下面的所有内容" in scope else "不递归")
    if facts.irreversible:
        out.append("不可恢复")
    return out


def card_lines(*, command: str, working_directory: str | None) -> dict[str, Any]:
    """主卡正文的前三行（规格 P3）。第四行结论由调用方填——词典不给结论。

    B3：``action`` 是**最危险那一段**的短语（与 ``actions[0]`` 相同），
    ``actions`` 是主卡上要列的全部动作短语（最危险的最多
    ``MAX_CARD_ACTIONS`` 条）。保留单数键是为了不打断既有调用方，
    真正决定"列几条"的是 ``actions``。

    B7：``consequence_specific`` / ``scope_specific`` 说这两行**有没有实质内容**。
    说不清的时候就别上卡片——一句「未知」占着最显眼的位置，
    比什么都不说更糟（用户会把它当成又一条废话划过去）。
    """
    facts = translate_segments(command, working_directory=working_directory)
    top = facts[0] if facts else translate(command)
    actions = card_actions(command, working_directory=working_directory)
    scope = scope_line(top, working_directory)
    return {
        "action": actions[0] if actions else action_phrase(top),
        "actions": actions,
        "consequence": f"后果：{top.consequence}",
        "scope": f"范围：{scope}",
        "consequence_specific": consequence_is_specific(top.consequence),
        "scope_specific": scope_is_specific(scope),
        "known": top.known,
        "irreversible": top.irreversible,
    }


def command_display_note(command: str) -> str:
    """命令超过卡片展示上限时的那一行提示。没超就返回空串。

    **这一行是安全件，不是装饰**：卡片只显示前 ``COMMAND_DISPLAY_MAX``
    字，而风险判定读的是全文。不告诉用户"你没看全"，就等于让他在
    信息不全的情况下点"允许"。所以超长时必须明说，并把全文指向
    「这是什么」——那里有等宽的完整原文。
    """
    total = command_length(command)
    if total <= COMMAND_DISPLAY_MAX:
        return ""
    return (f"命令共 {total} 字，只显示前 {COMMAND_DISPLAY_MAX} 字，"
            f"尾部未显示；完整命令在「这是什么」里")


def command_length(command: str) -> int:
    """命令的字数。**唯一来源**——播报、卡片、审计都用这一个数。

    老实现两处各算一遍，算法还不一样：播报那边数的是**渲染后的一行**
    （含【严重】前缀、定位尾巴，而命令本身早已被截到 80 字），
    审批那边数的是完整命令。同一条命令于是有两个字数
    （真机实测：播报 120 字 vs 审批 268 字）。
    用户是拿这个数字判断"我有没有看全"的——两个数字等于没有数字。
    """
    return len(" ".join(str(command or "").split()))


def first_banned(text: str) -> str | None:
    """返回第一个撞到的禁用词；没撞到返回 None。渲染与测试都用它自检。"""
    for phrase in (*BANNED_PHRASES, *BANNED_INTERNAL):
        if phrase in text:
            return phrase
    return None
