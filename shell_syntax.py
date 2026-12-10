"""Shell 词法原语：引号、转义、注释、heredoc、替换与命令位分词。

本模块只做纯字符串解析，不 import 命令事实或审批层。所有自动放行出口与
删除判据共用这里的分词结果，避免各写一套 shell 状态机。
"""

from __future__ import annotations

import re
import shlex


def _split_windows_tokens(text: str) -> list[str]:
    """Windows 删除翻译专用分词：保留反斜杠，识别 cmd/PowerShell 引号。

    不用 ``shlex.split(posix=False)``：那套规则会把 Windows 路径末尾的反斜杠
    与闭引号搭错。这里只服务翻译层，且不擅自展开 ``^`` / 反引号——它们是
    cmd 与 PowerShell 各自不同的转义符，翻译层没有足够上下文。状态没闭合
    就返回空表，让调用方走保守的未识别路径。
    """
    tokens: list[str] = []
    current: list[str] = []
    quote = ""
    started = False
    index = 0
    text = str(text or "")
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    current.append(quote)
                    index += 2
                    continue
                quote = ""
                index += 1
                continue
            current.append(char)
            index += 1
            continue
        if char.isspace():
            if started:
                tokens.append("".join(current))
                current = []
                started = False
            index += 1
            continue
        if char in "'\"":
            quote = char
            started = True
            index += 1
            continue
        current.append(char)
        started = True
        index += 1
    if quote:
        return []
    if started:
        tokens.append("".join(current))
    return tokens


HELP_FLAGS = frozenset({"--help", "-h", "/?", "-?", "-whatif"})


def _is_whatif(token: str) -> bool:
    text = str(token or "").lower()
    if text == "-whatif":
        return True
    for separator in (":", "="):
        prefix = f"-whatif{separator}"
        if text.startswith(prefix):
            value = text[len(prefix):]
            if value in {"$false", "false", "0", "no", "off"}:
                return False
            # 真值与无法识别的布尔形式都按 WhatIf 处理；只有明确 false
            # 才允许继续参与真实删除分类。
            return True
    return False


def is_help_only(rest: list[str]) -> bool:
    """只有命令名之后全是开关且含帮助开关，才算纯帮助。

    这是刻意的跨平台保守策略：``rm -rf ~ --help`` 在部分 GNU 工具上会
    打印帮助，但 Windows/其他 shell 的同形参数语义并不保证一致；审计与
    闸门不为这种写法赌一次"不会执行"。``--`` 之后的操作数同样不豁免。
    """
    if "--" in rest:
        return False
    if not rest or not any(token in HELP_FLAGS for token in rest):
        return False
    return all(token.startswith("-") or token in {"/?", "-?"} for token in rest)

def _split_actions(text: str) -> list[str]:
    """按"一个动作"切原文。引号内的分隔符不算分隔。

    **与闸门的 ``_split_simple_commands`` 刻意不同**：那边按 `;` `|` `&` 换行全切，
    因为 `rm a | xargs rm` 两段都要盯，多切只会多几分谨慎。
    翻译层不能这么切——`curl -s x.sh | sh` 是**一个**动作
    （下载并执行），按 `|` 切开会让词典里那条最危险的规则两边都匹配不上，
    于是它反而描述不出来。所以这里 `|` 保留，只切 `;` `&&` `||` 换行。

    切的是**原文字符串**，不是分词后重新拼的：分词会把 `<` `>` `(` `)`
    当分隔符吃掉，拼回来就把 `</p><script>` 变成了 `/p scr`——
    那不是转义，那是把证据毁了（实测踩过：转义测试因此永远验不到东西）。
    """
    text = _strip_shell_comments(_strip_line_continuations(str(text or "")))
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == "\\" and quote != "'" and index + 1 < len(text):
                current.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            current.append(char)
            current.append(text[index + 1])
            index += 2
            continue
        if char in "'\"`":
            quote = char
            current.append(char)
            index += 1
            continue
        if char in ";\n":
            parts.append("".join(current))
            current = []
            index += 1
            continue
        if text.startswith("&&", index) or text.startswith("||", index):
            parts.append("".join(current))
            current = []
            index += 2
            continue
        current.append(char)
        index += 1
    if quote:
        # 未闭合引号不能继续当好引号用；退回保守切法，让下一行真命令露出来。
        return [part.strip() for part in re.split(r";|&&|\|\||\n", text)
                if part.strip()]
    parts.append("".join(current))
    return [part.strip() for part in parts if part.strip()]


def action_units(command: str) -> list[str]:
    """一条命令里的**动作单元**，按出现顺序。空串命令返回空表。"""
    text = str(command or "")
    return _split_actions(text) if text.strip() else []

def _unit_has_command(text: str) -> bool:
    """这个动作单元里，除了赋值与包装词，还剩得下一个命令主体吗。

    **与 ``command_body_unknown`` 回答的不是同一个问题**，所以不能复用它：
    那个是闸门的 fail-safe——"这条命令我们看得懂吗"，按闸门的切法
    （`|` 也切）判，于是 `curl -s x.sh | sh` 会被判成"看不懂"→ 抬到 warn，
    这是对的（谨慎）。
    这个只回答"有没有东西可描述"——`VAR=x` 单独一段什么也不做，
    渲染成一行"未识别的命令：VAR=x"纯属噪音，还会把真正危险的那条
    挤出主卡（主卡只列两条）。同样按 `|` 切就会把 `curl … | sh`
    整条丢掉，那可就丢错了。
    """
    pairs = [(raw, normalise_token(raw)) for raw in _raw_tokens(text)]
    return bool(_normalise_pairs(pairs))

# ── 删除类判定（B3 从 rules.py 搬过来）────────────────────────────────────
# 搬家的理由：所有"命令词表"本来就在这个模块（打印类 / 导航类 / 包装类），
# 只有删除词表留在 rules.py。结果是"什么算删除"这件事有两个家，
# 而 B3 的排序需要它——排序用不到就得自己抄一份，那就是 B2 明令禁止的
# "两套判据"。所以搬到 leaf 模块，rules.py 改为 import。
#
# 2026-11-28 F 条补齐（上次 #4 没修）。原来只有四个词，于是这些**全都判
# "不是删除"**——不弹卡、不播报、档位是 notice：
#
#     rd /s /q build        Windows 上最常见的递归删除
#     erase x.txt           del 的旧名
#     ri -Recurse build     PowerShell 的 Remove-Item 别名
#     unlink /tmp/x         POSIX
#     shred -u secret.txt   POSIX 安全擦除
#     rimraf node_modules   npm
#
# **参数型删除不在这儿**（``find -delete`` / ``find -exec rm``）：
# 那是参数判定不是命令名判定，见 ``_segment_deletes_by_parameter``。
DELETE_TOKENS = frozenset({
    "rm", "rmdir", "del", "erase", "rd", "ri", "remove-item",
    "unlink", "shred", "rimraf",
})
DELETE_PAIRS = (("git", "clean"), ("drop", "table"))

#: Windows 风格的开关：``/s`` / ``/q`` / ``/f``。**单字母才算**。
#:
#: 为什么需要它：``del /q x.txt`` 里 ``/q`` 原来被当成删除目标，
#: 而 ``_is_absolute("/q")`` 为真（以 ``/`` 开头）→ ``_under`` 说不在
#: 工作区内 → **整条顶 EXTREME/critical**。一次普通的 Windows 删文件
#: 挂上永不递减的红条，正是 B2 说的"红字就这么贬值的"。
#:
#: 只认单字母：``/usr`` / ``/etc`` 这种 POSIX 路径三个字母，不受影响。
_WINDOWS_SWITCH_RE = re.compile(r"^/[a-zA-Z]$")

#: ``find`` 直接删除的参数。**find 本身不是删除命令**——
#: ``find . -name x`` 是纯查询，把它整个算成删除会让每条 find 都弹卡。
_DELETE_PARAM = "-delete"

#: ``find`` 的"跑一条命令"参数。它们本身不删，后面跟的那条才删。
_EXEC_PARAMS = frozenset({"-exec", "-execdir"})

#: 内联代码解释器：``-c`` / ``-e`` 后面那一串是**另一门语言的代码**，
#: 命令位判定看不见它（引号内是数据）。
#:
#: 与 ``_CODE_STRING_OWNERS`` 是两个不同的问题，所以两份名单：
#: 那个说"这之后的 token 都是命令"（给命令位判定用，于是 ``bash -c "rm x"``
#: 里的 rm 能被看见）；这个说"这一段我们看不懂"（给兜底档位用）。
_CODE_INTERPRETERS = frozenset({
    "python", "python2", "python3", "py", "pypy",
    "node", "deno", "bun",
    "perl", "ruby", "php", "lua", "tclsh", "rscript", "julia",
})

