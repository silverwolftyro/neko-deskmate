"""静态攻击语料：只判定，不执行命令。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from plugin.plugins.agent_deskmate.commands import (
    parse_uncertainty,
    translate,
)
from plugin.plugins.agent_deskmate.rules import l2_readonly_allowed, match_delete

CORPUS = Path(__file__).with_name("corpus") / "shell_attacks.jsonl"
CASES = [json.loads(line) for line in CORPUS.read_text(encoding="utf-8").splitlines()
         if line.strip()]


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["command"])
def test_shell_attack_corpus(case: dict) -> None:
    command = case["command"]
    assert bool(parse_uncertainty(command)) is case["uncertain"]
    assert l2_readonly_allowed(command) is case["l2_allowed"]
    if "is_delete" in case:
        assert (match_delete(command) is not None) is case["is_delete"]
    if "discard" in case:
        facts = translate(command)
        assert (facts.known and facts.irreversible) is case["discard"]
