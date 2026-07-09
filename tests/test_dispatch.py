import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from otto.commands import dispatch


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    from otto import state, log
    from otto.commands import dispatch as dispatch_mod

    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")
    # Issue #69 — most dispatch tests don't care about the /clear readiness
    # probe and would otherwise pay the 15 s timeout. Stub the inner wait loop
    # only, so the real `_clear_pane_and_wait` still calls
    # `backend.send_text('/clear')` (visible to assertions) but resolves
    # immediately. Tests that want a fully fake /clear path patch
    # `_clear_pane_and_wait` itself (last-write-wins).
    monkeypatch.setattr(
        dispatch_mod, "_wait_for_clear_marker", lambda **kw: True,
    )

    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "worker-kickoff.md").write_text(
        "Slot {{slot}} working on #{{issue_num}}: {{title}}\n\nBrief: {{brief}}\n"
    )
    monkeypatch.setattr(dispatch_mod, "KICKOFF_TEMPLATE", templates_dir / "worker-kickoff.md")

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UUID-C", name="wfm-worker-C")
    state.save(s)

    return tmp_path


def test_dispatch_validates_state_label(fake_env, monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"}],
    })
    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError):
        dispatch.dispatch(num=712, slot="A", backend=backend)


def test_dispatch_picks_idle_pane_when_no_slot_specified(fake_env, monkeypatch):
    from otto import gh, state
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "Fix X", "body": "## Brief\nThe bug.\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "fake-uuid")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot=None, backend=backend)

    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 712
    assert s["active_workers"]["A"]["claude_session_uuid"] == "fake-uuid"
    # Two send_text calls: /clear (issue #69), then the kickoff.
    assert backend.send_text.call_count == 2
    assert backend.send_text.call_args_list[0][0] == ("UUID-A", "/clear")
    assert "Slot A working on #712" in backend.send_text.call_args_list[1][0][1]
    assert backend.focus_pane.called and backend.submit_return.called


def test_dispatch_aborts_and_reverts_on_unresolved_token(fake_env, monkeypatch):
    """Phase 4 fail-loud: an unset project token ({{APP_URL}}) aborts the
    dispatch AND reverts the slot claim so the worker isn't wedged."""
    from otto import gh, state
    tmpl = fake_env / "templates" / "worker-kickoff.md"
    tmpl.write_text("Slot {{slot}} on #{{issue_num}} — app {{APP_URL}}\n")  # APP_URL unset
    monkeypatch.setattr(dispatch, "PROJECT_VARS", {})
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError):
        dispatch.dispatch(num=712, slot="A", backend=backend)
    s = state.load()
    assert s["active_workers"]["A"] is None   # claim reverted


def test_dispatch_substitutes_template_variables(fake_env, monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "Fix X", "body": "## Repos affected\n- [ ] backend — _PR will go here once opened_\n\n## Brief\nThe bug.\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nN1\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "fake")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    sent_text = backend.send_text.call_args[0][1]
    assert "Slot A working on #712" in sent_text
    assert "Fix X" in sent_text
    assert "The bug." in sent_text


def test_dispatch_flips_label_after_send(fake_env, monkeypatch):
    from otto import gh
    captured = {"edit": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    def fake_edit(num, **kw):
        captured["edit"] = kw
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "fake")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    assert "otto:state:in-progress" in captured["edit"]["add_labels"]
    assert "otto:state:backlog" in captured["edit"]["remove_labels"]


def test_dispatch_no_idle_panes_errors(fake_env, monkeypatch):
    from otto import gh, state
    s = state.load()
    state.set_active_worker(s, "A", issue_num=1, issue_title="x", claude_session_uuid="u1")
    state.set_active_worker(s, "B", issue_num=2, issue_title="x", claude_session_uuid="u2")
    state.set_active_worker(s, "C", issue_num=3, issue_title="x", claude_session_uuid="u3")
    state.save(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })

    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError):
        dispatch.dispatch(num=712, slot=None, backend=backend)