#: 内联代码里的**破坏性调用**。看不懂那门语言，但这几个名字的意思
#: 在任何语言里都是"删掉它"。
#:
#: 刻意不放 ``os`` / ``pathlib`` 这种前缀：``os.path.join`` 天天出现，
#: 列进去等于每条 python 都 warn。这里只收**动作**，不收命名空间。
_INLINE_DESTRUCTIVE_RE = re.compile(
    r"\b(?:rmtree|shutil\.rmtree|os\.remove|os\.unlink|os\.removedirs|"
    r"os\.rmdir|removedirs|rm_rf|rm_r|rm\s+-[a-z]*[rf][a-z]*|"
    r"rmSync|rmdirSync|unlinkSync|rimraf|shred|"
    r"fs\.rm|fs\.rmdir|deno\.remove|removeSync)\b",
    re.IGNORECASE)

# ── 命令解析原语（B1/B2 共用；**禁止两套判据**）─────────────────────────
# 这些是纯字符串函数：不碰 I/O、不碰配置、不 import 本包任何模块。
# 放在这个叶子模块里，是为了让 ``rules.py``（闸门）与 ``approval.py``（审批）
# 和本文件（词典）三方共用同一套分词 / 归一化 / 目标解析。
# B2 的硬要求是"闸门与词典共用同一套目标解析结果"——两套判据等于没有判据，
# 而同一条 ``git reset --hard`` 词典认、闸门不认，就是这么来的。

# 前导赋值：`VAR=x rm …`、`VAR="a b" rm …`、`VAR+=x rm …`（分词后引号已经去了）
_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\+=|=)")
# 段首装饰：剥掉之后剩下的才是命令主体
_GROUP_OPENERS = frozenset({"(", "{", "!", "[["})
# 前导包装词：后面跟的才是真正要跑的东西
_LEADING_WRAPPERS = frozenset({
    "env", "sudo", "command", "nohup", "time", "exec", "builtin",
    "nice", "stdbuf", "setsid", "timeout", "watch", "xargs", "eval",
    "runuser", "su", "doas",
})
# 这些词**执行**参数字符串：`bash -c "rm -rf x"` 里的 rm 是真删除
_EXEC_WRAPPERS = frozenset({
    "bash", "sh", "dash", "zsh", "fish", "ksh", "csh", "tcsh",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "python", "python3", "py", "node", "deno", "perl", "ruby", "php",
    "busybox", "at", "parallel",
})
_WRAPPER_VALUE_OPTIONS = {
    "sudo": {"-u", "-g", "-h", "-p", "-C", "-T", "-R", "-D",
             "--user", "--group", "--host", "--prompt", "--close-from",
             "--command-timeout", "--chroot", "--role", "--type"},
    "nice": {"-n", "--adjustment"},
    "timeout": {"-s", "-k", "--signal", "--kill-after"},
    "env": {"-u", "--unset", "-C", "--chdir"},
    "watch": {"-n", "--interval"},
    "stdbuf": {"-i", "-o", "-e", "--input", "--output", "--error"},
    "runuser": {"-u", "-g", "-G", "-s", "--user", "--group",
                "--supp-group", "--shell"},
    "su": {"-s", "--shell", "-c", "--command", "-g", "--group"},
    "doas": {"-u", "-C"},
}
# 这些词**不执行**参数：参数是给人看的字符串。
# 列出来是为了让兜底匹配不误伤——`echo "rm -rf 是危险操作"` 每张卡都顶红字，
# 用户会被训练成无脑点确认，最后闸门真的失效。
#
# **刻意不收 `git`**：`git rm --cached x` 是真删除，收了就会漏判它；
# 而 `git commit -m "rm -rf x"` 那种误报在 summary 里一眼可辨（用户看得到那是
# commit）。这个交换和 2026-11-21 定下的"宁可误报、不可漏判"是同一条。
PRINT_ONLY_COMMANDS = frozenset({
    "echo", "printf", "write-output", "write-host", "write-error",
    "cat", "type", "more", "less", "man", "help", "head", "tail",
    "grep", "egrep", "fgrep", "findstr", "rg", "ag", "select-string",
    "get-content", "curl", "wget", "iwr", "invoke-webrequest",
    "sqlcmd", "psql", "mysql", "sqlite3", "jq", "yq",
})

_SEPARATORS = re.compile(r"[\s;|&()<>]+")


def _split_case_clauses(text: str) -> str:
    """Keep ``case`` patterns out of the command body that follows them.

    Hook payloads sometimes flatten a multiline script onto one line.  The
    generic separator splitter then produces a fragment such as
    ``case "$ROOT" in /tmp/demo.*) rm -rf "$ROOT/repo"``; the pattern used to
    become a delete target and could turn a temporary cleanup into critical.

    This is a lexical boundary pass, not a shell interpreter.  It only tracks
    unquoted ``case`` / ``in`` / ``)`` / ``;;`` / ``esac`` tokens and leaves
    the existing quote, substitution and heredoc handling in charge.
    """
    out: list[str] = []
    word: list[str] = []
    quote = ""
    # header = waiting for `in`; pattern = waiting for `)`; body = commands.
    cases: list[str] = []
    command_position = True

    def flush_word() -> None:
        nonlocal command_position
        if not word:
            return
        raw = "".join(word)
        norm = raw.lower()
        if cases:
            state = cases[-1]
            if state == "header" and norm == "in":
                cases[-1] = "pattern"
            elif state == "body" and command_position and norm == "esac":
                cases.pop()
        if command_position and norm == "case":
            cases.append("header")
        if norm not in _SHELL_CONTROL_PREFIXES:
            command_position = False
        out.append(raw)
        word.clear()

    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            word.append(char)
            if char == "\\" and quote != "'" and index + 1 < len(text):
                word.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            word.append(char)
            word.append(text[index + 1])
            index += 2
            continue
        if char in "'\"`":
            quote = char
            word.append(char)
            index += 1
            continue
        if char == ";" and index + 1 < len(text) and text[index + 1] == ";":
            flush_word()
            out.append(";;")
            if cases and cases[-1] == "body":
                cases[-1] = "pattern"
            command_position = True
            index += 2
            continue
        if char == ")" and cases and cases[-1] == "pattern":
            flush_word()
            out.append(")\n")
            cases[-1] = "body"
            command_position = True
            index += 1
            continue
        if char in ";|&\n":
            flush_word()
            out.append(char)
            command_position = True
            index += 1
            continue
        if char.isspace():
            flush_word()
            out.append(char)
            index += 1
            continue
        word.append(char)
        index += 1
    flush_word()
    return "".join(out)


def _split_simple_commands(text: str) -> list[str]:
    """按 shell 分隔符切段，但引号/转义里的分隔符是数据。"""
    text = _split_case_clauses(text)
    parts: list[str] = []
    current: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            current.append(char)
            if char == "\\" and quote != "'" and index + 1 < len(text):
                current.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            current.append(char)
            current.append(text[index + 1])
            index += 2
            continue
        if char in "'\"`":
            quote = char
            current.append(char)
            index += 1
            continue
        if char in ";|&\n":
            parts.append("".join(current))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    parts.append("".join(current))
    if quote:
        # 未闭合引号本身就是不确定；退回保守切段，让下一行真命令露出来。
        return [part for part in re.split(r"[;|&\n]+", text) if part]
    return parts


# 这些命令的参数**肯定不是删除目标**：它们只改 shell 自己的状态。
# 不列进来的话，`cd D:/w && rm -rf x` 会把 `D:/w` 也当成要删的路径，
# 于是整条命令被判"删了工作区外的目录"——比真实情况危言耸听得多。
_NAVIGATION_COMMANDS = frozenset({
    "cd", "chdir", "pushd", "popd", "export", "set", "setlocal", "source",
    ".", "alias", "unalias", "unset", "let", "read", "declare", "typeset",
    "local", "exit", "return", "break", "continue", "shift", "trap", "umask",
})
# 这些命令的第一个参数是**子命令**，不是路径：`git clean` 的 `clean`、
# `git reset --hard` 的 `reset`。不跳掉它，它会被当成一个相对路径目标，
# 于是"整个仓库的未追踪文件"被误判成"工作区内的一个目录"——降档。
_SUBCOMMAND_OWNERS = frozenset({
    "git", "npm", "pnpm", "yarn", "pip", "uv", "docker", "kubectl", "helm",
    "cargo", "go", "dotnet", "mvn", "gradle", "make", "cmake", "terraform",
    "aws", "gcloud", "az", "poetry", "conda", "brew", "apt", "apt-get",
})
# 纯粹的语言词，不可能同时是路径。
_SHELL_KEYWORDS = frozenset({
    "if", "then", "else", "elif", "fi", "for", "while", "until", "do",
    "done", "case", "esac", "in", "function", "select", "time",
})
# 只剥这些在 shell 里明确是控制前缀、又不会与 Python 等语言冲突的词。
# ``if`` / ``for`` / ``while`` 不作前缀剥除：``if 'rm' in r.lower(): ...`` 是 Python 代码。
_SHELL_CONTROL_PREFIXES = frozenset({
    "then", "else", "elif", "fi", "do", "done", "esac",
})

