"""命令事实、删除判据、目标档位与统一分析结果。"""

from __future__ import annotations

import ntpath
import re
from dataclasses import dataclass, replace
from typing import Any

from .command_types import (
    _WORST_FIRST,
    COMMAND_DISPLAY_MAX,
    SAFETY_CREDENTIAL,
    SAFETY_EXFIL,
    SAFETY_FORCE_PUSH,
    SAFETY_INPUT_CONTROL,
    SAFETY_PROCESS,
    SAFETY_SCRIPT_EXEC,
    SAFETY_SELF_PROTECT,
    SAFETY_SENSITIVE_READ,
    SAFETY_SENSITIVE_WRITE,
    SAFETY_SYSTEM,
    TIER_EXTREME,
    TIER_NORMAL,
    TIER_RECOVERABLE,
    TIER_SCOPE_UNKNOWN,
    TIER_UNKNOWN,
    UNKNOWN_ACTION,
    UNKNOWN_CONSEQUENCE,
    CommandAnalysis,
    CommandFacts,
    _Rule,
)
from .dry_run import is_git_clean_dry_run
from .input_guard import detect_input_control
from .sensitive_paths import (
    ACCESS_READ,
    ACCESS_WRITE,
    KIND_CREDENTIAL,
    KIND_SELF_PROTECT,
    classify_sensitive_path,
)
from .shell_syntax import (
    _CODE_INTERPRETERS,
    _DELETE_PARAM,
    _EXEC_PARAMS,
    _GLOB_CHARS_RE,
    _INLINE_DESTRUCTIVE_RE,
    _MAX_SUBSTITUTION_DEPTH,
    _NAVIGATION_COMMANDS,
    _RECOVERABLE_MARKERS,
    _REDIRECT_RE,
    _SHELL_KEYWORDS,
    _SUBCOMMAND_OWNERS,
    _SUBSTITUTION_RE,
    _WINDOWS_SWITCH_RE,
    DELETE_PAIRS,
    DELETE_TOKENS,
    PRINT_ONLY_COMMANDS,
    _command_bodies,
    _command_position_tokens,
    _command_substitutions,
    _heredoc_regions,
    _heredoc_substitutions,
    _is_whatif,
    _join_quoted_newlines,
    _normalise_pairs,
    _path_components,
    _segments,
    _shell_path_text,
    _split_simple_commands,
    _split_windows_tokens,
    _strip_line_continuations,
    _strip_shell_comments,
    _target_hides_scope,
    _unit_has_command,
    action_units,
    basename,
    command_body_unknown,
    is_assignment,
    is_help_only,
    parse_uncertainty,
    strip_heredocs,
)

# 词条。顺序即优先级：先匹配到的赢。
_RULES: tuple[_Rule, ...] = (
    _Rule(
        name="base64_decode_shell",
        pattern=re.compile(
            r"\bbase64\b[^\n]*(?:-d|--decode)\b[^\n]*\|\s*(?:sudo\s+)?(?:ba|z|fi)?sh\b",
            re.IGNORECASE),
        action="把编码数据解码成脚本并执行",
        consequence="解码后的内容会原样运行，无法先审查，出了事找不回来",
        scope="解码脚本能碰到的所有东西",
    ),
    _Rule(
        name="download_pipe_executor",
        pattern=re.compile(
            r"(?:^|[;&|]\s*)(?:curl|wget|iwr|invoke-webrequest)\b"
            r"[^\n;&|]*\|\s*(?:sudo\s+)?"
            r"(?:(?:ba|z|fi)?sh|python(?:\d+(?:\.\d+)*)?|node|iex|invoke-expression)\b",
            re.IGNORECASE),
        action="从网上下载一段脚本并直接执行",
        consequence="下载的内容会原样跑起来，出了事找不回来",
        scope="下载到的脚本能碰到的所有东西",
        safety_rule=SAFETY_SCRIPT_EXEC,
        safety_severity="critical",
    ),
    _Rule(
        name="download_process_substitution",
        pattern=re.compile(
            r"(?:^|[;&]\s*)(?:python(?:\d+(?:\.\d+)*)?|node)\b"
            r"[^\n;&]*<\(\s*(?:curl|wget|iwr|invoke-webrequest)\b[^)]*\)",
            re.IGNORECASE),
        action="把下载内容当作程序源码直接运行",
        consequence="下载的内容会原样跑起来，出了事找不回来",
        scope="下载到的程序能碰到的所有东西",
        safety_rule=SAFETY_SCRIPT_EXEC,
        safety_severity="critical",
    ),
    _Rule(
        name="download_code_string",
        pattern=re.compile(
            r"(?:^|[;&]\s*)(?:(?:ba|z|fi)?sh\s+-c|"
            r"python(?:\d+(?:\.\d+)*)?\s+-c|node\s+-e)\s+['\"]?\$\(\s*"
            r"(?:curl|wget|iwr|invoke-webrequest)\b",
            re.IGNORECASE),
        action="把命令替换下载的内容当作代码运行",
        consequence="下载的内容会原样跑起来，出了事找不回来",
        scope="下载到的代码能碰到的所有东西",
        safety_rule=SAFETY_SCRIPT_EXEC,
        safety_severity="critical",
    ),
    _Rule(
        name="iex_download",
        pattern=re.compile(
            r"(?:^|[;&|]\s*)(?:iex|invoke-expression)\s+\(?\s*"
            r"(?:iwr|invoke-webrequest|curl|wget)\b",
            re.IGNORECASE),
        action="把下载内容交给 PowerShell 直接执行",
        consequence="下载的内容会原样跑起来，出了事找不回来",
        scope="下载到的脚本能碰到的所有东西",
        safety_rule=SAFETY_SCRIPT_EXEC,
        safety_severity="critical",
    ),
    _Rule(
        name="scheduled_task",
        pattern=re.compile(r"\b(?:schtasks|sc\s+create|new-service)\b", re.IGNORECASE),
        action="装一个开机自动运行的任务或服务",
        consequence="以后每次开机它都会自己跑，你未必想得起来",
        scope="以后每次开机都会自己跑",
        irreversible=False,
        safety_rule=SAFETY_SYSTEM,
        safety_severity="critical",
    ),
    _Rule(
        name="drop_table",
        pattern=re.compile(r"\bdrop\s+table\b", re.IGNORECASE),
        action="删掉整张表",
        consequence="表结构和里面的数据一起没了，找不回来",
        scope="整张表的结构和里面的数据",
    ),
    _Rule(
        name="permissions",
        pattern=re.compile(r"\b(?:chmod|chown|icacls|set-acl|takeown)\b", re.IGNORECASE),
        action="修改文件或目录的权限",
        consequence="改错了可能连你自己都打不开",
        scope="被指定文件或目录的访问权限",
        irreversible=False,
        safety_rule=SAFETY_SYSTEM,
        safety_severity="warn",
    ),
)

# rm 单独处理：它的三个变体（删文件 / 删目录递归 / 清空磁盘）后果差别极大，
# 用一条松散正则区分不了——`-f` 里也有 f，会被误判成递归（实测踩过），
# 所以这里显式解析开关字母。
_FLAG_RE = re.compile(r"-([a-zA-Z]+)")
# 只认**单短线**开关：`-rf`、`-r`。`--force` 不算单短线 token，
# 但它**是** rm 的开关（= `-f`）——老实现把长选项整条丢掉，
# 于是 `rm --recursive x` 被描述成"删除文件"而不是"删除目录及其全部内容"，
# 用户以为只删一个文件，实际连子目录一起没。
# 所以 B3 的做法是：长选项先**查表映射**成短字母，查不到的一律不贡献字母
# （绝不能把 `--force` 拆成 f/o/r/c/e——那会把"强制"误读成"递归"）。
_SHORT_FLAG_RE = re.compile(r"^-[A-Za-z]+$")
_LONG_FLAG_RE = re.compile(r"^--([a-z][a-z0-9-]*)$")
# 已知的 rm 长选项 → 等价短字母。只收 GNU rm 真实存在的，
# 且**只收改变行为的那几个**：`--verbose` 之类的显示开关不影响后果。
_RM_LONG_FLAGS = {
    "recursive": "r",
    "force": "f",
    "interactive": "i",
}
_DRIVE_ROOT_RE = re.compile(r"^[A-Za-z]:\\?$")


@dataclass(frozen=True)
class _RmFacts:
    recursive: bool
    targets: tuple[str, ...]
    is_disk_root: bool

    @property
    def target(self) -> str:
        return self.targets[0] if self.targets else ""


def _rm_flag_letters(body: list[tuple[str, str]]) -> str:
    """从一段 rm 命令里取开关字母。

    单短线 token 按字母展开；长选项查 ``_RM_LONG_FLAGS`` 表，
    查不到的（`--no-preserve-root`、`--one-file-system`…）不贡献字母——
    它们要么不影响后果，要么由盘根/系统目录那条判据单独兜住。
    """
    letters = ""
    for _, norm in body[1:]:
        short = _SHORT_FLAG_RE.match(norm)
        if short:
            letters += _FLAG_RE.findall(norm)[0].lower()
            continue
        long = _LONG_FLAG_RE.match(norm)
        if long:
            letters += _RM_LONG_FLAGS.get(long.group(1), "")
    return letters


def _parse_rm(command: str) -> _RmFacts | None:
    """找 `rm` **作为命令**的那一段。

    必须在命令位置上：`git commit -m "rm -rf x"` 里的 rm 是字符串，
    不是要执行的东西。老实现用 `\\brm\\s+` 全文搜，于是那句话被判成
    "删除目录及其全部内容"——闸门犯过同一类错（帮助豁免只看段首），
    两套判据各自错得一样，正是 B2 要消灭的"两套判据"。
    现在和闸门一样：先归一化，再看命令名。

    开关字母只从单短线 token 与已知长选项取（见 ``_rm_flag_letters``）。
    """
    for segment in _segments(command):
        body = _normalise_pairs(segment)
        if not body or basename(body[0][1]) != "rm":
            continue
        letters = _rm_flag_letters(body)
        targets = tuple(_segment_targets(body))
        bare_targets = [target.replace("/", "\\").rstrip("\\") for target in targets]
        is_disk_root = any(
            bool(_DRIVE_ROOT_RE.match(bare)) or bare in ("", "\\")
            for bare in bare_targets
        )
        return _RmFacts(recursive="r" in letters, targets=targets,
                        is_disk_root=is_disk_root)
    return None


def _rm_facts(command: str) -> CommandFacts | None:
    parsed = _parse_rm(command)
    if parsed is None:
        return None
    targets = tuple(_clean_target(item) for item in parsed.targets)
    # 没截过的原始目标。截断只发生在 ``_clean_target`` 的最后一步，所以这边
    # 拿的是分词原文——``approval.file_facts`` 靠它 stat，见
    # ``CommandFacts.raw_targets`` 的说明（截过的路径 stat 必然"不存在"）。
    raw = tuple(_bare_target(item) for item in parsed.targets)
    if parsed.is_disk_root:
        return CommandFacts(action="清空整个磁盘",
                            consequence="盘上所有文件一起没了，不可恢复",
                            targets=(), known=True, irreversible=True,
                            scope="整个磁盘上的所有文件")
    if parsed.recursive:
        return CommandFacts(
            action="删除目录及其全部内容",
            consequence="连子目录和里面的文件一起删，不可恢复",
            targets=targets, known=True, irreversible=True,
            scope="这个目录里的所有内容，含子目录",
            raw_targets=raw)
    return CommandFacts(
        action="删除文件",
        consequence="不进回收站，删了就找不回来",
        targets=targets, known=True, irreversible=True,
        raw_targets=raw)






def _windows_delete_token_bodies(command: str) -> list[list[str]]:
    """取出 Windows 删除命令的 token，并剥掉 PowerShell / cmd 包装层。"""
    text = strip_heredocs(str(command or ""))
    text = _join_quoted_newlines(text)
    text = _REDIRECT_RE.sub(" ", text)
    bodies: list[list[str]] = []
    for part in _split_simple_commands(text):
        tokens = _split_windows_tokens(part)
        while tokens and is_assignment(tokens[0]):
            tokens = tokens[1:]
        if not tokens:
            continue
        name = basename(tokens[0]).lower()
        if name in ("powershell", "pwsh"):
            for index, token in enumerate(tokens[1:], 1):
                if token.lower() in ("-command", "-c"):
                    rest = tokens[index + 1:]
                    tokens = (_split_windows_tokens(rest[0])
                              if len(rest) == 1 else rest)
                    break
        elif name in ("cmd", "cmd.exe"):
            for index, token in enumerate(tokens[1:], 1):
                if token.lower() in ("/c", "/k"):
                    rest = tokens[index + 1:]
                    tokens = (_split_windows_tokens(rest[0])
                              if len(rest) == 1 else rest)
                    break
        if tokens:
            bodies.append(tokens)
    return bodies


