"""Tests for `otto pane forget` — clears slot from registry + active worker."""
import pytest

from otto import state
from otto.commands import pane


def test_forget_clears_pane_and_active_worker(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.set_active_worker(s, "A", issue_num=100, issue_title="t", claude_session_uuid="u")
    state.save_atomic(s)
    pane.forget(slot="A")
    s2 = state.load()
    assert "A" not in s2["panes"]
    assert s2["active_workers"]["A"] is None


def test_forget_unknown_slot_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.save_atomic(s)
    with pytest.raises(pane.PaneError):
        pane.forget(slot="Z")


def test_forget_already_unregistered_is_idempotent(tmp_path, monkeypatch):
    """Calling forget on a slot that has no pane registered should not raise."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.save_atomic(s)
    pane.forget(slot="B")  # B not registered
    s2 = state.load()
    assert "B" not in s2["panes"]
    assert s2["active_workers"]["B"] is None
