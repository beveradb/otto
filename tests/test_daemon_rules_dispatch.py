"""Tests for the dispatch_to_idle rule."""
from otto.daemon import actions
from otto.daemon.rules import dispatch_to_idle


def _state(active=None):
    panes = {
        "A": {"iterm_session_uuid": "U-A"},
        "B": {"iterm_session_uuid": "U-B"},
        "C": {"iterm_session_uuid": "U-C"},
    }
    base_active = {"A": None, "B": None, "C": None}
    if active:
        base_active.update(active)
    return {"panes": panes, "active_workers": base_active, "daemon_enabled": True}


def _issue(num, priority="p2", created_at="2026-01-01T00:00:00Z"):
    return {
        "number": num,
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": f"otto:priority:{priority}"},
            {"name": "otto:assignee:alice"},
        ],
        "createdAt": created_at,
    }


def test_no_idle_panes_no_action():
    s = _state(active={"A": {"issue_num": 1}, "B": {"issue_num": 2}, "C": {"issue_num": 3}})
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == []


def test_empty_backlog_no_action():
    s = _state()
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == []


def test_idle_pane_plus_backlog_emits_dispatch():
    s = _state(active={"A": {"issue_num": 1}, "C": {"issue_num": 3}})
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="B", issue_num=100)]


def test_p0_wins_over_p2():
    s = _state()
    backlog = [_issue(100, priority="p2"), _issue(200, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)]


def test_fifo_tiebreak_within_priority():
    s = _state()
    backlog = [
        _issue(100, priority="p2", created_at="2026-01-02T00:00:00Z"),
        _issue(200, priority="p2", created_at="2026-01-01T00:00:00Z"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)]


def test_one_dispatch_per_tick_even_with_multi_idle():
    s = _state()
    backlog = [_issue(100), _issue(101), _issue(102)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert len(result) == 1


def test_manual_pane_skipped():
    s = _state(active={"B": {"issue_num": 999, "manual": True}})
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_ghost_pane_skipped():
    s = _state()
    backlog = [_issue(100)]
    # A is ghost (not in live_uuids)
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="B", issue_num=100)]


def test_dispatch_disabled_no_action():
    s = _state()
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"}, dispatch_enabled=False,
    )
    assert result == []


def test_unregistered_slot_skipped():
    """If a slot has no entry in panes, it can't be dispatched to."""
    s = {
        "panes": {"B": {"iterm_session_uuid": "U-B"}, "C": {"iterm_session_uuid": "U-C"}},
        "active_workers": {"A": None, "B": None, "C": None},
    }
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids={"U-B", "U-C"}, dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="B", issue_num=100)]


# ---------------------------------------------------------------------------
# Issue #149 — composite sort: backlog ∪ needs-triage with backlog-beats-triage
# at equal priority.
# ---------------------------------------------------------------------------


def _triage_issue(num, priority="p2", created_at="2026-01-01T00:00:00Z"):
    return {
        "number": num,
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": f"otto:priority:{priority}"},
            {"name": "otto:assignee:alice"},
        ],
        "createdAt": created_at,
    }


def test_backlog_beats_triage_at_equal_priority():
    """Plan §3 — at equal priority, a backlog item dispatches before a triage item.

    With the half-rank shift: backlog p1 → rank 1.0; triage p1 → rank 1.5.
    """
    s = _state()
    backlog = [_issue(100, priority="p1", created_at="2026-01-02T00:00:00Z")]
    triage_q = [_triage_issue(200, priority="p1", created_at="2026-01-01T00:00:00Z")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)], (
        "backlog p1 must beat triage p1 even when triage was filed earlier"
    )


def test_triage_p0_beats_backlog_p2():
    """Plan §3 — higher priority still wins, even with the half-rank shift.

    triage p0 → rank 0.5; backlog p2 → rank 2.0. 0.5 < 2.0.
    """
    s = _state()
    backlog = [_issue(100, priority="p2")]
    triage_q = [_triage_issue(200, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)], (
        "triage p0 must beat backlog p2 — priority dominates the shift"
    )


def test_triage_only_queue_dispatches_when_no_backlog():
    """Plan §3 — with no backlog, the highest-priority triage item runs."""
    s = _state()
    triage_q = [
        _triage_issue(200, priority="p2", created_at="2026-01-02T00:00:00Z"),
        _triage_issue(201, priority="p1", created_at="2026-01-03T00:00:00Z"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=201)], (
        "triage p1 (#201) must beat triage p2 (#200) by priority"
    )


def test_empty_both_queues_no_action():
    """Both queues empty → no dispatch."""
    s = _state()
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=[],
    )
    assert result == []


def test_needs_triage_q_default_none_preserves_legacy_behaviour():
    """Callers that don't pass needs_triage_q (legacy callsites) get the
    same behaviour as before: backlog-only dispatch.
    """
    s = _state()
    backlog = [_issue(100, priority="p1")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_triage_only_dispatches_when_backlog_empty_and_idle_pane_available():
    """Plan §Tests — triage-only queue with no backlog → triage dispatched."""
    s = _state()
    triage_q = [_triage_issue(200, priority="p2")]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)]


