"""Issue-level dispatch race tests (workspace#208).

These complement ``test_state_concurrency.py``'s same-slot race coverage by
exercising the OTHER race the agent-mode=both world surfaces: two dispatchers
each picking a DIFFERENT idle slot but for the SAME issue number. Without
the issue-level claim guard, both kickoffs would land — one issue, two
worker panes, double-dispatch. With the guard inside ``_atomically_claim_slot``'s
flock'd mutator, exactly one claim survives.

Two flavours:

1. ``test_concurrent_dispatch_same_issue_different_slots`` — two threads, two
   idle slots A & B, both dispatch ``num=999``. Exactly one DispatchError;
   exactly one slot ends up holding the issue.

2. ``test_concurrent_dispatch_stress_issue_level`` — replay 1) 20× to catch
   low-probability scheduling losses.
"""
from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from otto import gh, log, state
from otto.commands import dispatch as dispatch_mod


def _setup_two_idle_slots(tmp_path, monkeypatch):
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
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.save_atomic(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": f"#{num}", "body": "", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch_mod, "_capture_claude_session_uuid", lambda *a, **k: "u")
    monkeypatch.setattr(dispatch_mod, "_wait_for_clear_marker", lambda **kw: True)


def test_concurrent_dispatch_same_issue_different_slots(tmp_path, monkeypatch):
    """Two dispatchers, same issue, different slots — exactly one wins."""
    _setup_two_idle_slots(tmp_path, monkeypatch)

    backend = MagicMock()
    errors: list[Exception] = []

    def go(slot: str) -> None:
        try:
            dispatch_mod.dispatch(num=999, slot=slot, backend=backend)
        except dispatch_mod.DispatchError as e:
            errors.append(e)

    t1 = threading.Thread(target=go, args=("A",))
    t2 = threading.Thread(target=go, args=("B",))
    t1.start(); t2.start(); t1.join(); t2.join()

    final = state.load()

    # Exactly one slot holds #999 (the one that won the flock).
    holders = [
        slot for slot in ("A", "B")
        if (final["active_workers"].get(slot) or {}).get("issue_num") == 999
    ]
    assert len(holders) == 1, (
        f"expected exactly one slot holding #999, got {holders}; "
        f"state: {final['active_workers']}"
    )

    # The other dispatcher raised.
    assert len(errors) == 1, (
        f"expected exactly one DispatchError (the loser of the race), "
        f"got {len(errors)}: {[str(e) for e in errors]}"
    )
    # And the error message is the issue-level guard, not the slot-level one.
    assert "already active on slot" in str(errors[0]), str(errors[0])
    # Sanity: the loser names the OTHER slot in its error (the one that won).
    winner = holders[0]
    assert f"slot {winner!r}" in str(errors[0]), (
        f"loser's error doesn't reference the winning slot {winner!r}: {errors[0]}"
    )


def test_dispatch_refuses_when_issue_already_active_no_race(tmp_path, monkeypatch):
    """Pre-loaded state with #999 on slot A; dispatching #999 to B raises."""
    _setup_two_idle_slots(tmp_path, monkeypatch)

    # Pre-claim slot A for #999 by direct state mutation (mimics the winning
    # half of the race having completed by the time the loser calls dispatch).
    def claim(s):
        state.set_active_worker(
            s, "A", issue_num=999, issue_title="#999",
            claude_session_uuid="u", kickoff_prompt_path=None,
        )
    state.locked_update(claim)

    backend = MagicMock()
    with pytest.raises(dispatch_mod.DispatchError) as excinfo:
        dispatch_mod.dispatch(num=999, slot="B", backend=backend)
    assert "already active on slot 'A'" in str(excinfo.value), str(excinfo.value)


def test_dispatch_no_slot_specified_also_guarded(tmp_path, monkeypatch):
    """`slot=None` (auto-pick) path must hit the same guard.

    Regression check: the guard is INSIDE the mutator after the auto-pick
    branch, so it must reject just as cleanly when the dispatcher didn't
    name a slot up front.
    """
    _setup_two_idle_slots(tmp_path, monkeypatch)

    def claim(s):
        state.set_active_worker(
            s, "A", issue_num=888, issue_title="#888",
            claude_session_uuid="u", kickoff_prompt_path=None,
        )
    state.locked_update(claim)

    backend = MagicMock()
    with pytest.raises(dispatch_mod.DispatchError) as excinfo:
        dispatch_mod.dispatch(num=888, slot=None, backend=backend)
    assert "already active on slot 'A'" in str(excinfo.value), str(excinfo.value)


@pytest.mark.parametrize("trial", range(20))
def test_concurrent_dispatch_stress_issue_level(tmp_path, monkeypatch, trial):
    """Replay the same-issue race 20× to catch scheduling-dependent losses."""
    test_concurrent_dispatch_same_issue_different_slots(tmp_path, monkeypatch)
