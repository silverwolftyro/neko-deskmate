"""测试卫生：**自动发现默认关掉**。

## 为什么要有这个文件

2026-11-30 之前，`_ensure_watchers` 对 Codex / opencode 的口径是
「没有配置就没有适配器」——用户得自己知道 `~/.codex/sessions` 在哪并手写一行。
用户反馈：「他们不可能为此翻我自己都不知道的地方的」。于是改成
**没配就自己去发现**（走 `adapters/discovery.py` 的登记表，
`__init__.observed_data_path`）。

但**测试不许碰开发者的真家目录**：

- 断言会随机器上装了什么而变，那不是测试，是抽奖；
- 这正是第一版兜底路径搞出的那个坑——当时 39 条测试红，
  原因是它们意外读到了开发者真的 `~/.codex/sessions`。
  当年用"代码不兜底"来间接实现隔离，是把产品设计绑在测试便利上，
  方向错了。现在反过来：**产品该自动发现，测试显式关掉。**

## 怎么用

本 fixture 是 autouse，默认把发现层打成"什么都找不到"。
要验发现本身的用例自己 patch 回去（见 `test_discovery.py`）。

只打 `__init__.py 里那个名字`，不动 `discovery.observed_data_path` 本身——
那个函数有自己的单测，直接测更清楚。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_auto_discovery(monkeypatch: pytest.MonkeyPatch) -> None:
    """让「没配就去发现」在测试里找不到东西。

    想要发现的用例自己再 patch 一次 `observed_data_path`
    （monkeypatch 是后写的赢，所以那样能盖掉这里）。
    """
    import plugin.plugins.agent_deskmate as module

    monkeypatch.setattr(module, "observed_data_path",
                        lambda *_args, **_kwargs: None)