def test_no_idle_panes_with_triage_queue_no_action():
    """Idle-pane gate still applies even when only triage items are queued."""
    s = _state(active={"A": {"issue_num": 1}, "B": {"issue_num": 2}, "C": {"issue_num": 3}})
    triage_q = [_triage_issue(200, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == []


# ---------------------------------------------------------------------------
# workspace#331 / workspace#359 — wfm-self routing.
#
# workspace#331 introduced a dispatch refusal: the daemon, when running on a
# tmux (VM) backend, would filter ``otto:scope:wfm-self`` issues out of the
# queue so a worker couldn't ``pulumi up`` against the otto-vm stack and take
# its own runtime down mid-execution. workspace#359 removed that refusal:
# VM workers now pick up wfm-self issues just like any other type. The label
# remains as informational metadata, but no longer gates dispatch.
#
# The tests below assert the new behaviour — wfm-self issues dispatch on
# both tmux and iterm2 backends — plus a backwards-compat assertion that
# callers passing ``backend_kind=None`` continue to work unchanged.
# ---------------------------------------------------------------------------


def _wfm_self_issue(num, priority="p2", created_at="2026-01-01T00:00:00Z"):
    return {
        "number": num,
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": f"otto:priority:{priority}"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:scope:wfm-self"},
        ],
        "createdAt": created_at,
    }


def test_wfm_self_dispatches_on_tmux_backend():
    """workspace#359 — wfm-self issues now dispatch on VM tmux, just like any other."""
    s = _state()
    backlog = [_wfm_self_issue(100, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, backend_kind="tmux",
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)], (
        "wfm-self p0 must dispatch on tmux — workspace#359 removed the "
        "host-class gate that previously parked these issues on the VM"
    )


