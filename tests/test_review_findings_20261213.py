"""Regression coverage for the 0.6.184..0.6.222 review findings."""

from __future__ import annotations

import asyncio
import json
import os
import queue
from collections import OrderedDict, deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from plugin.plugins.agent_deskmate import (
    completion_store,
    hub_actions,
    startup_checks,
    watch_state,
)


class _Logger:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.infos: list[str] = []

    def warning(self, message: str, *args: object) -> None:
        self.warnings.append(message.format(*args))

    def info(self, message: str, *args: object) -> None:
        self.infos.append(message.format(*args))

    def error(self, message: str, *args: object) -> None:
        self.warnings.append(message.format(*args))


class _Merger:
    def __len__(self) -> int:
        return 2


def _watch_deps() -> watch_state.WatchStateDeps:
    return watch_state.WatchStateDeps(
        progress_tracker=lambda: SimpleNamespace(),
        final_reply_manager=lambda _logger: SimpleNamespace(),
        notice_merger=lambda: _Merger(),
        gated_failure_log=lambda: SimpleNamespace(),
        queue_module=SimpleNamespace(
            Queue=queue.Queue, SimpleQueue=lambda: SimpleNamespace()),
        ordered_dict_factory=OrderedDict,
        deque_factory=deque,
        notice_merge_seconds=20.0,
        review_log_limit=10,
    )


def test_reset_watch_state_tolerates_missing_merge_window() -> None:
    host = SimpleNamespace(
        _merger=_Merger(),
        _recent_notices=[],
        logger=_Logger(),
    )
    watch_state.reset_watch_state(host, _watch_deps())
    assert any('20.0s' in line for line in host.logger.warnings)
    assert host._hub_card_open == {}


class _Health:
    def __init__(self, state: str) -> None:
        self.state = state
        self.log_method = 'info'
        self.log_message = ''
        self.log_args = ()

    def as_dict(self) -> dict[str, object]:
        return {'state': self.state}


def test_input_guard_repair_uses_hookhealth_ok_constant(tmp_path: Path) -> None:
    host = SimpleNamespace(
        plugin_dir=tmp_path / 'plugin',
        data_path=lambda *_args: tmp_path / 'data',
        logger=_Logger(),
    )
    health_states = iter(('outdated', 'healthy'))
    deps = startup_checks.InputGuardCheckDeps(
        settings_path=lambda: tmp_path / 'settings.json',
        installed_hook=lambda *_args, **_kwargs: {'script': str(tmp_path / 'guard.py')},
        pre_tool_event_name='pre-tool',
        pre_skill_event_name='pre-skill',
        input_guard_script_name='guard.py',
        input_guard_policy_name='policy.json',
        security_alert_script_name='alert.py',
        relay_matches=lambda *_args: True,
        path_type=Path,
        classify_input_guard_hook=lambda *_args, **_kwargs: _Health(next(health_states)),
        input_guard_version_supported=lambda _version: True,
        claude_code_version=lambda: '2.1.332',
        outdated='outdated',
        script_missing='script_missing',
        ok_state='healthy',
        sync_input_guard=lambda *_args: (True, ''),
    )
    startup_checks.check_input_guard_hook(host, 1234, deps)
    assert any('已自动修复' in line for line in host.logger.warnings)


class _TrackingDict(dict):
    def __init__(self) -> None:
        super().__init__()
        self.max_len = 0

    def __setitem__(self, key, value) -> None:
        super().__setitem__(key, value)
        self.max_len = max(self.max_len, len(self))


def test_toggle_card_never_transiently_exceeds_cap() -> None:
    host = SimpleNamespace(
        _hub_card_open=_TrackingDict(),
        logger=_Logger(),
        _sync_waiting_view=lambda *_args, **_kwargs: asyncio.sleep(0),
    )
    deps = hub_actions.HubActionDeps(
        err=lambda error: ('err', str(error)),
        ok=lambda payload: ('ok', payload),
        sdk_error=lambda message: RuntimeError(message),
        session_cards=lambda **_kwargs: [],
        hub_card_retention=lambda _config: 1.0,
        background_silence_seconds=lambda _config: 1.0,
        hub_dismissal=lambda **kwargs: SimpleNamespace(**kwargs),
        hub_snooze_seconds=15.0,
        time=SimpleNamespace(time=lambda: 1.0),
        lanlan_of=lambda _ctx: None,
    )
    for index in range(257):
        asyncio.run(hub_actions.toggle_card(
            host, 'claude-code', f's{index}', False, {}, deps,
        ))
    assert len(host._hub_card_open) == 256
    assert ('claude-code', 's0') not in host._hub_card_open
    assert ('claude-code', 's256') in host._hub_card_open
    assert host._hub_card_open.max_len <= 256


@pytest.mark.parametrize('offset,expected', [(-599, True), (-601, False), (59, True), (61, False)])
def test_completion_restore_windows_are_explicit(tmp_path: Path, offset: int, expected: bool) -> None:
    now = 1_000.0
    due_at = now + offset
    projects = tmp_path / 'projects'
    projects.mkdir()
    transcript = projects / 'sess.jsonl'
    transcript.write_text('', encoding='utf-8')
    os.utime(transcript, (due_at, due_at))
    store = tmp_path / 'pending.json'
    store.write_text(json.dumps({
        'version': 1,
        'items': [{'agent': 'claude-code', 'session': 'sess', 'due_at': due_at}],
    }), encoding='utf-8')
    restored = []

    class _Tracker:
        def restore_completion(self, record):
            restored.append(record)
            return True

    host = SimpleNamespace(
        _tracker=_Tracker(),
        data_path=lambda _name: store,
        logger=_Logger(),
    )
    deps = completion_store.CompletionStoreDeps(
        pending_completions_filename='pending.json',
        atomic_write_json=lambda _path, _payload: None,
        json=json,
        expand=lambda value: Path(value) if value else None,
        watch_section=lambda config: config,
        iter_transcript_files=lambda _path: [transcript],
        time=SimpleNamespace(time=lambda: now),
    )
    completion_store.restore_pending_completions(
        host, {'claude_projects_dir': str(projects)}, deps,
    )
    assert bool(restored) is expected