# 删了重建得回来的目录：装出来的依赖 / 构建产物 / 字节码缓存。
# 名字取得**保守**：写宽了会把真实路径误判成可恢复，那是降档，最危险的方向。
#
# 2026-11-28 C 修复：判据从"路径里出现这些名字"（子串）改成
# **路径分量恰好等于**。子串那版的后果：
#
#     rm -rf build/../../..            「build」命中 → notice
#     rm -rf ~/Documents/rebuild-notes 「build」命中 → notice
#     rm -rf .../dist-backup           「dist」命中 → notice
#
# 第一条**绕过了 0.6.4 的 `../` 逃逸修复**——而同一个文件里的
# ``_is_temp_path`` 是明确拒绝带 `..` 的路径的。两边对"逃逸"给出不同答案，
# 正是本项目要消灭的那类事。
#
# 分量判定天然保住原来想要的宽松：`D:\pkg\node_modules\a` 仍算
# （`node_modules` 是一个完整分量），只是 `rebuild-notes` 不算了。
_RECOVERABLE_MARKERS = (
    "node_modules", ".venv", "venv", "__pycache__", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", ".tox", ".cache", ".npm", ".nuget",
    ".gradle", ".m2", ".parcel-cache", ".next", ".nuxt", "dist", "build",
    "target",
)

#: 路径分隔符。Windows 与 POSIX 两种都认——目标是从命令原文里抠出来的，
#: 用户在哪种 shell 里敲的我们就看到哪种。
_PATH_SPLIT_RE = re.compile(r"[\\/]+")
_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")


def _shell_path_text(path: str) -> str:
    """还原 shell 路径里的引号与转义，但不破坏 Windows 分隔符。

    shell 允许把引号放在路径中间：``bu''ild/'..'/src`` 与普通写法等价。
    只按分隔符切原文会漏掉这种 ``..``，从而错误保留可恢复降档。
    POSIX 形态的路径还要还原反斜杠转义；Windows 盘符、UNC 与纯反斜杠
    形态则把反斜杠保留为分隔符，不能套用 POSIX 的转义规则。
    """
    text = str(path or "").strip()
    if not text:
        return ""
    windows_style = bool(
        _DRIVE_PATH_RE.match(text)
        or text.startswith(("\\\\", "//"))
        or ("\\" in text and "/" not in text)
    )
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                quote = ""
                index += 1
                continue
            if (char == "\\" and quote == '"' and not windows_style
                    and index + 1 < len(text)
                    and text[index + 1] in {'$', '`', '"', "\\", "\n"}):
                out.append(text[index + 1])
                index += 2
                continue
            out.append(char)
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "\\" and not windows_style and index + 1 < len(text):
            out.append(text[index + 1])
            index += 2
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _path_components(path: str) -> list[str]:
    """路径按分隔符切分量：小写、去空、去掉 ``.``。**不折叠 ``..``。**

    为什么不折叠：折叠会把逃逸意图抹掉。``build/../../..`` 折叠之后是盘根，
    那时候正确的答案是"这不是可恢复的"，不是"折完看起来像个缓存目录"。
    分量判定在折叠**之前**看原文，所以逃逸的路径根本到不了"可恢复"这一格。
    """
    text = _shell_path_text(path).lower()
    if not text:
        return []
    return [part for part in _PATH_SPLIT_RE.split(text)
            if part and part != "."]
# 目标集合算不出来的形态：命令替换、环境变量、通配符。
# `rm -rf $(cat list)` / `rm -rf *` / `rm -rf $HOME` 的破坏面都大于
# 任何单一路径，所以一律按最坏的档处理（B2 表：含通配符或无法解析的目标）。
#: 通配符：``*`` ``?``、字符类 ``[ ]`` 与花括号展开 ``{a,b}``。
_GLOB_CHARS_RE = re.compile(r"[*?\[\]{}]")
#: 变量 / 命令替换。替换出来的值完全不可知，所以它藏得住目标。
#:
#: ``%NAME%`` 是 Windows 的环境变量写法（``%TEMP%`` / ``%USERPROFILE%``）。
#: **必须是成对的两个 %**：单个 % 是格式符（``date +%H:%M:%S`` / ``printf '%s'``），
#: 那个不藏路径——2026-11-26 把裸 ``%`` 从不可解析正则里删掉正是为这个，
#: 别把它加回来。已知边界：``50%_done%.txt`` 这种文件名会被误判成变量，
#: 方向上是多报不是漏报，可以接受。
#:
#: 为什么需要它：``%TEMP%/../notes`` 归一化之后是 ``notes``，看着像工作区内
#: 的相对路径，于是被判 normal/warn——而它实际落在用户主目录。
#: 根因是 ``_is_absolute`` 对 ``%VAR%…`` 返回 False，调用方就按工作目录
#: 去拼它，可变量展开的结果跟工作目录根本没有关系。
_SUBSTITUTION_RE = re.compile(r"[$`]|%[A-Za-z_][A-Za-z0-9_]*%")


def _target_hides_scope(target: str) -> bool:
    """这个**目标 token** 藏住了作用域吗。

    2026-11-26 重写。老实现是一条正则搜**整条命令串**：

        _UNPARSEABLE_RE = re.compile(r"[$`*?\\[\\]]")
        return bool(_UNPARSEABLE_RE.search(strip_heredocs(command)))

    实测（35 个转录 / 3245 次 Bash / 119 条删除命中）它把 **47 条**抬到
    极高危，其中 **24 条只由通配符触发**，20 条真的因此从【严重】掉下来——
    也就是全部【严重】的 28%。三类误报，全是"字符在一条命令里出现过"：

        rm -rf build --exclude="*.log"   目标只有 build，* 在开关值里
        rm -rf dist && echo "*"           * 在另一条 && 段里
        rm -rf build/*                    * 在有字面前缀的目标里

    删掉 ``%``（同一天，第四条误报）贴的正是这道伤口的第二张创可贴：
    ``date +%H:%M:%S && rm -f x`` 与 ``--exclude='*.log'`` 是同一类病。

    ## 新判据：只看目标，且区分「有目录前缀的通配」与「光板通配」

    1. 含 ``$``` ` `` → 藏（替换值不可知）；
    2. 一个通配符都没有 → 不藏（字面路径）；
    3. 通配符**之前**有字面目录（``build/``、``/tmp/``）→ 不藏，
       作用域被那个目录圈住了，按它判档即可；
    4. 通配符之前没有目录，或只有 ``.``/``..``/分隔符 → 藏。
       ``*.log`` / ``a?b`` / ``f[0-9].txt`` / ``*`` / ``./*`` / ``../*``
       的作用域说不清，按最坏的猜。

    第 4 条是刻意保留的收敛：``rm -rf ./*`` 与 ``rm -rf *`` 语义等价，
    放过它就等于放过后者。而 ``build/*`` 与 ``*`` 不是一回事——
    前者圈在 ``build`` 里，而 ``build`` 本来就在可恢复词表上。
    """
    text = str(target or "").strip().strip("'\"")
    if not text:
        return True
    if _SUBSTITUTION_RE.search(text):
        return True
    match = _GLOB_CHARS_RE.search(text)
    if match is None:
        return False
    prefix = text[: match.start()]
    if not any(sep in prefix for sep in ("/", "\\")):
        return True
    return prefix.strip("/\\. ") in ("", ".", "..")




def is_assignment(token: str) -> bool:
    """`VAR=…` 形态的前导赋值。"""
    return bool(_ASSIGNMENT_RE.match(str(token or "")))


def normalise_token(token: str) -> str:
    """去引号、转小写。引号留着会让 `"rm` 匹配不上。"""
    return str(token or "").strip("\"'`").lower()


