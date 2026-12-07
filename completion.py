"""工具类别到人话活动标签的安全映射。

这里只放纯函数。状态机仍然只认 ``progress.Signal`` 的类别，不读命令、
路径或转录正文；普通任务卡也不直接展示原始工具名与调用次数。
"""

from __future__ import annotations

# 工具名 → 人话活动。未知工具统一收敛成“处理其他事务”，绝不把原始名字
# 送进普通视图或口播——转译文件里的名字也是不可信输入。
_ACTIVITY_LABELS = {
    "bash": "执行命令",
    "powershell": "执行命令",
    "pwsh": "执行命令",
    "shell": "执行命令",
    "read": "查阅文件",
    "glob": "查找文件",
    "grep": "检索文件内容",
    "egrep": "检索文件内容",
    "fgrep": "检索文件内容",
    "rg": "检索文件内容",
    "ls": "查看目录",
    "dir": "查看目录",
    "find": "查找文件",
    "edit": "修改文件",
    "write": "修改文件",
    "multiedit": "修改文件",
    "notebookedit": "修改笔记",
    "webfetch": "查阅网上资料",
    "websearch": "搜索网上资料",
    "task": "分派子任务",
    "agent": "分派子任务",
    "todowrite": "整理任务清单",
    "taskcreate": "整理任务清单",
    "taskupdate": "更新任务清单",
}


def activity_label(kind: str) -> str:
    """把一个工具类别收敛成安全的人话活动标签。"""
    return _ACTIVITY_LABELS.get((kind or "").strip().lower(), "处理其他事务")
