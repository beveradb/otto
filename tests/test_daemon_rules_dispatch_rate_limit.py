"""Tests for the rate-limit admission gate in dispatch_to_idle (workspace#849).

The gate is BEFORE the slot claim — when the daemon would otherwise dispatch a
fresh worker but Claude.ai weekly usage is at/above the configured threshold,
the rule emits a ``SuppressedRateLimitDispatchAction`` instead. The action's
apply handler writes a forensic entry to runtime/log.jsonl.

Cross-references:

- workspace#615 — post-fact 429 detection (per-slot, AFTER a worker hits the
  wall). #849 is admission control BEFORE claiming a slot.
- workspace#536 — claude.ai usage endpoint integration. #849 consumes
  ``seven_day.utilization`` from there via a UsageFetcher injected into the
  daemon tick (separate fetcher instance from the web app's, same TTL semantics).
"""
from datetime import datetime, timezone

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


def _live():
    return {"U-A", "U-B", "U-C"}


# ---------------------------------------------------------------------------
# AC1 / AC6 — gate fires when usage >= threshold
# ---------------------------------------------------------------------------

def test_rate_limit_above_threshold_suppresses_dispatch():
    """90% usage with idle slot + dispatchable issue → suppress action, no DispatchAction."""
    s = _state()
    backlog = [_issue(841)]
    reset = datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc)
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=90.0,
        seven_day_resets_at=reset,
        rate_limit_threshold=85.0,
    )
    assert len(result) == 1
    a = result[0]
    assert isinstance(a, actions.SuppressedRateLimitDispatchAction)
    assert a.all_models_pct == 90.0
    assert a.threshold_pct == 85.0
    assert a.reset_at == reset
    assert a.would_have_dispatched_issue_num == 841
    assert a.would_have_used_slot == "A"


def test_rate_limit_below_threshold_dispatches_normally():
    """70% usage → gate disabled, normal dispatch."""
    s = _state()
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=70.0,
        seven_day_resets_at=datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc),
        rate_limit_threshold=85.0,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_rate_limit_at_exactly_threshold_suppresses():
    """Boundary at 85.0% → suppress (>=, not >)."""
    s = _state()
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=85.0,
        rate_limit_threshold=85.0,
    )
    assert len(result) == 1
    assert isinstance(result[0], actions.SuppressedRateLimitDispatchAction)


# ---------------------------------------------------------------------------
# Fail-soft: missing data must NOT block dispatch (cold-boot + outage path)
# ---------------------------------------------------------------------------

def test_rate_limit_data_missing_no_gate():
    """seven_day_utilization=None → gate disabled, dispatch proceeds.

    This is the fail-open semantics for cold boot (UsageFetcher hasn't done
    its first round-trip yet) and for situations where the claude.ai
    endpoint never returned a usable seven_day row. The TTL cache means
    this window is short in steady state.
    """
    s = _state()
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=None,
        rate_limit_threshold=85.0,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]


def test_rate_limit_default_threshold_is_85():
    """If caller doesn't pass rate_limit_threshold, default is 85.0%."""
    s = _state()
    backlog = [_issue(100)]
    # 84% is below default 85% → dispatch
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=84.0,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]
    # 86% is above default 85% → suppress
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=86.0,
    )
    assert len(result) == 1
    assert isinstance(result[0], actions.SuppressedRateLimitDispatchAction)


def test_rate_limit_threshold_configurable():
    """Caller can set a tighter threshold (e.g. 50%) for cautious operation."""
    s = _state()
    backlog = [_issue(100)]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=60.0,
        rate_limit_threshold=50.0,
    )
    assert len(result) == 1
    assert isinstance(result[0], actions.SuppressedRateLimitDispatchAction)


# ---------------------------------------------------------------------------
# Don't emit a suppress action when there was nothing to suppress
# ---------------------------------------------------------------------------

def test_rate_limit_no_idle_slots_no_emit():
    """Above threshold but all slots busy → no action at all (nothing to suppress)."""
    s = _state(active={
        "A": {"issue_num": 1}, "B": {"issue_num": 2}, "C": {"issue_num": 3},
    })
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=95.0,
        rate_limit_threshold=85.0,
    )
    assert result == []


def test_rate_limit_empty_queue_no_emit():
    """Above threshold but queue empty → no action at all."""
    s = _state()
    result = dispatch_to_idle.decide(
        state=s, backlog=[], live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=95.0,
        rate_limit_threshold=85.0,
    )
    assert result == []


def test_rate_limit_dispatch_disabled_no_emit():
    """Operator paused dispatch → early-return wins; no rate-limit emit either."""
    s = _state()
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids=_live(), dispatch_enabled=False,
        seven_day_utilization=95.0,
        rate_limit_threshold=85.0,
    )
    assert result == []


# ---------------------------------------------------------------------------
# Suppression always names the highest-priority issue (the one that WOULD have run)
# ---------------------------------------------------------------------------

def test_suppression_names_highest_priority_issue():
    """When suppressing, the action records WHICH issue + slot WOULD have been
    dispatched — not the first item in `backlog` list order."""
    s = _state()
    backlog = [
        _issue(100, priority="p2"),  # lower priority, listed first
        _issue(841, priority="p0"),  # higher priority, listed second
    ]
    result = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=92.0,
        rate_limit_threshold=85.0,
    )
    assert len(result) == 1
    a = result[0]
    assert isinstance(a, actions.SuppressedRateLimitDispatchAction)
    assert a.would_have_dispatched_issue_num == 841  # p0 wins


def test_suppression_records_first_idle_slot():
    """When B and C are idle but A is busy, suppression names B (first idle in slot order)."""
    s = _state(active={"A": {"issue_num": 1}})
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=92.0,
        rate_limit_threshold=85.0,
    )
    assert len(result) == 1
    assert result[0].would_have_used_slot == "B"


# ---------------------------------------------------------------------------
# Auto-resume (AC4): the gate is purely on the input value — no per-issue label
# ---------------------------------------------------------------------------

def test_dispatch_resumes_when_utilization_drops_below_threshold():
    """The next tick after the weekly window resets sees a low utilization
    and dispatches normally — no manual unwedge needed (AC4).

    This isn't really testing time — it's just reasserting that the gate is
    a stateless function of the utilization input. If the daemon's UsageFetcher
    refreshes after the weekly reset and returns a low number, dispatch runs."""
    s = _state()
    backlog = [_issue(100)]
    # Pre-reset: above threshold → suppress
    suppressed = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=92.0,
    )
    assert isinstance(suppressed[0], actions.SuppressedRateLimitDispatchAction)
    # Post-reset: below threshold → dispatch normally
    dispatched = dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=_live(), dispatch_enabled=True,
        seven_day_utilization=2.0,
    )
    assert dispatched == [actions.DispatchAction(slot="A", issue_num=100)]


# ---------------------------------------------------------------------------
# Backwards-compat: existing callers that don't pass the new kwargs still work
# ---------------------------------------------------------------------------

def test_back_compat_no_kwargs_no_gate():
    """Tick callers from before #849 don't pass rate-limit kwargs — gate disabled,
    behaviour byte-identical to pre-849."""
    s = _state()
    result = dispatch_to_idle.decide(
        state=s, backlog=[_issue(100)], live_uuids=_live(), dispatch_enabled=True,
    )
    assert result == [actions.DispatchAction(slot="A", issue_num=100)]
