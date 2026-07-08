"""Tests for the emit_heartbeat_probe rule (workspace#863).

The rule emits a periodic Web Push (default every 8h, configurable)
that Alice can use to confirm his subscription is alive end-to-end.
If the heartbeat fails to arrive within ~9h, the subscription is
broken — the daemon's silence on real alerts is no longer a
meaningful signal of health.

Pure-function: the rule returns the action list + the new
last-emitted-ts. tick.py persists the ts in the journal for next-tick
interval comparison.
"""
import time

from otto.daemon.actions import WfmHeartbeatProbeAction
from otto.daemon.rules import emit_heartbeat_probe


def _state(active=None):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


# ---------------------------------------------------------------------------
# First emission
# ---------------------------------------------------------------------------


def test_cold_start_does_not_emit_until_interval_elapsed():
    """previously_last_emitted_ts=None and uptime < interval → no emission.

    A freshly-bounced daemon does NOT spam a heartbeat on its first
    tick. The first heartbeat arrives one full ``interval_seconds``
    after process start.
    """
    now = 1_700_000_000.0
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(),
        queue_depth=2,
        daemon_started_ts=now - 30,  # daemon just booted 30s ago
        previously_last_emitted_ts=None,
        interval_seconds=8 * 3600,
        now=now,
    )
    assert actions == []
    # Persisted ts stays None so the next tick uses daemon_started_ts as baseline.
    assert ts is None


def test_first_emission_after_uptime_exceeds_interval():
    """Uptime >= interval AND no prior emission → emit (first heartbeat
    after a long-running cold start)."""
    now = 1_700_000_000.0
    interval = 8 * 3600
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(),
        queue_depth=2,
        daemon_started_ts=now - interval,  # daemon has been up exactly interval
        previously_last_emitted_ts=None,
        interval_seconds=interval,
        now=now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, WfmHeartbeatProbeAction)
    assert "A:idle" in a.panes_summary
    assert "B:idle" in a.panes_summary
    assert "C:idle" in a.panes_summary
    assert a.queue_depth == 2
    assert a.fingerprint.startswith("heartbeat-")
    assert ts == now


def test_emission_renders_active_workers():
    """Active panes show the issue they're on."""
    now = 1_700_000_000.0
    interval = 8 * 3600
    s = _state(active={
        "A": {"issue_num": 234, "claude_session_uuid": "uA"},
        "B": None,
        "C": {"issue_num": 999, "claude_session_uuid": "uC"},
    })
    actions, _ = emit_heartbeat_probe.decide(
        state=s, queue_depth=0,
        daemon_started_ts=now - interval,
        previously_last_emitted_ts=None,
        interval_seconds=interval,
        now=now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert "A:#234" in a.panes_summary
    assert "B:idle" in a.panes_summary
    assert "C:#999" in a.panes_summary


# ---------------------------------------------------------------------------
# Interval gating
# ---------------------------------------------------------------------------


def test_within_interval_emits_nothing():
    """previously_last_emitted_ts=now-1h, interval=8h → no emission."""
    now = 1_700_000_000.0
    interval = 8 * 3600
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(),
        queue_depth=0,
        daemon_started_ts=now - 7200,
        previously_last_emitted_ts=now - 3600,
        interval_seconds=interval,
        now=now,
    )
    assert actions == []
    # The persisted ts carries forward unchanged so the next tick can
    # compare against it (no clock-rolling-back bug).
    assert ts == now - 3600


def test_at_interval_emits():
    """Exactly interval_seconds elapsed → emit."""
    now = 1_700_000_000.0
    interval = 8 * 3600
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(),
        queue_depth=0,
        daemon_started_ts=now - interval,
        previously_last_emitted_ts=now - interval,
        interval_seconds=interval,
        now=now,
    )
    assert len(actions) == 1
    assert ts == now


def test_past_interval_emits_and_advances_ts():
    """previously_last_emitted_ts=now-9h, interval=8h → emit, ts advances."""
    now = 1_700_000_000.0
    interval = 8 * 3600
    prior = now - 9 * 3600
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(),
        queue_depth=0,
        daemon_started_ts=prior,
        previously_last_emitted_ts=prior,
        interval_seconds=interval,
        now=now,
    )
    assert len(actions) == 1
    assert ts == now  # advances to now, NOT to prior + interval (no drift accumulation)


# ---------------------------------------------------------------------------
# Uptime label rendering
# ---------------------------------------------------------------------------


def _emit_at_known_uptime(now: float, uptime_seconds: float):
    """Helper: trigger an emission at a known uptime by setting prior_ts
    to ``now - interval`` (so interval elapsed → emit) and started_ts
    to ``now - uptime_seconds`` (so uptime label reads the desired value).
    """
    interval = 8 * 3600
    actions, _ = emit_heartbeat_probe.decide(
        state=_state(), queue_depth=0,
        daemon_started_ts=now - uptime_seconds,
        previously_last_emitted_ts=now - interval,
        interval_seconds=interval,
        now=now,
    )
    return actions


def test_uptime_label_days_format():
    now = 1_700_000_000.0
    actions = _emit_at_known_uptime(now, 4 * 86400 + 16 * 3600)  # 4d 16h
    assert actions[0].uptime_label == "4d 16h"


def test_uptime_label_hours_format():
    now = 1_700_000_000.0
    actions = _emit_at_known_uptime(now, 3 * 3600 + 12 * 60)  # 3h 12m
    assert actions[0].uptime_label == "3h 12m"


def test_uptime_label_minutes_only():
    now = 1_700_000_000.0
    actions = _emit_at_known_uptime(now, 45 * 60)  # 45m
    assert actions[0].uptime_label == "45m"


# ---------------------------------------------------------------------------
# Fingerprint shape
# ---------------------------------------------------------------------------


def test_fingerprint_uses_hour_bucket():
    """The fingerprint is the hour bucket so two probes inside the same
    hour would dedup naturally if a daemon restart re-fires inside the
    interval window."""
    now = 1_777_984_440.0  # arbitrary fixed timestamp
    interval = 8 * 3600
    actions, _ = emit_heartbeat_probe.decide(
        state=_state(), queue_depth=0,
        daemon_started_ts=now - 2 * interval,
        previously_last_emitted_ts=now - interval,
        interval_seconds=interval,
        now=now,
    )
    fp = actions[0].fingerprint
    # Format check: heartbeat-YYYY-MM-DDTHH (no minutes)
    assert fp.startswith("heartbeat-")
    assert "T" in fp
    assert ":" not in fp.split("-", 1)[1]


# ---------------------------------------------------------------------------
# now defaults to time.time()
# ---------------------------------------------------------------------------


def test_now_defaults_to_time_time(monkeypatch):
    """When `now` is not passed, the rule reads from time.time()."""
    fake_now = [1_700_000_000.0]
    interval = 8 * 3600
    monkeypatch.setattr(time, "time", lambda: fake_now[0])
    actions, ts = emit_heartbeat_probe.decide(
        state=_state(), queue_depth=0,
        daemon_started_ts=fake_now[0] - 2 * interval,
        previously_last_emitted_ts=fake_now[0] - interval,
        interval_seconds=interval,
    )
    assert len(actions) == 1
    assert ts == fake_now[0]
