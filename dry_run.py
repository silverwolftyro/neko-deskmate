"""Git clean dry-run 的单一事实判据；只描述执行方式，不改变风险或门控。"""
from __future__ import annotations

from typing import Any

from .shell_syntax import basename, has_redirect, simple_commands


def git_clean_body_is_dry_run(body: list[tuple[str, str]] | tuple) -> bool:
    """单个 git clean 段是否带 ``--`` 前的 dry-run 标记。"""
    if not body or basename(body[0]) != "git":
        return False
    index = 1
    global_with_value = {
        "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--exec-path",
    }
    global_flags = {
        "--no-pager", "--paginate", "-p", "--bare", "--no-replace-objects",
    }
    while index < len(body):
        word = body[index]
        if word in global_with_value:
            index += 2
            continue
        if word in global_flags or any(
            word.startswith(prefix) for prefix in
            ("-C", "-c", "--git-dir=", "--work-tree=", "--namespace=", "--exec-path=")
        ):
            index += 1
            continue
        break
    if index >= len(body) or body[index] != "clean":
        return False
    args = body[index + 1:]
    if "--" in args:
        args = args[:args.index("--")]
    index = 0
    while index < len(args):
        word = args[index]
        if word in {"-e", "--exclude"}:
            index += 2
            continue
        if word.startswith("--exclude=") or (word.startswith("-e") and len(word) > 2):
            index += 1
            continue
        if (word == "--dry-run"
                or (word.startswith("-") and not word.startswith("--") and "n" in word[1:])):
            return True
        index += 1
    return False


def git_clean_dry_run_flags(command: str) -> list[bool] | None:
    """按段返回 Git clean 预览标记；有替换/重定向/管道时弃权。"""
    if has_redirect(command) or any(char in command for char in "$`|<>\r\n"):
        return None
    return [git_clean_body_is_dry_run(body) for body in simple_commands(command)]


def is_git_clean_dry_run(command: str, analysis: Any | None) -> bool:
    """整条命令恰好是一个无副作用的 ``git clean --dry-run`` 才是预览。

    不能因为任意一段带 dry-run 就把复合命令整体降成预览：后面的删除、
    命令替换或重定向仍会执行。解析不确定时一律不给出只读结论。
    """
    if analysis is not None and not analysis.certain:
        return False
    if len(simple_commands(command)) != 1:
        return False
    if has_redirect(command) or any(char in command for char in "$`|<>;\r\n"):
        return False
    return git_clean_body_is_dry_run(simple_commands(command)[0])


