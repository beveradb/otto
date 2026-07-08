"""Tests for the detect_stale_in_progress rule (workspace#860).

Reference incident workspace#744 root cause #4: an issue carries
``otto:state:in-progress`` but no slot in ``state.json`` is holding it
(typical cause: ``otto release --force`` clears active_workers but not
the GH label; or a worker dies without ``otto complete``). The
``dispatch_to_idle`` rule doesn't see in-progress issues (it queries
backlog only), so the work sits dangling until Alice notices.

This rule fires a HUMAN_INPUT_REQUIRED Pushbullet per stale issue with
the exact ``gh issue edit`` invocation to recover. Per-issue dedup:
once we've pushed about a stale issue we don't push again until the
label transitions away (Alice fixed it) or a slot picks it up.
"""
from otto.daemon.actions import StaleInProgressPushAction
from otto.daemon.rules import detect_stale_in_progress


def _state(active=None):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


def _issue(num: int, title: str = "issue title", labels=None):
    return {
        "number": num,
        "title": title,
        "labels": labels or [{"name": "otto:state:in-progress"}],
    }


# ---------------------------------------------------------------------------
# Negative cases — no stale issues
# ---------------------------------------------------------------------------


def test_empty_in_progress_list_emits_nothing():
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[],
    )
    assert actions == []
    assert pushed == set()


def test_in_progress_held_by_slot_is_not_stale():
    """The healthy case: issue is in-progress AND a slot is on it."""
    s = _state(active={
        "A": {"issue_num": 100, "claude_session_uuid": "uA"},
        "B": None,
        "C": None,
    })
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(100)],
    )
    assert actions == []
    assert pushed == set()


def test_multiple_in_progress_all_held_no_action():
    s = _state(active={
        "A": {"issue_num": 100, "claude_session_uuid": "uA"},
        "B": {"issue_num": 200, "claude_session_uuid": "uB"},
        "C": {"issue_num": 300, "claude_session_uuid": "uC"},
    })
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(100), _issue(200), _issue(300)],
    )
    assert actions == []
    assert pushed == set()


# ---------------------------------------------------------------------------
# Positive cases — emit per stale issue
# ---------------------------------------------------------------------------


def test_single_stale_issue_emits_one_push():
    """Issue is in-progress but no slot owns it → one push action."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[_issue(722, title="PLN PR-7 saturation")],
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, StaleInProgressPushAction)
    assert a.issue_num == 722
    assert a.issue_title == "PLN PR-7 saturation"
    assert pushed == {722}


def test_some_stale_some_held_emits_only_stale():
    """A is on #100, B is on #200, but #300 is in-progress with no slot
    → only #300 is stale."""
    s = _state(active={
        "A": {"issue_num": 100, "claude_session_uuid": "uA"},
        "B": {"issue_num": 200, "claude_session_uuid": "uB"},
        "C": None,
    })
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(100), _issue(200), _issue(300)],
    )
    assert len(actions) == 1
    assert actions[0].issue_num == 300
    assert pushed == {300}


def test_multiple_stale_emits_one_push_each_sorted():
    """Two stale issues → two push actions in sorted issue-num order."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[_issue(900), _issue(100), _issue(500)],
    )
    nums = [a.issue_num for a in actions]
    assert nums == [100, 500, 900]
    assert pushed == {100, 500, 900}


# ---------------------------------------------------------------------------
# Dedup
# ---------------------------------------------------------------------------


def test_already_pushed_issue_not_re_emitted():
    """Tick 1 pushed about #722. Tick 2 sees same #722 stale → no action,
    but #722 stays in the persisted set."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums={722},
    )
    assert actions == []
    assert pushed == {722}


