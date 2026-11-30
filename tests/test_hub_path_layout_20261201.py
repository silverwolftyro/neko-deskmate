"""Agent hub 目录行与工具摘要的布局回归。"""

from __future__ import annotations

import re
from xml.etree import ElementTree

from plugin.plugins.agent_deskmate.waiting_view import WAITING_CSS, _cwd_html


LONG_PATH = (
    r"D:\demo\workspace\packages\application\frontend\src\features\agent-deskmate\host"
    r"\plugin\plugins\agent_deskmate"
)


def test_long_directory_uses_div_not_paragraph() -> None:
    markup = _cwd_html(LONG_PATH)
    assert markup.startswith('<div class="dir">')
    assert '<p class="dir">' not in markup
    assert markup.endswith("</details></div>")


def test_details_is_not_nested_inside_a_paragraph() -> None:
    root = ElementTree.fromstring(_cwd_html(LONG_PATH))
    assert root.tag == "div"
    assert root.find("details") is not None
    assert root.find(".//p") is None


def test_css_clamps_only_direct_summary_paragraphs() -> None:
    assert re.search(r"\.ask\s*>\s*p\b", WAITING_CSS)
    assert not re.search(r"\.ask\s+p\b", WAITING_CSS)


def test_full_directory_path_stays_inside_code() -> None:
    root = ElementTree.fromstring(_cwd_html(LONG_PATH))
    code = root.find("./details/code")
    assert code is not None
    assert code.text == LONG_PATH
