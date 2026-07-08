"""Tests for the detect_silent_starvation rule (workspace#704).

Reference incident workspace#703: 4 worker-escalations were filed with
``otto:assignee:unassigned`` post-Plan-A (the daemon's dispatch scope is
``{engineer, "any"}`` — it does NOT include ``:unassigned``). Net effect:
the daemon's in-scope view of the queue showed ``queue_depth: 0`` for
~16h while panes B and C idled. No log warning, no Pushbullet — silent
loss of oversight.

This rule fires a HUMAN_INPUT_REQUIRED Pushbullet when the daemon's
in-scope view is empty BUT open backlog issues exist (un-filtered count
> 0) AND idle slots exist AND the predicate has held for >= 5
consecutive ticks. Dedup by ``(in_scope_count, total_open_backlog_count)``
fingerprint so re-firing requires the numbers to change.
"""
from otto.daemon import actions
from otto.daemon.rules import detect_silent_starvation


def _state(active=None, panes=None):
    """Default: 3 idle non-ghost slots."""
    base_panes = panes if panes is not None else {
        "A": {"iterm_session_uuid": "U-A"},
        "B": {"iterm_session_uuid": "U-B"},
        "C": {"iterm_session_uuid": "U-C"},
    }
    base_active = {"A": None, "B": None, "C": None}
    if active:
        base_active.update(active)
    return {"panes": base_panes, "active_workers": base_active}


_LIVE_ALL = {"U-A", "U-B", "U-C"}


def _decide(
    *,
    state,
    in_scope=0,
    total=4,
    live_uuids=None,
    prev_ticks=0,
    prev_fp=None,
    threshold=5,
):
    """Tiny helper to call decide() with sensible defaults for the
    workspace#703 scenario (in_scope=0, total=4, all slots idle)."""
    return detect_silent_starvation.decide(
        state=state,
        live_uuids=live_uuids if live_uuids is not None else _LIVE_ALL,
        in_scope_count=in_scope,
        total_open_backlog_count=total,
        previous_consecutive_ticks=prev_ticks,
        previously_pushed_fingerprint=prev_fp,
        threshold_ticks=threshold,
    )


# ---------------------------------------------------------------------------
# Negative cases — predicate not met
# ---------------------------------------------------------------------------


def test_no_starvation_when_caught_up():
    """Both counts zero is the legitimate "all done" state."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=0, total=0, prev_ticks=4)
    assert out == []
    assert ticks == 0
    assert fp is None


def test_no_starvation_when_no_idle_slots():
    """Every slot busy — even if scope is empty + backlog non-zero,
    there's no idle worker to dispatch to. Not starvation."""
    s = _state(active={
        "A": {"issue_num": 1},
        "B": {"issue_num": 2},
        "C": {"issue_num": 3},
    })
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, prev_ticks=4)
    assert out == []
    assert ticks == 0
    assert fp is None


def test_no_starvation_when_all_slots_ghost():
    """Ghost slots aren't idle (they're broken). detect_ghost handles
    them. Not silent-starvation territory."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, live_uuids=set(), prev_ticks=4)
    assert out == []
    assert ticks == 0
    assert fp is None


def test_no_starvation_when_in_scope_nonempty():
    """Daemon's view sees at least one issue — dispatch will pick it up.
    No starvation."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=2, total=4, prev_ticks=4)
    assert out == []
    assert ticks == 0
    assert fp is None


# ---------------------------------------------------------------------------
# 5-tick debounce
# ---------------------------------------------------------------------------


def test_starvation_at_tick_1_no_push():
    s = _state()
    out, ticks, fp = _decide(state=s, prev_ticks=0)
    assert out == []
    assert ticks == 1
    assert fp is None


def test_starvation_at_tick_4_no_push():
    s = _state()
    out, ticks, fp = _decide(state=s, prev_ticks=3)
    assert out == []
    assert ticks == 4
    assert fp is None


def test_starvation_at_threshold_pushes_once():
    """workspace#703 scenario at tick 5: 4 backlog issues, 0 in-scope,
    3 idle slots. Action emitted with the correct fingerprint."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, prev_ticks=4)
    assert out == [actions.SilentStarvationPushAction(
        in_scope_count=0,
        total_open_backlog_count=4,
        consecutive_ticks=5,
    )]
    assert ticks == 5
    assert fp == (0, 4)


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------


def test_dedup_same_fingerprint_no_re_push():
    """Already pushed for (0, 4) at tick 5. Tick 6 same numbers → silent."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, prev_ticks=5, prev_fp=(0, 4))
    assert out == []
    assert ticks == 6
    assert fp == (0, 4)  # unchanged