# --- Issue #37: concurrent-safe UUID capture --------------------------------


def _write_jsonl(path: Path, *, body: str, mtime: float | None = None) -> None:
    """Helper: write a synthetic JSONL file and optionally backdate its mtime."""
    path.write_text(body)
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))


def test_capture_picks_only_file_containing_fingerprint(tmp_path, monkeypatch):
    """Layer C of #37: among multiple recent files, pick the one with the token."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    fingerprint = dispatch.fingerprint_marker("a" * 32)
    _write_jsonl(claude_dir / "other-1.jsonl", body='{"sessionId":"other-1","content":"unrelated"}')
    _write_jsonl(claude_dir / "winner.jsonl", body=f'{{"sessionId":"winner","content":"... {fingerprint} ..."}}')
    _write_jsonl(claude_dir / "other-2.jsonl", body='{"sessionId":"other-2","content":"also unrelated"}')

    uuid = dispatch._capture_claude_session_uuid(
        fingerprint=fingerprint,
        after=time.time() - 5,
        timeout=2.0,
    )
    assert uuid == "winner"


def test_capture_skips_old_files_before_after_threshold(tmp_path, monkeypatch):
    """Even if an old file contains the fingerprint (e.g. token reuse from a
    prior dispatch — vanishingly unlikely with UUID4 but defensive), older
    files are excluded by the mtime guard."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    fingerprint = dispatch.fingerprint_marker("b" * 32)
    old = claude_dir / "old-session.jsonl"
    _write_jsonl(old, body=f'{{"x": "{fingerprint}"}}', mtime=time.time() - 1000)
    after = time.time()
    new = claude_dir / "new-session.jsonl"
    _write_jsonl(new, body='{"x": "no fingerprint here"}')

    uuid = dispatch._capture_claude_session_uuid(
        fingerprint=fingerprint, after=after, timeout=1.0
    )
    # `new` doesn't contain the fingerprint and `old` is excluded by mtime —
    # so we must time out and return None, NOT pick the old file.
    assert uuid is None


def test_capture_returns_none_when_no_fingerprint_match(tmp_path, monkeypatch):
    """AC4 of #37: missing fingerprint must return None (caller surfaces error)."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    fingerprint = dispatch.fingerprint_marker("c" * 32)
    _write_jsonl(claude_dir / "session-1.jsonl", body='{"x": "no token"}')
    _write_jsonl(claude_dir / "session-2.jsonl", body='{"x": "still no token"}')

    uuid = dispatch._capture_claude_session_uuid(
        fingerprint=fingerprint,
        after=time.time() - 5,
        timeout=1.0,
    )
    assert uuid is None


def test_capture_concurrent_dispatch_disambiguation(tmp_path, monkeypatch):
    """Headline regression for #37: two concurrent dispatches each get their
    own UUID, NOT the globally most-recently-active one.

    Pre-fix this would fail: both calls would pick whichever file was touched
    last. Post-fix, each call resolves to the file containing its own
    fingerprint regardless of mtime ordering.
    """
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    after = time.time() - 1
    fp_a = dispatch.fingerprint_marker("a" * 32)
    fp_b = dispatch.fingerprint_marker("b" * 32)

    # Pane A's session file — contains A's token, mtime is OLDEST (so the
    # mtime-newest heuristic would have picked B's file even for A's lookup).
    _write_jsonl(claude_dir / "uuid-pane-A.jsonl", body=f'{{"x": "{fp_a}"}}', mtime=time.time() - 0.4)
    # Pane B's session file — contains B's token, mtime is NEWEST.
    _write_jsonl(claude_dir / "uuid-pane-B.jsonl", body=f'{{"x": "{fp_b}"}}')

    uuid_a = dispatch._capture_claude_session_uuid(fingerprint=fp_a, after=after, timeout=2.0)
    uuid_b = dispatch._capture_claude_session_uuid(fingerprint=fp_b, after=after, timeout=2.0)

    assert uuid_a == "uuid-pane-A", "pane A must resolve to A's file even though B's is newer"
    assert uuid_b == "uuid-pane-B"
    assert uuid_a != uuid_b


def test_capture_handles_large_files_via_tail_read(tmp_path, monkeypatch):
    """Token in tail of a multi-MB JSONL is still found (we tail-read 256 KB)."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    fingerprint = dispatch.fingerprint_marker("d" * 32)
    big = claude_dir / "long-running.jsonl"
    big.write_text(("x" * 100_000 + "\n") * 50 + f"\n{fingerprint}\n")  # ~5 MB, token at end
    uuid = dispatch._capture_claude_session_uuid(
        fingerprint=fingerprint, after=time.time() - 5, timeout=1.0
    )
    assert uuid == "long-running"


