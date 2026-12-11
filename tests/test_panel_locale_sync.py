"""The English panel is generated, never hand-maintained."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).parents[1]
HEADER = (
    b"// Generated from panel.tsx by sync_panel_en.py; do not edit manually.\n"
    b"// Translation stays data-driven through t(); the host requires this .en.tsx sibling.\n"
    b"// Regenerate after every functional panel change.\n\n"
)


def test_english_panel_is_exact_generated_sibling() -> None:
    source = (ROOT / "ui/panel.tsx").read_bytes()
    english = (ROOT / "ui/panel.en.tsx").read_bytes()
    assert english == HEADER + source
