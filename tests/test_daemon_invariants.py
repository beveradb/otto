"""Invariants: daemon respects --manual flag and pause; no-double-dispatch."""
from unittest.mock import MagicMock

from otto import gh, log, state
from otto.commands import dispatch as dispatch_cmd
from otto.daemon.actions import DispatchAction
from otto.daemon.rules import dispatch_to_idle


def test_manual_flagged_pane_not_in_dispatch_targets(tmp_path, monkeypatch):
    """Rule-level: a slot whose active worker has manual=True is treated as busy."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="C")
    state.set_active_worker(
        s, "A", issue_num=999, issue_title="t", claude_session_uuid="u",
    )
    state.mark_manual(s, "A", True)
    state.save_atomic(s)
    backlog = [{
        "number": 100,
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:priority:p2"},
        ],
        "createdAt": "2026-01-01",
    }]
    result = dispatch_to_idle.decide(
        state=state.load(),
        backlog=backlog,
        live_uuids={"U-A", "U-B", "U-C"},
        dispatch_enabled=True,
    )
    # B is idle so dispatch goes there; A is busy AND manual.
    assert result == [DispatchAction(slot="B", issue_num=100)]


def test_dispatch_with_manual_flag_marks_state(tmp_path, monkeypatch):
    """`otto dispatch --pane B --manual` sets active_workers[B].manual = True."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_cmd, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_cmd, "RUNTIME_DIR", tmp_path / "rt")

    templates = tmp_path / "tpl"
    templates.mkdir()
    (templates / "k.md").write_text("X")
    monkeypatch.setattr(dispatch_cmd, "KICKOFF_TEMPLATE", templates / "k.md")

    s = state.empty_state()
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.save_atomic(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "t", "body": "", "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"},
        ],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: None)
    monkeypatch.setattr(dispatch_cmd, "_capture_claude_session_uuid", lambda *a, **k: "u")
    # Issue #91: dispatch's /clear is now strict-blocking. Mock it to succeed
    # since this test isn't exercising the probe.
    monkeypatch.setattr(dispatch_cmd, "_clear_pane_and_wait", lambda **kw: True)

    backend = MagicMock()
    dispatch_cmd.dispatch(num=100, slot="B", backend=backend, manual=True)
    s2 = state.load()
    assert s2["active_workers"]["B"]["manual"] is True


def test_dispatch_without_manual_flag_does_not_mark(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_cmd, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_cmd, "RUNTIME_DIR", tmp_path / "rt")

    templates = tmp_path / "tpl"
    templates.mkdir()
    (templates / "k.md").write_text("X")
    monkeypatch.setattr(dispatch_cmd, "KICKOFF_TEMPLATE", templates / "k.md")

    s = state.empty_state()
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.save_atomic(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "t", "body": "", "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"},
        ],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: None)
    monkeypatch.setattr(dispatch_cmd, "_capture_claude_session_uuid", lambda *a, **k: "u")
    # Issue #91: dispatch's /clear is now strict-blocking. Mock it to succeed
    # since this test isn't exercising the probe.
    monkeypatch.setattr(dispatch_cmd, "_clear_pane_and_wait", lambda **kw: True)

    backend = MagicMock()
    dispatch_cmd.dispatch(num=100, slot="B", backend=backend)  # no manual=
    s2 = state.load()
    # absent or False — both acceptable; explicitly False is cleaner.
    assert not s2["active_workers"]["B"].get("manual")