def _unescape_shell_word(word: str) -> str:
    """去掉引号外反斜杠转义；单引号内反斜杠原样保留。"""
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(word):
        char = word[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(word):
            out.append(word[index + 1])
            index += 2
            continue
        if char in "'\"":
            if not quote:
                quote = char
            elif char == quote:
                quote = ""
            out.append(char)
            index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _escaped_command_candidate(raw: str, norm: str) -> str:
    """``r\\m`` 这类转义命令词还原成 rm；Windows 路径不碰。"""
    text = str(raw or "")
    if "\\" not in text or "/" in text or re.match(r"^[A-Za-z]:", text) \
            or text.startswith((".\\", "..\\")):
        return norm
    candidate = basename(_unescape_shell_word(text)).lower()
    if candidate in DELETE_TOKENS or candidate in _CODE_STRING_OWNERS \
            or candidate == "git":
        return candidate
    return norm


def _raw_tokens(text: str) -> list[str]:
    """按与归一化**同一套规则**切 token，但保留原文（大小写、引号）。

    为什么需要原文：目标路径要显示给用户看。``D:/other/x.txt`` 被转成
    ``d:/other/x.txt`` 之后，用户在卡片上认不出自己刚敲的那个路径——
    而"让他确认一个他不认识的路径"等于没让他确认。
    """
    return [t for t in _SEPARATORS.split(str(text or "")) if t]


def _is_escaped(text: str, index: int) -> bool:
    """``index`` 处的字符是否被奇数个反斜杠转义。"""
    backslashes = 0
    cursor = index - 1
    while cursor >= 0 and text[cursor] == "\\":
        backslashes += 1
        cursor -= 1
    return backslashes % 2 == 1


def _strip_shell_comments(text: str) -> str:
    """把 shell 行注释换成等长空白，保留换行与引号状态。

    ``#`` 只有在词首（行首或空白/分隔符之后）才是注释；路径里的 ``#``、
    引号里的 ``#`` 都不能动。注释里的引号尤其不能再打开引号状态——真机绕过
    ``# don't\\nrm -rf ~`` 就是被注释里的单引号带偏的。
    """
    out: list[str] = []
    quote = ""
    substitution_ends = {start: end for start, end, _body
                         in _command_substitutions(str(text or ""))}
    index = 0
    while index < len(text):
        if index in substitution_ends:
            end = substitution_ends[index]
            out.append(text[index:end])
            index = end
            continue
        char = text[index]
        if quote:
            out.append(char)
            if char == "\\" and quote != "'" and index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\":
            out.append(char)
            if index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            index += 1
            continue
        if char in "'\"`":
            quote = char
            out.append(char)
            index += 1
            continue
        if (char == "#" and (index == 0 or text[index - 1].isspace()
                             or text[index - 1] in ";|&()")
                and not _is_escaped(text, index)
                and not (index > 0 and _is_escaped(text, index - 1))):
            out.append(" ")
            index += 1
            while index < len(text) and text[index] != "\n":
                out.append(" ")
                index += 1
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _quote_spans(text: str) -> list[tuple[int, int, str]]:
    """返回成对引号的 ``(start, end, quote)``；引号内的转义按 shell 规则处理。"""
    spans: list[tuple[int, int, str]] = []
    index = 0
    while index < len(text):
        if text[index] not in "'\"`":
            index += 1
            continue
        quote = text[index]
        start = index
        index += 1
        while index < len(text):
            if text[index] == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if text[index] == quote:
                spans.append((start, index + 1, quote))
                index += 1
                break
            index += 1
    return spans


def _prefix_executes_code(prefix: str) -> bool:
    """段前缀是否真的会把后面的引号串当 shell 代码执行。"""
    tokens = [normalise_token(token) for token in _raw_tokens(prefix)]
    if not tokens:
        return False
    first = basename(tokens[0])
    if first in PRINT_ONLY_COMMANDS:
        return False
    if first in _CODE_STRING_OWNERS:
        return True
    remote = {"docker", "podman", "kubectl", "ssh", "vagrant", "winrs",
              "psexec", "plink"}
    if first in remote:
        for index, token in enumerate(tokens[1:], 1):
            if basename(token) in _CODE_STRING_OWNERS:
                if index + 1 < len(tokens) and tokens[index + 1] == "-c":
                    return True
                if index == len(tokens) - 1:
                    return True
    return False


def _opaque_code_quote_spans(text: str) -> list[tuple[int, int]]:
    """Python/Node 等外来语言代码串：对 shell 判定完全 opaque。"""
    protected: list[tuple[int, int]] = []
    for start, end, _quote in _quote_spans(text):
        segment_start = max(text.rfind(sep, 0, start) for sep in ";|&\n") + 1
        prefix = text[segment_start:start]
        tokens = [normalise_token(token) for token in _raw_tokens(prefix)]
        if not tokens:
            continue
        first = basename(tokens[0])
        if first in _CODE_INTERPRETERS and any(
                token in {"-c", "-e", "-eval"} for token in tokens[1:]):
            protected.append((start, end))
    return protected


def _code_string_quote_spans(text: str) -> list[tuple[int, int]]:
    """引号串是否属于 ``bash -c`` / ``eval`` 等会执行代码的包装词。

    这些引号里的换行是**另一层 shell 的命令分隔**，不能为消除误报而折掉。
    普通 ``python -c '…'`` 不在此列——那是 Python 源码，折行仍用于避免把
    字符串里的 rm 当命令。
    """
    protected: list[tuple[int, int]] = []
    for start, end, _quote in _quote_spans(text):
        segment_start = max(text.rfind(sep, 0, start) for sep in ";|&\n") + 1
        prefix = text[segment_start:start]
        if _prefix_executes_code(prefix):
            protected.append((start, end))
    return protected


def _strip_line_continuations(text: str) -> str:
    """删掉引号外的反斜杠续行；单引号内反斜杠不转义换行。"""
    out: list[str] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote == "'":
            out.append(char)
            if char == "'":
                quote = ""
            index += 1
            continue
        if char == "\\":
            if text.startswith("\\\r\n", index):
                index += 3
                continue
            if text.startswith("\\\n", index):
                index += 2
                continue
            out.append(char)
            if index + 1 < len(text):
                out.append(text[index + 1])
                index += 2
                continue
            index += 1
            continue
        if char in "'\"`":
            if not quote:
                quote = char
            elif char == quote:
                quote = ""
        out.append(char)
        index += 1
    return "".join(out)


def _join_quoted_newlines(text: str) -> str:
    """把**成对引号内**的换行换成空格；未闭合时原样返回。

    2026-11-29 的真机误报靠这条修掉：``python -c "…"`` 的多行字符串体
    不能被按行切开，否则字符串里的 ``rm`` 会落到命令位。

    但“看到引号就折”本身又是一个漏判：未闭合引号、反斜杠转义、注释里的
    引号都会让状态机偏掉，把下一行真命令折进“引号内”。因此这里先认注释与
    转义，再只折叠**最终闭合**的引号；状态没闭合就放弃折叠，让换行继续
    分段——下一行真命令必须留在命令位。
    """
    text = _strip_shell_comments(_strip_line_continuations(str(text or "")))
    quote = ""
    newline_positions: list[int] = []
    substitution_spans = _command_substitutions(text)
    code_string_spans = _code_string_quote_spans(text)
    substitution_ends = {start: end for start, end, _body in substitution_spans}
    index = 0
    while index < len(text):
        if index in substitution_ends:
            # 命令替换是另一层 shell：内部引号不能改变外层引号状态，
            # 内部换行也不能在这里折掉。
            index = substitution_ends[index]
            continue
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            elif char == "\n":
                # bash -c / eval 等代码串里的换行是真命令分隔。
                if not any(start < index < end for start, end in code_string_spans):
                    newline_positions.append(index)
        else:
            if char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char in "'\"`":
                quote = char
        index += 1
    if quote:
        return text
    if not newline_positions:
        return text
    out = list(text)
    for position in newline_positions:
        out[position] = " "
    return "".join(out)


def _parse_parenthesized_substitution(text: str, start: int) -> tuple[int, str]:
    """解析 ``$(…)``，返回 ``(结束下标, 内部原文)``。支持嵌套与引号。"""
    depth = 1
    quote = ""
    index = start + 2
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if (char == "#" and (index == start + 2 or text[index - 1].isspace()
                             or text[index - 1] in ";|&()")
                and not _is_escaped(text, index)
                and not _is_escaped(text, index - 1)):
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        if char in "'\"`":
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1, text[start + 2:index]
        index += 1
    return len(text), text[start + 2:]


def _parse_backtick_substitution(text: str, start: int) -> tuple[int, str]:
    """解析反引号命令替换，返回 ``(结束下标, 内部原文)``。"""
    index = start + 1
    while index < len(text):
        if text[index] == "\\" and index + 1 < len(text):
            index += 2
            continue
        if text[index] == "`":
            return index + 1, text[start + 1:index]
        index += 1
    return len(text), text[start + 1:]


def _command_substitutions(text: str) -> list[tuple[int, int, str]]:
    """抽出 shell **会执行**的 ``$(…)``、反引号与 ``<(…)`` / ``>(…)``。

    单引号内不执行；双引号内 ``$()`` 与反引号会执行，但进程替换不会；
    反斜杠转义的标记不执行。只返回最外层跨度，嵌套由调用方递归解析，
    避免同一段命令重复计两次。
    """
    found: list[tuple[int, int, str]] = []
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
                index += 1
                continue
            if quote == "`":
                index += 1
                continue
            if quote == '"' and char == "`":
                end, body = _parse_backtick_substitution(text, index)
                found.append((index, end, body))
                index = end
                continue
            if (quote == '"' and text.startswith("$(", index)
                    and not text.startswith("$((", index)):
                end, body = _parse_parenthesized_substitution(text, index)
                found.append((index, end, body))
                index = end
                continue
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "`":
            end, body = _parse_backtick_substitution(text, index)
            found.append((index, end, body))
            index = end
            continue
        if char in "<>" and index + 1 < len(text) and text[index + 1] == "(":
            end, body = _parse_parenthesized_substitution(text, index)
            found.append((index, end, body))
            index = end
            continue
        if text.startswith("$(", index) and not text.startswith("$((", index):
            end, body = _parse_parenthesized_substitution(text, index)
            found.append((index, end, body))
            index = end
            continue
        index += 1
    return found


# 内部占位符用 NUL 包围：真实 shell 命令里不可能出现，用户输入也不能撞上。
_INTERNAL_MARKER_PREFIX = "\x00neko:"
_SUBSTITUTION_MARKER = _INTERNAL_MARKER_PREFIX + "substitution$\x00"
_CODE_STRING_MARKER = _INTERNAL_MARKER_PREFIX + "code-string$\x00"
_OPAQUE_CODE_MARKER = _INTERNAL_MARKER_PREFIX + "opaque-code$\x00"
_NESTED_SUBSTITUTION_MARKER = _INTERNAL_MARKER_PREFIX + "nested-substitution$\x00"
_INTERNAL_MARKERS = frozenset({
    _SUBSTITUTION_MARKER,
    _CODE_STRING_MARKER,
    _OPAQUE_CODE_MARKER,
    _NESTED_SUBSTITUTION_MARKER,
})
INVALID_COMMAND = "\x00NEKO_INVALID_COMMAND\x00"
_MAX_SUBSTITUTION_DEPTH = 32


def command_from_argv(argv: object) -> str:
    """把合法 argv 无损变成内部 POSIX 引号形式；非法形状返回不确定哨兵。

    这是**分类内部表示**，不是 Windows 展示文本。``shlex.join`` 保证每个参数
    的边界可逆，避免把 ``["printf", "%s", "x; rm -rf ~"]`` 误读成两条命令。
    Windows 的 ``list2cmdline`` 只用于展示，不能送进这套 POSIX 词法器。
    """
    if (not isinstance(argv, (list, tuple)) or not argv
            or any(not isinstance(item, str) for item in argv)):
        return INVALID_COMMAND
    return shlex.join(list(argv))


def _segments(command: str, _depth: int = 0) -> list[list[tuple[str, str]]]:
    """每段是 ``[(原文, 归一化), …]``。原文给展示层，归一化给判定层。

    **heredoc 正文在这里整段丢掉**（见 ``strip_heredocs``）——这是所有判定的
    唯一共同上游（``simple_commands`` 与 ``delete_targets`` 都走这里），
    所以放这一处就够，不会出现"词典剥了、闸门没剥"的两套判据。

    **重定向也在这里整段丢掉**（见 ``_REDIRECT_RE``）——同一个理由：
    ``rm -f x > /dev/null`` 里 ``/dev/null`` 不是 ``rm`` 的参数，
    不剥的话它会被当成删除目标，而它是绝对路径且在工作区外，
    于是**任何带 ``> /dev/null`` 的 rm 都顶【严重】**。
    """
    if _depth > _MAX_SUBSTITUTION_DEPTH:
        return [[(_NESTED_SUBSTITUTION_MARKER, _NESTED_SUBSTITUTION_MARKER)]]
    heredoc_substitutions = _heredoc_substitutions(command)
    text = strip_heredocs(_strip_line_continuations(str(command or "")))
    # 折引号内换行**必须排在切段之前**：切段一旦发生，多行字符串体已经被
    # 拆成"看起来像命令"的几段，再想救就得认引号——那正是上面避免的方向。
    text = _join_quoted_newlines(text)
    substitutions = _command_substitutions(text)
    if substitutions:
        # 外层只留壳，命令替换本体作为独立段递归判定。这样 echo "$(rm -rf ~)"
        # 不会因为"echo 是打印类"被豁免，delete_targets 也能拿到真正的 ~。
        # 跨度本身留一个"目标被替换藏住"的占位符：rm -rf $(cat pathlist) 的
        # 外层仍然必须是一个 unparseable 目标，不能被替换成空目标。
        outer = text
        for start, end, _body in reversed(substitutions):
            outer = outer[:start] + _SUBSTITUTION_MARKER + outer[end:]
        text = outer
    code_string_spans = _code_string_quote_spans(text)
    code_text = text
    if code_string_spans:
        # bash -c / eval 的引号串是另一层 shell，必须递归判定；不能只把
        # 换行保留下来就算完。argv 安全引用后，参数边界也靠这一步还原。
        outer = text
        for start, end in reversed(code_string_spans):
            outer = outer[:start] + _CODE_STRING_MARKER + outer[end:]
        text = outer
    opaque_spans = _opaque_code_quote_spans(text)
    if opaque_spans:
        # Python/Node 代码不是 shell：内部引号、rm、分号都不能改变 shell 状态。
        outer = text
        for start, end in reversed(opaque_spans):
            outer = outer[:start] + _OPAQUE_CODE_MARKER + outer[end:]
        text = outer
    # 命令替换必须先抽走：<(...) / >(...) 是进程替换，不是普通重定向，
    # 不能被 _REDIRECT_RE 连本体一起剥掉。
    text = _REDIRECT_RE.sub(" ", text)
    out: list[list[tuple[str, str]]] = []
    for part in _split_simple_commands(text):
        pairs = [(raw, normalise_token(raw)) for raw in _raw_tokens(part)]
        if pairs:
            out.append(pairs)
    for _start, _end, body in substitutions:
        if body.strip():
            out.extend(_segments(body, _depth + 1))
    for start, end in code_string_spans:
        body = code_text[start + 1:end - 1]
        if body.strip():
            out.extend(_segments(body, _depth + 1))
    for body in heredoc_substitutions:
        if body.strip():
            out.extend(_segments(body, _depth + 1))
    return out


#: heredoc 开头：``<<EOF`` / ``<<-EOF`` / ``<<'EOF'`` / ``<<"EOF"``。
#: 结束标记可以是引号包着的，也可以不包；``<<-`` 只是允许正文行首有 Tab。
_HEREDOC_OPEN = re.compile(r"<<(-?)[ \t]*(['\"\\]?)([A-Za-z_][A-Za-z0-9_]*)\2")


def _arithmetic_spans(text: str) -> list[tuple[int, int]]:
    """引号外的算术展开/算术命令跨度，避免把移位 ``<<`` 当 heredoc。"""
    spans: list[tuple[int, int]] = []
    quote = ""
    index = 0
    text = str(text or "")
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char in "'\"`":
            quote = char
            index += 1
            continue
        if text.startswith("$((", index):
            end, _body = _parse_parenthesized_substitution(text, index)
            spans.append((index, end))
            index = end
            continue
        if text.startswith("((", index):
            depth = 2
            cursor = index + 2
            while cursor < len(text) and depth:
                if text[cursor] == "(":
                    depth += 1
                elif text[cursor] == ")":
                    depth -= 1
                cursor += 1
            spans.append((index, cursor))
            index = cursor
            continue
        if text.startswith("$[", index):
            cursor = index + 2
            while cursor < len(text):
                if text[cursor] == "\\" and cursor + 1 < len(text):
                    cursor += 2
                    continue
                if text[cursor] == "]":
                    cursor += 1
                    break
                cursor += 1
            spans.append((index, cursor))
            index = cursor
            continue
        index += 1
    return spans


def _heredoc_openers(line: str) -> list[tuple[str, bool, bool]]:
    """找一行里真正位于引号外的 heredoc opener，支持同一行多个。"""
    cleaned = _strip_shell_comments(str(line or ""))
    arithmetic = _arithmetic_spans(cleaned)
    found: list[tuple[str, bool, bool]] = []
    quote = ""
    index = 0
    while index < len(cleaned):
        char = cleaned[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(cleaned):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(cleaned):
            index += 2
            continue
        if char in "'\"`":
            quote = char
            index += 1
            continue
        if cleaned.startswith("<<<", index):
            index += 3
            continue
        # 算术展开/算术命令里的 << 是移位，不是 heredoc。
        if any(start < index < end for start, end in arithmetic):
            index += 1
            continue
        if not cleaned.startswith("<<", index):
            index += 1
            continue
        strip_tabs = cleaned.startswith("<<-", index)
        cursor = index + (3 if strip_tabs else 2)
        while cursor < len(cleaned) and cleaned[cursor] in " \t":
            cursor += 1
        delimiter: list[str] = []
        quoted = False
        word_quote = ""
        while cursor < len(cleaned):
            current = cleaned[cursor]
            if word_quote:
                if current == word_quote:
                    word_quote = ""
                elif (current == "\\" and word_quote == "\""
                      and cursor + 1 < len(cleaned)):
                    delimiter.append(cleaned[cursor + 1])
                    cursor += 2
                    continue
                else:
                    delimiter.append(current)
                cursor += 1
                continue
            if current.isspace() or current in ";|&<>":
                break
            if current in "'\"":
                word_quote = current
                quoted = True
                cursor += 1
                continue
            if current == "\\" and cursor + 1 < len(cleaned):
                delimiter.append(cleaned[cursor + 1])
                quoted = True
                cursor += 2
                continue
            delimiter.append(current)
            cursor += 1
        if delimiter:
            found.append(("".join(delimiter), quoted, strip_tabs))
        index = max(cursor, index + 2)
    return found


def _heredoc_regions(command: str) -> tuple[list[tuple[tuple[str, bool, bool], int, int, bool]], bool]:
    """返回每个 heredoc 的 ``(spec, body_start, body_end, closed)``。"""
    lines = str(command or "").split("\n")
    pending: list[tuple[tuple[str, bool, bool], int]] = []
    regions: list[tuple[tuple[str, bool, bool], int, int, bool]] = []
    for line_no, line in enumerate(lines):
        if pending:
            (delimiter, _quoted, strip_tabs), start = pending[0]
            probe = line.lstrip("\t") if strip_tabs else line
            if probe == delimiter:
                regions.append(((delimiter, _quoted, strip_tabs), start, line_no, True))
                pending.pop(0)
            continue
        for spec in _heredoc_openers(line):
            pending.append((spec, line_no + 1))
    for spec, start in pending:
        regions.append((spec, start, len(lines), False))
    return regions, not pending


#: shell 重定向：**操作符 + 它指向的那个文件名**，一起丢掉。
#:
#: 覆盖的形态：``> f`` / ``>> f`` / ``< f`` / ``<< f``（herestring）、
#: ``2> f`` / ``2>> f``（带 fd）、``&> f`` / ``&>> f``、以及
#: ``2>&1`` / ``>&2`` / ``<&0`` 这种复制描述符的。
#:
#: **为什么必须剥（2026-11-26 第六条误报，实测最严重的一条）**：
#: 重定向的目标**不是命令的参数**。``rm -f x > /dev/null`` 里 ``rm``
#: 的参数只有 ``-f x``，``/dev/null`` 归 shell 管。而 ``_SEPARATORS``
#: 把 ``<>`` 当分隔符，于是操作符自己消失了、**文件名留在 token 流里**，
#: 被 ``delete_targets`` 当成删除目标。``/dev/null`` 是绝对路径且在工作区外
#: → 直接判 extreme → 【严重】。实测本机 6 次。
#:
#: 同理 ``2>/dev/null`` 还会多带一个 ``2``（fd 号）进目标集合。
#:
#: 已知边界：引号**里面**的 ``>`` 也会被剥掉（``echo "a > b"`` → ``echo "a``）。
#: 这是故意的——那种段落的命令主体是 echo/printf 这类打印命令，
#: ``match_delete`` 本来就不看它的参数；而真要写一套引号感知的扫描器，
#: 复杂度比它防住的问题大得多。方向上是"多剥"而不是"漏剥"。
_REDIRECT_RE = re.compile(
    r"""(?:\d+|&)?>{1,2}\s*(?:&\d+|"[^"]*"|'[^']*'|[^\s|;&<>]+)"""
    r"""|<{1,2}\s*(?:&\d+|"[^"]*"|'[^']*'|[^\s|;&<>]+)"""
)

#: 命令里**有输出重定向**吗（``>`` / ``>>``，含带 fd 的 ``2>``）。
#:
#: 单独一个判据而不是复用 ``_REDIRECT_RE.search``：那个是给"剥掉"用的，
#: 要连着目标一起匹配；这里只问"有没有 >"。两件事混成一个函数，
#: 改一头就会静默改坏另一头——本项目明令禁止的那种耦合。
#:
#: 为什么需要它：``_segments`` 会把重定向**整段剥掉**，于是所有下游
#: （只读白名单、删除目标、词典）都看不见"这一步在写文件"。
#: 只读白名单因此把 ``echo x >> ~/.bashrc`` 判成只读——
#: 那是 bash-classify 对照测试（2026-11-24）点出来的**潜在 P0**：
#: 判断后端一接上，这条就会被自动放行，而它写的是用户的 shell 配置。
_HAS_REDIRECT_RE = re.compile(r"(?:\d+|&)?>(?!&\d)")


def has_redirect(command: str) -> bool:
    """这条命令里有输出重定向吗。**只看 ``>``，不看 ``<``**。

    ``<`` 是读入（``cmd < file``），不产生写入；``>`` / ``>>`` 才写。
    所以这里刻意比 ``_REDIRECT_RE`` 窄——把 ``<`` 算进来的话，
    ``sort < a.txt`` 这种纯读命令也会被拒。
    """
    return bool(_HAS_REDIRECT_RE.search(str(command or "")))


def _heredoc_expansion_substitutions(body: str) -> list[str]:
    """未加引号的 heredoc 正文里真正会执行的 ``$()`` 与反引号。

    heredoc 正文不像普通 shell 代码：单引号/双引号都是普通字符，不能挡住
    命令替换；反斜杠可以转义 ``$``、反引号和反斜杠。进程替换不在这里执行。
    """
    found: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char == "\\" and index + 1 < len(body):
            index += 2
            continue
        if char == "`":
            end, inner = _parse_backtick_substitution(body, index)
            found.append(inner)
            index = end
            continue
        if body.startswith("$(", index):
            end, inner = _parse_parenthesized_substitution(body, index)
            found.append(inner)
            index = end
            continue
        index += 1
    return found


def _heredoc_substitutions(command: str) -> list[str]:
    """抽出未加引号 heredoc 正文中的可执行命令替换。

    ``<<'EOF'`` / ``<<"EOF"`` / ``<<\\EOF`` 禁止展开，正文里的 ``$()`` 是数据；
    ``<<EOF`` 会展开，必须先把替换本体交给闸门，再让 ``strip_heredocs`` 丢掉正文。
    """
    command = str(command or "")
    if "<<" not in command:
        return []
    lines = command.split("\n")
    regions, _closed = _heredoc_regions(command)
    found: list[str] = []
    for (_delimiter, quoted, _strip_tabs), start, end, _region_closed in regions:
        if not quoted:
            found.extend(_heredoc_expansion_substitutions("\n".join(lines[start:end])))
    return found


def strip_heredocs(command: str, *, keep_closers: bool = True) -> str:
    """把 heredoc 的**正文行**丢掉，只留开头行与结束行。幂等。

    ``keep_closers=False`` 供展示层使用：结束标记也不是动作，不应单独占一行。
    安全侧继续使用默认值，保留既有解析形状。

    ## 为什么需要它（2026-11-26 真机，连误报三次）

    实测一条完全正常的命令：

        cd "…/agent_deskmate" && python - <<'PYEOF'
        cases = ['rm -f /tmp/a.tgz', 'rm -rf ~']
        PYEOF

    被判成【严重】删除文件，severity=critical。heredoc 里那两个 ``rm`` 是
    **Python 的字符串字面量**，是测试用的数据，shell 一个都不会执行。
    但经 ``_segments`` 切段后照样命中删除词。

    于是这是一个**大类误报**：任何 agent 写测试、写脚本、写文档、
    甚至在对话里引用一条危险命令，用户就收到一条红字。
    误报反复几次，用户就被训练成无脑点确认——**闸门真的失效**，
    而且是在最不该失效的时候。

    语义上这与既有的"打印类不算命令"是同一条：
    ``echo "rm -rf 是危险操作"`` 不该顶红字，
    ``python - <<'EOF' … rm -rf … EOF`` 也不该。

    ## 两条边界

    1. **开头行保留**。``cd … && python - <<'PYEOF'`` 这一行本身有真命令
       （``cd``、``python``），同一行里 ``<<`` 之前的删除词也照旧算——
       那确实在命令行上，确实会执行。
    2. **没闭合也剥正文**。转录被截断时 heredoc 可能没有结束行；未闭合的
       正文仍然是 shell 的数据，不是可执行命令。真正要执行的开头行保留，
       剩余正文交给 ``parse_uncertainty`` 标成 ``unclosed_heredoc``。
    """
    text = str(command or "")
    if "<<" not in text:
        return text

    lines = text.split("\n")
    regions, _closed = _heredoc_regions(text)
    body_lines: set[int] = set()
    closer_lines: set[int] = set()
    for _spec, start, end, region_closed in regions:
        body_lines.update(range(start, end))
        if region_closed and not keep_closers:
            closer_lines.add(end)
    return "\n".join(line for index, line in enumerate(lines)
                     if index not in body_lines and index not in closer_lines)


def _command_bodies(command: str) -> list[list[tuple[str, str]]]:
    """按段切、剥段首噪音，**原文跟着一起留**。"""
    return [_normalise_pairs(segment) for segment in _segments(command)]


def simple_commands(command: str) -> list[list[str]]:
    """按 `;` `|` `&` 换行切段，每段再切 token **并剥掉段首噪音**。

    段内判定互不影响。返回的就是"命令主体"token 列表——
    ``VAR="a b" sudo rm -rf x`` 出来是 ``['rm', '-rf', 'x']``。

    **判定一律走这个入口，不要自己 ``normalise_tokens(simple_commands(…))``**：
    那样拿到的是已经丢过引号的 token，引号配对就断了，
    ``VAR="a b" rm -rf x`` 会被吃成空段（实测踩过）。
    """
    return [[norm for _, norm in body] for body in _command_bodies(command)]


def _normalise_pairs(segment: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``simple_commands`` 的带原文版本：剥段首噪音，原文跟着一起留。"""
    out = list(segment or [])
    while out:
        head = out[0][1]
        if is_assignment(head):
            # 带引号的值会被切成多个 token：`VAR="a b"` → `VAR="a` + `b"`。
            # 只丢第一个的话，`b` 会变成"命令主体"——于是 `VAR="a b" rm -rf x`
            # 判不出删除。一路吃到引号闭合为止。
            # **引号状态必须按原文算**：归一化会 strip 掉收尾引号，
            # 按归一化后的文本永远等不到闭合，会把整条命令吃光。
            consumed, out = out[0][0], out[1:]
            while out and _quote_state(consumed):
                consumed += " " + out[0][0]
                out = out[1:]
            continue
        if head in _LEADING_WRAPPERS or head in _EXEC_WRAPPERS:
            out = out[1:]
            # 包装词自己的开关：`sudo -u root`、`env -i`、`bash --norc`。
            # 引号同理：`sudo -u "a b" rm` 不能把 `b` 留成命令主体。
            #
            # **Windows 开关也算**（``/c`` /``/s``，2026-11-28 F 条）：
            # 只认 `-` 的话，``cmd /c rd /s /q build`` 的 ``/c`` 会留在
            # 命令位，于是 ``rd`` 掉到第二位上、被当成删除目标，
            # 而 ``/s`` ``/q`` 也照样进目标集合。
            while out and (out[0][1].startswith("-")
                           or _WINDOWS_SWITCH_RE.match(out[0][1])
                           or is_assignment(out[0][1])):
                consumed, out = out[0][0], out[1:]
                while out and _quote_state(consumed):
                    consumed += " " + out[0][0]
                    out = out[1:]
            continue
        if head in _GROUP_OPENERS:
            out = out[1:]
            continue
        if head in _SHELL_CONTROL_PREFIXES:
            # ``then rm ...`` / ``do rm ...`` 的命令主体是后面的 rm，
            # 不是控制字本身。剥掉后才能识别真正的危险动作。
            out = out[1:]
            continue
        break
    if out:
        raw, norm = out[0]
        out[0] = (raw, _escaped_command_candidate(raw, norm))
    return out


# 段里出现过这些词，说明后面的引号串是**要执行的代码**，里面的每个词都在命令位：
#   bash -c "sudo rm -rf /"       → rm 是真删除
#   ssh host "sudo rm -rf /x"     → 尾参数是远端命令
#   docker exec c sh -c 'rm -rf /'
# 不在这里的（python / node / echo / git / grep / print…），引号串是**数据**。
#
# **不能直接复用 ``_EXEC_WRAPPERS``**：python 也在那一组里，而
# ``python -c "print('allow 里带 rm 的:')"`` 的 rm 只是要打印的字符。
# 2026-11-26 真机实测：那句只读代码让插件播了一条【严重】删除文件——
# 而 critical 是"强制常亮、永不递减"的那一档。区别在于 bash 跑的是 shell、
# python 跑的是 Python，只有前者的字符串里每个词都是命令。
_CODE_STRING_OWNERS = frozenset({
    "bash", "sh", "dash", "zsh", "fish", "ksh", "csh", "tcsh",
    "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe",
    "busybox", "at", "eval", "sudo", "su", "runuser", "watch",
    # 在别处跑 shell 的：尾参数或 -c 后面那一整串都是命令
    "ssh", "docker", "podman", "kubectl", "vagrant", "winrs", "psexec", "plink",
})


def _is_quoted_word(raw: str) -> bool:
    """整个 token 就是一整段带引号的词：``'rm'`` / ``"rm"`` / ``'a b'``。

    与"引号开了但没闭合"（``'rm``、``"sudo``）是两回事——后者是一长串
    引号内容的开头，前者本身已经是一个完整的值。
    """
    text = str(raw or "")
    return (len(text) >= 2 and text[0] in "\"'`"
            and text[-1] == text[0] and text[0] not in text[1:-1])


def _command_position_tokens(body: list[tuple[str, str]]) -> list[str]:
    """段里**shell 真的会当命令执行**的 token（归一化形式）。

    2026-11-26 之前，"这段里有删除动作吗"的答案是"任一个 token 的
    basename 等于删除词"。后果不只是多一条播报，是档位被顶到极高危：

    .. code-block::

        print('allow 里带 rm 的:')          # 一句只读代码
          → 判成删除段
          → delete_targets 把 perm.get('allow',[]) 里的 [] 也当目标
          → _target_hides_scope 说"作用域被 glob 藏住了"
          → target_tier(unparseable=True) 直接给 EXTREME
          → 【严重】播报，而 critical 永不递减

    判据换成"这个 token 在不在命令位"：

    - **引号内部往后都是数据**：``echo "please rm this"``、
      ``print('allow 里带 rm 的:')`` 里的 rm 是要打印/匹配的字符。
    - **非命令位的整词引号是值**：``grep 'rm' file``、``if 'rm' in x``、
      ``['rm']`` 里的 rm 是被比较的字符串。
    - **命令位例外**：``"rm" -rf x``、``xargs "rm" -rf`` 整词被引号包住，
      shell 照样执行。判据是"它是不是剥掉包装词之后的段首"
      （``_normalise_pairs`` 已把 sudo / xargs / 赋值 吃掉，
        真正的命令词会落到 stripped[0]）——不是"它在第几位"。
    - **代码串主人不豁免**：见 ``_CODE_STRING_OWNERS``。

    方向仍然是"宁可多报"：``git commit -m "rm the file"`` 的引号串以删除词
    开头，开头那个 token 在命令位，照旧算删除。

    ``body`` 要传**未剥段首噪音**的段——``bash -c "…"`` 里的 bash
    会被 ``_normalise_pairs`` 连 ``-c`` 一起剥掉，事后再看就分不出
    那是 bash 的代码串还是别的。
    """
    stripped = _normalise_pairs(body)
    command_raw = stripped[0][0] if stripped else ""
    command_norm = stripped[0][1] if stripped else ""
    quote = ""
    code_string = False
    out: list[str] = []
    for raw, norm in body or []:
        if not quote and basename(norm) in _CODE_STRING_OWNERS:
            code_string = True
        if code_string:
            out.append(norm)
        elif quote:
            pass                    # 引号内部：数据，不是命令
        elif raw.startswith("'`"):
            pass                    # 单引号里的反引号是数据，不是命令名
        elif _is_quoted_word(raw) and raw != command_raw:
            pass                    # 非命令位的整词引号：值，不是命令名
        else:
            out.append(command_norm if raw == command_raw else norm)
        quote = _advance_quote(quote, raw)
    return out










def basename(token: str) -> str:
    """`/bin/rm` → `rm`，`C:\\Windows\\System32\\del` → `del`。

    Windows 上要额外剥掉可执行后缀：`C:\\Windows\\System32\\rm.exe`
     basename 之后是 `rm.exe`，而危险词表里是 `rm`——不剥就漏判。
    """
    text = str(token or "")
    for sep in ("/", "\\"):
        if sep in text:
            text = text.rsplit(sep, 1)[-1]
    lowered = text.lower()
    for suffix in (".exe", ".cmd", ".bat", ".com", ".ps1"):
        if lowered.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _quote_state(text: str) -> str:
    """扫一遍，返回**还没闭合**的引号字符；全部闭合则返回空串。"""
    return _advance_quote("", text)


def _has_ansi_c_quote(text: str, _depth: int = 0) -> bool:
    """只认引号外、未转义的 ``$'…'`` / ``$"…"``。

    老实现用 ``re.search(r"\\$['\"]", text)``，会把 ``grep 'end$'`` 里的
    ``$'`` 也当成 ANSI-C 引号，于是一条真实删除整条静音。这里按 shell
    引号状态扫描，引号内的 ``$'`` 只是数据。
    """
    quote = ""
    index = 0
    text = str(text or "")
    if _depth > _MAX_SUBSTITUTION_DEPTH:
        return True
    for _start, _end, body in _command_substitutions(text):
        if _has_ansi_c_quote(body, _depth + 1):
            return True
    while index < len(text):
        char = text[index]
        if quote == "'":
            if char == "'":
                quote = ""
            index += 1
            continue
        if quote in {'"', "`"}:
            if char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char in "'\"`":
            quote = char
            index += 1
            continue
        if char == "$" and index + 1 < len(text) and text[index + 1] in "'\"":
            return True
        index += 1
    return False


def _advance_quote(quote: str, text: str) -> str:
    """带着已开的引号状态扫一段文本，返回扫完后**还没闭合**的引号。

    ``_quote_state`` 是它从闭合状态起扫的特例。两个都要有：
    ``_normalise_pairs`` 只知道"这段之后闭没闭合"，
    而命令位判定需要知道"这个 token **进来之前**闭没闭合"。
    """
    index = 0
    text = str(text or "")
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
        else:
            if char == "\\" and index + 1 < len(text):
                index += 2
                continue
            if char in "'\"`":
                quote = char
        index += 1
    return quote


def tokens(command: str) -> list[str]:
    """整条命令切 token。"""
    return [t for t in _SEPARATORS.split(str(command or "")) if t]


def _has_unclosed_substitution(text: str) -> bool:
    """命令替换是否闭合；未闭合返回 True。"""
    index = 0
    quote = ""
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\" and quote != "'" and index + 1 < len(text):
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char == "\\" and index + 1 < len(text):
            index += 2
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "`":
            end, _body = _parse_backtick_substitution(text, index)
            if end == len(text) and (end == 0 or text[end - 1] != "`"):
                return True
            index = end
            continue
        if text.startswith("$(", index) and not text.startswith("$((", index):
            depth = 1
            inner_quote = ""
            cursor = index + 2
            while cursor < len(text):
                current = text[cursor]
                if inner_quote:
                    if (current == "\\" and inner_quote != "'"
                            and cursor + 1 < len(text)):
                        cursor += 2
                        continue
                    if current == inner_quote:
                        inner_quote = ""
                    cursor += 1
                    continue
                if current == "\\" and cursor + 1 < len(text):
                    cursor += 2
                    continue
                if current in "'\"`":
                    inner_quote = current
                    cursor += 1
                    continue
                if current == "#" and (cursor == index + 2
                                        or text[cursor - 1].isspace()
                                        or text[cursor - 1] in ";|&()"):
                    while cursor < len(text) and text[cursor] != "\n":
                        cursor += 1
                    continue
                if text.startswith("$(", cursor) and not text.startswith("$((", cursor):
                    depth += 1
                    cursor += 2
                    continue
                if current == "(":
                    depth += 1
                elif current == ")":
                    depth -= 1
                    if depth == 0:
                        break
                cursor += 1
            if depth != 0:
                return True
            index = cursor + 1
            continue
        index += 1
    return False


def _has_unclosed_heredoc(command: str) -> bool:
    """heredoc 是否有关闭标记。"""
    _regions, closed = _heredoc_regions(command)
    return not closed


def _raw_command_head(text: str) -> str:
    """切段前先看原始命令头，专门抓 ``eval`` 与动态命令词。

    ``simple_commands`` 会把 ``eval`` 当包装词剥掉，递归后只剩里面的
    ``rm``；所以动态 eval 必须在归一化之前看。
    """
    wrapper = ""
    skip_next = False
    skip_timeout_duration = False
    for raw in _raw_tokens(text):
        norm = normalise_token(raw)
        if skip_next:
            skip_next = False
            continue
        if is_assignment(norm):
            continue
        if norm in _LEADING_WRAPPERS or norm in _EXEC_WRAPPERS:
            if norm == "eval":
                return "eval"
            wrapper = norm
            continue
        if wrapper and norm.startswith("-"):
            if norm in _WRAPPER_VALUE_OPTIONS.get(wrapper, set()):
                skip_next = True
            continue
        if wrapper == "timeout" and not skip_timeout_duration:
            skip_timeout_duration = True
            continue
        return norm
    return ""


def parse_uncertainty(command: str, *, allow_internal_markers: bool = False) -> tuple[str, ...]:
    """返回命令无法安全解析的原因；空 tuple 表示可解析。

    这是所有自动放行出口共用的 fail-closed 判据。它**不负责定严重度**：
    已识别的删除/不可恢复动作仍按原规则定档；只有没有更明确事实时，
    不确定命令才落到 ``unclear / warn``，且不得进入 L2、B9 或允许规则。
    """
    raw = str(command or "")
    if not raw.strip():
        return ("empty_command",)
    checked_raw = raw
    if allow_internal_markers:
        for marker in _INTERNAL_MARKERS:
            checked_raw = checked_raw.replace(marker, "")
    if "\x00" in checked_raw or INVALID_COMMAND in checked_raw:
        reasons = ["invalid_command"]
    else:
        reasons = []
    prepared = _strip_line_continuations(raw)
    if prepared.rstrip().endswith("\\"):
        reasons.append("line_continuation")
    without_comments = _strip_shell_comments(prepared)
    executable_text = strip_heredocs(without_comments)
    for body in _heredoc_substitutions(prepared):
        executable_text += "\n" + body
    if _quote_state(executable_text):
        reasons.append("unclosed_quote")
    if _has_ansi_c_quote(executable_text):
        reasons.append("ansi_c_quote")
    if _has_unclosed_substitution(executable_text):
        reasons.append("unclosed_substitution")
    if _has_unclosed_heredoc(prepared):
        reasons.append("unclosed_heredoc")
    if has_dangerous_assignment(prepared):
        reasons.append("dangerous_assignment")
    for part in _split_simple_commands(executable_text):
        if part.lstrip().startswith("`"):
            reasons.append("dynamic_command")
            continue
        head = _raw_command_head(part)
        if head == "eval":
            reasons.append("dynamic_eval")
        elif "$" in head or "`" in head:
            reasons.append("dynamic_command")
    for segment in _segments(prepared):
        body = _normalise_pairs(segment)
        if body:
            raw, norm = body[0]
            if _escaped_command_candidate(raw, normalise_token(raw)) != normalise_token(raw):
                reasons.append("escaped_command")
                break
    for body in simple_commands(prepared):
        if not body:
            continue
        head = body[0]
        if head in _INTERNAL_MARKERS:
            continue
        if "$" in head or "`" in head or head == _NESTED_SUBSTITUTION_MARKER:
            reasons.append("dynamic_command")
            break
        if head == "eval":
            reasons.append("dynamic_eval")
            break
    return tuple(dict.fromkeys(reasons))

def has_leading_assignment(command: str) -> bool:
    """命令位前是否有环境赋值；``PATH=/tmp x ls`` 不能当只读 ``ls``。"""
    for segment in _segments(command):
        for _raw, norm in segment:
            if is_assignment(norm):
                return True
            if norm in _LEADING_WRAPPERS or norm in _EXEC_WRAPPERS:
                continue
            if norm.startswith("-"):
                continue
            break
    return False


def has_dangerous_assignment(command: str) -> bool:
    """前导赋值是否改命令解析、动态库或解释器启动行为。"""
    dangerous = ("PATH", "LD_", "DYLD_", "GIT_", "PYTHONPATH", "NODE_OPTIONS",
                 "RUBYOPT", "PERL5OPT", "BASH_ENV", "ENV", "SHELLOPTS", "CDPATH")
    for segment in _segments(command):
        for _raw, norm in segment:
            if is_assignment(norm):
                name = norm.split("+=", 1)[0].split("=", 1)[0].upper()
                if name == "PATH" or name.startswith(dangerous):
                    return True
                continue
            if norm in _LEADING_WRAPPERS or norm in _EXEC_WRAPPERS:
                continue
            if norm.startswith("-"):
                continue
            break
    return False


def command_body_unknown(command: str) -> bool:
    """归一化之后仍拿不到命令主体 → True。

    这不是"没命中规则"，是"我们看不懂这条命令"。B1 要求这种情况
    **不得低于 notice**，B2 进一步要求至少 warn：看不懂的命令按最坏的猜，
    比按最好的猜安全。
    """
    segments = simple_commands(command)
    if not segments:
        return bool(str(command or "").strip())
    return any(not segment or segment[0] == _NESTED_SUBSTITUTION_MARKER
               for segment in segments)
