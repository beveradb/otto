"""Tests for the release_closed_slot rule (workspace#1119).

The rule fires when ``active_workers[slot]["issue_num"]`` corresponds
to an issue that the caller has already confirmed is CLOSED (the
caller fetches state via ``gh.issue_view`` and passes a
``closed_issue_info: dict[int, str]`` mapping issue_num → closedAt ISO).

Per AC#1 the rule must handle:
  (a) slot points at closed issue → action emitted,
  (b) slot points at open issue → no action,
  (c) slot is None → no action,
  (d) GH API failure for issue lookup → no action (fail-safe; let next
      tick retry). At the rule layer this collapses into (b): the caller
      omits failed-lookup issues from ``closed_issue_info``, so the rule
      sees the same "issue_num not in map" case for both.
"""
from otto.daemon.actions import ReleaseClosedSlotAction
from otto.daemon.rules import release_closed_slot


def _state(active=None):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


def _worker(issue_num: int):
    return {
        "issue_num": issue_num,
        "claude_session_uuid": f"uuid-{issue_num}",
        "started_at": "2026-05-13T22:16:52Z",
    }


# AC#1(a) — slot points at closed issue → action emitted.
def test_single_closed_slot_emits_one_action():
    s = _state(active={"A": _worker(1060), "B": None, "C": None})
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},
        now=1778811412.0,  # 2026-05-15T02:16:52Z — 28h after close
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, ReleaseClosedSlotAction)
    assert a.slot == "A"
    assert a.closed_issue_num == 1060
    assert a.closed_at == "2026-05-13T22:16:52Z"
    # 2026-05-15T02:16:52Z - 2026-05-13T22:16:52Z = 28h = 100_800s
    assert a.elapsed_since_close_s == 100_800


# AC#1(b) — slot points at open issue → no action.
def test_open_issue_emits_nothing():
    s = _state(active={"A": _worker(1119), "B": None, "C": None})
    actions = release_closed_slot.decide(
        state=s, closed_issue_info={},  # 1119 is open; not in map
        now=1778811412.0,
    )
    assert actions == []


# AC#1(c) — slot is None → no action.
def test_all_idle_slots_emit_nothing():
    actions = release_closed_slot.decide(
        state=_state(),
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},  # nobody on it
        now=1778811412.0,
    )
    assert actions == []


# AC#1(d) — GH API failure for issue lookup → no action.
# At the rule layer (b) and (d) share a code path: the caller doesn't add
# failed-lookup issues to closed_issue_info, so "issue_num absent" handles
# both. This test pins down that behaviour: an issue the caller couldn't
# look up (omitted from the map) is NOT released.
def test_gh_lookup_failure_emits_nothing():
    s = _state(active={"A": _worker(9999), "B": None, "C": None})
    actions = release_closed_slot.decide(
        state=s, closed_issue_info={},  # caller's gh.issue_view raised
        now=1778811412.0,
    )
    assert actions == []


# Multiple slots all closed → multiple actions (sorted by slot for stable apply order).
def test_multiple_closed_slots_emits_one_per_slot_sorted():
    s = _state(active={
        "A": _worker(1060),
        "B": _worker(1040),
        "C": _worker(900),
    })
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={
            1060: "2026-05-13T22:16:52Z",
            1040: "2026-05-13T10:00:00Z",
            900: "2026-05-10T00:00:00Z",
        },
        now=1778811412.0,
    )
    slots = [a.slot for a in actions]
    assert slots == ["A", "B", "C"]
    issues = [a.closed_issue_num for a in actions]
    assert issues == [1060, 1040, 900]


# Mixed — some closed, some open — only closed emit actions.
def test_mixed_open_and_closed_emits_only_closed():
    s = _state(active={
        "A": _worker(1119),  # open
        "B": _worker(1060),  # closed
        "C": _worker(1105),  # open
    })
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},
        now=1778811412.0,
    )
    assert len(actions) == 1
    assert actions[0].slot == "B"
    assert actions[0].closed_issue_num == 1060


# Defensive: malformed active worker (missing issue_num) is skipped.
def test_active_worker_missing_issue_num_skipped():
    s = _state(active={
        "A": {"claude_session_uuid": "u"},  # no issue_num key
        "B": None, "C": None,
    })
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},
        now=1778811412.0,
    )
    assert actions == []


# Defensive: missing active_workers field doesn't crash.
def test_missing_active_workers_field():
    actions = release_closed_slot.decide(
        state={"panes": {}},
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},
        now=1778811412.0,
    )
    assert actions == []


# Defensive: malformed closed_at (un-parseable) sets elapsed=0 (fail-soft).
# We don't want to crash the entire tick on a weird closedAt; the action
# still emits so the slot gets freed.
def test_malformed_closed_at_falls_through_with_zero_elapsed():
    s = _state(active={"A": _worker(1060), "B": None, "C": None})
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={1060: "not-a-timestamp"},
        now=1778811412.0,
    )
    assert len(actions) == 1
    assert actions[0].closed_at == "not-a-timestamp"
    assert actions[0].elapsed_since_close_s == 0


# now=None → rule uses time.time() and returns sensible non-negative elapsed.
def test_now_defaults_to_time_dot_time():
    s = _state(active={"A": _worker(1060), "B": None, "C": None})
    actions = release_closed_slot.decide(
        state=s,
        closed_issue_info={1060: "2026-05-13T22:16:52Z"},
    )
    assert len(actions) == 1
    assert actions[0].elapsed_since_close_s >= 0
