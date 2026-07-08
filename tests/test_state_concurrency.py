"""Concurrency tests for state.json mutations."""
import json
import threading

import pytest

from otto import state


def test_save_atomic_writes_via_rename(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    s["panes"]["A"] = {"iterm_session_uuid": "U-A", "name": "A", "registered_at": "now"}
    state.save_atomic(s)
    leftovers = list(tmp_path.glob("state.json.tmp.*"))
    assert leftovers == [], f"unexpected temp files: {leftovers}"
    assert (tmp_path / "state.json").exists()
    loaded = json.loads((tmp_path / "state.json").read_text())
    assert loaded["panes"]["A"]["iterm_session_uuid"] == "U-A"


def test_state_lock_serializes_writers(tmp_path, monkeypatch):
    """Two threads incrementing a counter via locked_update must not lose updates."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    s["counter"] = 0
    state.save_atomic(s)

    def increment_many(n: int) -> None:
        def bump(s):
            s["counter"] = s["counter"] + 1
        for _ in range(n):
            state.locked_update(bump)

    t1 = threading.Thread(target=increment_many, args=(50,))
    t2 = threading.Thread(target=increment_many, args=(50,))
    t1.start(); t2.start(); t1.join(); t2.join()
    final = state.load()
    assert final["counter"] == 100, f"lost updates: got {final['counter']}/100"


def test_concurrent_dispatch_to_same_slot_only_one_wins(tmp_path, monkeypatch):
    """Two dispatches to the same idle slot — exactly one wins, other raises."""
    from unittest.mock import MagicMock
    from otto import gh, log
    from otto.commands import dispatch as dispatch_mod

    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "k.md").write_text("Slot {{slot}} on #{{issue_num}}")
    monkeypatch.setattr(dispatch_mod, "KICKOFF_TEMPLATE", templates / "k.md")

    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.save_atomic(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": f"#{num}", "body": "", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch_mod, "_capture_claude_session_uuid", lambda *a, **k: "u")
    # Issue #69: dispatch now sends /clear before the kickoff. The readiness
    # probe would otherwise burn 15 s per attempt × 2 threads × 20 stress
    # trials. Short-circuit it for the concurrency-only assertion.
    monkeypatch.setattr(dispatch_mod, "_wait_for_clear_marker", lambda **kw: True)

    backend = MagicMock()
    errors: list[Exception] = []

    def go(num: int) -> None:
        try:
            dispatch_mod.dispatch(num=num, slot="A", backend=backend)
        except dispatch_mod.DispatchError as e:
            errors.append(e)

    t1 = threading.Thread(target=go, args=(700,))
    t2 = threading.Thread(target=go, args=(701,))
    t1.start(); t2.start(); t1.join(); t2.join()

    final = state.load()
    assert final["active_workers"]["A"] is not None
    assert final["active_workers"]["A"]["issue_num"] in (700, 701)
    assert len(errors) == 1, f"expected exactly one DispatchError, got {len(errors)}: {errors}"


@pytest.mark.parametrize("trial", range(20))
def test_concurrent_dispatch_stress(tmp_path, monkeypatch, trial):
    """Stress: replay the concurrent-dispatch test 20× to catch low-probability races."""
    test_concurrent_dispatch_to_same_slot_only_one_wins(tmp_path, monkeypatch)
