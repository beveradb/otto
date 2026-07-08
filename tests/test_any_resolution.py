"""Tests for R1 any-issue resolution — saturation handoff (Plan D PR-7, workspace#722).

Two new actions extend ``dispatch_to_idle.decide()``:

  - ``RelabelAnyToPeerAction`` — default VM is saturated and can hand the
    issue off to an untried peer. The apply layer atomically removes
    ``otto:assignee:any``, adds ``otto:assignee:<peer>``, and stamps
    ``otto:any-rebalance:tried-<peer>``.
  - ``ParkSaturationAction`` — every peer has been tried and local has
    no capacity. Park with ``otto:state:stuck-on-saturation`` + comment.

These tests stay at the rule layer — apply-side tests live in
``test_daemon_apply_any_resolution.py``.
"""
from __future__ import annotations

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


def _saturated_state():
    """All three slots busy — saturated."""
    return _state(active={
        "A": {"issue_num": 1},
        "B": {"issue_num": 2},
        "C": {"issue_num": 3},
    })


def _any_issue(num, *, tried=(), state="backlog", priority="p2",
               created_at="2026-01-01T00:00:00Z"):
    labels = [
        {"name": f"otto:state:{state}"},
        {"name": f"otto:priority:{priority}"},
        {"name": "otto:assignee:any"},
    ]
    for peer in tried:
        labels.append({"name": f"otto:any-rebalance:tried-{peer}"})
    return {"number": num, "labels": labels, "createdAt": created_at}


def _named_issue(num, *, assignee, state="backlog", priority="p2",
                 created_at="2026-01-01T00:00:00Z"):
    return {
        "number": num,
        "labels": [
            {"name": f"otto:state:{state}"},
            {"name": f"otto:priority:{priority}"},
            {"name": f"otto:assignee:{assignee}"},
        ],
        "createdAt": created_at,
    }


def _set_default_vm(monkeypatch, *, engineer="alice", default=True):
    monkeypatch.setenv("OTTO_ENGINEER_NAME", engineer)
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true" if default else "false")


# ---------------------------------------------------------------------------
# AC #1 — handoff happy path
# ---------------------------------------------------------------------------


def test_default_vm_relabels_any_to_peer_when_saturated(monkeypatch):
    _set_default_vm(monkeypatch)
    s = _saturated_state()
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
    ]


def test_handoff_action_carries_peer_for_apply_to_stamp(monkeypatch):
    """Action shape carries enough info for apply to stamp tried-<peer>."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob", "eve"],
    )
    assert len(result) == 1
    a = result[0]
    assert isinstance(a, actions.RelabelAnyToPeerAction)
    assert a.next_peer in {"bob", "eve"}  # alphabetical first untried peer


# ---------------------------------------------------------------------------
# AC #2 — tried-* idempotency: skip already-tried peers
# ---------------------------------------------------------------------------


def test_handoff_skips_already_tried_peer(monkeypatch):
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50, tried=("bob",))]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob", "eve"],
    )
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="eve"),
    ]


def test_handoff_skips_self(monkeypatch):
    """Self never appears in handoff targets even if listed in peers."""
    _set_default_vm(monkeypatch, engineer="alice")
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
    ]


def test_handoff_alphabetical_order(monkeypatch):
    """When multiple untried peers, pick alphabetically first."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "eve", "carol", "bob"],
    )
    # Alphabetical untried peers (excluding self=alice): bob, carol, eve
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
    ]


# ---------------------------------------------------------------------------
# AC #3 — all peers tried → park with stuck-on-saturation
# ---------------------------------------------------------------------------


def test_all_peers_tried_parks(monkeypatch):
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50, tried=("bob", "eve"))]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob", "eve"],
    )
    assert result == [
        actions.ParkSaturationAction(issue_num=50, peers_tried=("bob", "eve")),
    ]


