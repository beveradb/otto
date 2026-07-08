"""A paused daemon must STILL publish a heartbeat (2026-05-24).

Regression guard: ``otto daemon pause`` sets ``daemon_enabled=False`` and the
tick used to return early — before the control-plane heartbeat POST — so the
Team View showed the (healthy) VM as ✗ Offline. The paused branch now beats
too, with ``daemon_enabled=False`` in the payload.
"""
from __future__ import annotations

from tests.test_daemon_tick import fake_world  # noqa: F401  (fixture re-export)

from otto import control_plane_client, state
from otto.daemon import host_facts
from otto.daemon import tick as tick_mod


def test_paused_tick_still_publishes_heartbeat(fake_world, monkeypatch):
    captured = {}
    monkeypatch.setattr(control_plane_client, "post_heartbeat",
                        lambda **kw: captured.update(kw))
    monkeypatch.setattr(host_facts, "collect", lambda *_a, **_k: {
        "uptime_seconds": 1, "kernel": "test", "disk": {"root": {"pct": 50}},
        "git_head": "abc", "bootstrap_state": "active",
        "tmux_pane_count": 4, "claude_pids": 4, "env_vars": [],
    })

    # Pause the daemon, then tick.
    state.set_daemon_enabled(False)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    assert entry["paused"] is True
    # Heartbeat still went out, flagged as paused.
    assert captured, "paused tick must still call post_heartbeat"
    assert captured["daemon_enabled"] is False
    assert "disk" in captured