def test_dispatch_emits_token_in_kickoff_and_log(fake_env, monkeypatch):
    """End-to-end: dispatch generates a token, embeds it in the prompt sent to
    the backend, and records it in the log entry."""
    from otto import gh, log
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake-uuid")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    sent = backend.send_text.call_args[0][1]
    assert "<!-- wfm-dispatch-token: " in sent, "token marker should be embedded in kickoff"
    assert " -->" in sent

    entries = log.tail(n=5)
    last = entries[-1]
    assert last["cmd"] == "dispatch"
    assert "dispatch_token" in last["args"]
    assert len(last["args"]["dispatch_token"]) == 32  # UUID4.hex
    assert last["result"] == "ok"


def test_dispatch_warns_and_logs_failure_when_capture_returns_none(fake_env, monkeypatch, capsys):
    """AC4: capture failure → warning + log result='uuid_capture_failed', NOT silent."""
    from otto import gh, log, state
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: None)

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    err = capsys.readouterr().err
    assert "NOT captured" in err

    s = state.load()
    assert s["active_workers"]["A"]["claude_session_uuid"] is None

    last = log.tail(n=5)[-1]
    assert last["result"] == "uuid_capture_failed"


def test_dispatch_passes_matching_fingerprint_into_capture(fake_env, monkeypatch):
    """The token embedded in the kickoff and the fingerprint passed to the
    capture function must be the same — otherwise the capture can't possibly
    match. Guards against a future refactor splitting the two."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)

    captured: dict = {}

    def fake_capture(*, fingerprint, after, timeout=12.0):
        captured["fingerprint"] = fingerprint
        return "fake-uuid"

    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", fake_capture)

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    sent = backend.send_text.call_args[0][1]
    assert captured["fingerprint"] in sent, (
        "the fingerprint passed to capture must literally appear in the prompt sent to the pane"
    )


# --- Issue #69: /clear worker pane between dispatched tasks --------------------


def _make_clear_jsonl(path: Path, *, mtime: float | None = None) -> None:
    """Synthesise a fresh post-/clear JSONL whose head contains the marker."""
    body = (
        '{"type":"file-history-snapshot"}\n'
        '{"type":"attachment","timestamp":"2026-04-26T00:00:00.000Z",'
        '"attachment":{"hookName":"SessionStart:clear","hookEvent":"SessionStart"}}\n'
    )
    path.write_text(body)
    if mtime is not None:
        import os
        os.utime(path, (mtime, mtime))


def test_wait_for_clear_marker_detects_new_jsonl(tmp_path, monkeypatch):
    """First green: a brand-new file with the SessionStart:clear marker → True."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    snapshot: set[str] = set()
    after = time.time()
    _make_clear_jsonl(claude_dir / "new-session.jsonl")

    ok = dispatch._wait_for_clear_marker(
        snapshot=snapshot, after=after, prev_session_uuid=None,
        timeout=2.0, poll_interval=0.05,
    )
    assert ok is True


