"""同桌猫冒烟测试。

init 生成的版本只断言 plugin.toml 里存在两行字符串，挡不住 entry 拼写错误、
装饰器没生效、i18n 缺键。这里补上真正会炸的那几类。
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parents[1]

_TR_KEY_RE = re.compile(r'\btr\(\s*"([^"]+)"')


def _manifest() -> dict:
    with (PLUGIN_DIR / "plugin.toml").open("rb") as stream:
        return tomllib.load(stream)


def _locales() -> dict[str, dict]:
    locales_dir = PLUGIN_DIR / "i18n"
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(locales_dir.glob("*.json"))
    }


def test_plugin_manifest_exists() -> None:
    manifest = PLUGIN_DIR / "plugin.toml"
    assert manifest.is_file()
    text = manifest.read_text(encoding="utf-8")
    assert 'id = "agent_deskmate"' in text
    assert 'entry = "plugin.plugins.agent_deskmate:AgentDeskmatePlugin"' in text


def test_entry_class_importable() -> None:
    """entry 必须真的能 import 到那个类（提前暴露拼写错误）。"""
    from plugin.sdk.plugin import NekoPluginBase

    entry = _manifest()["plugin"]["entry"]
    module_path, _, class_name = entry.partition(":")
    module = __import__(module_path, fromlist=["*"])
    cls = getattr(module, class_name)
    assert issubclass(cls, NekoPluginBase)


def test_events_registered() -> None:
    """装饰器必须真的把 startup/shutdown/status 注册进宿主事件表。

    只断言"方法存在"挡不住装饰器没生效——宿主是按 __neko_event_meta__
    发现入口的，没有这个属性，入口在插件管理器里根本不出现。
    """
    module = __import__("plugin.plugins.agent_deskmate", fromlist=["*"])
    cls = module.AgentDeskmatePlugin

    registered = {}
    for name in dir(cls):
        obj = getattr(cls, name, None)
        meta = getattr(obj, "__neko_event_meta__", None) if obj is not None else None
        if meta is not None:
            registered[meta.id] = meta

    # ``approval_show``（「返回审批」）在 2026-11-22 第二轮被删掉：
    # 解释卡改成追加新消息而不是替换审批卡之后，"切换回审批态"这个动作
    # 整个消失了，入口也就没有存在理由。
    #
    # ``panel_context``（2026-11-25）不是入口而是 ``@ui.context``，
    # 所以不进这张集合；它供的是设置面板的 state。
    # ``settings_set_roots`` 是面板的第一个写入口（面板没有写配置的能力）。
    # ``settings_set_speak`` 是第二个——切播报方式，同样只能走入口。
    # ``settings_set_broadcast_review`` 是第三个——B11 的审查开关，
    # 复用 ``[agent_deskmate.auto_review]`` 那一节，所以它写的是 enabled。
    # ``view_probe`` / ``view_probe_decide`` / ``view_probe_close`` 是
    # AgentHUD 视图探针（2026-11-27，``ctx.create_view`` 首次接入）。
    # 它们是**探针不是产品功能**：一张不对应任何真实请求的假卡，
    # 验完留着当回归基线。三个都要在这儿列出来——漏一个就说明
    # ``actions`` 的 ``entry`` 和真正的入口对不上，按钮会点了没反应。
    assert set(registered) == {
        "startup", "shutdown", "config_change", "status", "dump_events", "scan_now",
        "watch", "approval", "approval_decide", "approval_explain",
        "approval_authorize", "hook_install", "hook_uninstall", "hook_manage_status", "hook_manage_save",
        # Codex 的审批 hook（2026-11-30）。**与 CC 那对分开**：写的文件不同
        # （`~/.codex/hooks.json` vs `~/.claude/settings.json`）、判据不同、
        # 而且 Codex 多一道授信——合成一个入口就是两套判据共用一个名字。
        # `codex_hook_status` 是只读体检，面板是消费者。
        "codex_hook_install", "codex_hook_status", "codex_hook_uninstall",
        "dsh_observer_install", "dsh_observer_uninstall", "dsh_observer_status",
        "model_test",
        "onboarding_test_card",
        "pending_list", "audit_list",
        "settings_set_roots", "settings_set_speak", "speak_test",
        "settings_set_broadcast_review", "settings_set_explain_context",
        # 跑完/出事/在等的语音开关（2026-11-28）。它以前只在 toml 里，
        # 用户够不着——而它管的正是最侵入的那种输出。
        "settings_set_voice",
        "settings_set_notifications", "settings_set_model_connection",
        "settings_set_hub_cards",
        "hub_toggle_card", "hub_toggle_subagents", "hub_dismiss_card", "hub_confirm_background_end",
        "hub_restore_card", "hub_restore_cards",
            "input_guard_decide", "input_guard_revoke", "input_guard_ack",
        "security_alert_ack",
        "view_probe", "view_probe_decide", "view_probe_close",
    }, sorted(registered)
    assert registered["startup"].event_type == "lifecycle"
    assert registered["shutdown"].event_type == "lifecycle"
    assert registered["config_change"].event_type == "lifecycle"
    assert registered["status"].event_type == "plugin_entry"
    assert registered["dump_events"].event_type == "plugin_entry"
    assert registered["scan_now"].event_type == "plugin_entry"
    # M0-lite-5：审批卡片按钮的落点，必须是 plugin_entry（@ui.action 叠加在它上面）
    assert registered["approval_decide"].event_type == "plugin_entry"
    assert registered["approval_explain"].event_type == "plugin_entry"
    # 授权入口：L1/L2 唯一的开启路径，同样靠 @ui.action 承接卡片按钮
    assert registered["approval_authorize"].event_type == "plugin_entry"
    # hook 装配：5a 实测发现没人装 hook 是"卡片永远不来"的头号原因
    assert registered["hook_install"].event_type == "plugin_entry"
    assert registered["codex_hook_uninstall"].event_type == "plugin_entry"
    assert registered["hook_uninstall"].event_type == "plugin_entry"
    # 5b：模型建议 + 测试连接
    assert registered["model_test"].event_type == "plugin_entry"
    assert registered["onboarding_test_card"].event_type == "plugin_entry"
    # 5a：审批待办与审计两个查询入口
    assert registered["pending_list"].event_type == "plugin_entry"
    assert registered["audit_list"].event_type == "plugin_entry"
    # 常驻观测轮询必须是 timer，不能是 entry——entry 只在被调用时跑
    assert registered["watch"].event_type == "timer"
    # 审批卡片也走 timer：create_card 是 async SDK 调用，hook handler 在纯线程里
    # 没有事件循环可 await，只能由 timer 代劳。
    assert registered["approval"].event_type == "timer"



def test_manifest_declares_all_plugin_entries_for_host_fallback() -> None:
    """运行时 profiles 改变源码指纹后，宿主回退到 manifest 也必须保留全部入口。"""
    module = __import__("plugin.plugins.agent_deskmate", fromlist=["*"])
    cls = module.AgentDeskmatePlugin
    runtime = {
        meta.id
        for name in dir(cls)
        if (meta := getattr(getattr(cls, name, None), "__neko_event_meta__", None))
        and meta.event_type == "plugin_entry"
    }
    declared = {entry["id"] for entry in _manifest().get("entries", [])}
    assert runtime <= declared, sorted(runtime - declared)
    assert {
        "hub_toggle_card", "hub_toggle_subagents", "hub_dismiss_card", "hub_restore_card",
        "hub_restore_cards", "hub_confirm_background_end",
    } <= declared

def test_settings_actions_are_exposed_to_hosted_ui() -> None:
    """设置页按钮必须同时是 UI action；只有 plugin_entry 会变成「点了没反应」。"""
    module = __import__("plugin.plugins.agent_deskmate", fromlist=["*"])
    cls = module.AgentDeskmatePlugin
    for entry in ("model_test", "settings_set_model_connection",
                  "settings_set_notifications", "settings_set_hub_cards",
                  "hub_toggle_card", "hub_toggle_subagents", "hub_dismiss_card", "hub_confirm_background_end",
                  "hub_restore_card", "hub_restore_cards",
            "input_guard_decide", "input_guard_revoke", "input_guard_ack",
        "security_alert_ack",
                  "hook_install", "hook_uninstall"):
        meta = getattr(getattr(cls, entry), "__neko_ui_action__", None)
        assert meta and meta.get("id") == entry, f"{entry} 未注册为 UI action"


def test_observation_lives_in_the_timer_not_in_an_entry() -> None:
    """观测必须在 timer 里，不能挪进 status / dump_events / scan_now。

    entry 只在被调用时跑：把观测搬进入口，等于"没人点就完全不观测"。
    scan_now 是刻意的例外——它是**只读诊断**，见它自己的文档字符串。
    """
    import inspect

    module = __import__("plugin.plugins.agent_deskmate", fromlist=["*"])
    cls = module.AgentDeskmatePlugin

    timers = [
        meta.id for meta in (
            getattr(getattr(cls, name), "__neko_event_meta__", None)
            for name in dir(cls)
        )
        if meta is not None and meta.event_type == "timer"
    ]
    # 两个 timer：watch 做观测，approval 把挂起的审批请求变成卡片。
    # 审批必须是 timer 而不是塞进 watch：create_card 是 async SDK 调用，
    # 而 hook 的 handler 跑在纯线程里，没有事件循环可 await。
    assert sorted(timers) == ["approval", "watch"]

    for entry_name in ("status", "dump_events", "scan_now"):
        source = inspect.getsource(getattr(cls, entry_name))
        assert "_poll_once" not in source, f"{entry_name} 里出现了常驻轮询调用"


def test_source_constant_is_plugin_id() -> None:
    """红线 1：播报 source 必须显式，且必须等于 plugin_id。"""
    module = __import__("plugin.plugins.agent_deskmate", fromlist=["*"])
    assert module.SOURCE == "agent_deskmate"


def test_i18n_covers_required_locales() -> None:
    """第三方插件必须带 zh-CN 与 en 两套语言（官方契约）。"""
    locales = _locales()
    assert {"zh-CN", "en"} <= set(locales), sorted(locales)


def test_i18n_keys_match_across_locales() -> None:
    """两套语言必须是同一组键；缺键会让某个语言的用户看到未翻译文本。"""
    locales = _locales()
    zh_keys = set(locales["zh-CN"])
    en_keys = set(locales["en"])
    assert zh_keys == en_keys, f"only zh-CN: {sorted(zh_keys - en_keys)}; only en: {sorted(en_keys - zh_keys)}"


def test_every_tr_key_has_translations() -> None:
    """代码里每个 tr("key") 都必须在两套语言里有翻译。"""
    locales = _locales()
    used: set[str] = set()
    for path in sorted(PLUGIN_DIR.glob("*.py")):
        used |= set(_TR_KEY_RE.findall(path.read_text(encoding="utf-8")))

    assert used, "没有找到任何 tr() 调用——用户可见文本可能硬编码了"
    for key in sorted(used):
        for locale in ("zh-CN", "en"):
            assert key in locales[locale], f"{locale} 缺少键 {key!r}"
