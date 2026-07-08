"""Daemon end-to-end: 3 sequential auto-dispatches, each clears the pane first.

Issue #69 acceptance criterion 4 — exercise the daemon's auto-dispatch path
(``apply_dispatch`` → ``dispatch_cmd.dispatch``) three times in a row across
freed slots and assert that each call routes through ``_clear_pane_and_wait``
before the kickoff. The Phase-2 daemon's safety as a long-running background
process depends on this invariant.
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def daemon_env(monkeypatch, tmp_path):
    """Same plumbing as test_dispatch.fake_env but applied to the apply layer."""
    from otto import state, log
    from otto.commands import dispatch as dispatch_mod
    from otto.daemon import apply as apply_mod

    # Issue #99: this lifecycle pre-dates the LLM-judge step. Disable the
    # judge so the Stop hook still transitions cooling → idle directly.
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "1")
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")
    # Fast-resolve the readiness probe so the test isn't paying a 15 s timeout
    # on every dispatch. The real `_clear_pane_and_wait` still runs and calls
    # `backend.send_text('/clear')`, which the assertions below count.
    monkeypatch.setattr(dispatch_mod, "_wait_for_clear_marker", lambda **kw: True)
    # Avoid the JSONL polling for the kickoff token too — we don't write fake
    # JSONLs in this test.
    monkeypatch.setattr(
        dispatch_mod, "_capture_claude_session_uuid",
        lambda **kw: f"fake-session-{kw['fingerprint'][-8:]}",
    )

    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "worker-kickoff.md").write_text(
        "Slot {{slot}} #{{issue_num}}: {{title}}"
    )
    monkeypatch.setattr(dispatch_mod, "KICKOFF_TEMPLATE", templates_dir / "worker-kickoff.md")

    # Force apply_dispatch to use a controllable backend mock instead of the
    # real iTerm2 backend (which would try to talk to AppleScript).
    backend = MagicMock()
    monkeypatch.setattr(apply_mod, "detect_backend", lambda: backend)

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="U-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="wfm-worker-C")
    state.save(s)

    return {"backend": backend, "tmp_path": tmp_path}


def _stub_gh_for_issue(monkeypatch, num: int, title: str = "T") -> None:
    """Make `gh.issue_view`/`issue_edit` answer for one specific issue number."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": title, "body": f"## Brief\n#{n}\n", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda n, **kw: None)


def test_three_sequential_auto_dispatches_each_clear_pane_first(daemon_env, monkeypatch):
    """Phase-2 daemon safety guarantee: every auto-dispatch must `/clear` the
    pane before the kickoff. Three sequential dispatches across the same slot
    should yield three distinct `/clear` + kickoff pairs in send_text order.
    """
    from otto import state
    from otto.commands import complete as complete_cmd
    from otto.daemon import actions, apply

    backend: MagicMock = daemon_env["backend"]

    # GitHub stub answers for all issues uniformly; the loop below dispatches
    # 100, 101, 102 in turn.
    _stub_gh_for_issue(monkeypatch, num=0)

    # Auto-release simulation: after each dispatch, complete the issue so the
    # slot frees. We patch only the GH side; state mutations go through the
    # real `complete` path so `last_claude_session_uuid` plumbing exercises.
    from otto import gh
    def _complete_friendly_view(n, **kw):
        return {
            "title": "T",
            "body": "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n## Brief\nB\n",
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
        }

    for issue_num in (100, 101, 102):
        # Fresh dispatch GH stub
        monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
            "title": f"Task #{n}", "body": "## Brief\nB", "state": "OPEN",
            "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
        })
        monkeypatch.setattr(gh, "issue_edit", lambda n, **kw: None)

        # Daemon dispatches via the apply layer. Issue #149: apply_dispatch
        # now also returns the resolved kind ("impl" for backlog issues).
        result = apply.apply(actions.DispatchAction(slot="A", issue_num=issue_num))
        assert result == {"status": "ok", "kind": "impl"}

        # Simulate complete + auto-release (ships single workspace PR).
        monkeypatch.setattr(gh, "issue_view", _complete_friendly_view)
        monkeypatch.setattr(gh, "issue_close", lambda n, **kw: None)
        monkeypatch.setattr(gh, "issue_edit", lambda n, **kw: None)
        complete_cmd.complete(
            num=issue_num,
            prs={"workspace": f"acme/workspace#{900 + issue_num}"},
            by_pane="A",
        )

        # Issue #91: complete now transitions to cooling (not idle). Simulate
        # the Stop hook firing: otto worker-idle resolves cooling → idle. The
        # daemon's normal flow does this implicitly when the worker pane stops
        # firing turns; we trigger it explicitly here for the test.
        from otto.commands import worker_idle as wi_mod
        from otto import state as state_mod
        # Reload state to get the current claude_session_uuid (set by dispatch).
        cur_state = state_mod.load()
        cuuid = cur_state["active_workers"]["A"]["claude_session_uuid"]
        wi_mod.process(slot=None, stdin_payload={"session_id": cuuid})

        # The slot must be released, ready for the next dispatch.
        s = state.load()
        assert s["active_workers"]["A"] is None, (
            f"after dispatch+complete+Stop-hook of #{issue_num}, slot A should be free"
        )

    # Three dispatches × (1 /clear + 1 kickoff) = 6 send_text calls.
    calls = backend.send_text.call_args_list
    assert len(calls) == 6, f"expected 6 send_text calls, got {len(calls)}: {calls}"

    # Even-indexed calls are /clear, odd-indexed are kickoffs.
    for i in (0, 2, 4):
        assert calls[i][0] == ("U-A", "/clear"), (
            f"dispatch {i//2 + 1}: expected /clear at call {i}, got {calls[i][0]}"
        )
    for i, expected_issue in zip((1, 3, 5), (100, 101, 102)):
        kickoff_text = calls[i][0][1]
        assert f"#{expected_issue}" in kickoff_text, (
            f"dispatch {i//2 + 1}: kickoff for #{expected_issue} missing from {kickoff_text!r}"
        )
        assert "wfm-dispatch-token" in kickoff_text