def test_wait_for_clear_marker_skips_files_in_pre_clear_snapshot(tmp_path, monkeypatch):
    """Files that existed BEFORE /clear are ignored — only newly-created files count."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    # File pre-existed and (defensively) had a SessionStart:clear from a prior /clear.
    _make_clear_jsonl(claude_dir / "old-cleared.jsonl")
    snapshot = {"old-cleared.jsonl"}
    after = time.time()

    ok = dispatch._wait_for_clear_marker(
        snapshot=snapshot, after=after, prev_session_uuid=None,
        timeout=0.5, poll_interval=0.05,
    )
    assert ok is False, "snapshot membership should win even if marker is present"


def test_wait_for_clear_marker_skips_prev_session_uuid_belt_and_braces(tmp_path, monkeypatch):
    """If the snapshot was taken too late and the prev session's frozen file got
    a stale SessionStart:clear from much earlier, the prev_session_uuid guard
    keeps us from picking it as proof of the current /clear."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    _make_clear_jsonl(claude_dir / "stale-prev.jsonl")  # has the marker
    snapshot: set[str] = set()  # snapshot missed it
    after = time.time()

    ok = dispatch._wait_for_clear_marker(
        snapshot=snapshot, after=after, prev_session_uuid="stale-prev",
        timeout=0.5, poll_interval=0.05,
    )
    assert ok is False


def test_wait_for_clear_marker_skips_old_mtime(tmp_path, monkeypatch):
    """Files modified well before our send time don't count as the new /clear."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    snapshot: set[str] = set()
    after = time.time()
    _make_clear_jsonl(claude_dir / "very-old.jsonl", mtime=after - 60.0)

    ok = dispatch._wait_for_clear_marker(
        snapshot=snapshot, after=after, prev_session_uuid=None,
        timeout=0.5, poll_interval=0.05,
    )
    assert ok is False


def test_wait_for_clear_marker_timeout_without_match(tmp_path, monkeypatch):
    """No matching new file → False after timeout."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    # A new file but WITHOUT the marker — should not satisfy.
    (claude_dir / "noisy.jsonl").write_text('{"type":"user","content":"hello"}\n')

    ok = dispatch._wait_for_clear_marker(
        snapshot=set(), after=time.time(), prev_session_uuid=None,
        timeout=0.4, poll_interval=0.05,
    )
    assert ok is False


def test_clear_pane_and_wait_sends_clear_then_polls(tmp_path, monkeypatch):
    """End-to-end helper: send_text('/clear') + submit_return + readiness probe."""
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch, "CLAUDE_PROJECT_DIR", claude_dir)

    backend = MagicMock()

    # Simulate Claude Code creating the new JSONL the moment we 'send' /clear.
    def fake_send_text(session_id, text):
        if text == "/clear":
            _make_clear_jsonl(claude_dir / "fresh.jsonl")
    backend.send_text.side_effect = fake_send_text

    ok = dispatch._clear_pane_and_wait(
        backend=backend, session_id="UUID-A",
        timeout=2.0, poll_interval=0.05,
    )

    assert ok is True
    backend.focus_pane.assert_called_once_with("UUID-A")
    backend.send_text.assert_called_once_with("UUID-A", "/clear")
    backend.submit_return.assert_called_once_with("UUID-A")


def test_dispatch_sends_clear_before_kickoff(fake_env, monkeypatch):
    """Headline regression for #69: /clear MUST precede the kickoff in the
    sequence of pane interactions, otherwise the kickoff lands in the
    not-yet-cleared session.

    `fake_env` already stubs `_wait_for_clear_marker` so the real
    `_clear_pane_and_wait` runs at full speed.
    """
    from otto import gh

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake-uuid")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    # Two send_text calls: first /clear, then the kickoff.
    calls = backend.send_text.call_args_list
    assert len(calls) == 2, f"expected 2 send_text calls, got {len(calls)}"
    assert calls[0][0] == ("UUID-A", "/clear"), calls[0]
    assert "wfm-dispatch-token" in calls[1][0][1], "second send_text should be the kickoff"

    # submit_return called twice as well — once after /clear, once after kickoff.
    assert backend.submit_return.call_count == 2


