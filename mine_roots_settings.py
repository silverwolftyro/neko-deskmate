"""Mine roots settings validation and persistence.

The plugin entry point resolves result constructors and path helpers per call.
This module only validates and saves declared roots; it never accesses directories,
expands user/environment variables, or rebuilds watchers.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class MineRootsSettingsDeps:
    """Entry-point globals resolved once per mine roots save."""

    err: Callable[[Any], Any]
    ok: Callable[[Any], Any]
    sdk_error: Callable[[str], Any]
    mine_root_max_chars: int
    mine_roots_max: int
    path_type: Callable[[Any], Any]
    normalize_root: Callable[[str], str]


async def set_roots(host: Any, roots: list | None, deps: MineRootsSettingsDeps):
    """写 ``[agent_deskmate.mine].roots``。

    为什么走入口而不是让面板直接写配置：**面板没有写配置的能力**
    （``config:write`` 在 SDK 里是个没有实现的权限，宿主侧也没有对应通道）。
    而且校验该留在 Python——项目纪律是"真正的兜底全在代码里"，
    手改配置文件的用户根本不过面板这张表单。

    顺手把 ``/`` 归一成 ``\\``：Windows 上手敲两种都认，
    但存成一种，用户回来看配置时不用猜。

    ⚠️ **盘根的尾巴不能去**（2026-11-29 修）。原来写成
    ``text.replace("/", "\\").rstrip("\\")``，于是用户声明的 ``C:\\``
    被静默存成 ``C:``——而 ``os.path.abspath("C:")`` 的含义是
    "**进程当前所在驱动器上**的当前目录"，不是 C 盘根。
    `events._under_any` 走的就是这条，结果同一份配置换个启动目录
    就归到不同的盘里去（可能只匹配一个子目录，也可能匹配整个 C:）。
    顺带 ``"/"`` 也因为后面的 ``or text`` 逃过归一化，原样存成 ``/``。
    """
    if roots is None:
        raw: list[Any] = []
    elif isinstance(roots, list):
        raw = roots
    else:
        return deps.err(deps.sdk_error("目录声明必须是列表；空列表等于撤销声明。"))
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            return deps.err(deps.sdk_error("目录声明里的每一项都必须是路径字符串。"))
        text = item.strip()
        if not text:
            continue
        if len(text) > deps.mine_root_max_chars:
            return deps.err(deps.sdk_error(
                f"单个目录路径过长（上限 {deps.mine_root_max_chars} 字）。"))
        if "\x00" in text:
            return deps.err(deps.sdk_error("目录路径不能包含 NUL 字符。"))
        if not deps.path_type(text).is_absolute():
            return deps.err(deps.sdk_error(f"目录必须是绝对路径：{text}"))
        path = deps.normalize_root(text)
        if path not in cleaned:
            cleaned.append(path)
    if len(cleaned) > deps.mine_roots_max:
        return deps.err(deps.sdk_error(f"目录声明最多 {deps.mine_roots_max} 条。"))
    # 不存在的目录也收：用户可能先声明、后建目录。
    # 但**不**帮它 expanduser/expandvars——那会让配置里出现
    # 一个用户没写过的路径，回来看时不认得。
    try:
        await host.config.set("agent_deskmate.mine.roots", cleaned, timeout=5.0)
    except Exception as exc:
        host.logger.error("写 roots 失败：{}", type(exc).__name__)
        return deps.err(deps.sdk_error("保存失败：{}".format(type(exc).__name__)))
    host.logger.info("已声明 {} 个目录为「我自己开的会话」所在处", len(cleaned))
    return deps.ok({
        "roots": cleaned,
        "count": len(cleaned),
        "message": ("已保存 {} 个目录。下一次播报就用新声明；"
                    "不声明时高危通知显示「发起者未知」。".format(len(cleaned))),
    })
