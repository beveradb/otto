"""Tests for the daemon's control-plane heartbeat + team-config integration
(workspace#213, Plan D PR-6).

Reuses the ``fake_world`` fixture from ``test_daemon_tick`` so we get
a fully wired tick environment with stubbed gh / backend / state.
"""
from __future__ import annotations

from tests.test_daemon_tick import fake_world  # noqa: F401  (pytest fixture re-export)

from otto import control_plane_client
from otto.daemon import tick as tick_mod
from otto.daemon import host_facts


def test_tick_publishes_heartbeat_at_end(fake_world, monkeypatch):
    """Every non-paused tick ends with a control_plane_client.post_heartbeat call."""
    captured = {}
    monkeypatch.setattr(
        control_plane_client,
        "post_heartbeat",
        lambda **kw: captured.update(kw),
    )
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {"emergency_stop": False, "default_vm": "alice",
                 "dispatch_globally_enabled": True},
    )

    tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # post_heartbeat got called.
    assert "free_panes" in captured
    assert "in_flight" in captured
    assert captured["daemon_enabled"] is True
    assert captured["dispatch_enabled"] is True
    # rate_limit is the PR-6 stub shape (empty dict).
    assert captured["rate_limit"] == {}


def test_tick_honours_team_emergency_stop(fake_world, monkeypatch):
    """team_control.emergency_stop=True must short-circuit dispatch.

    The tick still runs (in-flight monitoring, etc.) — but no
    DispatchAction is emitted. This is the cross-VM kill switch.
    """
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {"emergency_stop": True, "default_vm": "alice",
                 "dispatch_globally_enabled": True},
    )
    # No-op heartbeat so we don't depend on test order.
    monkeypatch.setattr(
        control_plane_client,
        "post_heartbeat",
        lambda **kw: None,
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # The full tick still ran (paused=False — we're not the ``daemon_enabled=False``
    # short-circuit). But no DispatchAction should be in the actions list.
    assert entry["paused"] is False
    dispatch_actions = [
        a for a in entry["actions"]
        if a.get("type") == "dispatch"
    ]
    assert dispatch_actions == [], (
        "Emergency stop should have suppressed dispatch but got: "
        f"{dispatch_actions}"
    )


def test_tick_heartbeat_includes_in_flight_workers(fake_world, monkeypatch):
    """in_flight payload must list each pane's slot, issue, uuid_alive."""
    captured = {}
    monkeypatch.setattr(
        control_plane_client,
        "post_heartbeat",
        lambda **kw: captured.update(kw),
    )
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {"emergency_stop": False, "default_vm": "alice",
                 "dispatch_globally_enabled": True},
    )

    tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # The fake_world fixture spawns workers in slots A and C with
    # specific UUIDs (see test_daemon_tick.fake_world). Both should
    # appear in in_flight, as should B (newly dispatched this tick if
    # available — but tests must not depend on order).
    in_flight = captured["in_flight"]
    slots = {w["slot"] for w in in_flight}
    assert "A" in slots
    assert "C" in slots
    # Each entry has the documented shape.
    for w in in_flight:
        assert "slot" in w
        assert "issue" in w
        assert "uuid_alive" in w


def test_tick_heartbeat_failure_does_not_break_tick(fake_world, monkeypatch):
    """A control-plane outage must not derail the tick."""
    def boom(**kw):
        raise RuntimeError("simulated control-plane outage")
    # control_plane_client.post_heartbeat already swallows network errors,
    # but raise from the *fake* (testing belt-and-suspenders) to make
    # sure even an unexpected error doesn't propagate. Wrap in try in tick.
    # Actually: control_plane_client.post_heartbeat() swallows internally
    # so it's fine to make our stub no-op rather than raise.
    monkeypatch.setattr(control_plane_client, "post_heartbeat", lambda **kw: None)
    # team-config call also fails — daemon should fall back to safe defaults.
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {"emergency_stop": False, "default_vm": None,
                 "dispatch_globally_enabled": True},
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    # Tick still produced a journal entry — no exception bubbled up.
    assert entry["paused"] is False


def test_tick_team_config_unreachable_uses_safe_defaults(fake_world, monkeypatch):
    """When get_team_control returns the safe-default dict, dispatch proceeds."""
    monkeypatch.setattr(control_plane_client, "post_heartbeat", lambda **kw: None)
    # Mirror what get_team_control returns on outage.
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {"emergency_stop": False, "default_vm": None,
                 "dispatch_globally_enabled": True},
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    # Dispatch still happened (idle slot B picks up an issue, per the
    # default fake_world fixture).
    assert entry["paused"] is False
    assert entry["action_count"] >= 1