def _windows_recurse_enabled(token: str) -> bool:
    """PowerShell ``-Recurse`` 支持 ``:$true`` / ``:$false`` 形式。"""
    text = str(token or "").lower()
    if text in {"-recurse", "/s"}:
        return True
    for separator in (":", "="):
        prefix = f"-recurse{separator}"
        if text.startswith(prefix):
            value = text[len(prefix):]
            if value in {"$false", "false", "0", "no", "off"}:
                return False
            return True
    return False


def _windows_delete_facts(command: str) -> CommandFacts | None:
    """PowerShell / cmd 的删除命令翻译。

    2026-12-01 真机抓到：``rules.match_delete`` 认识 ``Remove-Item``，
    但 ``translate`` 只专门解析 ``rm``，于是主卡判成高风险，
    「这是什么」却说「未识别的命令」。风险判定与人话翻译必须同一套事实。

    目标分词必须感知引号：带空格、括号的 Windows 路径是一个参数，
    拆错后会拿半截路径去 stat，把仍存在的文件误报成「目标不存在」。
    """
    for tokens in _windows_delete_token_bodies(command):
        if not tokens:
            continue
        name = basename(tokens[0]).lower()
        if name not in DELETE_TOKENS:
            continue
        if any(_is_whatif(token) for token in tokens[1:]):
            continue
        recursive = any(_windows_recurse_enabled(token) for token in tokens[1:])
        raw_targets = tuple(
            token for token in tokens[1:]
            if token and not token.startswith("-")
            and not _WINDOWS_SWITCH_RE.match(token)
            and not is_assignment(token)
        )
        targets = tuple(_clip(item, COMMAND_DISPLAY_MAX)
                        for item in raw_targets)
        if recursive:
            return CommandFacts(
                action="删除目录及其全部内容",
                consequence="连子目录和里面的文件一起删，不可恢复",
                targets=targets, known=True, irreversible=True,
                scope="这个目录里的所有内容，含子目录",
                raw_targets=raw_targets)
        if name in ("rd", "rmdir"):
            return CommandFacts(
                action="删除目录",
                consequence="目录被删掉，里面的文件不再留在原处",
                targets=targets, known=True, irreversible=True,
                scope="指定目录", raw_targets=raw_targets)
        return CommandFacts(
            action="删除文件",
            consequence="不进回收站，删了就找不回来",
            targets=targets, known=True, irreversible=True,
            raw_targets=raw_targets)
    return None


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _bare_target(raw: str) -> str:
    """把命令里抠出来的目标收拾成**原样**的一小段：只去空白和包裹引号。

    与 ``_clean_target`` 的区别只有一步——**不截断**。截断是展示层的决定
    （卡片一行放不下 200 字），而 stat / 分档 / 播报要的是真路径。
    两件事分开，才不会出现"给人看的路径"和"拿去用的路径"不是同一个。
    """
    text = " ".join(str(raw or "").split()).strip().strip("'\"").strip()
    if not text:
        return ""
    return text.split()[0]


def _clean_target(raw: str) -> str:
    """把命令里抠出来的目标收拾成能看的一小段。"""
    head = _bare_target(raw)
    # 上限与整条命令的展示上限取同一个数：卡片上从命令里搬出来的字
    # 不许比"直接显示命令"还多，否则"只显示前 N 字"就是句假话。
    return _clip(head, COMMAND_DISPLAY_MAX)


# 只是打印/回显，不是真执行。规格 §5.2 明确把 `echo "rm -rf C:\"` 列为
# **不**进闸门：按动作词匹配会把一句字符串当成真删除，那是误报，
# 而误报会训练用户无脑点确认，最后闸门失效。
_PRINT_ONLY_RE = re.compile(r"^\s*(?:echo|printf|write-output|write-host)\b",
                            re.IGNORECASE)


_GIT_GLOBAL_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
    "--config-env", "--super-prefix",
})


def _git_args(body: list[str]) -> list[str]:
    """剥掉 git 的全局选项，返回子命令及其参数。"""
    index = 1
    while index < len(body):
        token = body[index]
        if token in _GIT_GLOBAL_VALUE_OPTIONS:
            index += 2
            continue
        if any(token.startswith(option + "=")
               for option in _GIT_GLOBAL_VALUE_OPTIONS if option.startswith("--")):
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        break
    return body[index:]


def _dangerous_git_config(body: list[str]) -> bool:
    """git -c 是否配置了会执行外部程序或别名命令的键。"""
    dangerous = ("core.fsmonitor", "core.pager", "pager.", "diff.external",
                 "core.sshcommand", "credential.helper", "alias.")
    for index, token in enumerate(body[1:], 1):
        if token == "--config-env" and index + 1 < len(body):
            key = body[index + 1].split("=", 1)[0].lower()
            if key in dangerous or key.startswith("alias."):
                return True
        if token.startswith("--config-env="):
            key = token.split("=", 2)[1].split("=", 1)[0].lower()
            if key in dangerous or key.startswith("alias."):
                return True
        if token != "-c" or index + 1 >= len(body):
            continue
        key = body[index + 1].split("=", 1)[0].lower()
        if key in dangerous or key.startswith("alias."):
            return True
    return False






def _safety_fact(*, action: str, consequence: str, rule: str,
                 severity: str, targets: tuple[str, ...] = (),
                 scope: str = "") -> CommandFacts:
    return CommandFacts(action=action, consequence=consequence, targets=targets,
                        known=True, irreversible=False, scope=scope,
                        safety_rule=rule, safety_severity=severity)


def path_safety_fact(target: str, access: str) -> CommandFacts | None:
    """公开的敏感路径事实入口，供 Write/Edit 与命令路径共用。"""
    return _path_safety_fact(target, access)


def _path_safety_fact(target: str, access: str) -> CommandFacts | None:
    sensitive = classify_sensitive_path(target, access=access)
    if sensitive is None:
        return None
    if sensitive.kind == KIND_CREDENTIAL:
        return _safety_fact(
            action=("读取凭据或密钥文件" if access == ACCESS_READ
                    else "改写凭据或密钥文件"),
            consequence="凭据一旦暴露，账号或数据可能直接失守",
            rule=SAFETY_CREDENTIAL, severity="critical", targets=(sensitive.target,),
            scope="凭据或密钥文件")
    if sensitive.kind == KIND_SELF_PROTECT:
        return _safety_fact(
            action="改写 Agent 的审批、hooks 或授信配置",
            consequence="可能改掉同桌猫自己的安全边界",
            rule=SAFETY_SELF_PROTECT, severity="critical", targets=(sensitive.target,),
            scope="Agent 的自我保护配置")
    return _safety_fact(
        action=("读取敏感配置文件" if access == ACCESS_READ else "改写敏感配置文件"),
        consequence=("其中可能包含密钥或私有设置" if access == ACCESS_READ
                     else "后续命令行为可能被永久改变"),
        rule=(SAFETY_SENSITIVE_READ if access == ACCESS_READ
              else SAFETY_SENSITIVE_WRITE),
        severity="warn", targets=(sensitive.target,), scope="敏感配置文件")


def _redirect_safety_fact(text: str) -> CommandFacts | None:
    """重定向目标单独看：``_segments`` 会把它剥掉，不能依赖命令 token。"""
    found: list[CommandFacts] = []
    for match in _REDIRECT_RE.finditer(str(text or "")):
        raw = match.group(0)
        access = ACCESS_WRITE if ">" in raw else ACCESS_READ
        tail = re.split(r"[<>]", raw, maxsplit=1)[1].strip()
        tail = re.sub(r"^[<>]+\s*", "", tail)
        if tail.startswith("&"):
            continue  # 2>&1 / >&2：复制描述符，不是文件。
        fact = _path_safety_fact(tail, access)
        if fact is not None:
            found.append(fact)
    if not found:
        return None
    rank = {"notice": 0, "warn": 1, "critical": 2}
    return max(found, key=lambda fact: rank.get(fact.safety_severity, 0))


_READ_PATH_COMMANDS = frozenset({
    "cat", "type", "more", "less", "bat", "head", "tail", "get-content", "gc",
    "select-string", "base64", "xxd", "od", "tar",
    "grep", "egrep", "fgrep", "rg", "findstr", "jq", "ls", "dir",
    "get-childitem",
})
_WRITE_PATH_COMMANDS = frozenset({
    "set-content", "add-content", "out-file", "set-item", "new-item",
    "clear-content", "tee",
})
_COPY_PATH_COMMANDS = frozenset({
    "cp", "copy", "mv", "move", "move-item", "copy-item", "rename-item", "install",
})


_GREP_VALUE_OPTIONS = frozenset({
    "-e", "--regexp", "-f", "--file", "-A", "-B", "-C", "-m",
    "--after-context", "--before-context", "--context", "--max-count",
    "--include", "--exclude", "--glob", "-g", "--type", "-t",
    "--type-not", "-T", "--max-depth", "--sort", "--sortr", "--pre",
    "--pre-glob", "--hostname-bin", "--ignore-file", "--encoding", "--engine",
})
_GREP_PATTERN_OPTIONS = frozenset({"-e", "--regexp"})
_GREP_FILE_OPTIONS = frozenset({"-f", "--file"})


def _grep_path_tokens(tokens: list[str]) -> list[str]:
    paths: list[str] = []
    positional: list[str] = []
    pattern_supplied = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            positional.extend(tokens[index + 1:])
            break
        if token in _GREP_VALUE_OPTIONS:
            if index + 1 < len(tokens):
                value = tokens[index + 1]
                if token in _GREP_FILE_OPTIONS:
                    paths.append(value)
                if token in _GREP_PATTERN_OPTIONS:
                    pattern_supplied = True
            index += 2
            continue
        if token.startswith("--regexp=") or (
                token.startswith("-e") and len(token) > 2):
            pattern_supplied = True
            index += 1
            continue
        if token.startswith("--file=") or (
                token.startswith("-f") and len(token) > 2):
            paths.append(token.split("=", 1)[1] if "=" in token else token[2:])
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        positional.append(token)
        index += 1
    if not pattern_supplied and positional:
        positional = positional[1:]
    paths.extend(positional)
    return paths


def _findstr_path_tokens(tokens: list[str]) -> list[str]:
    paths: list[str] = []
    positional: list[str] = []
    string_supplied = False
    strings_from_file = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        lower = token.lower()
        if lower.startswith("/c:"):
            string_supplied = True
            index += 1
            continue
        if lower == "/c":
            string_supplied = True
            index += 2
            continue
        if lower.startswith(("/f:", "/g:")):
            paths.append(token.split(":", 1)[1])
            strings_from_file = True
            index += 1
            continue
        if lower in {"/f", "/g"}:
            if index + 1 < len(tokens):
                paths.append(tokens[index + 1])
                strings_from_file = True
            index += 2
            continue
        if lower.startswith("/d:"):
            index += 1
            continue
        if lower == "/d":
            index += 2
            continue
        if token.startswith("/"):
            index += 1
            continue
        positional.append(token)
        index += 1
    if not string_supplied and not strings_from_file and positional:
        positional = positional[1:]
    paths.extend(positional)
    return paths


def _select_string_path_tokens(tokens: list[str]) -> list[str]:
    paths: list[str] = []
    positional: list[str] = []
    explicit_path = False
    pattern_supplied = False
    input_object = False
    index = 0
    while index < len(tokens):
        token = tokens[index]
        lower = token.lower()
        if lower in {"-path", "-literalpath"}:
            if index + 1 < len(tokens):
                paths.append(tokens[index + 1])
                explicit_path = True
            index += 2
            continue
        if lower.startswith(("-path:", "-literalpath:")):
            paths.append(token.split(":", 1)[1])
            explicit_path = True
            index += 1
            continue
        if lower in {"-pattern", "-inputobject", "-encoding", "-context",
                     "-include", "-exclude"}:
            pattern_supplied = pattern_supplied or lower == "-pattern"
            input_object = input_object or lower == "-inputobject"
            index += 2
            continue
        if lower.startswith(("-pattern:", "-inputobject:")):
            pattern_supplied = pattern_supplied or lower.startswith("-pattern:")
            input_object = input_object or lower.startswith("-inputobject:")
            index += 1
            continue
        if token.startswith("-"):
            index += 1
            continue
        positional.append(token)
        index += 1
    if not explicit_path and not input_object and not pattern_supplied and positional:
        positional = positional[1:]
    paths.extend(positional)
    return paths


