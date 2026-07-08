"""CLI override warning tests (workspace#849, AC3).

When ``otto dispatch <num> --pane X`` is invoked while the admission gate
would otherwise suppress dispatch (claude.ai weekly usage at/above
threshold), the CLI prints a loud stderr warning explaining the bypass —
but does NOT block the operator. The escape hatch must always work.

Tests exercise the warning helper in isolation rather than the full
``dispatch.dispatch()`` flow (which requires a registered tmux pane,
GH state, and a kickoff template — too much setup for a one-liner check).
"""
from __future__ import annotations

import io
from datetime import datetime, timezone

from otto.commands import dispatch as dispatch_cmd


def test_warning_above_threshold_prints_to_stderr(monkeypatch):
    monkeypatch.setattr(
        dispatch_cmd, "_current_seven_day_usage",
        lambda: (92.0, datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc)),
    )
    monkeypatch.setattr(
        dispatch_cmd, "_dispatch_rate_limit_threshold", lambda: 85.0,
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    out = buf.getvalue()
    assert "RATE-LIMIT BYPASS" in out
    assert "92" in out
    assert "85" in out
    assert "resets" in out.lower()


def test_warning_below_threshold_silent(monkeypatch):
    monkeypatch.setattr(
        dispatch_cmd, "_current_seven_day_usage",
        lambda: (70.0, datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc)),
    )
    monkeypatch.setattr(
        dispatch_cmd, "_dispatch_rate_limit_threshold", lambda: 85.0,
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    assert buf.getvalue() == ""


def test_warning_data_missing_silent(monkeypatch):
    """No usage data (cold boot / missing secrets) → no warning, no crash."""
    monkeypatch.setattr(
        dispatch_cmd, "_current_seven_day_usage", lambda: (None, None),
    )
    monkeypatch.setattr(
        dispatch_cmd, "_dispatch_rate_limit_threshold", lambda: 85.0,
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    assert buf.getvalue() == ""


def test_warning_at_threshold_fires(monkeypatch):
    """Boundary at exactly 85% → fires (>=, mirrors the daemon gate)."""
    monkeypatch.setattr(
        dispatch_cmd, "_current_seven_day_usage",
        lambda: (85.0, datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc)),
    )
    monkeypatch.setattr(
        dispatch_cmd, "_dispatch_rate_limit_threshold", lambda: 85.0,
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    assert "RATE-LIMIT BYPASS" in buf.getvalue()


def test_warning_no_reset_at_renders_unknown(monkeypatch):
    """Missing reset_at → warning still fires with graceful 'unknown' string."""
    monkeypatch.setattr(
        dispatch_cmd, "_current_seven_day_usage", lambda: (92.0, None),
    )
    monkeypatch.setattr(
        dispatch_cmd, "_dispatch_rate_limit_threshold", lambda: 85.0,
    )
    buf = io.StringIO()
    dispatch_cmd._maybe_print_rate_limit_bypass_warning(stream=buf)
    out = buf.getvalue()
    assert "RATE-LIMIT BYPASS" in out
    # Doesn't crash, doesn't print 'None'.
    assert "None" not in out
