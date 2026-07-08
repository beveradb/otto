"""Tri-state banner tests for ``compose_summary`` (workspace#849).

State machine:

| Condition                                   | prefix    |
|---------------------------------------------|-----------|
| any attention reason present                | ATTENTION |
| else: rate_limit_pause active AND queue >0  | PAUSED    |
| else                                        | OK        |

The PAUSED state ONLY fires when there's actually work being held back. If
``rate_limit_pause.active=true`` but the backlog is empty, that's still OK —
the dashboard reader doesn't need to know the daemon is throttled when
nothing's queued.
"""
from __future__ import annotations

from otto.commands.summary import compose_summary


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


def _last_tick(*, q=0, nt=0, ai=0, tb=0, ghost=None, rate_limit=None):
    """Build a minimal daemon-journal entry shape compose_summary expects."""
    entry = {
        "queue_depth": q,
        "needs_triage_depth": nt,
        "awaiting_input_depth": ai,
        "triage_blocked_depth": tb,
        "ghost_panes": ghost or [],
        "stuck_panes": [],
        "content_blocks": [],
        "content_blocks_detail": [],
        "timestamp": "2026-05-03T16:53:00Z",
    }
    if rate_limit is not None:
        entry["rate_limit_pause"] = rate_limit
    return entry


def test_idle_empty_queue_50pct_returns_ok():
    """No attention, queue empty, paused=false → OK."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(rate_limit={
            "active": False,
            "all_models_pct": 50.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["prefix"] == "OK"


def test_idle_queued_90pct_returns_paused():
    """No attention, q=2, paused=true → PAUSED with countdown reason."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=2, rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["prefix"] == "PAUSED"
    # The reason text should mention the percentage and the reset countdown.
    reasons_blob = " ".join(result["reasons"]).lower()
    assert "92" in reasons_blob
    assert "85" in reasons_blob
    assert "reset" in reasons_blob


def test_idle_empty_queue_90pct_stays_ok():
    """Above threshold but nothing to dispatch → still OK (no work being held)."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=0, nt=0, rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["prefix"] == "OK"


def test_paused_queue_can_be_needs_triage_too():
    """Triage queue counts toward 'work being held back', same as backlog."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=0, nt=3, rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["prefix"] == "PAUSED"


def test_attention_overrides_paused():
    """Wedged worker (ATTENTION reason) wins over PAUSED."""
    result = compose_summary(
        state_dict=_state(active={"B": {"issue_num": 100, "started_at": "2026-05-03T10:00:00Z"}}),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=2, ghost=["A"], rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"


def test_no_rate_limit_field_in_journal_treated_as_inactive():
    """Journal entries from before #849 don't carry ``rate_limit_pause`` —
    treat as inactive (gate disabled), don't crash."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=2),  # no rate_limit kwarg
        pane_states={},
    )
    assert result["prefix"] == "OK"


def test_paused_line_format():
    """PAUSED line starts with `PAUSED:` so manager-Claude can branch on it."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=2, rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": "2026-05-05T22:00:00+00:00",
        }),
        pane_states={},
    )
    assert result["line"].startswith("PAUSED:")
    assert "92" in result["line"]


def test_paused_with_no_reset_at_renders_unknown_countdown():
    """If reset_at is None (claude.ai response had no reset row) we still
    render PAUSED with a graceful '(reset time unknown)' string."""
    result = compose_summary(
        state_dict=_state(),
        daemon_running=True,
        daemon_paused=False,
        last_tick=_last_tick(q=2, rate_limit={
            "active": True,
            "all_models_pct": 92.0,
            "threshold_pct": 85.0,
            "reset_at": None,
        }),
        pane_states={},
    )
    assert result["prefix"] == "PAUSED"
    # No crash — and the reason mentions the percentages.
    assert any("92" in r for r in result["reasons"])