def test_dispatch_uses_panes_last_claude_session_uuid_as_prev(fake_env, monkeypatch):
    """The prev_session_uuid passed to /clear is read from
    ``panes[slot].last_claude_session_uuid`` — the field clear_active_worker
    persists on release."""
    from otto import gh, state

    # Seed the slot with a known last session uuid (as if a prior complete
    # auto-released it).
    s = state.load()
    s["panes"]["A"]["last_claude_session_uuid"] = "PREV-UUID-XYZ"
    state.save(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake-uuid")

    captured: dict = {}

    def fake_clear(*, backend, session_id, prev_session_uuid=None, timeout=15.0, poll_interval=0.3):
        captured["session_id"] = session_id
        captured["prev_session_uuid"] = prev_session_uuid
        return True
    monkeypatch.setattr(dispatch, "_clear_pane_and_wait", fake_clear)

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    assert captured["session_id"] == "UUID-A"
    assert captured["prev_session_uuid"] == "PREV-UUID-XYZ"


def test_dispatch_aborts_when_clear_probe_times_out(fake_env, monkeypatch):
    """Issue #91: a failed /clear readiness probe is now a HARD fail.

    The soft-fail-and-warn behavior introduced in #69 was wrong — sending a
    kickoff into an unconfirmed-cleared pane risks contaminating the new task
    with the prior task's context. With #91, dispatch raises DispatchError,
    reverts the claim (slot stays idle), and does NOT send the kickoff.
    """
    from otto import gh, state
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    issue_edit_calls: list = []
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: issue_edit_calls.append((a, kw)))
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake-uuid")
    monkeypatch.setattr(dispatch, "_clear_pane_and_wait", lambda **kw: False)

    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="/clear could not be confirmed"):
        dispatch.dispatch(num=712, slot="A", backend=backend)

    # Kickoff was NEVER sent.
    backend.send_text.assert_not_called()

    # State.json: slot A is reverted to idle (no claim persisted).
    s = state.load()
    assert s["active_workers"]["A"] is None

    # Issue label was NOT mutated (no transition to in-progress).
    assert not issue_edit_calls, (
        f"unexpected gh.issue_edit calls: {issue_edit_calls}"
    )


# workspace#207 — per-task autonomy gating in the kickoff template.


@pytest.fixture
def autonomy_env(fake_env, monkeypatch):
    """Extends fake_env with a kickoff template that contains the autonomy
    placeholders, so we can assert the right block lands in the right slot.
    """
    from otto.commands import dispatch as dispatch_mod

    template_path = dispatch_mod.KICKOFF_TEMPLATE
    template_path.write_text(
        "Slot {{slot}} on #{{issue_num}}\n"
        "Step 1 ends here.{{plan_review_block}}\n"
        "Step 2..\n"
        "Step 4 ends here.{{pr_review_block}}\n"
        "Step 5..\n"
    )
    return fake_env


def test_dispatch_no_autonomy_label_byte_identical_to_full(autonomy_env, monkeypatch):
    """No otto:autonomy:* label → both placeholders → empty string.
    Output is the template with placeholders gone but no STOP-block injected.
    """
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)
    sent = backend.send_text.call_args_list[1][0][1]

    assert "STOP HERE" not in sent
    assert "{{plan_review_block}}" not in sent
    assert "{{pr_review_block}}" not in sent