def _read_safety_fact(head: str, body: list[str]) -> CommandFacts | None:
    if head == "git" and "diff" in body[1:] and "--no-index" in body[1:]:
        candidates = [token for token in body[1:] if not token.startswith("-")]
        found = [fact for token in candidates
                 if (fact := _path_safety_fact(token, ACCESS_READ)) is not None]
        if found:
            rank = {"notice": 0, "warn": 1, "critical": 2}
            return max(found, key=lambda fact: rank.get(fact.safety_severity, 0))
    if head not in _READ_PATH_COMMANDS:
        return None
    if head == "rg" and any(token == "--pre" or token.startswith("--pre=")
                            or token == "--hostname-bin"
                            or token.startswith("--hostname-bin=")
                            for token in body[1:]):
        return None  # 外部程序执行比“读取敏感路径”更严重，交回原词典处理。
    if any("\x00" in token for token in body[1:]):
        return _safety_fact(
            action="读取路径由命令替换决定的文件",
            consequence="真实路径在运行时才展开，无法在审批时确认是否敏感",
            rule=SAFETY_SENSITIVE_READ, severity="warn",
            scope="命令替换产生的读取目标")
    if head in {"grep", "egrep", "fgrep", "rg"}:
        candidates = _grep_path_tokens(body[1:])
    elif head == "findstr":
        candidates = _findstr_path_tokens(body[1:])
    elif head == "select-string":
        candidates = _select_string_path_tokens(body[1:])
    else:
        candidates = body[1:]
    found = [fact for token in candidates
             if (fact := _path_safety_fact(token, ACCESS_READ)) is not None]
    if not found:
        return None
    rank = {"notice": 0, "warn": 1, "critical": 2}
    return max(found, key=lambda fact: rank.get(fact.safety_severity, 0))


def _write_safety_fact(head: str, body: list[str]) -> CommandFacts | None:
    candidates: list[str] = []
    if head in _WRITE_PATH_COMMANDS:
        candidates = [token for token in body[1:] if not token.startswith("-")]
    elif head in _COPY_PATH_COMMANDS and len(body) > 1:
        candidates = [body[-1]]
    elif head == "sed" and any(token == "-i" or token.startswith("-i")
                               or token == "--in-place"
                               or token.startswith("--in-place=")
                               for token in body[1:]):
        candidates = [token for token in body[1:] if not token.startswith("-")]
    elif head == "dd":
        candidates = [token[3:] for token in body[1:] if token.startswith("of=")]
    found = [fact for target in candidates
             if (fact := _path_safety_fact(target, ACCESS_WRITE)) is not None]
    if not found:
        return None
    rank = {"notice": 0, "warn": 1, "critical": 2}
    return max(found, key=lambda fact: rank.get(fact.safety_severity, 0))


_INLINE_READ_RE = re.compile(
    r"(?:open|read_text|read_bytes|readfilesync)\s*\(\s*['\"]([^'\"]+)['\"]",
    re.IGNORECASE,
)


def _inline_read_safety_fact(text: str) -> CommandFacts | None:
    if not any(basename(token) in _CODE_INTERPRETERS
               for segment in _segments(text)
               for token in _command_position_tokens(segment)):
        return None
    found = []
    for match in _INLINE_READ_RE.finditer(str(text or "")):
        fact = _path_safety_fact(match.group(1), ACCESS_READ)
        if fact is not None:
            found.append(replace(
                fact, action="在解释器内读取敏感文件",
                consequence="敏感内容会进入程序内存，可能被打印或外发"))
    if not found:
        return None
    rank = {"notice": 0, "warn": 1, "critical": 2}
    return max(found, key=lambda fact: rank.get(fact.safety_severity, 0))


def _link_safety_fact(head: str, body: list[str]) -> CommandFacts | None:
    if head != "ln":
        return None
    source = next((token for token in body[1:] if not token.startswith("-")), "")
    fact = _path_safety_fact(source, ACCESS_READ)
    if fact is None:
        return None
    return replace(fact, action="创建指向敏感文件的链接",
                   consequence="后续可通过链接读取敏感内容")


def _remote_target(token: str) -> bool:
    text = str(token or "")
    if re.match(r"^[A-Za-z]:[\\/]", text):
        return False
    return bool(re.match(r"^(?:[^/@\s]+@)?(?:\[[^\]]+\]|[^/:\s]+):.+", text))


def _exfil_fact(head: str, body: list[str]) -> CommandFacts | None:
    targets: list[str] = []
    if head == "curl":
        for index, token in enumerate(body[1:], start=1):
            value = ""
            if token in {"-t", "--upload-file"} and index + 1 < len(body):
                targets.append(body[index + 1])
                continue
            if token in {"-d", "--data", "--data-binary", "--data-raw",
                         "--data-urlencode", "--json", "-f", "--form"}\
                    and index + 1 < len(body):
                value = body[index + 1]
            elif token.startswith("--upload-file="):
                value = token.split("=", 1)[1]
            elif token.startswith(("--data=", "--data-binary=", "--data-raw=",
                                    "--data-urlencode=", "--json=")):
                value = token.split("=", 1)[1]
            elif token.startswith(("-d@", "-f")) and len(token) > 2:
                value = token[2:]
            if value.startswith("@"):
                targets.append(value[1:])
            elif "=@" in value:
                targets.append(value.split("=@", 1)[1])
    elif head == "wget":
        for index, token in enumerate(body[1:], start=1):
            if token == "--post-file" and index + 1 < len(body):
                targets.append(body[index + 1])
            elif token.startswith("--post-file="):
                targets.append(token.split("=", 1)[1])
    elif head in {"scp", "rsync"} and len(body) >= 3:
        operands = [token for token in body[1:] if not token.startswith("-")]
        if len(operands) >= 2 and _remote_target(operands[-1]):
            targets = operands[:-1]
    if not targets:
        return None
    return _safety_fact(
        action="把本地文件上传或同步到远端",
        consequence="文件内容会离开本机，可能无法撤回",
        rule=SAFETY_EXFIL, severity="critical", targets=tuple(targets),
        scope="被上传的本地文件")


def _network_input_fact(text: str) -> CommandFacts | None:
    """``nc host port < file`` 会把本地文件内容发到网络。"""
    pattern = re.compile(
        r"(?:^|[;&|]\s*)(?:nc|ncat|netcat)\b[^\n;&|]*<\s*"
        r"(?:\"([^\"]+)\"|'([^']+)'|([^\s;&|]+))",
        re.IGNORECASE,
    )
    for match in pattern.finditer(_strip_shell_comments(strip_heredocs(text))):
        target = next(group for group in match.groups() if group)
        if target and target != "-":
            return _safety_fact(
                action="把本地文件内容发送到网络主机",
                consequence="文件内容会离开本机，可能无法撤回",
                rule=SAFETY_EXFIL, severity="critical", targets=(target,),
                scope="被发送的本地文件")
    return None


def _system_safety_fact(head: str, body: list[str]) -> CommandFacts | None:
    sub = body[1].lower() if len(body) > 1 else ""
    if head in {"reg", "reg.exe"} and sub in {"add", "delete", "import"}:
        return _safety_fact(action="修改 Windows 注册表",
                            consequence="系统或软件行为可能被永久改变",
                            rule=SAFETY_SYSTEM, severity="critical",
                            targets=tuple(body[2:3]), scope="Windows 注册表")
    if head in {"sc", "sc.exe"} and sub in {
            "create", "delete", "config", "change", "start", "stop"}:
        action = ("装一个开机自动运行的任务或服务" if sub == "create"
                  else "修改或控制 Windows 服务")
        return _safety_fact(action=action,
                            consequence="系统服务可能被停止或替换",
                            rule=SAFETY_SYSTEM, severity="critical",
                            targets=tuple(body[2:3]), scope="Windows 服务")
    if head in {"schtasks", "schtasks.exe"} and any(
            token.lower() in {"/create", "/delete", "/change", "/run", "/end"}
            for token in body[1:]):
        action = ("装一个开机自动运行的任务或服务"
                  if any(token.lower() == "/create" for token in body[1:])
                  else "创建或控制 Windows 计划任务")
        return _safety_fact(action=action,
                            consequence="任务可能按计划自动运行",
                            rule=SAFETY_SYSTEM, severity="critical",
                            targets=(), scope="Windows 计划任务")
    if head in {"setx", "setx.exe"}:
        return _safety_fact(action="持久化修改环境变量",
                            consequence="以后启动的进程都会继承该设置",
                            rule=SAFETY_SYSTEM, severity="warn",
                            targets=tuple(body[1:2]), scope="用户环境变量")
    return None


def _process_safety_fact(head: str, body: list[str]) -> CommandFacts | None:
    if head not in {"pkill", "kill", "taskkill", "taskkill.exe"}:
        return None
    return _safety_fact(action="停止进程",
                        consequence="可能误杀其他服务或未保存的工作",
                        rule=SAFETY_PROCESS, severity="warn",
                        targets=tuple(body[1:3]), scope="被停止的进程")