def test_wfm_self_dispatches_on_iterm2_backend():
    """workspace#359 — unchanged: wfm-self issues dispatch on the laptop."""
    s = _state()
    backlog = [_wfm_self_issue(100, priority="p2")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, backend_kind="iterm2",
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_wfm_self_obeys_priority_ordering_alongside_non_wfm_self():
    """workspace#359 — wfm-self items take their normal place in the queue.

    Previously, on tmux the wfm-self p0 would be filtered out and the
    non-wfm-self p1 would win by default. With #359, p0 wins on priority.
    """
    s = _state()
    backlog = [
        _wfm_self_issue(100, priority="p0", created_at="2026-01-01T00:00:00Z"),
        _issue(200, priority="p1", created_at="2026-01-02T00:00:00Z"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, backend_kind="tmux",
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)], (
        "wfm-self p0 must beat non-wfm-self p1 by priority — the label "
        "is now informational and doesn't affect ordering"
    )


def test_wfm_self_dispatches_when_backend_kind_none():
    """workspace#359 — callers that don't pass backend_kind still get dispatch.

    This is the legacy callsite signature — preserved for backwards compat.
    """
    s = _state()
    backlog = [_wfm_self_issue(100, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_wfm_self_in_triage_queue_dispatches_on_tmux():
    """workspace#359 — needs-triage wfm-self items also dispatch on tmux now."""
    s = _state()
    triage_q = [
        {
            "number": 200,
            "labels": [
                {"name": "otto:state:needs-triage"},
                {"name": "otto:priority:p0"},
                {"name": "otto:assignee:alice"},
                {"name": "otto:scope:wfm-self"},
            ],
            "createdAt": "2026-01-01T00:00:00Z",
        },
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q, backend_kind="tmux",
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)]


# ---------------------------------------------------------------------------
# workspace#370 — claimed-by skip.
#
# An issue carrying any ``otto:claimed-by:*`` label is hidden from this
# rule regardless of state. The label tells the daemon "an external actor
# (laptop orchestrator, Alice's phone, a CI bot, another engineer's
# session) is about to ship this — don't dispatch a VM worker to race it."
# ---------------------------------------------------------------------------


def _claimed_issue(num, *, claimer="laptop-orchestrator", priority="p2",
                   created_at="2026-01-01T00:00:00Z", state="backlog"):
    return {
        "number": num,
        "labels": [
            {"name": f"otto:state:{state}"},
            {"name": f"otto:priority:{priority}"},
            {"name": "otto:assignee:alice"},
            {"name": f"otto:claimed-by:{claimer}"},
        ],
        "createdAt": created_at,
    }


def test_claimed_backlog_issue_skipped_even_when_alone():
    """workspace#370 — single claimed item + idle slot → no dispatch.

    Headline regression: pre-fix, the daemon would happily dispatch a
    backlog item carrying otto:claimed-by:laptop-orchestrator and race
    the actor that filed it.
    """
    s = _state()
    backlog = [_claimed_issue(100, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [], (
        "claimed issue must not be dispatched even when it tops the queue "
        "and an idle slot is waiting"
    )


def test_claimed_needs_triage_issue_also_skipped():
    """workspace#370 — the gate is state-agnostic. A claimed needs-triage
    item is filtered the same way as a claimed backlog item.
    """
    s = _state()
    triage_q = [_claimed_issue(200, priority="p0", state="needs-triage")]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == []


def test_unclaimed_wins_over_claimed_at_same_priority():
    """workspace#370 — at equal priority, the unclaimed item runs and the
    claimed item is silently held back. Created-at order is irrelevant —
    the claim filter runs before sort.
    """
    s = _state()
    backlog = [
        _claimed_issue(100, priority="p1", created_at="2026-01-01T00:00:00Z"),
        _issue(200, priority="p1", created_at="2026-01-02T00:00:00Z"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)], (
        "claimed p1 (#100, older) must be skipped; unclaimed p1 (#200) wins"
    )


def test_unclaimed_p2_wins_over_claimed_p0():
    """workspace#370 — claim is a hard skip, not a priority demotion. A
    claimed p0 doesn't run even when the only alternative is an unclaimed p2.
    """
    s = _state()
    backlog = [
        _claimed_issue(100, priority="p0"),
        _issue(200, priority="p2"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)], (
        "claim is an absolute filter — even p0 yields to an unclaimed p2"
    )


def test_claim_removal_re_eligibilises_for_dispatch():
    """workspace#370 — the rule is stateless; an issue with no claim label
    on this tick is dispatched normally regardless of any prior tick. We
    simulate the "claim removed" lifecycle by passing the same issue twice
    to back-to-back decide() calls — once with the claim label and once
    without — and asserting the second call dispatches.
    """
    s = _state()
    claimed = _claimed_issue(100, priority="p1")
    first = dispatch_to_idle.decide(
        state=s, backlog=[claimed], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert first == []

    # Strip the claim label — emulate `gh issue edit N --remove-label …`.
    unclaimed = {
        **claimed,
        "labels": [
            lbl for lbl in claimed["labels"]
            if not lbl["name"].startswith("otto:claimed-by:")
        ],
    }
    second = dispatch_to_idle.decide(
        state=s, backlog=[unclaimed], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert second == [actions.DispatchAction(slot="A", issue_num=100)], (
        "removing the claim label must re-eligibilise the issue on the "
        "next tick"
    )


def test_unknown_claimer_value_still_skipped():
    """workspace#370 — the namespace is open. An issue claimed by a
    bespoke actor (e.g. otto:claimed-by:alice-phone) must be skipped
    even if the value isn't in the canonical CLAIMERS list. The daemon
    sees the namespace prefix and that's all it cares about.
    """
    s = _state()
    backlog = [_claimed_issue(100, claimer="alice-phone", priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == []


def test_claim_filter_does_not_affect_other_issues_in_queue():
    """workspace#370 — filtering one claimed item must not mis-order or
    mis-count the rest of the queue. With one claimed + two unclaimed,
    the highest-priority unclaimed wins and the queue length the rule
    sees post-filter is 2, not 3.
    """
    s = _state()
    backlog = [
        _claimed_issue(100, priority="p0"),               # filtered
        _issue(200, priority="p2"),
        _issue(300, priority="p1"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=300)], (
        "after filtering #100, #300 (p1) beats #200 (p2)"
    )


# ---------------------------------------------------------------------------
# Workspace#615 — otto:rate-limit-pause skip.
# ---------------------------------------------------------------------------


def _rate_limit_paused_issue(num, *, priority="p2",
                             created_at="2026-01-01T00:00:00Z", state="backlog"):
    return {
        "number": num,
        "labels": [
            {"name": f"otto:state:{state}"},
            {"name": f"otto:priority:{priority}"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:rate-limit-pause"},
        ],
        "createdAt": created_at,
    }


def test_rate_limit_paused_backlog_issue_skipped_when_alone():
    s = _state()
    backlog = [_rate_limit_paused_issue(615, priority="p0")]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [], "rate-limit-paused issue must not be dispatched"


def test_rate_limit_paused_needs_triage_also_skipped():
    s = _state()
    triage_q = [_rate_limit_paused_issue(615, priority="p0", state="needs-triage")]
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, needs_triage_q=triage_q,
    )
    assert result == []


def test_rate_limit_pause_label_removal_re_eligibilises():
    """Auto-resume removes the label → next tick dispatches normally."""
    s = _state()
    paused = _rate_limit_paused_issue(615, priority="p1")
    first = dispatch_to_idle.decide(
        state=s, backlog=[paused], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert first == []
    cleared = {**paused, "labels": [
        lbl for lbl in paused["labels"]
        if lbl["name"] != "otto:rate-limit-pause"
    ]}
    second = dispatch_to_idle.decide(
        state=s, backlog=[cleared], live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert second == [actions.DispatchAction(slot="A", issue_num=615)]


def test_rate_limit_paused_p0_yields_to_unpaused_p2():
    """Hard skip — not a priority demotion."""
    s = _state()
    backlog = [
        _rate_limit_paused_issue(100, priority="p0"),
        _issue(200, priority="p2"),
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=200)]