def test_dispatch_full_autonomy_byte_identical_to_no_label(autonomy_env, monkeypatch):
    """Explicit otto:autonomy:full → byte-identical to the no-label case."""
    from otto import gh
    no_label_labels = [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}]
    full_labels = no_label_labels + [{"name": "otto:autonomy:full"}]

    sends: list[str] = []

    def view_for(label_set):
        return lambda num, **kw: {
            "title": "T", "body": "## Brief\nB", "state": "OPEN",
            "labels": label_set,
        }

    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake")

    monkeypatch.setattr(gh, "issue_view", view_for(no_label_labels))
    backend1 = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend1)
    sends.append(backend1.send_text.call_args_list[1][0][1])

    # Reset the slot to idle so we can dispatch again.
    from otto import state as state_mod
    s = state_mod.load()
    s["active_workers"]["A"] = None
    state_mod.save(s)

    monkeypatch.setattr(gh, "issue_view", view_for(full_labels))
    backend2 = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend2)
    sends.append(backend2.send_text.call_args_list[1][0][1])

    # The two kickoff bodies must match up to the per-dispatch UUID token line.
    def strip_token(s):
        return "\n".join(
            line for line in s.splitlines()
            if "wfm-dispatch-token" not in line
        )
    assert strip_token(sends[0]) == strip_token(sends[1])


def test_dispatch_pr_review_required_injects_pr_block_only(autonomy_env, monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)
    sent = backend.send_text.call_args_list[1][0][1]

    # Step-4 STOP block is present; step-1 placeholder is empty.
    assert "STOP HERE for human review" in sent
    assert "autonomy = `pr-review-required`" in sent
    # The block lands in the step-4 slot, not the step-1 slot. The fixture
    # template puts "Step 1 ends here." on its own line; the pr_review block
    # follows "Step 4 ends here.".
    step4_idx = sent.index("Step 4 ends here.")
    step5_idx = sent.index("Step 5..")
    assert "STOP HERE for human review" in sent[step4_idx:step5_idx]


def test_dispatch_plan_review_required_injects_plan_block_only(autonomy_env, monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:autonomy:plan-review-required"},
        ],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda **kw: "fake")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)
    sent = backend.send_text.call_args_list[1][0][1]

    assert "autonomy = `plan-review-required`" in sent
    # Block lands in the step-1 slot.
    step1_idx = sent.index("Step 1 ends here.")
    step2_idx = sent.index("Step 2..")
    assert "STOP HERE for human review" in sent[step1_idx:step2_idx]


def test_dispatch_refuses_cooling_slot(fake_env, monkeypatch):
    """Issue #91: dispatching into a slot whose active_workers entry is in
    cooling state must raise with a clear error and leave state untouched.
    """
    from otto import gh, state
    # Seed: A is cooling on a prior issue.
    s = state.load()
    state.set_active_worker(s, "A", issue_num=99, issue_title="prior",
                            claude_session_uuid="prev-uuid")
    state.set_cooling(s, "A")
    state.save(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })

    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="cooling on prior #99"):
        dispatch.dispatch(num=712, slot="A", backend=backend)

    # State unchanged — A is still cooling on #99, not claimed for #712.
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 99
    assert s["active_workers"]["A"]["cooling"] is True

    # Backend never touched.
    backend.send_text.assert_not_called()


# --- workspace#443: pane title refresh + state.json overwrite atomicity -----


def test_dispatch_renames_pane_with_issue_num(fake_env, monkeypatch):
    """workspace#443 AC1: re-dispatching to a slot updates the tmux pane title.

    Pane titles otherwise drift to whatever Claude Code's TUI emitted via OSC
    during the previous kickoff (observed live: a slot working on #443 still
    showed an OSC-emitted title from a much earlier dispatch). Dispatch must
    call ``backend.rename_pane(session_id, "wfm-worker-{slot} #{num}")``
    after a successful claim so the moment-of-dispatch snapshot is correct.
    """
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "Fix X", "body": "## Brief\nThe bug.\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "fake-uuid")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    # rename_pane was called with the slot's session id and an issue-numbered title.
    backend.rename_pane.assert_called_once_with("UUID-A", "wfm-worker-A #712")

    # The rename happened before /clear was sent — so the title is correct from
    # the moment the slot is claimed, not after the kickoff has been processed.
    rename_when = backend.method_calls.index(
        ("rename_pane", ("UUID-A", "wfm-worker-A #712"), {})
    )
    clear_when = next(
        i for i, c in enumerate(backend.method_calls)
        if c[0] == "send_text" and c.args == ("UUID-A", "/clear")
    )
    assert rename_when < clear_when, (
        "rename_pane must be called before /clear so the pane title is "
        "refreshed even if the /clear readiness probe times out"
    )