def test_second_dispatch_passes_first_dispatchs_session_uuid_as_prev(daemon_env, monkeypatch):
    """The second auto-dispatch must thread the FIRST dispatch's
    claude_session_uuid into the /clear probe as ``prev_session_uuid`` so the
    probe can ignore the now-frozen old JSONL.

    Without `clear_active_worker` persisting the session UUID through release,
    the second dispatch would have no way to recover this — the kickoff token
    would still find the right new file, but the readiness probe would either
    stall or false-positive on stale data.
    """
    from otto import gh, state
    from otto.commands import complete as complete_cmd, dispatch as dispatch_mod
    from otto.daemon import actions, apply

    captured_prev: list[str | None] = []

    real_clear = dispatch_mod._clear_pane_and_wait

    def spy_clear(**kw):
        captured_prev.append(kw.get("prev_session_uuid"))
        return real_clear(**kw)

    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", spy_clear)

    # Each dispatch fixes a known session UUID so we can assert the second one
    # sees the first's value.
    fixed_uuids = iter(["SESSION-FIRST", "SESSION-SECOND"])
    monkeypatch.setattr(
        dispatch_mod, "_capture_claude_session_uuid", lambda **kw: next(fixed_uuids),
    )

    # First dispatch.
    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "First", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda n, **kw: None)
    apply.apply(actions.DispatchAction(slot="B", issue_num=200))

    # Complete -> cooling (issue #91).
    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "First",
        "body": "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n## Brief\nB\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}],
    })
    monkeypatch.setattr(gh, "issue_close", lambda n, **kw: None)
    complete_cmd.complete(
        num=200, prs={"workspace": "acme/workspace#900"}, by_pane="B",
    )

    # Issue #91: complete sets cooling. Simulate Stop hook to advance to idle.
    from otto.commands import worker_idle as wi_mod
    wi_mod.process(slot=None, stdin_payload={"session_id": "SESSION-FIRST"})

    s = state.load()
    assert s["panes"]["B"]["last_claude_session_uuid"] == "SESSION-FIRST"

    # Second dispatch into the now-free slot.
    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "Second", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda n, **kw: None)
    apply.apply(actions.DispatchAction(slot="B", issue_num=201))

    # Two `_clear_pane_and_wait` calls; the SECOND one received SESSION-FIRST.
    assert len(captured_prev) == 2
    assert captured_prev[0] is None, "first ever dispatch has no prior session"
    assert captured_prev[1] == "SESSION-FIRST", (
        "second dispatch must inherit the first's UUID via panes[B].last_claude_session_uuid"
    )
