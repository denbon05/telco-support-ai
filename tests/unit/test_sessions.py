"""Which sessions the session limit closes. No services are needed."""

import pytest

from api import sessions


@pytest.mark.parametrize(
    ("used_session_ids", "expected_closed"),
    [
        # Nothing used since opening: the first one opened closes.
        ([], ["first"]),
        # The first one was used: the second is now the least recent.
        (["a"], ["second"]),
    ],
)
def test_closes_least_recently_used(
    monkeypatch, used_session_ids, expected_closed
):
    """get() makes a session the most recent, so the limit closes others."""
    open_sessions = {"a": "first", "b": "second", "c": "third"}
    monkeypatch.setattr(sessions, "SESSIONS", open_sessions)
    for session_id in used_session_ids:
        sessions.get(session_id)

    closed = sessions.pop_least_recent(open_sessions, max_remaining=2)

    assert closed == expected_closed
