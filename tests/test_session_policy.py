"""Session timing and waiting policy have one authority."""
from __future__ import annotations

from plugin.plugins.agent_deskmate import background, final_reply, session_policy, tracker, waiting_view


def test_session_policy_values_are_reexported_without_duplicates() -> None:
    assert background.DEFAULT_BACKGROUND_SILENCE_SECONDS == session_policy.DEFAULT_BACKGROUND_SILENCE_SECONDS
    assert tracker.RECENT_ACTION_TTL_SECONDS == session_policy.RECENT_ACTION_TTL_SECONDS
    assert waiting_view.IDLE_AFTER_SECONDS == session_policy.IDLE_AFTER_SECONDS
    assert waiting_view.RECENT_ACTION_TTL_SECONDS == session_policy.RECENT_ACTION_TTL_SECONDS
    assert final_reply.BLOCKING_WAITING_KINDS is session_policy.BLOCKING_WAITING_KINDS
    assert waiting_view.BLOCKING_WAITING_KINDS is session_policy.BLOCKING_WAITING_KINDS
