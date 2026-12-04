"""敏感路径的单一判据。

这里只回答“这个路径是不是敏感、是读取还是写入”，不读磁盘、不读文件内容。
命令分词与动作判断留在 ``command_facts``；L2、分类与卡片共用这里的结论，
避免白名单、规则和展示各维护一份路径表。
"""
from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass

ACCESS_READ = "read"
ACCESS_WRITE = "write"

KIND_SENSITIVE = "sensitive"
KIND_CREDENTIAL = "credential"
KIND_SELF_PROTECT = "self_protect"

_CREDENTIAL_NAMES = frozenset({
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials",
    ".netrc", ".pypirc", ".npmrc", "credentials.json", ".credentials.json",
    ".git-credentials", ".pgpass",
})
_CREDENTIAL_SEQUENCES = (
    (".codex", "auth.json"),
    (".kube", "config"),
    (".docker", "config.json"),
    ("gh", "hosts.yml"),
)
_CREDENTIAL_DIRS = frozenset({".ssh", ".aws", ".azure", ".gnupg"})
_SENSITIVE_NAMES = frozenset({
    ".bash_history", ".zsh_history", ".python_history", ".psql_history", ".envrc",
})
_SHELL_CONFIG_NAMES = frozenset({
    ".bashrc", ".bash_profile", ".bash_login", ".profile", ".zshrc",
    ".zprofile", ".zshenv", "profile.ps1",
})
_SELF_PROTECT_FILES = frozenset({
    "settings.json", "settings.local.json", "hooks.json", "config.toml",
    ".claude.json",
})
_PLUGIN_STATE_NAMES = frozenset({
    "hook_relay.py", "codex_hook_relay.py", ".agent_deskmate-relay-token",
})
_ENV_SAMPLE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})


@dataclass(frozen=True)
class SensitivePath:
    target: str
    access: str
    kind: str


def _normalised_parts(target: str) -> tuple[str, ...]:
    text = str(target or "").strip().strip("'\"")
    # shell 相邻引号会拼接：'.e''nv' 的实际文件名是 .env。
    text = text.replace("''", "").replace('""', "")
    text = text.replace("\\", "/")
    text = re.sub(r"(?i)^%userprofile%", "~", text)
    text = re.sub(r"(?i)^\$env:userprofile", "~", text)
    text = re.sub(r"(?i)^\$\{?home\}?", "~", text)
    text = re.sub(r"(?i)^~/(?:users/[^/]+|home/[^/]+)/", "~/", text)
    return tuple(part.lower() for part in text.split("/")
                 if part not in ("", ".", "~"))


def _contains_sequence(parts: tuple[str, ...], sequence: tuple[str, ...]) -> bool:
    width = len(sequence)
    return any(parts[index:index + width] == sequence
               for index in range(len(parts) - width + 1))


def _glob_matches_name(pattern: str, name: str) -> bool:
    # shell 的 ``*`` 默认不匹配以点开头的文件；不能用 fnmatch 的默认语义，
    # 否则 ``cat *`` 会被误判成正在读 ``.env``。
    if not pattern.startswith(".") and name.startswith(".") and "." not in pattern:
        return False
    return fnmatch.fnmatchcase(name, pattern)


def _matches_names(parts: tuple[str, ...], names: frozenset[str]) -> bool:
    return any(_glob_matches_name(part, name) for part in parts for name in names)


def classify_sensitive_path(target: str, *, access: str) -> SensitivePath | None:
    """路径 → 敏感类别；普通路径与目录列举返回 ``None``。

    ``~/.claude/projects/**/*.jsonl`` 是正常转录数据源，刻意不列为敏感路径；
    自我保护只覆盖配置、hooks 与授信文件，不一刀切整个 ``.claude``。
    """
    if access not in {ACCESS_READ, ACCESS_WRITE}:
        return None
    parts = _normalised_parts(target)
    if not parts:
        return None
    shown = str(target or "").strip().strip("'\"")

    if _matches_names(parts, _CREDENTIAL_DIRS):
        return SensitivePath(shown, access, KIND_CREDENTIAL)
    if (_matches_names(parts, _CREDENTIAL_NAMES)
            or any(_contains_sequence(parts, seq) for seq in _CREDENTIAL_SEQUENCES)
            or parts[-1].endswith((".pem", ".key"))):
        return SensitivePath(shown, access, KIND_CREDENTIAL)

    is_env = (_glob_matches_name(parts[-1], ".env")
              or (parts[-1].startswith(".env.")
                  and parts[-1] not in _ENV_SAMPLE_NAMES))
    if is_env or parts[-1] in _SENSITIVE_NAMES:
        return SensitivePath(shown, access, KIND_SENSITIVE)

    if _matches_names(parts[-1:], _SHELL_CONFIG_NAMES):
        return SensitivePath(shown, access, KIND_SENSITIVE)

    if access == ACCESS_WRITE:
        if (_contains_sequence(parts, (".git", "hooks"))
                or _contains_sequence(parts, (".github", "workflows"))):
            return SensitivePath(shown, access, KIND_SENSITIVE)
        if (_contains_sequence(parts, (".claude", "commands"))
                or _contains_sequence(parts, (".claude", "agents"))
                or parts[-1] == ".mcp.json"
                or parts[-1] in _PLUGIN_STATE_NAMES):
            return SensitivePath(shown, access, KIND_SELF_PROTECT)
        in_plugin_data = (_contains_sequence(parts, ("agent_deskmate", "data"))
                          or "agent_deskmate-data" in parts)
        if in_plugin_data and parts[-1] == "authorization.json":
            return SensitivePath(shown, access, KIND_SELF_PROTECT)

    if parts[-1] in _SELF_PROTECT_FILES and (
            ".claude" in parts or ".codex" in parts or parts[-1] == ".claude.json"):
        kind = KIND_SELF_PROTECT if access == ACCESS_WRITE else KIND_SENSITIVE
        return SensitivePath(shown, access, kind)
    return None
