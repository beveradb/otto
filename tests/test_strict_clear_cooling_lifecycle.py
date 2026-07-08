"""Integration test for the full strict-clear + cooling lifecycle (issue #91).

Exercises the regression scenario the AC names:

  dispatch task A → otto complete → assert slot transitions to cooling
  → otto dispatch <new> --pane <slot> refuses while cooling
  → Stop hook fires → slot transitions to idle
  → dispatch then succeeds

Plus the failure-mode scenario:

  /clear probe always times out → dispatch fails after the (single, short)
  attempt → state.json untouched → no kickoff sent → no labels mutated.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from otto import gh, state
from otto.commands import complete, dispatch
from otto.commands import worker_idle as wi_mod


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    # Issue #99: this lifecycle test predates the LLM-judge step. Disable the
    # judge so the Stop hook still transitions cooling → idle directly, matching
    # the original #91 flow this test was written for. The new lifecycle (with
    # the judge step) is covered by tests/test_verify_completion.py.
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "1")
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="iterm-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="iterm-C", name="C")
    state.save(s)
    # Capture issue_edit calls
    edits = []
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: edits.append((a, kw)))
    monkeypatch.setattr(gh, "issue_close", lambda *a, **kw: None)
    return tmp_path, edits


def _fake_issue_view(*, num: int, title: str, body: str, label_state: str):
    return {
        "title": title,
        "body": body,
        "state": "OPEN" if label_state != "done" else "CLOSED",
        "labels": [
            {"name": f"otto:state:{label_state}"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:repo:workspace"},
        ],
    }


# ---------------------------------------------------------------------------
# Regression test (full lifecycle)
# ---------------------------------------------------------------------------


def test_full_lifecycle_dispatch_complete_stop_dispatch(fake_env, monkeypatch):
    tmp_path, edits = fake_env

    # Stub dispatch's /clear + capture to succeed.
    monkeypatch.setattr(dispatch, "_clear_pane_and_wait", lambda **kw: True)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid",
                        lambda **kw: "claude-uuid-task1")

    # ---- Dispatch task #100 to slot A ----
    body_100 = (
        "## Repos affected\n- [ ] workspace\n\n"
        "## Brief\nTask 1\n\n"
        "## Acceptance criteria\n- AC1\n"
    )
    monkeypatch.setattr(gh, "issue_view",
                        lambda num, **kw: _fake_issue_view(num=num, title="Task 1",
                                                           body=body_100, label_state="backlog"))
    backend = MagicMock()
    dispatch.dispatch(num=100, slot="A", backend=backend)

    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 100
    assert s["active_workers"]["A"]["claude_session_uuid"] == "claude-uuid-task1"
    assert not state.is_cooling(s, "A")

    # ---- otto complete (all repos checked) → slot A goes to cooling ----
    body_100_done = (
        "## Repos affected\n- [x] workspace — acme/workspace#1001\n\n"
        "## Brief\nTask 1\n\n"
        "## Acceptance criteria\n- AC1\n"
    )

    def issue_view_after_complete(num, **kw):
        # When complete reads the body it's still in-progress; after complete writes
        # back, subsequent reads see the closed state. We just return the pre-write
        # view since complete handles the body update internally.
        return _fake_issue_view(num=num, title="Task 1", body=body_100_done,
                                label_state="in-progress")
    monkeypatch.setattr(gh, "issue_view", issue_view_after_complete)

    complete.complete(
        num=100,
        prs={"workspace": "acme/workspace#1001"},
        by_pane="A",
    )

    s = state.load()
    assert state.is_cooling(s, "A"), (
        "after otto complete, slot A must be cooling (issue #91)"
    )
    assert s["active_workers"]["A"]["issue_num"] == 100  # history retained

    # ---- Try to dispatch a NEW task to A while cooling — must refuse ----
    body_200 = (
        "## Repos affected\n- [ ] workspace\n\n"
        "## Brief\nTask 2\n\n"
        "## Acceptance criteria\n- AC1\n"
    )
    monkeypatch.setattr(gh, "issue_view",
                        lambda num, **kw: _fake_issue_view(num=num, title="Task 2",
                                                           body=body_200, label_state="backlog"))
    with pytest.raises(dispatch.DispatchError, match="cooling on prior #100"):
        dispatch.dispatch(num=200, slot="A", backend=backend)

    # State.json: A is still cooling on #100, NOT claimed for #200.
    s = state.load()
    assert state.is_cooling(s, "A")
    assert s["active_workers"]["A"]["issue_num"] == 100

    # ---- Stop hook fires → otto worker-idle resolves cooling ----
    payload = {"session_id": "claude-uuid-task1"}
    wi_mod.process(slot=None, stdin_payload=payload)
    s = state.load()
    assert s["active_workers"]["A"] is None, (
        "Stop hook must transition cooling → idle (issue #91)"
    )

    # ---- Now dispatch task #200 to A — should succeed ----
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid",
                        lambda **kw: "claude-uuid-task2")
    backend.reset_mock()

    # Patch quiet-buffer check: prev_session_uuid points at a JSONL that doesn't
    # exist in the test's CLAUDE_PROJECT_DIR, so the buffer guard sees no
    # mtime → returns silently. Good.
    dispatch.dispatch(num=200, slot="A", backend=backend)

    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 200
    assert s["active_workers"]["A"]["claude_session_uuid"] == "claude-uuid-task2"
    assert not state.is_cooling(s, "A")


# ---------------------------------------------------------------------------
# Failure-mode test (/clear probe never lands)
# ---------------------------------------------------------------------------


def test_clear_failure_aborts_dispatch_and_leaves_state_untouched(fake_env, monkeypatch):
    """AC: simulate /clear that never lands. Dispatch must fail; state.json
    must NOT mark the slot as in-progress; no kickoff written; no GH labels
    mutated.
    """
    tmp_path, edits = fake_env

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: _fake_issue_view(
        num=num, title="X", body="## Brief\nB\n## Repos affected\n- [ ] workspace",
        label_state="backlog",
    ))
    # Force probe to always time out.
    monkeypatch.setattr(dispatch, "_clear_pane_and_wait", lambda **kw: False)

    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="/clear could not be confirmed"):
        dispatch.dispatch(num=712, slot="A", backend=backend)

    # State.json: slot A still idle.
    s = state.load()
    assert s["active_workers"]["A"] is None

    # Backend.send_text never called for the kickoff.
    backend.send_text.assert_not_called()

    # gh.issue_edit was NOT called (no in-progress label transition).
    assert not edits, f"unexpected gh.issue_edit calls: {edits}"
