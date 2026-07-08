"""Tests for the allow-usage-overage operator toggle.

Browser-toggleable override of the daemon's weekly-usage dispatch pause
(default 85%). State layer + daemon gate + CLI warning + summary banner.
"""
from __future__ import annotations

import io
import math
from datetime import datetime, timezone

import pytest

from otto import state


@pytest.fixture
def tmp_state_path(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    monkeypatch.setattr(state, "STATE_PATH", p)
    return p


# --------------------------------------------------------------------------
# Task 1 — state layer
# --------------------------------------------------------------------------
def test_set_allow_usage_overage_round_trips(tmp_state_path):
    s = state.set_allow_usage_overage(True, by="alice@beveridge.uk")
    assert s["allow_usage_overage"] is True
    assert s["allow_usage_overage_at"] is not None
    assert s["allow_usage_overage_by"] == "alice@beveridge.uk"
    assert state.get_allow_usage_overage() is True


def test_disable_clears_metadata(tmp_state_path):
    state.set_allow_usage_overage(True, by="alice@beveridge.uk")
    s = state.set_allow_usage_overage(False)
    assert s["allow_usage_overage"] is False
    assert s["allow_usage_overage_at"] is None
    assert s["allow_usage_overage_by"] is None
    assert state.get_allow_usage_overage() is False


def test_get_defaults_false_on_empty_state():
    assert state.get_allow_usage_overage({}) is False


# --------------------------------------------------------------------------
# Task 2 — daemon gate semantics (the override relies on these)
# --------------------------------------------------------------------------
_LIVE_UUIDS = {"uuid-A", "uuid-B", "uuid-C"}


def _idle_state():
    return {
        "active_workers": {"A": None, "B": None, "C": None},
        "panes": {
            "A": {"iterm_session_uuid": "uuid-A"},
            "B": {"iterm_session_uuid": "uuid-B"},
            "C": {"iterm_session_uuid": "uuid-C"},
        },
    }


def _backlog_item():
    return {
        "number": 999,
        "title": "t",
        "labels": [{"name": "otto:state:backlog"}],
        "url": "https://example/999",
    }


def test_gate_suppresses_at_99_pct_without_overage():
    from otto.daemon.rules import dispatch_to_idle

    actions = dispatch_to_idle.decide(
        state=_idle_state(),
        backlog=[_backlog_item()],
        live_uuids=_LIVE_UUIDS,
        dispatch_enabled=True,
        needs_triage_q=[],
        seven_day_utilization=99.0,
        rate_limit_threshold=85.0,
    )
    # Gate trips: a suppression action (forensic log), NOT a real dispatch.
    assert len(actions) == 1
    assert isinstance(actions[0], dispatch_to_idle.SuppressedRateLimitDispatchAction)


def test_inf_threshold_lets_dispatch_proceed_at_99_pct():
    from otto.daemon.rules import dispatch_to_idle

    actions = dispatch_to_idle.decide(
        state=_idle_state(),
        backlog=[_backlog_item()],
        live_uuids=_LIVE_UUIDS,
        dispatch_enabled=True,
        needs_triage_q=[],
        seven_day_utilization=99.0,
        rate_limit_threshold=math.inf,
    )
    # inf threshold disables the gate → a real dispatch happens.
    assert len(actions) == 1
    assert isinstance(actions[0], dispatch_to_idle.DispatchAction)


# --------------------------------------------------------------------------
# Task 3 — CLI bypass warning honours the toggle
# --------------------------------------------------------------------------
def test_cli_warning_suppressed_when_overage_on(tmp_state_path, monkeypatch):
    from otto.commands import dispatch as dispatch_cmd

    state.set_allow_usage_overage(True, by="alice@beveridge.uk")
    monkeypatch.setattr(
        dispatch_cmd,
        "_current_seven_day_usage",
        lambda: (99.0, datetime.now(timezone.utc)),
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    assert buf.getvalue() == ""  # overage on → effective threshold inf → no warning


def test_cli_warning_fires_when_overage_off(tmp_state_path, monkeypatch):
    from otto.commands import dispatch as dispatch_cmd

    state.set_allow_usage_overage(False)
    monkeypatch.setenv("OTTO_DISPATCH_RATE_LIMIT_THRESHOLD", "85")
    monkeypatch.setattr(
        dispatch_cmd,
        "_current_seven_day_usage",
        lambda: (99.0, datetime.now(timezone.utc)),
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    assert "RATE-LIMIT BYPASS" in buf.getvalue()


# --------------------------------------------------------------------------
# Task 4 — loud banner in compose_summary
# --------------------------------------------------------------------------
def _compose(state_dict, last_tick=None):
    from otto.commands import summary as summary_cmd

    return summary_cmd.compose_summary(
        state_dict=state_dict,
        daemon_running=True,
        daemon_paused=False,
        last_tick=last_tick
        or {
            "queue_depth": 0,
            "needs_triage_depth": 0,
            "awaiting_input_depth": 0,
        },
        pane_states={},
    )


def test_summary_shows_overage_token_when_on():
    out = _compose(
        {
            "allow_usage_overage": True,
            "allow_usage_overage_at": "2026-05-25T01:00:00Z",
            "allow_usage_overage_by": "alice@beveridge.uk",
        }
    )
    assert "OVERAGE-ON" in out["line"]
    assert out["allow_usage_overage"] is True
    assert out["allow_usage_overage_at"] == "2026-05-25T01:00:00Z"
    assert out["allow_usage_overage_by"] == "alice@beveridge.uk"


def test_summary_no_overage_token_when_off():
    out = _compose({})
    assert "OVERAGE-ON" not in out["line"]
    assert out["allow_usage_overage"] is False