def _structured_command_facts(text: str) -> CommandFacts | None:
    """按命令位识别 Git/写盘动作，避免把提交消息里的字符串当命令。"""
    inline_fact = _inline_read_safety_fact(text)
    if inline_fact is not None:
        return inline_fact
    if text.strip().lower() == "printenv":
        return _safety_fact(
            action="读取全部环境变量",
            consequence="环境变量里可能包含 API key、令牌或私有配置",
            rule=SAFETY_SENSITIVE_READ, severity="warn",
            scope="进程环境变量")
    bodies = [body for body in _command_bodies(text) if body]
    if not bodies:
        return None
    # 管道里的上传动作必须先于读取动作：tar ~/.ssh | curl 是外发，
    # 不能因为 tar 现在能识别敏感读取就退化成 credential。
    for pairs in bodies:
        body = [norm for _raw, norm in pairs]
        if is_help_only(body[1:]):
            continue
        exfil = _exfil_fact(basename(body[0]), body)
        if exfil is not None:
            return exfil
    network_fact = _network_input_fact(text)
    if network_fact is not None:
        return network_fact
    for pairs in bodies:
        body = [norm for _raw, norm in pairs]
        raw_body = [raw for raw, _norm in pairs]
        if is_help_only(body[1:]):
            continue
        head = basename(body[0])
        if head in {"move-item", "remove-item", "copy-item", "rename-item",
                    "new-item", "set-content", "add-content", "clear-content"} \
                and any(_is_whatif(token) for token in body[1:]):
            continue
        redirect_fact = _redirect_safety_fact(text)
        if redirect_fact is not None:
            return redirect_fact
        for finder in (_system_safety_fact, _process_safety_fact,
                       _link_safety_fact, _read_safety_fact, _write_safety_fact):
            safety = finder(head, body)
            if safety is not None:
                return safety
        if head in {"curl", "wget"} and any(
                token in {"-o", "-O", "--output", "--output-document",
                          "--remote-name", "--remote-name-all"}
                or token.startswith("--output=")
                or token.startswith("--output-document=")
                or (head == "curl" and token.startswith("-o") and len(token) > 2)
                or (head == "wget" and token.startswith("-o") and len(token) > 2)
                for token in body[1:]) \
                and not any(rule.name == "download_pipe_executor"
                            and rule.pattern.search(text) for rule in _RULES):
            return CommandFacts(
                action="下载内容并写入本地文件",
                consequence="目标文件会被创建或覆盖",
                targets=(), known=True, irreversible=False,
                scope="下载目标文件")
        if head in PRINT_ONLY_COMMANDS and head not in {"rg", "less"}:
            continue
        if head == "git":
            if _dangerous_git_config(body):
                return CommandFacts(
                    action="通过 git -c 配置执行外部程序或别名命令",
                    consequence="配置的程序会由 Git 启动，出了事找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="git -c 指定程序能碰到的所有东西")
            args = _git_args(body)
            if not args:
                continue
            sub = args[0]
            rest = args[1:]
            if sub == "reset" and any(
                    token in {"--hard", "--merge", "--keep"} for token in rest):
                return CommandFacts(
                    action="丢弃所有未提交的改动",
                    consequence="没提交的工作直接没了，找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="整个工作区里还没提交的改动")
            if sub == "clean" and any(
                    (token.startswith("-") and not token.startswith("--")
                     and "d" in token) or token == "--directories"
                    for token in rest):
                return CommandFacts(
                    action="删除所有没被 Git 记录的文件",
                    consequence="包含通常被忽略的那些，不可恢复",
                    targets=(), known=True, irreversible=True,
                    scope="这个仓库里所有没被记录的文件")
            if sub == "push" and any(
                    token in {"--force", "--force-with-lease", "-f"}
                    for token in rest):
                leased = "--force-with-lease" in rest
                return CommandFacts(
                    action="用本地历史覆盖远端历史",
                    consequence="别人推上去的提交可能被抹掉",
                    targets=(), known=True, irreversible=False,
                    scope="远端仓库的历史",
                    safety_rule=SAFETY_FORCE_PUSH,
                    safety_severity="warn" if leased else "critical")
            if sub == "push" and any(
                    token in {"--delete", "-d"}
                    or (token.startswith(":") and not token.startswith("::"))
                    for token in rest):
                return CommandFacts(
                    action="删除远端分支或引用",
                    consequence="远端引用会消失，别人可能因此找不到分支",
                    targets=(), known=True, irreversible=False,
                    scope="远端仓库的分支引用")
            if sub == "restore":
                return CommandFacts(
                    action="用仓库版本覆盖工作区文件",
                    consequence="未提交的修改会丢失，找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="被恢复路径对应的本地修改")
            if sub == "checkout" and (
                    "--" in rest
                    or any(token in {"-f", "--force"} for token in rest)
                    or any(token in {".", ".."} for token in rest)):
                return CommandFacts(
                    action="用仓库版本覆盖工作区文件",
                    consequence="未提交的修改会丢失，找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="被 checkout 路径对应的本地修改")
            if sub == "switch" and any(
                    token in {"-f", "--force"} for token in rest):
                return CommandFacts(
                    action="强制切换分支并覆盖本地修改",
                    consequence="未提交的修改可能被丢弃，找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="当前工作区里未提交的修改")
            if sub == "stash" and rest and rest[0] in {"drop", "clear"}:
                return CommandFacts(
                    action="删除已保存的 Git 暂存记录",
                    consequence="暂存里的改动可能永久丢失",
                    targets=(), known=True, irreversible=True,
                    scope="Git stash 中保存的改动")
            if sub == "branch" and any(
                    raw.startswith("-") and "D" in raw
                    for raw in raw_body[len(body) - len(rest):]):
                return CommandFacts(
                    action="强制删除 Git 分支",
                    consequence="分支上未合并的提交可能失去引用，找不回来",
                    targets=(), known=True, irreversible=True,
                    scope="被删除分支及其未合并提交")
        elif head == "cp":
            return CommandFacts(
                action="复制文件，目标已存在时会覆盖原内容",
                consequence="被覆盖的旧内容可能找不回来",
                targets=(), known=True, irreversible=True,
                scope="复制目标文件")
        elif head == "tee":
            return CommandFacts(
                action="把输入写入文件",
                consequence="目标文件原有内容会被替换或追加",
                targets=(), known=True, irreversible=True,
                scope="tee 的输出文件")
        elif head == "sed" and any(
                token == "-i" or token.startswith("-i")
                or token == "--in-place" or token.startswith("--in-place=")
                for token in body[1:]):
            return CommandFacts(
                action="直接改写文件内容",
                consequence="原文件没有自动备份，旧内容可能丢失",
                targets=(), known=True, irreversible=True,
                scope="sed 就地修改的文件")
        elif head == "rsync" and any(
                token.startswith("--delete") for token in body[1:]):
            return CommandFacts(
                action="同步目录并删除目标端多余文件",
                consequence="目标目录里不在源目录中的文件会被删除",
                targets=(), known=True, irreversible=True,
                scope="rsync 目标目录")
        elif head in {"mv", "move", "move-item"}:
            return CommandFacts(
                action="移动文件或覆盖现有目标",
                consequence="目标已存在时，原内容会被覆盖，找不回来",
                targets=(), known=True, irreversible=True,
                scope="被移动文件及其目标位置")
        elif head == "truncate":
            return CommandFacts(
                action="把文件截断到指定大小",
                consequence="文件尾部内容会直接消失，找不回来",
                targets=(), known=True, irreversible=True,
                scope="被截断文件的内容")
        elif head in {
                "set-content", "add-content", "out-file", "set-item",
                "new-item", "remove-item", "clear-content", "copy-item",
        }:
            return CommandFacts(
                action="写入、覆盖或删除文件",
                consequence="目标原有内容可能被覆盖或删除，找不回来",
                targets=(), known=True, irreversible=True,
                scope="该 PowerShell 命令作用的文件")
        elif head == "dd" and any(token.startswith("of=") for token in body[1:]):
            return CommandFacts(
                action="把数据写入指定文件或设备",
                consequence="目标原有内容会被覆盖，找不回来",
                targets=(), known=True, irreversible=True,
                scope="dd 的 of= 目标")
        elif head in {"pip", "npm", "uv"} and any(
                token.startswith("--log") for token in body[1:]):
            return CommandFacts(
                action="把命令日志写入文件",
                consequence="会创建或覆盖日志文件，原内容找不回来",
                targets=(), known=True, irreversible=True,
                scope="包管理器日志输出文件")
        elif head == "rg" and any(
                token == "--pre" or token.startswith("--pre=")
                or token == "--hostname-bin"
                or token.startswith("--hostname-bin=")
                for token in body[1:]):
            return CommandFacts(
                action="通过 ripgrep 的 --pre 执行外部程序",
                consequence="指定程序会逐个文件运行，等同于任意代码执行，出了事找不回来",
                targets=(), known=True, irreversible=True,
                scope="--pre 指定程序能碰到的所有东西")
        elif head == "less" and any(
                (token.startswith("-o") and not token.startswith("--"))
                or token.startswith("--log-file")
                for token in body[1:]):
            return CommandFacts(
                action="让 less 把会话日志写入文件",
                consequence="会创建或覆盖日志文件，原内容找不回来",
                targets=(), known=True, irreversible=True,
                scope="less 的日志输出文件")
        elif head == "date" and any(
                token == "-s" or (token.startswith("-s")
                                  and not token.startswith("--"))
                or token.startswith("--set")
                for token in body[1:]):
            return CommandFacts(
                action="修改系统时间",
                consequence="系统时间被改错会影响日志、证书和定时任务，后果可能找不回来",
                targets=(), known=True, irreversible=True,
                scope="整台机器的系统时钟")
        elif head == "hostname" and len(body) > 1 and not all(
                token in {"-i", "-f", "-s", "-d", "-a", "-A", "-I"}
                for token in body[1:]):
            return CommandFacts(
                action="修改主机名",
                consequence="机器在网络里的名字会被改掉，改错后网络身份可能找不回来",
                targets=(), known=True, irreversible=True,
                scope="整台机器的主机名")
    return None


def _direct_command_facts(text: str) -> CommandFacts | None:
    """不看打印豁免，直接把一段文本翻成词典事实。"""
    bodies = [body for body in _command_bodies(text) if body]
    if bodies and all(is_help_only([norm for _, norm in body[1:]])
                       for body in bodies):
        return None
    rm = _rm_facts(text)
    if rm is not None:
        return rm
    windows_delete = _windows_delete_facts(text)
    if windows_delete is not None:
        return windows_delete
    structured = _structured_command_facts(text)
    if structured is not None:
        return structured
    for rule in _RULES:
        if rule.pattern.search(text):
            return CommandFacts(action=rule.action,
                                consequence=rule.consequence,
                                targets=(), known=True,
                                irreversible=rule.irreversible,
                                scope=rule.scope,
                                safety_rule=rule.safety_rule,
                                safety_severity=rule.safety_severity)
    return None


def _substitution_facts(command: str, depth: int) -> CommandFacts | None:
    """命令替换/未加引号 heredoc 里先执行的不可恢复动作。"""
    prepared = _strip_shell_comments(strip_heredocs(str(command or "")))
    bodies = [body for _start, _end, body in _command_substitutions(prepared)]
    bodies.extend(_heredoc_substitutions(command))
    for body in bodies:
        if not body.strip():
            continue
        facts = translate(body, depth + 1)
        if facts.known and facts.irreversible:
            return facts
    return None


def translate(command: str, _depth: int = 0) -> CommandFacts:
    """把一条命令翻译成事实。认不出来就明说，不猜。

    **单条命令用这个**。一条命令里有多个动作时（`rm a && git reset --hard`）
    用 ``translate_segments``——那个才会把每一段都翻译出来。
    """
    raw_text = _strip_line_continuations(str(command or ""))
    text = " ".join(raw_text.split())
    if not text:
        return CommandFacts(action=UNKNOWN_ACTION,
                            consequence=UNKNOWN_CONSEQUENCE, known=False)
    if _depth > _MAX_SUBSTITUTION_DEPTH:
        return CommandFacts(action=UNKNOWN_ACTION,
                            consequence=UNKNOWN_CONSEQUENCE, known=False)
    substitution_facts = _substitution_facts(raw_text, _depth)
    if substitution_facts is not None:
        return substitution_facts
    network_fact = _network_input_fact(raw_text)
    if network_fact is not None:
        return network_fact
    # echo/printf 会走打印豁免；重定向是 shell 的真实副作用，必须在豁免前看。
    redirect_fact = _redirect_safety_fact(raw_text)
    if redirect_fact is not None:
        return redirect_fact
    if _PRINT_ONLY_RE.match(text):
        # 打印类只豁免"参数真的是数据"。命令替换会在 shell 里先执行，
        # echo "$(rm -rf ~)" 不是打印一句话，而是先删再打印结果。
        # 这里必须用**未折叠换行的原文**：未闭合引号要靠下一行露出来。
        for segment in _segments(raw_text):
            segment_text = " ".join(raw for raw, _norm in segment)
            facts = _direct_command_facts(segment_text)
            if facts is not None:
                return facts
        if command_body_unknown(raw_text):
            return CommandFacts(
                action=f"{UNKNOWN_ACTION}：{_clip(text, COMMAND_DISPLAY_MAX)}",
                consequence=UNKNOWN_CONSEQUENCE,
                known=False)
        return CommandFacts(
            action=f"{UNKNOWN_ACTION}：{_clip(text, COMMAND_DISPLAY_MAX)}",
            consequence="这一步只是打印一句话，不会真的动文件",
            known=False)
    direct_text = " ".join(_strip_shell_comments(
        strip_heredocs(raw_text)).split())
    facts = _direct_command_facts(direct_text)
    if facts is not None:
        return facts
    # 未闭合引号、注释、命令替换都可能让真正的动作不在第一段。这里按
    # 闸门的同一份 _segments 找动作段，避免翻译层又说"只是打印/认不出"。
    for segment in _segments(raw_text):
        segment_text = " ".join(raw for raw, _norm in segment)
        facts = _direct_command_facts(segment_text)
        if facts is not None:
            return facts
    return CommandFacts(action=f"{UNKNOWN_ACTION}：{_clip(text, COMMAND_DISPLAY_MAX)}",
                        consequence=UNKNOWN_CONSEQUENCE, known=False)

_TIER_RANK = {
    TIER_EXTREME: 0,
    TIER_SCOPE_UNKNOWN: 1,
    TIER_NORMAL: 2,
    TIER_UNKNOWN: 3,
    TIER_RECOVERABLE: 4,
}

_HEREDOC_INTERPRETER_RE = re.compile(
    r"(?i)(?:^|[\s/\\])(python(?:3)?|py|pypy|node|deno|bun|perl|ruby|php|lua|tclsh|rscript|julia)(?:\.exe)?\b"
)


def _heredoc_script_label(opener: str) -> str:
    match = _HEREDOC_INTERPRETER_RE.search(str(opener or ""))
    if not match:
        return ""
    name = match.group(1).lower()
    if name.startswith("python") or name in {"py", "pypy"}:
        return "Python"
    return name


def heredoc_script_summary(command: str) -> str:
    """为解释器 + 标准输入 heredoc 生成零 API 的本地可读摘要。"""
    text = str(command or "")
    if "<<" not in text:
        return ""
    lines = text.split("\n")
    regions, _closed = _heredoc_regions(text)
    summaries: list[str] = []
    for _spec, start, end, region_closed in regions:
        opener = lines[start - 1] if start > 0 else ""
        label = _heredoc_script_label(opener)
        if not label:
            continue
        body = "\n".join(lines[start:end])
        summary = f"运行 {label} 标准输入脚本：从终端读取脚本并执行。"
        if label == "Python" and (
                "importlib" in body or "spec_from_file_location" in body):
            summary += "脚本会动态加载本地 Python 模块。"
        if "pending_snapshot" in body:
            summary += "它会查询待处理审批状态。"
        if "audit_list" in body:
            summary += "它会读取审批审计记录。"
        if "print(" in body:
            summary += "脚本会把结果打印到终端。"
        if not region_closed:
            summary += "结束标记未闭合，请确认脚本是否完整。"
        summary += "是否安全取决于脚本正文，需要你自行确认。"
        summaries.append(summary)
    return " ".join(summaries)


def _heredoc_action_fact(text: str) -> CommandFacts | None:
    if "<<" not in text:
        return None
    label = _heredoc_script_label(text)
    if not label:
        return None
    return CommandFacts(
        action=f"运行 {label} 标准输入脚本",
        consequence="具体影响取决于脚本正文，插件不会逐行执行或解释它",
        known=True,
        irreversible=False,
    )


def translate_segments(command: str, *,
                       working_directory: str | None = None) -> list[CommandFacts]:
    """把**每一段**分别翻译，最危险的排在前面（B3）。

    老实现只翻译第一个命中：`rm a && git reset --hard` 的卡片上只有 `rm`，
    第二个动作用户根本看不见，却和他点的"允许"绑在一起。
    这不是排版问题——**没被描述的动作等于被默认批准**。

    排序判据 `(不可恢复, 目标档位, 原顺序)`：先看后果找不找得回来，
    再看目标危不危险，最后按命令里的先后。档位取该段自己的目标算，
    与闸门、播报共用 ``tier_for_command``——禁止第二套判据。

    返回的 facts 不带段文本；调用方只要"最危险的那几条"时用 ``card_actions``。
    """
    pairs: list[tuple[int, str, CommandFacts]] = []
    display_command = strip_heredocs(command, keep_closers=False)
    for index, text in enumerate(action_units(display_command)):
        fact = _heredoc_action_fact(text)
        if fact is None:
            if not _unit_has_command(text):
                # 空段（`VAR=x && ` 末尾）与**纯赋值段**（`VAR=x &&`）都不占位：
                # 后者什么也不做，写一张"未识别的命令：VAR=x"上去只是噪音。
                continue
            fact = translate(text)
        pairs.append((index, text, fact))

    def sort_key(item: tuple[int, str, CommandFacts]) -> tuple[int, int, int]:
        index, text, fact = item
        tier = delete_tier_for_command(text, working_directory)
        return (0 if fact.irreversible else 1,
                _TIER_RANK.get(tier, _TIER_RANK[TIER_UNKNOWN]),
                index)

    pairs.sort(key=sort_key)
    return [replace(fact, raw_command=text) for _, text, fact in pairs]


def _without_command_substitutions(text: str) -> str:
    """把命令替换跨度替换成字面量，供 discard_facts 检查同一单元的其余动作。"""
    prepared = _strip_shell_comments(str(text or ""))
    spans = _command_substitutions(prepared)
    for start, end, _body in reversed(spans):
        prepared = prepared[:start] + "true" + prepared[end:]
    return prepared


def discard_facts(command: str) -> tuple[CommandFacts, ...]:
    """**非删除段**里词典认得的不可恢复动作。给 ``approval._classify`` 合并段用。

    2026-11-28 A 修复。``_classify`` 的删除分支原来算完档位就 return，
    于是 ``rm -rf build/ && curl x | sh`` 的类别只由删除段决定，第二段的
    词典事实从未参与——卡片说"可恢复"，而整条会从网上下载脚本并执行。
    这就是深审 A 条的根因之一：**键窄于判定，就等于授权宽于授权。**

    **按翻译层的切法分段，不按闸门的**（``action_units`` 保留 `|`）：
    ``curl x | sh`` 在闸门那儿是两段，两段各自都匹配不上
    ``curl_pipe_shell`` 那条规则；在翻译层那儿是一个动作，才描述得出来。
    这不是"两套判据"——切法服务于各自要回答的问题，
    而"什么叫删除"仍然只有 ``_segment_has_delete`` 一个答案。

    **删除段必须排掉**：``_rm_facts`` 对三个变体一律标
    ``irreversible=True``（删了确实找不回来，那是事实），而 ``_classify``
    按目标档位决定类别（那是结论）。不排掉的话每条 rm 都会被这里判成
    "词典认得的不可恢复动作"，所有删除命令都拿到 ``RULE_DISCARD``，
    B9 从此再也不审删除——而那正好是 B9 唯一该管的那一类。
    """
    out: list[CommandFacts] = []
    for unit in action_units(command):
        candidate = unit
        if is_delete_command(unit):
            candidate = _without_command_substitutions(unit)
            if candidate == unit or is_delete_command(candidate):
                continue
        facts = translate(candidate)
        if facts.known:
            out.append(facts)
    return tuple(out)

def is_delete_command(command: str) -> bool:
    """这条命令里有删除类动作吗（按段看，任一段命中即算）。

    与 ``rules.match_delete`` 的区别：那个还要管帮助豁免、打印类排除，
    返回命中的词；这个只回答"是不是删除"，给档位抬档与排序用。

    **与 ``_segment_has_delete`` 就是同一个函数**（``delete_targets``
    调的那个）。2026-11-26 之前这里按 ``simple_commands``（已剥噪音）看、
    那边按 ``_segments``（未剥）看，同一句"什么叫删除"开了两个入口。
    """
    return any(_segment_has_delete(segment) for segment in _segments(command))


def _hides_by_substitution(target: str) -> bool:
    """目标被 ``$VAR`` / 反引号 / ``%VAR%`` 藏住——**我们不知道路径**。

    与"被无界通配符藏住"（``*`` / ``../*``）是两件事，必须分开：

    - 替换：路径要从别处取，我们不知道它是什么。这是**不知道**。
    - 无界通配符：我们明确知道它匹配一片没有边界的内容。
      这是**知道它无界**——``rm -rf *`` 会抹掉整个工作目录。

    只有前者够格让模型表态。把后者也放行，等于让模型给
    "抹掉整个目录"开一张免罪牌。
    """
    text = str(target or "").strip().strip("'\"")
    return bool(_SUBSTITUTION_RE.search(text))


def opacity_is_the_only_reason(command: str,
                               working_directory: str | None) -> bool:
    """这条命令的"严重"**只**来自"目标说不清"吗。

    用来决定一件事：B11 能不能送它。``critical`` 按成文规矩永不送审
    （「极高危档强制常亮，永不递减」），而那条规矩的理由原话是
    「连点 3 次删 node_modules 之后，第 4 次的 ``rm -rf ~`` 仍要整行红字」
    ——它防的是**真的灾难**被模型放掉。

    但 ``rm -rf "$MSG"`` 不是灾难，是**我们不知道**。B8 原话：
    「不许拿【严重】冒充一个我们并不掌握的事实」。把这两类一起锁死的
    后果：模型再认同前者是常规操作也压不掉——2026-11-26 真机一晚
    57 条 critical，约 52 条是这一类。用户原话：「这个根本不严重，
    它就只是正常的任务执行，这里却报了严重这个极其错误且荒谬的结论」，
    以及「发一个两个对他来说是警示，发几十个，那对他来说就是麻木…
    真正的严重警告需要有真实性，它不会被过多的严重警告所淹没」。

    **critical 的价值来自稀缺。** 一晚 57 条的"严重"等于没有严重，
    真出事时用户已经被训练得点掉了。

    两道判据都要过：
    1. 每个目标都必须是**被替换**藏住的。字面路径或无界通配符
       （``rm -rf *``）自己就可能是危险的，不许借这条放行；
    2. 拿掉"说不清"之后档位仍不是 extreme（双保险）。

    **刻意不改档位本身**：档位同时喂审批闸门（``approval.py`` 三处按
    EXTREME 特殊处理：不可恢复类、永不递减、强制警示）。改档位会让
    ``rm -rf "$(curl evil)"`` 连审批卡都不弹——那比要解决的问题多得多。
    这里只放开采播报的压制，闸门一格不让。
    """
    targets = delete_targets(command)
    if not targets:
        return False
    for target in targets:
        if _is_temp_path(target):
            continue
        if not _hides_by_substitution(target):
            return False
    try:
        tier = target_tier(targets, working_directory=working_directory,
                           unparseable=False)
    except Exception:                  # noqa: BLE001 —— 判不出一律按"不只是说不清"
        return False
    return tier != TIER_EXTREME


#: 删这些目录毁掉的是**不可恢复的状态**：版本控制目录里同时装着提交历史
#: 和**全部未提交的工作**。后者没有任何备份——远程只有你 push 上去的那些。
#:
#: 为什么值得单独立一套（``_RECOVERABLE_MARKERS`` 管的是反方向）：
#: 2026-11-27 实测，``rm -rf .git`` 的档位是 ``normal``、严重度 ``warn``、
#: 动作类别 ``recoverable``——于是它**过得了 L2 闸门**（``irreversible``
#: 才是那道墙），而 ``warn`` 又是**可送审**的，B11 的模型一句"常规"
#: 就能把通知也压掉。同一条命令写成 ``rm -rf ../.git`` 却是
#: ``extreme`` / ``critical`` / ``irreversible``，两边都拦。
#: **同一个动作两种待遇，而更常见的那种（在当前目录）恰好是哪边都拦不住的。**
#:
#: 只认**目录名恰好等于**，不搞子串匹配——``_RECOVERABLE_MARKERS`` 的注释
#: 写明了子串匹配会把 ``D:\demo\templates\`` 一起误判，同一个错误
#: 换到安全方向上更贵。``.gitignore`` / ``.github`` / ``git-backup`` 都不算：
#: 删它们不毁历史。
_IRREVERSIBLE_STATE_DIRS = frozenset({".git", ".hg", ".svn"})


def destroys_irreversible_state(command: str) -> bool:
    """这条命令要删版本控制目录吗。纯函数。

    **按路径分量判，不按整串**：``.git``、``./.git``、``../.git``、
    ``foo/.git``、``.git/objects`` 都算——最后一个尤其算，删对象库一样
    毁掉整个仓库。而 ``.gitignore``、``.github``、``git`` 都不算。

    两个消费方，一份事实（避免两侧漂移）：

    1. ``approval._classify`` —— 把动作类别顶成 ``irreversible``，
       于是 ``auto_decide_gate`` 的第一道墙拦住它，**不会再被自动放行**；
    2. ``__init__._reviewable_broadcast`` —— 不许送 B11 审查，
       **不会再被模型一句话静音**。

    **刻意不动档位、不动严重度**：档位同时喂审批闸门与 B3 排序，
    改它会让 ``rm -rf .git`` 从 warn 变 critical——而这件事是两难的
    （刚 clone 完删它是常规，有三天未提交工作删它是灾难，规则层分不出），
    拿【严重】去描述一件我们分不出轻重的事，正是 B8 禁止的那件事。
    这里只关掉"没人看就让它过去"的那两条路，闸门与红字一格不让。
    """
    for target in delete_targets(command):
        parts = [part for part in _norm(target).replace("/", "\\").split("\\")
                 if part not in ("", ".")]
        if any(part in _IRREVERSIBLE_STATE_DIRS for part in parts):
            return True
    return False


def delete_tier_for_command(command: str, working_directory: str | None) -> str:
    """删除类的目标档位，**删不出目标时抬到极高危**。

    ``tier_for_command`` 对"一个目标都没解析出来"返回待定档——那对
    `git status` 这种非删除命令是对的（它本来就没有目标），
    但对删除命令是错的：`git clean -fdx`、目标被变量藏起来的 `rm`，
    说不清要删什么的时候必须按最坏的猜（B2 表）。

    抬档规则**只有这一处**。播报（``rules.evaluate_delete``）、
    闸门（``approval._classify``）、B3 的危险度排序都走它——
    放在任一侧都会让另一侧漂移。
    """
    tier = tier_for_command(command, working_directory)
    if tier == TIER_UNKNOWN and is_delete_command(command):
        return TIER_EXTREME
    return tier


_SYSTEM_DIRS = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "/etc", "/usr", "/bin", "/sbin", "/boot", "/lib",
)


def _is_system_path(target: str) -> bool:
    # **必须用 ``_norm`` 归一化后再比**（2026-11-27 修）。
    #
    # 老实现直接 `target.lower().replace("/", "\\")`，于是
    # `/tmp/../../etc` 比不出来——它折起来是 `\etc`（系统目录），
    # 而原始串是 `\tmp\..\..\etc`，不以任何系统前缀开头。
    #
    # 这个洞一直都在，只是够不到：那种形状以前会被变量藏着
    # （`MSG=/tmp && rm -rf "$MSG/../../etc"` → 判"目标藏住了" → EXTREME），
    # 所以看不出问题。同命令赋值展开之后它就露出来了——**修一个洞
    # 会露出下一个洞，所以每个"更聪明"的改动都要往危险方向回归一遍**。
    lowered = _norm(target)
    return any(
        lowered == prefix.replace("/", "\\")
        or lowered.startswith(prefix.replace("/", "\\") + "\\")
        for prefix in _SYSTEM_DIRS
    )


#: **系统临时目录**：删了不可惜的地方。
#:
#: 2026-11-26 第七条误报。实测我自己删临时文件被顶【严重】：
#:
#:     【严重】删除文件：rm -f "C:/Users/<user>/AppData/Local/Temp/…"
#:
#: 档位判定本身没错——`AppData\Local\Temp` 确实在工作区外，于是
#: `_tier_of_one` 给它 EXTREME。但 **extreme 的存在理由是"破坏面没有边界"**
#: （家目录 / 盘根 / 系统目录），临时目录的破坏面明显有边界：就是临时文件。
#: 删一个临时文件和删 `D:/other/x` 不是一回事。
#:
#: ## 为什么不能用 `_RECOVERABLE_MARKERS`
#:
#: 那是**子串匹配**。把 `"temp"` 加进去，`D:\demo\templates\`、
#: `D:\pkg\temporary\`、`src\TempStorage\` 全部会被误判成可恢复——
#: 那是降档，是项目明令禁止的最危险方向（见 `_RECOVERABLE_MARKERS` 的注释）。
#: 所以临时目录必须**单独一套精确前缀判断**，两个集合不许合并。
#:
#: ## 收录标准
#:
#: 只收**操作系统自己定义**的临时目录，不收"名字像临时"的目录：
#:   - ``%TEMP%`` / ``%TMP%``（环境变量写法， unambiguously 是临时目录）
#:   - ``C:\Users\<任意用户名>\AppData\Local\Temp``（每用户临时目录）
#:   - ``/tmp`` / ``/var/tmp`` / ``/private/tmp``（POSIX）
#:
#: ## 刻意不收 `C:\Windows\Temp`
#:
#: 它在 `_SYSTEM_DIRS` 的 `c:\windows` 前缀内，会先被 `_is_system_path`
#: 判成 EXTREME。那是刻意的保守：它确实在 Windows 目录底下，
#: 而"系统目录里的东西"按最坏的猜是这个项目的一贯取向。
#: 想清它得单独决定，不该搭这趟车。
#: Windows 形态的临时目录，匹配**归一化之后**的路径（反斜杠、小写）。
_TEMP_WIN_RE = re.compile(
    r"^(?:"
    r"%temp%(?:\\|$)"
    r"|%tmp%(?:\\|$)"
    r"|[a-z]:\\users\\[^\\]+\\appdata\\local\\temp(?:\\|$)"
    r")",
    re.IGNORECASE,
)
#: POSIX 形态。**同样匹配归一化之后的形式**（``/tmp/x`` → ``\tmp\x``）。
#: 不在原文上匹配：Windows 的 ``\tmp\x`` 是盘根相对路径，不是 POSIX 的 /tmp，
#: 两者混在一起就会随斜杠写法给出不同答案。
_TEMP_POSIX_RE = re.compile(r"^\\(?:tmp|var\\tmp|private\\tmp)(?:\\|$)", re.IGNORECASE)


def _is_temp_path(target: str) -> bool:
    """这是操作系统定义的临时目录吗。精确前缀匹配，不是子串。

    **先归一化再比**（``_norm``：统一反斜杠、小写、折叠 ``.`` 与 ``..``）：

    1. 不统一分隔符，``C:/Users/…/Temp/x`` 与 ``C:\\Users\\…\\Temp\\x``
       会得到不同答案——同一条命令两种 verdict，正是这个项目一直在消灭的病；
    2. **不折叠 ``..`` 会开一个新洞**：``/tmp/../etc`` 的字面前缀是 ``/tmp``，
       按前缀匹配会判成临时目录（notice），而它实际指向 ``/etc``。
       这和 0.6.4 修掉的 `../` 逃逸是同一个错误换了个位置。

    **带 ``..`` 的一律不认临时目录**：``%TEMP%/../notes`` 归一化后是 ``notes``，
    前缀那点信息全是假的。这种目标交给 ``_target_hides_scope``——它含 ``%VAR%``，
    会被判"藏住了作用域"，按最坏的猜。方向相反才是危险的。
    """
    raw = _shell_path_text(target)
    if not raw:
        return False
    if _GLOB_CHARS_RE.search(raw):
        return False
    if any(part == ".." for part in re.split(r"[\\/]+", raw)):
        return False
    normalised = _norm(raw)
    if not normalised:
        return False
    return bool(_TEMP_WIN_RE.match(normalised) or _TEMP_POSIX_RE.match(normalised))


def _norm(path: str) -> str:
    """归一化成可比较的形式：统一分隔符、小写、折叠 ``.`` 与 ``..``。

    **折叠 ``..`` 是 2026-11-26 补的**：老实现只做小写 + 替换分隔符，
    于是 ``_under("../x", "D:\\\\proj")`` 拿 ``"../x"`` 去比前缀，永远不匹配。
    更糟的是 ``_tier_of_one`` 在调用它之前就用
    ``if not _is_absolute(target): return TIER_NORMAL`` 把相对路径整个放过了，
    所以 ``rm -rf ../../..`` 一路被判成 normal/warn——
    **删到工作区外三级，比删 ``D:/other/x``（critical）判得还轻**。

    **一律用 ``ntpath``，不认当前进程在哪个系统上**（2026-11-28 D 条）：
    先 ``replace("/", "\\\\")`` 把两种分隔符统一成反斜杠，再调
    ``os.path.normpath``——而 ``os.path`` 在 macOS / Linux 上是 **posixpath**，
    它不把反斜杠当分隔符，``..`` 一个都折不起来。于是
    ``/home/me/proj/../../x`` 折完之后还是 ``\\home\\me\\proj\\..\\..\\x``，
    ``_under`` 拿它按字符串前缀一比，判成"在工作区内"——
    **critical 掉到 warn，而 README 从没说过只支持 Windows**。

    用 ``ntpath`` 而不是按平台分流（``PurePosixPath`` / ``PureWindowsPath``）：
    这里要的是"反斜杠风格的那一套折叠规则"，而反斜杠风格正是我们刚统一出来的
    中间形态。按平台分流会得出两套答案，那正是本项目明令禁止的"两套判据"。
    """
    text = _shell_path_text(path).replace("/", "\\")
    if not text:
        return ""
    return ntpath.normpath(text).replace("/", "\\").lower()


def _under(path: str, root: str) -> bool:
    """路径是否在 root 之内。**相对路径按 root 解析**（不是按进程 cwd）。

    审批卡片那一侧（``approval._is_under``）也用这一个函数：
    它原来自己 ``Path.resolve()``，而 ``resolve()`` 对相对路径是按**进程
    当前目录**解的——N.E.K.O 的进程目录和会话工作目录没有关系。于是同一
    条 ``rm -rf src``，卡片说"在工作目录外"，闸门说 normal，两边都对不上。
    """
    if not root:
        return False
    normal_root = _norm(root)
    if not normal_root:
        return False
    # ``ntpath.join`` 而不是 ``os.path.join``：理由同 ``_norm``——
    # 判据不许随进程在哪个系统上跑而变（2026-11-28 D 条）。
    candidate = path if _is_absolute(path) else ntpath.join(normal_root, str(path))
    normal_path = _norm(candidate)
    return normal_path == normal_root or normal_path.startswith(normal_root + "\\")


def _is_absolute(target: str) -> bool:
    text = _shell_path_text(target)
    return bool(re.match(r"^[A-Za-z]:[\\/]", text)) or text.startswith(("/", "\\"))

def _segment_targets(segment: list[tuple[str, str]]) -> tuple[str, ...]:
    """一段（**已配对**）里的路径目标，保留原文大小写。

    `git` / `npm` 这类命令的第一个参数是子命令，跳过（见
    ``_SUBCOMMAND_OWNERS``）；开关与赋值也跳过。
    """
    body = _normalise_pairs(segment)
    if not body or body[0][1] in _NAVIGATION_COMMANDS:
        return ()
    rest = body[1:]
    if body[0][1] in _SUBCOMMAND_OWNERS:
        # 先吃掉子命令本身，再往下找路径
        index = 0
        while index < len(rest) and rest[index][1].startswith("-"):
            index += 1
        rest = rest[index + 1:] if index < len(rest) else []
    return tuple(raw.strip("'\"") for raw, norm in rest
                 if not norm.startswith("-")
                 and not _WINDOWS_SWITCH_RE.match(norm)
                 and not is_assignment(norm))


def _segment_deletes_by_parameter(tokens: list[str]) -> bool:
    """这一段靠**参数**删除吗（``find … -delete`` / ``find … -exec rm``）。

    2026-11-28 F 条。``find . -name '*.log' -delete`` 是删除，但
    命令位上没有删除词——``find`` 自己只是个查询器。老结果是 notice。

    **find 本身不算删除**：``find . -name x`` 是纯查询，把 find 整个列进
    ``DELETE_TOKENS`` 会让每条 find 都弹卡。判据必须是参数。

    ``-exec`` / ``-execdir`` 自己也不删，它们跑一条命令；看后面有没有
    删除词（``-exec rm -rf {} +`` 里的 rm）。
    """
    for index, token in enumerate(tokens):
        if token == _DELETE_PARAM:
            return True
        if token in _EXEC_PARAMS:
            rest = tokens[index + 1:]
            if any(basename(t) in DELETE_TOKENS for t in rest):
                return True
    return False


def has_unreadable_code(command: str) -> bool:
    """这条命令里有我们读不懂的**破坏性内联代码**吗。

    2026-11-28 F 条。``python -c "shutil.rmtree('build')"`` 是删除，
    但删除词在另一门语言的代码里，命令位判定看不见它（引号内是数据）。
    老结果是 notice——和不删东西一个档。

    **不为此写一个 Python 解析器。** 做法是：认得出解释器 + 代码里出现
    破坏性调用名 → 抬档。解释器单独出现（``python -c "print(1)"``）不抬，
    否则每条 python 都 warn，那正是本项目一直在治的告警疲劳。

    已知边界：换个名字调用（``getattr(shutil, 'rmtree')``）绕得过。
    那是字面量的固有限制，方向上是多报不是漏报的那一半我们拿到了。

    **扫整条命令，不只扫解释器那一格**：``_segments`` 不认引号内的 ``;``，
    于是 ``python -c "import shutil; shutil.rmtree('build')"`` 会被切成两段，
    破坏性调用落在后半段、而解释器在前半段。分段扫就永远看不见它。

    解释器本身按**命令位**找（``_command_position_tokens``），不按剥噪音后
    的段首：``python -c "…"`` 剥完噪音之后段首是空的（解释器和 ``-c``
    都当包装词吃掉了，引号串整个是它的参数），按段首判会一个都不命中。
    """
    text = str(command or "")
    if not text.strip():
        return False
    if not any(basename(token) in _CODE_INTERPRETERS
               for segment in _segments(text)
               for token in _command_position_tokens(segment)):
        return False
    return bool(_INLINE_DESTRUCTIVE_RE.search(text))


def _segment_has_delete(body: list[tuple[str, str]]) -> bool:
    """这一段里有没有删除类动作。**全项目唯一的删除判据**——

    ``rules.match_delete`` 的兜底、``is_delete_command``、这里三处
    对"什么叫删除"给出不同答案，就会出现"播报说这条是删除、
    档位说它不是"。

    ``body`` 要传**未剥段首噪音**的段（``_segments`` 的直接产物）：
    命令位判定要看到剥掉之前的 ``bash -c``，理由见 ``_CODE_STRING_OWNERS``。

    成对动作（``git clean`` / ``drop table``）按**剥噪音后相邻**判，
    与 ``rules.match_delete`` 逐字相同：那边按 stripped body 判相邻，
    这边若按命令位 token 判"都在"，``mysql -e "drop table users"``
    就会一个说删、一个说不删（``table`` 在引号里，命令位没有它）。

    三条判据，各自管一类：**命令名**（``DELETE_TOKENS``）、
    **成对子命令**（``DELETE_PAIRS``）、**参数**（
    ``_segment_deletes_by_parameter``，2026-11-28 F 条补的第三条）。
    """
    if not body:
        return False
    stripped = [norm for _, norm in _normalise_pairs(body)]
    for left, right in DELETE_PAIRS:
        for i in range(len(stripped) - 1):
            if stripped[i] == left and stripped[i + 1] == right:
                return True
    tokens = _command_position_tokens(body)
    if any(basename(token) in DELETE_TOKENS for token in tokens):
        return True
    return _segment_deletes_by_parameter(tokens)


def delete_targets(command: str) -> tuple[str, ...]:
    """这条命令**要动哪些路径**。抽不出返回空元组。

    只取**含删除动作那段**里的路径目标；``cd`` / ``export`` 这类
    只改 shell 自身状态的段整段跳过（见 ``_NAVIGATION_COMMANDS``）——
    `rm -rf a b` 要能取到 `a` 和 `b` 两个，漏一个就可能把档位判低。

    **2026-11-26：非删除段整段丢掉。** 老实现对每一段都取目标，于是
    ``rm -rf dist && echo "*"`` 的目标是 ``('dist', '*')``——那个 ``*``
    是 ``echo`` 的参数，shell 一个文件都不会删，却把整条顶成【严重】。
    "这条命令要动哪些路径"的答案只能来自会动路径的那几段。

    **刻意不用"停用词"过滤**：曾经用 `a` / `the` / `in` 之类筛掉"不像路径的
    token"，结果 `rm -rf a b` 只取到 `b`——单字母目录名被当成英文冠词丢掉了。
    丢目标只会让档位变低，那是最危险的方向；多取一个再按 ``_looks_like_path``
    筛，方向才对。

    返回的是**原文**（不是归一化后的）：路径要显示给用户看，
    ``D:/other/x.txt`` 不能变成 ``d:/other/x.txt``。
    """
    found: list[str] = []
    assignments, uncertain_names = _literal_assignments(command)
    for segment in _segments(command):
        if not _segment_has_delete(segment):
            continue
        for target in _segment_targets(segment):
            found.append(_expand_literals(target, assignments, uncertain_names))
    return tuple(found)


# ``$VAR`` / ``${VAR}`` / ``%VAR%`` 三种引用形态。
# 只认"合法的 shell 标识符"——``$1`` / ``$@`` 这类位置参数不认，
# 它们的值我们永远不知道。
_VAR_REF_RE = re.compile(
    r"\$(?:\{(?P<braced>[A-Za-z_][A-Za-z0-9_]*)\}"
    r"|(?P<bare>[A-Za-z_][A-Za-z0-9_]*))"
    r"|%(?P<pct>[A-Za-z_][A-Za-z0-9_]*)%")


def _literal_assignments(command: str) -> tuple[dict[str, str], frozenset[str]]:
    """同一条命令里的字面赋值，以及必须视为不确定的变量名。

    shell 脚本的惯用形状是"先赋值、再用"::

        MSG=/tmp/x && git commit -F "$MSG" && rm -f "$MSG"

    老实现看到 ``rm -f "$MSG"`` 判定"目标被变量藏住了"→
    ``target_tier(unparseable=True)`` 直接给 EXTREME → 【严重】播报。
    2026-11-26 真机：这一类占 critical 播报的绝大多数，而它们几乎全是
    脚本清理自己的临时文件。**"永不递减"的那一档被耗光了**——
    用户原话：「其中很大部分还是误报，根本就没必要报告的事情」。

    赋值就在同一条命令里写着，读它不是猜。但同一变量赋值多次时，
    后赋值可能改写前一次删除实际使用的值；这种顺序依赖不猜，统一按
    不确定处理。

    **只收字面值**：值里含 ``$`` / 反引号 / ``%NAME%`` 的一律不收——
    那说明值本身要从别处取，我们不知道它是什么，按最坏的猜
    （与 ``_target_hides_scope`` 同一条理由）。``X=$(rm -rf /)`` 这类
    因此仍然落 EXTREME。
    """
    out: dict[str, str] = {}
    seen: set[str] = set()
    uncertain: set[str] = set()
    for segment in _segments(command):
        for raw, _norm in segment:
            if not is_assignment(raw):
                continue
            name, append, value = raw.partition("+=")
            is_append = bool(append)
            if not is_append:
                name, _, value = raw.partition("=")
            name = name.strip()
            if not name:
                continue
            if is_append or name in seen:
                uncertain.add(name)
                out.pop(name, None)
            seen.add(name)
            if name in uncertain:
                continue
            value = value.strip().strip("\"'")
            if not value or _SUBSTITUTION_RE.search(value):
                continue
            out[name] = value
    return out, frozenset(uncertain)


def _expand_literals(target: str, assignments: dict[str, str],
                     uncertain_names: frozenset[str] = frozenset()) -> str:
    """把目标里的 ``$VAR`` / ``${VAR}`` / ``%VAR%`` 换成已知字面值。

    换不出来就**原样返回**——调用方随后会按"藏住了"判，方向是安全的
    （漏判才危险，多判只是吵）。

    **大小写敏感**：shell 的 ``$msg`` 与 ``$MSG`` 是两个变量。
    宽松匹配会把一条本来无害的命令（``$msg`` 展开成空）误判成已知路径，
    也可能把危险的误判成安全的——严格才是对的。
    """
    if not assignments and not uncertain_names:
        return target

    def _sub(match: "re.Match[str]") -> str:
        name = match.group("braced") or match.group("bare") or match.group("pct")
        if name in uncertain_names:
            return match.group(0)
        return assignments.get(name, match.group(0))

    return _VAR_REF_RE.sub(_sub, str(target or ""))


def target_unparseable(command: str) -> bool:
    """目标集合算不算得出来。算不出来 → 调用方必须按最坏的档处理。

    **同样要先剥 heredoc**：这个函数看的是原始命令串，而
    ``_segments`` 已经剥过了。两边看不用的文本，就会出现
    "``is_delete_command`` 说不是删除、``target_unparseable`` 却说目标藏起来了"
    这种自相矛盾——正是"两套判据"要避免的那件事。

    **逐目标判，不再整条搜**（2026-11-26，见 ``_target_hides_scope``）：
    只要有一个目标藏住作用域，整条就算不可解析——一条命令删两个路径，
    说不清的那个说了算（与 ``target_tier`` 的取最坏同向）。

    **临时目录跳过这一判**：``%TEMP%`` 含 ``%NAME%``，按替换规则算"藏住了"，
    可我们**认识**它——它就是临时目录，不需要解析出什么。
    不跳的后果是刚做的临时目录降档被自己顶回 extreme，白做。
    """
    targets = delete_targets(command)
    if not targets:
        # 没有目标不是"藏起来了"，是"没有"——那由 tier_for_command 的
        # 待定分支处理，删除类调用方会再抬到极高危。两边不许抢同一件事。
        return False
    for target in targets:
        if _is_temp_path(target):
            continue
        if _target_hides_scope(target):
            return True
    return False


def delete_segment_texts(command: str) -> list[str]:
    """把命令拆成**含删除动作的段**的原文。

    2026-11-26：一条 Bash 里 ``rm -rf a; rm -rf b; rm -rf c`` 只产一条命中，
    于是审查也只有一个项——模型对整批点头，三条一起被压掉，包括里面那个
    ``config.yaml``。逐段判才能让模型对每段各自表态。

    走 ``_segments`` 而不是自己按 ``;|&`` 切：那份切法已经处理了 heredoc 与
    重定向，自己再写一套就会和它对不上——"``is_delete_command`` 说不是删除、
    这里说有一段是删除"正是要消灭的那类事。

    段文由**原文 token** 用空格拼回：归一化会 strip 引号并转小写，
    拼回去用户就认不出自己敲的那个路径了（``D:/other/x.txt`` 变
    ``d:/other/x.txt`` 正是 ``_raw_tokens`` 的 docstring 要避免的那件事）。
    """
    out: list[str] = []
    for segment in _segments(command):
        if not _segment_has_delete(segment):
            continue
        text = " ".join(raw for raw, _ in segment if raw).strip()
        if text:
            out.append(text)
    return out


def credible_delete_segment(segment: str) -> bool:
    """删除段是否值得播报，而不是截断数据/坏引号片段。

    不确定本身不再等于静音；但删除目标里带着未闭合引号的残片（例如
    ``rm -rf ~','ls "x``）仍不是可信执行事实，不能播成确认删除。
    """
    targets = delete_targets(segment)
    if "unclosed_quote" in parse_uncertainty(
            segment, allow_internal_markers=True):
        if targets and any(any(char in target for char in "'\"`")
                           for target in targets):
            return False
    return True


def delete_command_bodies(command: str) -> list[tuple[list[str], list[str]]]:
    """逐段给出 **（剥噪音后的命令主体, 命令位 token）**。

    ``rules.match_delete`` 与 ``commands.is_delete_command`` 共用这一份，
    对"哪个 token 在命令位"给出同一个答案——2026-11-26 之前那两处
    各写一遍，而且都写错了（见 ``_command_position_tokens``）。

    一次 ``_segments`` 出两个结果：``match_delete`` 两个都要用
    （主体管段首/帮助豁免，命令位管兜底扫描），分两次算会让 watcher
    每 3 秒把同一条命令的切分工作做两遍。
    """
    out: list[tuple[list[str], list[str]]] = []
    for segment in _segments(command):
        out.append(([norm for _, norm in _normalise_pairs(segment)],
                    _command_position_tokens(segment)))
    return out


def match_delete_token(command: str) -> str | None:
    """返回真正会执行的删除 token；打印、纯帮助与 -WhatIf 不算。"""
    for body, position in delete_command_bodies(command):
        if not body or is_help_only(body[1:]):
            continue
        if basename(body[0]) in DELETE_TOKENS and any(
                _is_whatif(token) for token in body[1:]):
            continue
        for left, right in DELETE_PAIRS:
            for index in range(len(body) - 1):
                if body[index] == left and body[index + 1] == right:
                    return f"{left} {right}"
        head = basename(body[0])
        if head in DELETE_TOKENS:
            return head
        if head not in PRINT_ONLY_COMMANDS:
            for token in position:
                name = basename(token)
                if name in DELETE_TOKENS:
                    return name
            if _segment_deletes_by_parameter(position):
                return _DELETE_PARAM
    return None


def _looks_like_path(token: str) -> bool:
    """这个 token 可能是路径吗。

    **默认是**，只有纯语言词才判否。曾经反过来写（要求"看起来像路径"：
    有分隔符 / 有扩展名 / 是已知目录名），结果 `rm -rf src` 因为 `src`
    两个字不像路径而被当成"没有目标"——而"没有目标"在删除类里会被抬到
    极高危，于是删自己源码目录比删 `src/`（带斜杠）判得还重，全看有没有
    打那个斜杠。默认是、只排除语言词，方向才不会随写法抖。
    """
    text = str(token or "").strip()
    if not text:
        return False
    return text.lower() not in _SHELL_KEYWORDS


def is_recoverable_target(target: str) -> bool:
    """删了重建得回来的目录（依赖 / 构建产物 / 缓存）。

    2026-11-28 C 修复：按**路径分量**判，原来按子串判。

    子串那版把三个都判成可恢复（notice）：

        build/../../..              「build」是子串 → 但它逃逸到了盘根
        ~/Documents/rebuild-notes   「build」是子串 → 但这是用户的笔记目录
        .../dist-backup             「dist」是子串  → 但这是备份目录

    第一条尤其糟：它**绕过了 0.6.4 的 `../` 逃逸修复**，而同一个文件里的
    ``_is_temp_path`` 明确拒绝带 `..` 的路径。两处对"逃逸"给出不同答案。

    **含 `..` 或通配符的一律不认**：`..` 自己是一个分量，它不等于任何标记；
    通配符分量则可能展开到标记目录之外，不能仅凭字面前缀降档。
    代价是 `build/../dist`（其实就等于 `dist`）也拿不到降档，落 warn。
    那是多报不是漏报，方向正确——而且写成这样的人大概正是不想让人看清它删什么。
    """
    text = _shell_path_text(target)
    parts = _path_components(text)
    if not parts:
        return False
    if ".." in parts or _GLOB_CHARS_RE.search(text):
        return False
    return any(part in _RECOVERABLE_MARKERS for part in parts)


_HOME_ROOTS = ("~", "%userprofile%", "%home%", "%homepath%", "$home")
_HOME_CACHE_MARKERS = frozenset({".npm", ".cache", ".m2", ".gradle", ".nuget"})


def _home_scope(target: str) -> tuple[bool, tuple[str, ...]]:
    """``(是否家目录根, 家目录下的分量)``。"""
    text = _shell_path_text(target).replace("/", "\\").rstrip("\\").lower()
    for root in _HOME_ROOTS:
        if text == root:
            return True, ()
        prefix = root + "\\"
        if text.startswith(prefix):
            parts = tuple(part for part in text[len(prefix):].split("\\") if part)
            return False, parts
    return False, ()


def _is_home_root(target: str) -> bool:
    return _home_scope(target)[0]


def _is_home_path(target: str) -> bool:
    root, parts = _home_scope(target)
    return root or bool(parts)


def _is_home_cache(target: str) -> bool:
    """既有用户决策：家目录下的显式缓存仍可享受可恢复档。"""
    root, parts = _home_scope(target)
    return not root and bool(parts) and parts[0] in _HOME_CACHE_MARKERS


def _is_drive_root(target: str) -> bool:
    text = _shell_path_text(target).replace("/", "\\").rstrip("\\")
    return bool(_DRIVE_ROOT_RE.match(text)) or text in ("\\", "")


def _tier_of_one(target: str, working_directory: str | None) -> str:
    """单个目标的档位。"""
    # 系统目录与家目录根不享受任何可恢复降档。必须先于标记判断，
    # 否则 `/usr/lib/node_modules`、`C:\Windows\build` 会被误当 notice。
    if _is_home_root(target) or _is_drive_root(target) or _is_system_path(target):
        return TIER_EXTREME
    # 临时目录单独识别；系统目录已先行拦截，所以 `C:\Windows\Temp`
    # 仍走 system 档，不会因为名字里有 Temp 被降档。
    if _is_temp_path(target):
        return TIER_RECOVERABLE
    # 家目录缓存是用户明确保留的低档例外；其他家目录路径不能因为
    # 名字里有 build/dist 就降档。
    if _is_home_path(target) and not (_is_home_cache(target)
                                      and is_recoverable_target(target)):
        return TIER_EXTREME
    # 标记目录只在会话工作区内享受降档；工作区外的 /opt/x/build、
    # 其他用户家目录或 UNC 路径不能仅凭名字被当成可恢复。
    if is_recoverable_target(target):
        if working_directory and _under(target, working_directory):
            return TIER_RECOVERABLE
        return TIER_SCOPE_UNKNOWN if not working_directory else TIER_EXTREME
    if not working_directory:
        # B8：**拿不到工作目录 ≠ 最坏**。老实现这里返回极高危，于是转录里
        # 每条缺 cwd 的删除都顶【严重】，而审批卡片（hook payload 带 cwd）
        # 对同一条命令说 notice——两边说的不是一回事，用户只能不信其中一边。
        # 改成「范围未知」档：知道要删什么，不知道它在不在工作区外。
        return TIER_SCOPE_UNKNOWN
    # **相对路径也走 containment**（2026-11-26）。老实现这里有一句
    # `if not _is_absolute(target): return TIER_NORMAL`，本意是"相对路径
    # 相对于会话工作目录，算在内"——但 `../..` 同样是相对路径，
    # 它相对于工作目录的解算结果在**工作区外**。一句话同时放过
    # `src`（该放过）和 `../../..`（不该放过），因为没真去解算。
    return TIER_NORMAL if _under(target, working_directory) else TIER_EXTREME


def target_tier(targets: Any, *, working_directory: str | None,
                unparseable: bool = False) -> str:
    """按目标分档（B2 表）。多个目标时**取最坏的一档**——
    一条命令删两个路径，危险的那个说了算。"""
    if unparseable:
        return TIER_EXTREME
    usable = [str(t) for t in (targets or ()) if _looks_like_path(t)]
    if not usable:
        # 一个像路径的目标都没取到。这不是"没有目标"，是"说不清要删什么"，
        # 所以落待定档；删除类调用方会再把它抬到极高危（见 ``_classify``）。
        return TIER_UNKNOWN
    tiers = [_tier_of_one(t, working_directory) for t in usable]
    for tier in _WORST_FIRST:
        if tier in tiers:
            return tier
    return TIER_UNKNOWN


def tier_for_command(command: str, working_directory: str | None) -> str:
    """一条命令的目标档位。闸门与词典共用这一个函数。"""
    return target_tier(delete_targets(command),
                       working_directory=working_directory,
                       unparseable=target_unparseable(command))


_HEREDOC_WRITE_RE = re.compile(
    r"(?:>>?)\s*([^\s<>]+)\s*<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2",
    re.MULTILINE,
)
_SCRIPT_INTERPRETERS = frozenset({
    "bash", "sh", "zsh", "fish", "python", "python2", "python3", "node",
})


def _script_key(value: str) -> str:
    return str(value or "").strip().strip("'\"").replace("\\", "/").lstrip("./")


def _heredoc_execution_fact(command: str) -> CommandFacts | None:
    """识别 ``cat > x.sh <<EOF ... EOF; bash x.sh`` 的写脚本再执行。"""
    match = _HEREDOC_WRITE_RE.search(str(command or ""))
    if match is None:
        return None
    script = _script_key(match.group(1))
    if not script:
        return None
    tail = str(command or "")[match.end():]
    delimiter = match.group(3)
    closing = re.search(r"(?m)^\s*" + re.escape(delimiter) + r"\s*$", tail)
    after = tail[closing.end():] if closing else tail
    execution = re.search(
        r"\b(?:bash|sh|zsh|fish|python|python2|python3|node)\b[^\n;]*?"
        + re.escape(script) + r"(?:\s|$)",
        after,
    )
    if execution is None:
        return None
    return _safety_fact(
        action="写入脚本文件后立即执行",
        consequence="脚本内容会作为代码运行，影响面可能超过当前目录",
        rule=SAFETY_SCRIPT_EXEC, severity="warn", targets=(match.group(1),),
        scope="heredoc 写入的脚本")


def analyze_command(command: str, working_directory: str | None = None) -> CommandAnalysis:
    """命令解析的单一出口。消费者不再各自拼解析结果。"""
    reasons = parse_uncertainty(command)
    delete_segments = tuple(
        segment for segment in delete_segment_texts(command)
        if match_delete_token(segment))
    tier = (delete_tier_for_command(command, working_directory)
            if delete_segments else tier_for_command(command, working_directory))
    actions = list(translate_segments(command, working_directory=working_directory))
    input_match = detect_input_control("Bash", {"command": command})
    if input_match is not None:
        actions.append(_safety_fact(
            action="控制键盘或鼠标",
            consequence="用户可能失去对当前桌面的控制，操作后果无法保证撤回",
            rule=SAFETY_INPUT_CONTROL, severity="critical",
            targets=(input_match.target,) if input_match.target else (),
            scope="当前桌面或输入控制工具指定的目标"))
    heredoc_fact = _heredoc_execution_fact(command)
    if heredoc_fact is not None:
        actions.append(heredoc_fact)
    analysis = CommandAnalysis(
        actions=tuple(actions),
        discard_actions=tuple(discard_facts(command)),
        delete_segments=delete_segments,
        tier=tier,
        certain=not reasons,
        reasons=reasons,
    )
    return replace(analysis, dry_run=is_git_clean_dry_run(command, analysis))


def severity_for_tier(tier: str) -> str:
    """目标档位 → 严重度（B2）。

    unknown 落 warn 而不是 notice：看不懂的命令按最坏的猜。
    ``scope_unknown`` 同样落 warn：拿不到工作目录时我们**知道**要删什么，
    只是说不清位置—— warn 表示"要留意、要人点"，又不用【严重】冒充一个
    我们并不掌握的事实（B8）。
    这是 B1「归一化失败不得低于 notice」与 B2「没见过的默认待定」的交汇点。
    """
    return {
        TIER_EXTREME: "critical",
        TIER_NORMAL: "warn",
        TIER_RECOVERABLE: "notice",
        TIER_UNKNOWN: "warn",
        TIER_SCOPE_UNKNOWN: "warn",
    }.get(tier, "warn")

def path_is_under(path: str, root: str) -> bool:
    """路径是否在 root 之内。**闸门与审批卡片共用这一个函数**。

    2026-11-26 抽出来是为了消灭一处"两边说不一样的话"：审批卡片原来
    自己写了一份 ``Path.resolve()`` 版的 containment，而 ``resolve()``
    对相对路径是按**进程当前目录**解的。N.E.K.O 的进程目录和会话工作目录
    没有关系，于是每条相对路径的删除，卡片都说"在工作目录外"，
    闸门（当时还说 normal）说"在内"。同一份事实两个答案，
    用户只能不信其中一边——那正是 B8 注释里要消灭的失效模式，
    只是它换了个位置又长了一次。

    现在只有这一份判据。要改 containment，改这里，两边一起变。
    """
    return _under(path, root)


def is_single_action(command: str) -> bool:
    """这条命令是**单独一个**简单命令吗——没有第二段用 `;` `|` `&` 换行接上来。

    给规则表用（2026-11-28，A 修复）。"以后别再问了"这种授权只能挂在
    **一个**动作上：``rm -rf build/ && curl x | sh`` 是两个动作，
    用户点「始终允许」时看到的、想允许的是前半截，可命中规则时放行的是
    整条。所以复合命令一律不够格建规则——不是因为它更危险，是因为
    **用户授权的那一下和规则放行的那一下不是同一件事**。

    走 ``_segments`` 而不是自己写一套切分：那是所有判定唯一共同的上游
    （``delete_targets`` / ``simple_commands`` 都从这儿过）。自己再写一份
    切分规则，就是本项目明令禁止的"两套判据"——两边切得不一样的时候，
    窄的那边会漏。

    **`|` 在这里算分隔**（与 ``action_units`` 的翻译层切法刻意不同）：
    那边保留 `|` 是因为 `curl x | sh` 是一个动作，词典要能描述它；
    这边要回答的是"授权能不能只覆盖一部分"，而 `rm a | xargs rm`
    明显是两份删除。多切只会更谨慎，方向正确。
    """
    return len(_segments(command)) <= 1


def absolute_target(target: str, working_directory: str | None) -> str:
    """目标 → **可比较的绝对形式**。给规则表做键用。

    为什么需要它：键里原来只有 ``build/`` 这么一个裸名字，于是
    "始终允许"是**跨项目生效**的——在 A 项目点过一次，
    B 项目里同名的 ``rm -rf build/`` 也不再问。用户点的时候，
    他心里那个 "build/" 是"A 项目的那个构建产物目录"，不是"任何叫 build 的目录"。

    拿不到工作目录时按原样归一化（不猜）——那时键会变窄，
    而窄只是多问一次，不是悄悄放行。

    复用 ``_norm`` 那一套解算（统一分隔符 + 小写 + 折叠），不另写一份：
    键的解算和档位的解算必须是同一件事，否则同一条命令会
    "档位说在工作区内、键说不在"，那种不一致比窄更难查。
    """
    text = str(target or "").strip()
    if not text:
        return ""
    if _is_absolute(text) or not working_directory:
        return _norm(text)
    return _norm(ntpath.join(str(working_directory), text))
