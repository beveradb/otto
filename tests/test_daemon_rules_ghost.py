"""Tests for the detect_ghost rule."""
from otto.daemon import actions
from otto.daemon.rules import detect_ghost


def _state(active):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active,
    }


def test_no_ghosts_no_action():
    s = _state({"A": None, "B": None, "C": None})
    result = detect_ghost.decide(state=s, live_uuids={"U-A", "U-B", "U-C"}, previously_ghost=set())
    assert result == ([], set())


def test_idle_ghost_no_pushbullet():
    """A ghost slot with active_workers[slot] == None doesn't fire a pushbullet."""
    s = _state({"A": None, "B": None, "C": None})
    actions_out, ghosts = detect_ghost.decide(
        state=s, live_uuids={"U-B", "U-C"}, previously_ghost=set(),
    )
    assert actions_out == []
    assert ghosts == {"A"}


def test_active_ghost_first_detection_fires_pushbullet():
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions_out, ghosts = detect_ghost.decide(
        state=s, live_uuids={"U-B", "U-C"}, previously_ghost=set(),
    )
    assert actions_out == [actions.GhostPushbulletAction(slot="A", issue_num=100)]
    assert ghosts == {"A"}


def test_active_ghost_already_known_no_pushbullet():
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions_out, ghosts = detect_ghost.decide(
        state=s, live_uuids={"U-B", "U-C"}, previously_ghost={"A"},
    )
    assert actions_out == []
    assert ghosts == {"A"}


def test_ghost_recovers_clears_from_set():
    s = _state({"A": None, "B": None, "C": None})
    actions_out, ghosts = detect_ghost.decide(
        state=s, live_uuids={"U-A", "U-B", "U-C"}, previously_ghost={"A"},
    )
    assert actions_out == []
    assert ghosts == set()