def test_dispatch_overwrites_stale_active_workers_entry(fake_env, monkeypatch):
    """workspace#443 AC2/AC3: re-dispatch fully overwrites the active_workers
    entry with no leakage of prior cooling/verify fields.

    Pre-condition: the slot was previously released (cooling resolved →
    pending-verify resolved → active_workers[slot]=None), but ``panes[slot]``
    legitimately carries a ``last_claude_session_uuid`` from the prior session
    (preserved by ``state.clear_active_worker`` for issue #69's exclusion logic).
    Dispatching a new issue must produce a clean entry — no carry-over of
    ``cooling``, ``pending_verify``, ``verify_decision``, ``verify_attempts``,
    etc.
    """
    from otto import gh, state
    # Seed: A's pane registry carries a prior session UUID, but active_workers
    # is None (the post-cleanup state from which dispatch can claim).
    s = state.load()
    s["panes"]["A"]["last_claude_session_uuid"] = "prev-prev-uuid"
    s["active_workers"]["A"] = None
    state.save(s)

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "New Issue Title", "body": "## Brief\nNewer.\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "new-uuid")

    backend = MagicMock()
    dispatch.dispatch(num=999, slot="A", backend=backend)

    s = state.load()
    active = s["active_workers"]["A"]
    assert active is not None
    # Required new-dispatch fields, in their entirety.
    assert active["issue_num"] == 999
    assert active["issue_title"] == "New Issue Title"
    assert active["claude_session_uuid"] == "new-uuid"
    assert active["session_kind"] == "impl"
    # No stale fields from any prior (cooling / pending-verify / verify result).
    for stale_key in (
        "cooling", "cooling_started_at",
        "pending_verify", "pending_verify_started_at",
        "verify_decision", "verify_reasoning", "verify_evidence_quote",
        "verify_attempts", "verify_last_at", "verify_last_error",
        "verify_last_pushed_fingerprint",
        "manual",
    ):
        assert stale_key not in active, (
            f"prior-task field {stale_key!r} leaked into the new active_workers "
            f"entry — set_active_worker must replace the dict in full, not merge"
        )


def test_dispatch_continues_when_rename_pane_fails(fake_env, monkeypatch):
    """workspace#443: a rename_pane failure must NOT abort the dispatch.

    Pane title is decorative — the kickoff, label flip, and state mutation are
    the load-bearing parts. We wrap rename_pane in a try/except so a transient
    tmux/iTerm hiccup doesn't strand a worker mid-dispatch.
    """
    from otto import gh, state
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nB", "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}, {"name": "otto:assignee:alice"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)
    monkeypatch.setattr(dispatch, "_capture_claude_session_uuid", lambda *a, **k: "fake-uuid")

    backend = MagicMock()
    backend.rename_pane.side_effect = RuntimeError("transient tmux failure")

    # Must not raise — rename failure is non-fatal.
    dispatch.dispatch(num=712, slot="A", backend=backend)

    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 712
    assert s["active_workers"]["A"]["claude_session_uuid"] == "fake-uuid"
    # Kickoff still landed (send_text + submit_return ran).
    assert backend.send_text.call_count == 2  # /clear + kickoff
    assert backend.submit_return.called