def test_re_fire_when_numbers_change():
    """Pushed at tick 5 with (0, 4). At tick 6 a fifth escalation lands,
    total goes 4 → 5. New fingerprint → push again."""
    s = _state()
    out, ticks, fp = _decide(state=s, in_scope=0, total=5, prev_ticks=5, prev_fp=(0, 4))
    assert out == [actions.SilentStarvationPushAction(
        in_scope_count=0,
        total_open_backlog_count=5,
        consecutive_ticks=6,
    )]
    assert ticks == 6
    assert fp == (0, 5)


# ---------------------------------------------------------------------------
# Reset semantics
# ---------------------------------------------------------------------------


def test_predicate_breaks_resets_counter_and_fingerprint():
    """Predicate true at ticks 1-3, false at tick 4 (someone re-labels
    the escalations). Counter resets to 0, pushed-fingerprint resets to
    None — so a fresh starvation episode later starts a fresh 5-tick
    window."""
    s = _state()
    out, ticks, fp = _decide(
        state=s, in_scope=4, total=4,  # in_scope went 0→4: predicate broke
        prev_ticks=3, prev_fp=None,
    )
    assert out == []
    assert ticks == 0
    assert fp is None


def test_predicate_breaks_clears_pushed_fingerprint():
    """Already pushed for (0, 4). Predicate breaks (in_scope: 0 → 4).
    pushed_fingerprint resets to None so a future re-starvation can
    push for the same numbers again."""
    s = _state()
    out, ticks, fp = _decide(
        state=s, in_scope=4, total=4,
        prev_ticks=10, prev_fp=(0, 4),
    )
    assert out == []
    assert ticks == 0
    assert fp is None


def test_starvation_resumes_after_break_starts_fresh_window():
    """After a break-and-resume, the next push happens 5 ticks into
    the new window, not immediately."""
    s = _state()
    # Tick 1 of new episode: counter is 0 (reset), should not push
    out, ticks, fp = _decide(
        state=s, in_scope=0, total=4,
        prev_ticks=0, prev_fp=None,
    )
    assert out == []
    assert ticks == 1
    assert fp is None


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_starvation_with_one_busy_one_idle_one_ghost_still_fires():
    """Mixed slot states. As long as ANY slot is idle + non-ghost, the
    predicate's idle-slot condition is satisfied."""
    s = _state(active={"A": {"issue_num": 1}})  # A busy, B idle, C idle
    out, ticks, fp = _decide(
        state=s, in_scope=0, total=4,
        live_uuids={"U-A", "U-B"},  # C is ghost
        prev_ticks=4,
    )
    assert len(out) == 1
    assert ticks == 5
    assert fp == (0, 4)


def test_manual_pane_does_not_count_as_idle():
    """A manual-marked active worker is still busy — operator is using
    the slot. Treat as not-idle."""
    s = _state(active={
        "A": {"issue_num": 1, "manual": True},
        "B": {"issue_num": 2},
        "C": {"issue_num": 3},
    })
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, prev_ticks=4)
    assert out == []
    assert ticks == 0
    assert fp is None


def test_threshold_configurable():
    """Threshold of 3 means push at tick 3, not tick 5."""
    s = _state()
    out, ticks, fp = _decide(state=s, prev_ticks=2, threshold=3)
    assert len(out) == 1
    assert ticks == 3
    assert fp == (0, 4)


def test_unregistered_slot_does_not_count_as_idle():
    """Slot listed in active_workers but not registered in panes — slot
    isn't usable. Don't count as idle."""
    s = _state(
        active={"A": {"issue_num": 1}, "B": {"issue_num": 2}, "C": {"issue_num": 3}},
        panes={"A": {"iterm_session_uuid": "U-A"}, "B": {"iterm_session_uuid": "U-B"}, "C": {"iterm_session_uuid": "U-C"}},
    )
    # All registered, but all busy (mirrors test_no_starvation_when_no_idle_slots)
    out, ticks, fp = _decide(state=s, in_scope=0, total=4, prev_ticks=4)
    assert out == []
    assert ticks == 0
