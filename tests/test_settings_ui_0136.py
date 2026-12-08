"""0.6.136 设置页简化：静态结构与隐私回归。"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).parents[1]


def test_settings_panel_uses_compact_structure_and_one_key_field() -> None:
    panel = (ROOT / "ui/panel.tsx").read_text(encoding="utf-8")
    english = (ROOT / "ui/panel.en.tsx").read_text(encoding="utf-8")
    assert "settings_set_model_connection" in panel
    assert "settings_set_notifications" in panel
    assert "PasswordInput" in panel
    assert "Accordion" in panel
    assert panel.count("<Accordion") == 2
    assert panel.count("open={false}") == 2
    assert "去上面填 key" not in panel
    assert "去下面填 key" not in panel
    assert "panel.settings.elsewhere" not in panel
    assert 'const [apiKeyDraft, setApiKeyDraft] = useState("")' in panel
    assert english.endswith(panel)


def test_new_settings_copy_exists_in_both_locales() -> None:
    keys = (
        "panel.settings.notifications",
        "panel.settings.ai",
        "panel.settings.model_configured",
        "panel.settings.model_unconfigured",
        "panel.settings.model_key",
        "panel.settings.advanced",
        "panel.settings.debug",
    )
    for locale in ("zh-CN.json", "en.json"):
        data = json.loads((ROOT / "i18n" / locale).read_text(encoding="utf-8"))
        for key in keys:
            assert data.get(key), f"{locale} missing {key}"
