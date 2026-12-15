"""审批纯策略：风险分类、L1/L2 门控与建议安全收拢。

本模块不持有 Gateway 状态，不执行审批状态迁移；所有函数保持原有签名与返回值。
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .approval_cards import (
    ADVICE_STATE_FALLBACK,
    ADVICE_STATE_READY,
    AUTH_SCOPE_ADVICE,
    AUTH_SCOPE_AUTO,
    AUTH_SCOPE_REVIEW,
)
from .auto_review import REVIEW_MAX_COMMAND_CHARS
from .command_cards import unknown_actions_are_shell_noise
from .command_facts import path_safety_fact
from .command_types import SAFETY_RULES
from .commands import (
    ACTION_CLASS_IRREVERSIBLE,
    CONCLUSION_ALLOW,
    CONCLUSION_UNSURE,
    DEFAULT_ACTION_CLASS,
    DEFAULT_RISK_SEVERITY,
    INVALID_COMMAND,
    IRREVERSIBLE_CLASSES,
    RULE_DELETE,
    RULE_DISCARD,
    RULE_UNCLEAR,
    SEVERITY_CRITICAL,
    SEVERITY_ORDER,
    SEVERITY_WARN,
    TIER_EXTREME,
    TIER_RECOVERABLE,
    TIER_UNKNOWN,
    analyze_command,
    command_body_unknown,
    command_from_argv,
    conclusion_for,
    delete_targets,
    destroys_irreversible_state,
    has_unreadable_code,
    is_delete_command,
    parse_uncertainty,
    path_is_under,
    severity_for_tier,
)
from .rules import match_delete
from .sensitive_paths import ACCESS_WRITE

# ── 三层门控（规格 §1） ────────────────────────────────────────────────────

AUTO_OFF = "off"
AUTO_LOW_RISK_ONLY = "low_risk_only"
AUTO_DECIDE_VALUES = (AUTO_OFF, AUTO_LOW_RISK_ONLY)

# **极高危档本身不可被自动放行**（规格 §3 表：极高危"任何配置不得自动放行"）。
# 这是独立于动作类别的第二道墙：万一将来某条规则忘了声明类别，
# severity=critical 也照样挡住。于是 auto_decide_max_severity 这个旋钮
# 最高只能开到 warn——开到 critical 会被压回 warn 并在启动日志里说明。
AUTO_DECIDE_MAX_SEVERITY_CEILING = "warn"
DEFAULT_MAX_SEVERITY = "notice"

def _argv_of(tool_input: Any) -> tuple[str, ...] | None:
    """返回合法的 argv 结构；字符串命令或非法形状返回 None。"""
    if not isinstance(tool_input, dict):
        return None
    value = tool_input.get("command")
    if not isinstance(value, (list, tuple)):
        return None
    if not value or any(not isinstance(item, str) for item in value):
        return None
    return tuple(value)


def _command_of(tool_input: Any) -> str:
    """从 tool_input 里取命令原文。只认 ``command`` 一个键——不猜。

    **字符串与 argv 数组都认**（2026-11-29 E 批，真机探针抓到的）：

    Claude Code 的 ``Bash`` 工具入参是 ``{"command": "rm -rf build/"}``（字符串），
    而 Codex 的 shell 类工具是 ``{"command": ["rm","-rf","build/"]}``（argv 数组，
    上游 ``ShellToolCallParams.command: Vec<String>``）。

    老实现只认字符串，于是 Codex 过来的每一条命令这里都返回空串 →
    ``assess_risk`` 的 ``if tool_name == "Bash" and command`` 整个为假 →
    落到 ``DEFAULT_RISK_SEVERITY``（notice）/ 无规则 / ``recoverable``。
    **后果不是"分类粗了一点"**：用户授权过 ``auto_decide`` 时，
    ``rm -rf /`` 会被静默放行、一张卡都不弹。真机探针实录：
    ``rule="-" severity="notice" decided_by="ai"``。

    合法 argv 走 ``command_from_argv`` 的无损内部表示；展示用的平台渲染只在
    ``_command_text`` / ``_full_command`` 那一层，不能反过来送进分类器。
    """
    if not isinstance(tool_input, dict):
        return ""
    argv = _argv_of(tool_input)
    if argv is not None:
        return command_from_argv(argv)
    return _command_text(tool_input.get("command"), platform="posix")


def _class_for_tier(tier: str) -> str:
    """目标档位 → 动作类别。只有极高危显式声明"不可恢复"，
    其余按可恢复算（与"未判定时按可恢复"同一理由：宁可漏，不可错杀）。"""
    return (ACTION_CLASS_IRREVERSIBLE if tier == TIER_EXTREME
            else DEFAULT_ACTION_CLASS)


@dataclass(frozen=True)
class Classification:
    severity: str
    rule: str
    action_class: str
    tier: str
    analysis: Any


def _with_safety(result: Classification, analysis: Any) -> Classification:
    """把非删除安全事实合并进分类；复合命令取最坏结论。"""
    findings = [fact for fact in analysis.actions if fact.safety_rule]
    if not findings:
        return result
    worst = max(findings, key=lambda fact: SEVERITY_ORDER.get(fact.safety_severity, 0))
    severity = str(worst.safety_severity or result.severity)
    if (SEVERITY_ORDER.get(severity, 0) > SEVERITY_ORDER.get(result.severity, 0)
            or (severity == result.severity and severity != SEVERITY_CRITICAL)):
        action_class = (ACTION_CLASS_IRREVERSIBLE
                        if severity == SEVERITY_CRITICAL else result.action_class)
        return Classification(severity, str(worst.safety_rule), action_class,
                              result.tier, analysis)
    return result


def classify_command(command: str, working_directory: str | None,
                     analysis: Any | None = None,
                     argv: tuple[str, ...] | list[str] | None = None) -> Classification:
    """一条 Bash 命令的完整判定，连同统一事实快照一起返回。

    ``argv`` 存在时先消费原始参数结构，再生成无损的内部表示；展示用的
    Windows 命令行不参与分类，避免反斜杠被 POSIX 词法器当转义。
    """
    if argv is not None:
        command = command_from_argv(argv)
    analysis = analysis or analyze_command(command, working_directory)
    uncertain = not analysis.certain
    if analysis.has_delete:
        tier = analysis.tier
        action_class = _class_for_tier(tier)
        if action_class != ACTION_CLASS_IRREVERSIBLE \
                and destroys_irreversible_state(command):
            action_class = ACTION_CLASS_IRREVERSIBLE
        rule = (RULE_DISCARD
                if any(fact.known and fact.irreversible
                       for fact in analysis.discard_actions)
                else RULE_DELETE)
        result = Classification(severity_for_tier(tier), rule, action_class,
                                tier, analysis)
        return _with_safety(result, analysis)

    if any(fact.known and fact.irreversible
           for fact in analysis.discard_actions):
        tier = analysis.tier
        result = Classification(severity_for_tier(tier), RULE_DISCARD,
                                _class_for_tier(tier), tier, analysis)
        return _with_safety(result, analysis)

    if uncertain or command_body_unknown(command) or has_unreadable_code(command):
        # 纯 shell 关键字/内建在卡片侧已是噪音，分类层不能再用另一套口径
        # 把它报成 unclear/warn。真正未知动作仍有事实，不会被放行。
        if (not uncertain and not has_unreadable_code(command)
                and unknown_actions_are_shell_noise(analysis)):
            result = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                                    TIER_UNKNOWN, analysis)
        else:
            result = Classification(SEVERITY_WARN, RULE_UNCLEAR,
                                    DEFAULT_ACTION_CLASS, TIER_UNKNOWN, analysis)
        return _with_safety(result, analysis)
    result = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                            TIER_UNKNOWN, analysis)
    return _with_safety(result, analysis)


def _classify(command: str, working_directory: str | None
              ) -> tuple[str, str, str, str]:
    """兼容旧调用方：返回 ``(severity, rule, action_class, tier)``。"""
    result = classify_command(command, working_directory)
    return result.severity, result.rule, result.action_class, result.tier


def _file_path_of(tool_input: Any) -> str:
    if not isinstance(tool_input, dict):
        return ""
    value = tool_input.get("file_path")
    return value if isinstance(value, str) else ""


def classify_tool_input(tool_name: str, tool_input: Any,
                        working_directory: str | None = None,
                        argv: tuple[str, ...] | list[str] | None = None) -> Classification:
    """命令与 Write/Edit 共用的唯一风险入口。"""
    command = _command_of(tool_input)
    if command:
        return classify_command(command, working_directory, argv=argv)
    default = Classification(DEFAULT_RISK_SEVERITY, "", DEFAULT_ACTION_CLASS,
                             TIER_UNKNOWN, None)
    if str(tool_name or "").lower() not in {"write", "edit", "notebookedit"}:
        return default
    fact = path_safety_fact(_file_path_of(tool_input), ACCESS_WRITE)
    if fact is None:
        return default
    severity = str(fact.safety_severity or DEFAULT_RISK_SEVERITY)
    action_class = (ACTION_CLASS_IRREVERSIBLE
                    if severity == SEVERITY_CRITICAL else DEFAULT_ACTION_CLASS)
    return Classification(severity, str(fact.safety_rule), action_class,
                          TIER_UNKNOWN, None)


def assess_risk(tool_name: str, tool_input: Any,
                working_directory: str | None = None) -> tuple[str, str, str]:
    """评估一次工具调用。纯函数，不接模型。

    返回 ``(severity, rule, action_class)``。档位另由 ``assess_tier`` 取——
    两者同一份判定，只是视图不同，不会打架。

    ``action_class`` 是**独立于规则名**的一维：规则名会随规则库变，类别不会。
    门控只认类别与极高危档，所以新规则只要声明自己不可恢复就自动继承排除，
    不需要有人记得改门控（规格 §16.3 C3）。

    刻意不看 ``tool_input`` 里除命令以外的字段：猜动作是归因错的高发区。

    **门是 ``command`` 在不在，不是工具名**（2026-11-29 E 批）：

    老写法 ``if tool_name == "Bash" and command`` 有两处会漏。
    ① ``_command_of`` 只认字符串时，旧版/别家 argv 数组会让它整个为假；
    ② 就算①修好了，工具名那半句仍是第二处漏——上游把 shell 类工具的
    hook 名从 ``Bash`` 改成别的（或我们接第三家 Agent）时，
    这里会**静默**退回 notice，而 notice 在 ``auto_decide`` 授权下是被放行的那一档。

    shell 类工具仍只看 ``command``，不靠工具名猜动作。Write / Edit /
    NotebookEdit 是明确例外：只按 ``file_path`` 做写路径敏感分类，其他字段
    不参与风险判定；Read / Grep 等非写入工具保持 DEFAULT。
    """
    classified = classify_tool_input(tool_name, tool_input, working_directory)
    return classified.severity, classified.rule, classified.action_class


def assess_tier(tool_name: str, tool_input: Any,
                working_directory: str | None = None) -> str:
    """这次请求的**目标档位**。闸门与警示计数共用它（B2）。

    不是删除、也不是词典认得的不可恢复动作时返回 ``TIER_UNKNOWN``——
    那种请求根本不亮红条，给它一个具体档位只会让计数键无意义地散开。

    门与 ``assess_risk`` 同口径：看 ``command`` 在不在，不看工具名。
    两处门不一致的话，会出现"严重度是 critical 而档位是 unknown"这种
    自相矛盾的组合，而警示计数与闸门各信一边。
    """
    return classify_tool_input(tool_name, tool_input, working_directory).tier


def _rule_may_allow(record: Any) -> bool:
    """规则放行的**第二道墙**：现算的严重度 / 目标档位 / 规则类别都还得是低的那一档。

    ``allowrules.rule_key`` 里那道墙问的是"这条命令够不够格**建**规则"；
    这道问的是"现在这条请求够不够格**放行**"。两道故意不共用判据：
    键是**当时**按当时那条命令算的，而命中是**以后**的事，中间只要有一环
    漂移（分类改了、词典加了新词、档位算法换了），只有一道墙就会跟着漂。
    B0 原则 6 说的是同一件事——不靠上游自觉，靠结构限制。

    2026-11-28 A 修复加上。原来这条路通篇不看严重度，于是
    「始终允许」可以把一条 critical 也放掉。
    """
    if SEVERITY_ORDER.get(getattr(record, "severity", ""), 99) \
            >= SEVERITY_ORDER["critical"]:
        return False
    if getattr(record, "risk_tier", "") == TIER_EXTREME:
        return False
    if getattr(record, "rule", "") == RULE_DISCARD:
        return False
    if getattr(record, "rule", "") in SAFETY_RULES:
        return False
    return True


def _command_of_record(record: Any) -> str:
    """从挂起的审批记录里取命令原文。取不到就空串（→ 不进白名单）。"""
    request = getattr(record, "request", None)
    return str(getattr(request, "full_command", "") or "")


def request_has_command(request: Any) -> bool:
    """这条审批是否真的是 shell 命令请求。

    ``build_request`` 会精确设置 ``has_command``；兼容旧测试/手工构造的
    ``ApprovalRequest`` 时，再认工具名与非空 ``full_command``，避免把 Bash
    误判成文件工具。
    """
    if bool(getattr(request, "has_command", False)):
        return True
    if str(getattr(request, "full_command", "") or "").strip():
        return True
    return str(getattr(request, "tool_name", "") or "").strip() in {
        "Bash", "bash", "shell", "Shell", "run_command", "execute_command",
    }


def local_facts_for(record: Any) -> str:
    """B10 第 3 类输入：**目标本地事实**，一行给人也給模型看的话。

    只收四样：存不存在 / 是文件还是目录 / 多大 / 在不在工作目录里。
    **不看内容**（那可能是一整份源码或一份密钥），也**不读 git**
    （一次子进程调用换来一句"被跟踪/没被跟踪"，代价与注入面都不值）。

    全部来自本机文件系统，一次 ``stat`` 而已；拿不到就说"说不清"——
    事实说不清的时候编一条，比没有更坏。
    """
    request = getattr(record, "request", None)
    command = str(getattr(request, "full_command", "") or "")
    cwd = str(getattr(request, "working_directory", "") or "")
    targets = delete_targets(command)
    if not targets:
        return "（没有可检查的路径目标）"
    bits: list[str] = []
    for target in targets[:3]:
        path = Path(target)
        if not path.is_absolute() and cwd:
            path = Path(cwd) / path
        if not path.exists():
            bits.append(f"{target}：不存在")
            continue
        try:
            size = path.stat().st_size
        except OSError:
            bits.append(f"{target}：存在，大小说不清")
            continue
        kind = "目录" if path.is_dir() else "文件"
        inside = ""
        if cwd:
            inside = "，在当前目录内" if _is_under(path, cwd) else "，在当前目录外"
        bits.append(f"{target}：{kind}，约 {size} 字节{inside}")
    return "；".join(bits)


def _is_under(path: Path, root: str) -> bool:
    """路径是否在 root 之内。**转交 commands.path_is_under**（2026-11-26）。

    原来这里自己写了一份 ``Path.resolve()`` 版。两个问题：

    1. ``resolve()`` 对**相对路径按进程当前目录**解，而 N.E.K.O 的进程目录
       与会话工作目录没有关系——于是每条相对路径的删除，卡片都说
       "在当前目录外"；
    2. 更根本的：闸门（``commands._under``）与卡片这里是**两份判据**，
       而同一条命令两个答案，用户只能不信其中一边。

    现在只有 ``commands.path_is_under`` 一份。改 containment 改那里。
    """
    return path_is_under(str(path), root)


def effective_max_severity(configured: str) -> str:
    """把配置里的 L2 阈值夹到合法上限。纯函数，便于单测。

    极高危档不可被自动放行（规格 §3），所以阈值开到 ``critical`` 是没有意义的——
    它要么是用户没理解这个旋钮管什么，要么是想绕过极高危墙。压回 ``warn``
    并让调用方打日志，比默默接受一个"看起来开了其实开不动"的配置好。
    """
    wanted = str(configured or "").strip().lower()
    if wanted not in SEVERITY_ORDER:
        return DEFAULT_MAX_SEVERITY
    if SEVERITY_ORDER[wanted] > SEVERITY_ORDER[AUTO_DECIDE_MAX_SEVERITY_CEILING]:
        return AUTO_DECIDE_MAX_SEVERITY_CEILING
    return wanted


def auto_decide_gate(*, severity: str, ai_judgement: bool,
                     has_key: bool, auto_decide: str,
                     max_severity: str,
                     authorized_scopes: tuple[str, ...] = (),
                     action_class: str = DEFAULT_ACTION_CLASS,
                     readonly: bool = False) -> tuple[bool, str]:
    """L2 门控。返回 ``(是否放行, 原因)``。纯函数，便于单测。

    六条全中才放行，缺任何一条都给出**具体原因**——原因要能写进审计，
    不能只回一个 False 让人猜。授权检查排在 ai_judgement 之后、key 之前：
    配置说"要开"只是意愿，用户在授权入口签了字才算数。

    排除判据按**动作类别**与**极高危档**，不按规则名（规格 §16.3 C3）：
    规则名会随规则库增删而变，靠它排除就意味着每加一条规则都得回来改门控。
    所以这个函数**刻意不收 ``rule`` 参数**——收了就会有人顺着它写规则名判断。
    ``readonly`` 收的是一个**已算好的事实**（``rules.l2_readonly_allowed``
    的结果），不是命令字符串：解析留在 rules 里单测，门控只消费结论。

    ``readonly`` 默认 False（**不批**）：B2 之后删除类会按目标分档，
    `rm -rf build/` 落在可恢复档、阈值之内，没有这道白名单它就会被自动放行。
    默认不批意味着将来哪个调用点忘了算这个事实，L2 静默不生效——
    那是安全的失败方向。
    """
    if auto_decide != AUTO_LOW_RISK_ONLY:
        return False, f"auto_decide={auto_decide!r} 未开启"
    if not ai_judgement:
        # 不能跳级：没开 L1 就没有解释能力，此时的自动决定是黑箱代办。
        return False, "ai_judgement 未开启（L2 必须建立在 L1 之上）"
    if AUTH_SCOPE_ADVICE not in authorized_scopes:
        return False, "未确认 ai_judgement 授权（见 approval_authorize）"
    if AUTH_SCOPE_AUTO not in authorized_scopes:
        return False, "未确认 auto_decide 授权（见 approval_authorize）"
    if not has_key:
        return False, "未配置 api_key（没 key 不判断）"
    # 第一道墙：动作类别。不可恢复的一律排除，阈值开到顶也一样。
    if action_class in IRREVERSIBLE_CLASSES:
        return False, f"{action_class} 类动作永不进入 L2（无论阈值怎么设）"
    # 第二道墙：极高危档。独立于类别，防将来某条规则忘了声明类别。
    if SEVERITY_ORDER.get(severity, 99) >= SEVERITY_ORDER["critical"]:
        return False, f"风险 {severity} 属极高危档，任何配置不得自动放行"
    if SEVERITY_ORDER.get(severity, 99) > SEVERITY_ORDER.get(max_severity, 0):
        return False, f"风险 {severity} 超过阈值 {max_severity}，回落为 L1"
    # 第三道墙：只读白名单（B2）。可恢复 + 阈值之内也未必能自动放行——
    # 代办范围必须收敛到"看了不会出事"的命令。
    if not readonly:
        return False, "不在 L2 只读白名单内，回落为 L1"
    return True, "L2 门控通过"


def auto_review_gate(*, severity: str, rule: str, risk_tier: str,
                     enabled: bool, authorized_scopes: tuple[str, ...] = (),
                     command: str = "", action_class: str = DEFAULT_ACTION_CLASS,
                     uncertainty_reasons: tuple[str, ...] = (),
                     ) -> tuple[bool, str]:
    """B9：值得**去问模型一次**的本地门槛。过了才发起审查。

    与 ``auto_decide_gate`` 是两道不同的墙，别合起来：

    - ``auto_decide_gate`` 是"本地事实自己就够放行"（只读白名单），
      所以它要求 ``readonly``；
    - 这道是"本地说不准，让模型补一只眼"，所以**不要求白名单**——
      否则 B9 永远只会覆盖 `ls` 这类已经放行了的东西，白做。

    但本地仍然留着五道否决权（B0 原则 6：模型可能错误放权，
    不靠模型自觉，靠结构限制）：

    1. 没开 / 没签字 → 不问；
    2. critical 严重度 → 不问（极高危档任何配置不得自动放行）；
    3. 极高危档位 → 不问（工作区外 / 家目录 / 盘根 / 系统目录 / 目标不可解析）；
    4. 词典认得的不可恢复动作（``discard``，如 ``git reset --hard``）→ 不问。
       这一类本地已经知道"找不回来"，让模型一句话就放行不合理。
    5. 删除类不是可恢复档 → 不问。``warn/normal`` 删除仍然可能删掉源码或
       既有数据，不能靠模型一句 low+allow 就替用户放行。
    6. **命令超过 ``REVIEW_MAX_COMMAND_CHARS`` 字 → 不问**（2026-11-28，深审 E 条）。
       prompt 里命令是头尾各 200 字、中间省略；超过 400 字，中间那段模型
       一个字都没见过，而那正是塞 ``git push -f`` / ``chmod`` / ``schtasks``
       的位置。本地只判删除目标与词典项，中间漏过，它判 low+allow 就放行。

    过了这道门也只意味着"可以问"，**最终放行与否由模型那一侧的
    合法组合表决定**（``auto_review.parse_review``），且只有 ``low+allow`` 放行。

    ``command`` 不传就不做长度判断——调用方只有审批网关一处，它一直传。
    """
    if not enabled:
        return False, "自动审查档未开启"
    if AUTH_SCOPE_REVIEW not in authorized_scopes:
        return False, "未确认 auto_review 授权（见 approval_authorize）"
    if uncertainty_reasons or (command and parse_uncertainty(command)):
        return False, "命令解析不确定，不送自动审查"
    if action_class in IRREVERSIBLE_CLASSES:
        return False, "不可恢复动作不进自动审查"
    if SEVERITY_ORDER.get(severity, 99) >= SEVERITY_ORDER["critical"]:
        return False, f"风险 {severity} 属极高危档，任何配置不得自动放行"
    if risk_tier == TIER_EXTREME:
        return False, "目标属极高危档位，任何配置不得自动放行"
    if rule == RULE_DISCARD:
        return False, "词典已认定它不可恢复，不让模型一句话放行"
    if rule == RULE_DELETE or is_delete_command(command):
        if risk_tier != TIER_RECOVERABLE:
            return False, "删除类仅可恢复档可进自动审查，其余必须人工确认"
    if rule in SAFETY_RULES:
        return False, "敏感或系统安全动作不进自动审查"
    # 长度按**原文**算，不能走 command_length 的折叠空白口径：换行是 shell
    # 语义，折叠后长度变短，等于让模型只看到半条命令就放行。
    length = len(str(command or "").strip())
    if length > REVIEW_MAX_COMMAND_CHARS:
        return False, (f"命令 {length} 字超过自动审查上限 "
                       f"{REVIEW_MAX_COMMAND_CHARS} 字，中间段模型看不见")
    return True, "自动审查档门控通过"


def auto_allow_notice(*, tool_name: str, command: str, reason: str,
                      rule: str = "") -> str:
    """自动放行的通知。**固定三行，不加第四行**（P2，真机验收后重写）。

        已自动放行（低风险）
        它要执行：<命令>        ← 删除类写「它要删除：<目标>」
        理由：<一句，来自模型>

    为什么是这个形状：真机原文把模型名、授权版本、三重括号全挤进一行，
    主信息（到底放了什么）被埋在最里面，读起来像机制说明而不是一件事。
    用户在这一刻要回答的是"它干了什么、凭什么"，不是"这是哪一版授权"。

    **不进这里的东西**（全部只进审计，``audit_list`` 看得见）：
    模型名、授权版本、「模型建议 / 让模型先审一次」这类机制说明、
    以及怎么把它关掉。通知只留人做判断需要的那三行——
    多一行都是把最该被看见的那行往下推。

    **全文不许出现内部词**：``L2`` / ``auto_review`` / ``auto_decide`` /
    ``ai_judgement`` 一个都不许（P3）。用户不知道那些是什么。
    """
    text = " ".join(str(command or "").split())
    if not text:
        text = str(tool_name or "").strip() or "某个工具"
    if rule == RULE_DELETE or match_delete(text):
        targets = delete_targets(text)
        what = f"它要删除：{targets[0]}" if targets else f"它要删除：{text}"
    else:
        what = f"它要执行：{text}"
    return (f"已自动放行（低风险）\n"
            f"{what}\n"
            f"理由：{str(reason or '').strip() or '模型未给理由'}")


def auto_allow_setting_line(*, enabled: bool) -> str:
    """设置页常驻那一行：自动放行开着没有、怎么关（P2）。

    **只在这里说一次**：通知里再说一遍"可关闭"就是每件事都提醒一遍，
    而那正是用户被训练成无视提示的路径。放「这是什么」与首启日志各一处，
    notification 里没有。
    """
    return "自动放行：已开启（可关闭）" if enabled else "自动放行：未开启"


def advice_state(*, ai_judgement: bool, has_key: bool, backend_ready: bool,
                 authorized: bool = True) -> str:
    """卡片上"建议"那块显示成什么样。四种状态，都不许假装成功。

    ``authorized`` 单独一档：配置开了但用户没签字时，卡片必须说"未确认授权"，
    不能显示成"没有 key"——那是两件事，混起来用户不知道该去哪补。
    """
    if not ai_judgement:
        return ADVICE_STATE_FALLBACK
    if not authorized:
        return "unauthorized"
    if not has_key:
        return "no_key"
    if not backend_ready:
        return "pending_backend"
    return ADVICE_STATE_READY


# 模型建议与风险档冲突时，写进审计的那句话。
ADVICE_CONFLICT_NOTE = "模型建议与风险档冲突，已按无法判断呈现"


def safe_conclusion(suggestion: str, *, risk: str,
                    action_class: str, rule: str = "") -> tuple[str, str]:
    """把模型的建议收拢到安全区间。返回 ``(结论, 冲突说明)``。

    **critical / 不可恢复的请求永不显示「建议允许」**（规格 §2 硬规则 3）：
    模型硬说 allow 也降级成「无法判断」。理由很直白——这类动作一旦放行
    就没有第二次机会，而模型会错；一个没有依据的"建议允许"会替用户
    把最不该省的那一步省掉。

    注意它**只压 allow**：模型说 deny 时照样显示"建议拒绝"，说 unsure
    时照样显示"无法判断"。这是单向阀门，不是把建议整条关掉。

    放在这个模块而不是 model_advice：判据（风险档、动作类别）在这边，
    而建议客户端不该知道规则库怎么分级。
    """
    conclusion = conclusion_for(suggestion)
    high_risk = (action_class in IRREVERSIBLE_CLASSES
                 or rule == RULE_DISCARD
                 or SEVERITY_ORDER.get(risk, 0) >= SEVERITY_ORDER["critical"])
    if high_risk and conclusion == CONCLUSION_ALLOW:
        return CONCLUSION_UNSURE, ADVICE_CONFLICT_NOTE
    return conclusion, ""


_INVALID_COMMAND = INVALID_COMMAND


def _command_text(value: Any, *, platform: str | None = None) -> str:
    """命令字段的保真表示：字符串原样，argv 逐参数安全引用。

    分类与展示**故意分开**：分类先把 argv 无损规范化成 POSIX 引号形式，
    避免 Windows 反斜杠被 ``shlex`` 当转义；用户看到的文本则按运行平台
    渲染，Windows 用 ``list2cmdline``，POSIX 用 ``shlex.join``。

    非法形状返回一个带 ``$`` 的哨兵，让统一的 ``parse_uncertainty``
    把它判为不确定命令，而不是静默退化成 notice 后自动放行。
    """
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        if not value or any(not isinstance(item, str) for item in value):
            return _INVALID_COMMAND
        argv = list(value)
        renderer = subprocess.list2cmdline if (platform or os.name) == "nt" \
            else shlex.join
        return renderer(argv)
    if value is None:
        return ""
    return _INVALID_COMMAND