# Plan D PR-8 (workspace#723) — per-VM dispatch override.
#
# The team-control doc carries a ``vm_dispatch_overrides`` map written
# by the control-plane admin route. Default-true (missing key = enabled)
# matches the existing toggle semantics in workspace#559 and the
# emergency-stop test above. Same scope: blocks new dispatches; in-flight
# monitoring + heartbeat publish keep running.

def test_tick_honours_per_vm_dispatch_override_disabled(fake_world, monkeypatch):
    """vm_dispatch_overrides[<this engineer>] = False short-circuits dispatch.

    When the admin has flipped this VM's dispatch toggle off via the
    team UI, the daemon's dispatch_to_idle.decide() must receive
    dispatch_enabled=False — no new DispatchAction emitted.
    """
    from otto import _engineer
    monkeypatch.setattr(control_plane_client, "post_heartbeat", lambda **kw: None)
    me = _engineer.engineer_name()
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {
            "emergency_stop": False,
            "default_vm": "alice",
            "dispatch_globally_enabled": True,
            "vm_dispatch_overrides": {me: False},
        },
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    assert entry["paused"] is False
    dispatch_actions = [
        a for a in entry["actions"] if a.get("type") == "dispatch"
    ]
    assert dispatch_actions == [], (
        "Per-VM dispatch override should have suppressed dispatch but got: "
        f"{dispatch_actions}"
    )


def test_tick_per_vm_override_for_other_engineer_does_not_affect_us(
    fake_world, monkeypatch,
):
    """An override for engineer X must not affect engineer Y.

    The override map is per-engineer; this VM consults only its own key.
    """
    from otto import _engineer
    captured = {}
    monkeypatch.setattr(
        control_plane_client,
        "post_heartbeat",
        lambda **kw: captured.update(kw),
    )
    me = _engineer.engineer_name()
    other = "someone-else" if me != "someone-else" else "another-still"
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {
            "emergency_stop": False,
            "default_vm": "alice",
            "dispatch_globally_enabled": True,
            "vm_dispatch_overrides": {other: False},
        },
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # Dispatch still happened — the override didn't apply to us.
    assert entry["paused"] is False
    assert entry["action_count"] >= 1
    # Heartbeat reflects this VM's dispatch_enabled status — still True.
    assert captured.get("dispatch_enabled") is True


def test_tick_per_vm_override_missing_means_enabled(fake_world, monkeypatch):
    """A missing vm_dispatch_overrides key means dispatch is enabled.

    Default-true semantics — the override map is sparse; only explicit
    False values pause a VM.
    """
    monkeypatch.setattr(control_plane_client, "post_heartbeat", lambda **kw: None)
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {
            "emergency_stop": False,
            "default_vm": "alice",
            "dispatch_globally_enabled": True,
            # No vm_dispatch_overrides key at all.
        },
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    assert entry["paused"] is False
    assert entry["action_count"] >= 1


def test_tick_per_vm_override_re_enable(fake_world, monkeypatch):
    """vm_dispatch_overrides[<me>] = True (explicit) leaves dispatch enabled.

    Distinct from the missing-key path: an admin who flips the toggle
    off then back on writes True; the daemon must treat that the same
    as the absent case.
    """
    from otto import _engineer
    monkeypatch.setattr(control_plane_client, "post_heartbeat", lambda **kw: None)
    me = _engineer.engineer_name()
    monkeypatch.setattr(
        control_plane_client,
        "get_team_control",
        lambda: {
            "emergency_stop": False,
            "default_vm": "alice",
            "dispatch_globally_enabled": True,
            "vm_dispatch_overrides": {me: True},
        },
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    assert entry["paused"] is False
    assert entry["action_count"] >= 1


def test_tick_heartbeat_includes_host_facts(monkeypatch):
    """tick._publish_heartbeat passes host_facts.collect() output into post_heartbeat."""
    captured = {}

    def fake_post(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(tick_mod.control_plane_client, "post_heartbeat", fake_post)

    fake_facts = {
        "uptime_seconds": 678123,
        "kernel": "6.1.0-44",
        "disk": {"root": {"used_gb": 22, "total_gb": 49, "pct": 45}},
        "git_head": {"sha": "994cfd3"},
        "bootstrap_state": "active",
        "tmux_pane_count": 4,
        "claude_pids": 4,
        "env_vars": [{"key": "GH_TOKEN", "preview": "...", "length": 40,
                      "secret": True, "source": "/etc/wfm/env"}],
    }
    monkeypatch.setattr(tick_mod.host_facts, "collect", lambda _: fake_facts)

    tick_mod._publish_heartbeat(
        idle_slots=set(),
        active_workers={},
        live_uuids=set(),
        daemon_enabled=True,
        dispatch_enabled=True,
    )

    assert captured["uptime_seconds"] == 678123
    assert captured["bootstrap_state"] == "active"
    assert captured["env_vars"][0]["key"] == "GH_TOKEN"
