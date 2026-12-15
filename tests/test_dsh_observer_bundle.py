"""The vendored DSH observer must be a complete, self-contained bundle."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

PLUGIN = Path(__file__).resolve().parents[1]
BUNDLE = PLUGIN / "dsh_observer"


@pytest.mark.parametrize("name", [
    "package.json", "cordis.patch.yml", "index.mjs", "mapper.mjs",
])
def test_vendored_observer_contains_required_runtime_file(name: str) -> None:
    path = BUNDLE / name
    assert path.is_file(), name
    assert path.stat().st_size > 0, name


def test_vendored_observer_declares_bundle_patch_and_cordis_peer() -> None:
    package = json.loads((BUNDLE / "package.json").read_text(encoding="utf-8"))
    assert package["name"] == "@deskmate/dsh-observer"
    assert package["version"] == "0.1.6"
    assert package["dsh"]["bundle"]["patch"] == "./cordis.patch.yml"
    assert package["peerDependencies"]["@deepseek-ai/cordis"] == "~4.2.0"
    assert "cordis.patch.yml" in package["files"]


def test_vendored_bundle_patch_selects_the_packaged_module() -> None:
    patch = (BUNDLE / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "- id: deskmate-observer" in patch
    assert "name: '@deskmate/dsh-observer'" in patch


def test_vendored_observer_contains_no_credentials_or_local_paths() -> None:
    for path in BUNDLE.iterdir():
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8").lower()
        assert "agent_deskmate-relay-token" not in text
        assert "c:/users/" not in text
        assert ("d:" + "/workspace/") not in text