def test_already_parked_no_action(monkeypatch):
    """Idempotency: don't re-park or re-comment on an already-parked issue."""
    _set_default_vm(monkeypatch)
    issue = {
        "number": 50,
        "labels": [
            {"name": "otto:state:stuck-on-saturation"},
            {"name": "otto:priority:p2"},
            {"name": "otto:assignee:any"},
            {"name": "otto:any-rebalance:tried-bob"},
            {"name": "otto:any-rebalance:tried-eve"},
        ],
        "createdAt": "2026-01-01T00:00:00Z",
    }
    # Note: stuck-on-saturation issues won't normally appear in the backlog
    # query (filter is otto:state:backlog), but if it did somehow leak in
    # (e.g. multiple state labels) the rule must still be idempotent.
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=[issue],
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob", "eve"],
    )
    assert result == []


# ---------------------------------------------------------------------------
# Edge cases — non-default VM, no peers, idle slots, mixed queue, multi-issue
# ---------------------------------------------------------------------------


def test_non_default_vm_does_not_handoff(monkeypatch):
    """Only the default VM resolves any → no handoff from non-default VMs."""
    _set_default_vm(monkeypatch, engineer="bob", default=False)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == []


def test_idle_slot_dispatches_normally_no_handoff(monkeypatch):
    """Saturation handoff only when fully saturated."""
    _set_default_vm(monkeypatch)
    s = _state(active={"A": {"issue_num": 1}, "C": {"issue_num": 3}})
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    # Slot B is idle → normal dispatch path takes over.
    assert result == [actions.DispatchAction(slot="B", issue_num=50)]


def test_no_peers_no_handoff(monkeypatch):
    """Empty peers list (e.g. control plane unreachable) → no-op fail-soft."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=[],
    )
    assert result == []


def test_peers_none_no_handoff(monkeypatch):
    """Default ``peers=None`` (callers haven't been updated yet) → no-op."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    assert result == []


def test_only_self_in_peers_no_handoff(monkeypatch):
    """If the peer list is just self (e.g. solo engineer), no peer to hand off to."""
    _set_default_vm(monkeypatch, engineer="alice")
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice"],
    )
    # No peers to hand off to AND no tried peers → no park either (we don't
    # park solo-engineer setups; just queue locally and wait for capacity).
    assert result == []


def test_only_any_issues_get_handed_off(monkeypatch):
    """Mixed queue: only assignee:any items hand off; assignee:<engineer> stays."""
    _set_default_vm(monkeypatch)
    backlog = [
        _named_issue(40, assignee="alice"),
        _any_issue(50),
    ]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    # Only #50 is otto:assignee:any; #40 stays in alice's queue.
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
    ]


def test_handoff_iterates_all_any_issues(monkeypatch):
    """Two any-issues queued → two handoff actions in one tick."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50), _any_issue(51)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
        actions.RelabelAnyToPeerAction(issue_num=51, next_peer="bob"),
    ]


def test_handoff_disabled_when_dispatch_disabled(monkeypatch):
    """``dispatch_enabled=False`` short-circuits everything including handoff."""
    _set_default_vm(monkeypatch)
    backlog = [_any_issue(50)]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=False, peers=["alice", "bob"],
    )
    assert result == []


def test_mixed_handoff_and_park(monkeypatch):
    """One issue gets handed off, another (all peers tried) parks."""
    _set_default_vm(monkeypatch)
    backlog = [
        _any_issue(50),  # untried
        _any_issue(51, tried=("bob",)),  # all peers tried
    ]
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == [
        actions.RelabelAnyToPeerAction(issue_num=50, next_peer="bob"),
        actions.ParkSaturationAction(issue_num=51, peers_tried=("bob",)),
    ]


def test_claimed_issue_skipped(monkeypatch):
    """A otto:claimed-by:* labelled any-issue is hidden from handoff just
    like dispatch (workspace#370 — the claim namespace gates *all* paths)."""
    _set_default_vm(monkeypatch)
    issue = _any_issue(50)
    issue["labels"].append({"name": "otto:claimed-by:laptop-orchestrator"})
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=[issue],
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == []


def test_rate_limit_paused_issue_skipped(monkeypatch):
    """Same posture as claimed-by: a rate-limit-paused any-issue is hidden."""
    _set_default_vm(monkeypatch)
    issue = _any_issue(50)
    issue["labels"].append({"name": "otto:rate-limit-pause"})
    result = dispatch_to_idle.decide(
        state=_saturated_state(), backlog=[issue],
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True, peers=["alice", "bob"],
    )
    assert result == []