def test_label_removed_drops_from_pushed_set():
    """Tick 1 pushed #722. Tick 2 #722 no longer carries the label
    (Alice flipped it back to backlog) → drops from pushed set so a
    future re-stale of the same issue can fire fresh."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[],  # #722 is gone from the in-progress list
        previously_pushed_issue_nums={722},
    )
    assert actions == []
    assert pushed == set()


def test_slot_picks_up_drops_from_pushed_set():
    """Tick 1 pushed #722. Tick 2 a slot is now on #722 → drops from
    pushed set; future re-stale fires fresh."""
    s = _state(active={
        "A": {"issue_num": 722, "claude_session_uuid": "uA"},
        "B": None,
        "C": None,
    })
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums={722},
    )
    assert actions == []
    assert pushed == set()


def test_re_stale_after_recovery_re_fires():
    """End-to-end dedup lifecycle: stale → push → recovery → re-stale → re-push."""
    s_idle = _state()
    s_held = _state(active={
        "A": {"issue_num": 722, "claude_session_uuid": "uA"},
        "B": None,
        "C": None,
    })

    # Tick 1: stale → push.
    actions1, pushed1 = detect_stale_in_progress.decide(
        state=s_idle,
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums=set(),
    )
    assert len(actions1) == 1 and pushed1 == {722}

    # Tick 2: still stale → no push (dedup).
    actions2, pushed2 = detect_stale_in_progress.decide(
        state=s_idle,
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums=pushed1,
    )
    assert actions2 == [] and pushed2 == {722}

    # Tick 3: a slot picks up #722 → drops from set.
    actions3, pushed3 = detect_stale_in_progress.decide(
        state=s_held,
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums=pushed2,
    )
    assert actions3 == [] and pushed3 == set()

    # Tick 4: slot released again — re-stale → push fires fresh.
    actions4, pushed4 = detect_stale_in_progress.decide(
        state=s_idle,
        in_progress_issues=[_issue(722)],
        previously_pushed_issue_nums=pushed3,
    )
    assert len(actions4) == 1 and pushed4 == {722}


def test_mixed_new_and_already_pushed():
    """Tick 1 pushed #100. Tick 2 #100 still stale + #200 newly stale →
    only #200 emits an action; both end up in pushed set."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[_issue(100), _issue(200)],
        previously_pushed_issue_nums={100},
    )
    assert len(actions) == 1
    assert actions[0].issue_num == 200
    assert pushed == {100, 200}


# ---------------------------------------------------------------------------
# Edge cases
# ---------------------------------------------------------------------------


def test_malformed_issue_number_skipped_safely():
    """Issues with missing/invalid number field don't crash the rule."""
    actions, pushed = detect_stale_in_progress.decide(
        state=_state(),
        in_progress_issues=[
            {"title": "no number"},
            {"number": "not-an-int", "title": "bad number"},
            _issue(500),
        ],
    )
    assert len(actions) == 1
    assert actions[0].issue_num == 500
    assert pushed == {500}


def test_missing_active_workers_field():
    """state.json missing active_workers shouldn't crash."""
    actions, pushed = detect_stale_in_progress.decide(
        state={"panes": {}},
        in_progress_issues=[_issue(500)],
    )
    assert len(actions) == 1
    assert pushed == {500}


# ---------------------------------------------------------------------------
# workspace#1423 — exclude issues another rule is resolving this tick
# ---------------------------------------------------------------------------


def test_excluded_issue_is_not_treated_as_stale():
    """An issue close_on_dev_merge is auto-closing this tick must be skipped:
    no push and not added to the persisted dedup set — otherwise the daemon
    would alert Alice about an issue it is simultaneously closing."""
    s = _state()  # no slots → issue 100 would normally be stale
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(100)],
        exclude_issue_nums={100},
    )
    assert actions == []
    assert pushed == set()


def test_exclusion_only_affects_named_issues():
    """A mixed pool: the excluded issue is skipped, the other still fires."""
    s = _state()
    actions, pushed = detect_stale_in_progress.decide(
        state=s,
        in_progress_issues=[_issue(100), _issue(101)],
        exclude_issue_nums={100},
    )
    assert [a.issue_num for a in actions] == [101]
    assert pushed == {101}
