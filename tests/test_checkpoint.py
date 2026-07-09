"""Tests for wfm/commands/checkpoint.py — context-rotation flow.

Issue #70: when ctx_pct exceeds the threshold, send a checkpoint prompt to
the worker, wait for the file, validate, /clear, re-dispatch with a resume
kickoff that loads the checkpoint as ground truth.
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from otto import context, state
from otto.commands import checkpoint as cp


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


VALID_CHECKPOINT_BODY = """\
# Checkpoint: slot {slot}, issue #{issue}

<!-- wfm-checkpoint-version: 1 -->
<!-- wfm-checkpoint-token: {token} -->

## Done
- Implemented context.py module with read_context()
- Wired CONTEXT column into otto status

## Left
- Implement otto checkpoint command
- Wire daemon auto_checkpoint rule

## Decisions + rationale
- JSONL usage is exact ground truth — better than SDK tokenizer (the API itself counted these)
- Threshold default 70% — leaves 300k headroom on 1M Opus

## Open files / branches / PRs
- Worktree: /Users/alice/Projects/otto-workspace-issue-70-wfm-context-checkpoint-resume
- Branch: fix/issue-70-wfm-context-checkpoint-resume
- PRs opened: #75 (plan, merged), #76 (observability slice, merged)
- Files edited: .workflow-manager/wfm/context.py, .workflow-manager/wfm/commands/status.py

## Blockers / open questions
- None

## What NOT to redo
- The SDK tokenizer investigation — JSONL has exact usage, no need to call count_tokens
- The /clear plumbing — workspace#69 owns this
"""


def _checkpoint_body(*, slot, issue, token):
    return VALID_CHECKPOINT_BODY.format(slot=slot, issue=issue, token=token)


def _assistant_with_usage(used_tokens):
    """Build an assistant JSONL entry that yields ``used_tokens`` total."""
    return {
        "type": "assistant",
        "message": {
            "model": "claude-opus-4-7",
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": used_tokens,
                "output_tokens": 0,
            },
            "content": [{"type": "text", "text": "ok"}],
        },
    }


class FakeBackend:
    """Captures send_text / focus_pane / submit_return calls."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []

    def send_text(self, session_id, text):
        self.calls.append(("send_text", session_id, text))

    def focus_pane(self, session_id):
        self.calls.append(("focus_pane", session_id))

    def submit_return(self, session_id):
        self.calls.append(("submit_return", session_id))

    def live_session_uuids(self):  # for backend protocol completeness
        return {"UUID-A", "UUID-B", "UUID-C"}


@pytest.fixture
def cp_env(monkeypatch, tmp_path):
    """Wire up state, claude project dir, checkpoint dir, fake backend, fake gh."""
    from otto import gh as gh_mod
    from otto.commands import status as status_mod
    from otto.commands import tail as tail_mod
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(status_mod, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(status_mod, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(tail_mod, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(cp, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setenv("OTTO_CHECKPOINT_DIR", str(tmp_path / "checkpoints"))
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    monkeypatch.setenv("OTTO_CONTEXT_MAX_TOKENS", "1000000")
    (tmp_path / "claude").mkdir()
    (tmp_path / "checkpoints").mkdir()

    # Pretend the dispatch + send + push commands are no-ops; tests assert
    # the CALL not the side effect.
    dispatch_calls: list[dict] = []
    send_calls: list[dict] = []
    push_calls: list[dict] = []

    def fake_dispatch_resume(*, num, slot, checkpoint_path, backend, by_pane="manager"):
        dispatch_calls.append({
            "num": num, "slot": slot, "checkpoint_path": str(checkpoint_path),
            "by_pane": by_pane,
        })

    def fake_send_clear(*, slot, backend, by_pane="manager"):
        send_calls.append({"slot": slot, "by_pane": by_pane})

    def fake_push(*, message, title="Otto Input Needed", reason=None):
        push_calls.append({"message": message, "title": title, "reason": reason})

    monkeypatch.setattr(cp, "_dispatch_resume", fake_dispatch_resume)
    monkeypatch.setattr(cp, "_send_clear", fake_send_clear)
    monkeypatch.setattr(cp, "_push", fake_push)

    # Set up state with slot A active on #100, claude session UUID = "abc-123"
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.set_active_worker(s, "A", issue_num=100, issue_title="test issue",
                             claude_session_uuid="abc-123")
    state.save(s)

    return {
        "tmp_path": tmp_path,
        "claude_dir": tmp_path / "claude",
        "ckpt_dir": tmp_path / "checkpoints",
        "dispatch_calls": dispatch_calls,
        "send_calls": send_calls,
        "push_calls": push_calls,
        "backend": FakeBackend(),
    }


def _write_session(cp_env, *, used_tokens):
    """Write a fake JSONL with `used_tokens` as the most recent ctx total."""
    f = cp_env["claude_dir"] / "abc-123.jsonl"
    f.write_text(json.dumps(_assistant_with_usage(used_tokens)) + "\n")


# ---------------------------------------------------------------------------
# validate_checkpoint
# ---------------------------------------------------------------------------


def test_validate_checkpoint_accepts_valid_body():
    body = _checkpoint_body(slot="A", issue=100, token="TOKEN1")
    issues = cp.validate_checkpoint(
        body, expected_token="TOKEN1", expected_slot="A", expected_issue_num=100,
    )
    assert issues == []


def test_validate_checkpoint_rejects_missing_version_marker():
    body = _checkpoint_body(slot="A", issue=100, token="TOKEN1").replace(
        "<!-- wfm-checkpoint-version: 1 -->", ""
    )
    issues = cp.validate_checkpoint(body, expected_token="TOKEN1",
                                       expected_slot="A", expected_issue_num=100)
    assert any("version" in i for i in issues)


def test_validate_checkpoint_rejects_wrong_token():
    body = _checkpoint_body(slot="A", issue=100, token="WRONG")
    issues = cp.validate_checkpoint(body, expected_token="EXPECTED",
                                       expected_slot="A", expected_issue_num=100)
    assert any("token" in i for i in issues)


def test_validate_checkpoint_rejects_missing_section():
    body = _checkpoint_body(slot="A", issue=100, token="T").replace("## What NOT to redo", "")
    issues = cp.validate_checkpoint(body, expected_token="T",
                                       expected_slot="A", expected_issue_num=100)
    assert any("What NOT to redo" in i for i in issues)


def test_validate_checkpoint_rejects_too_small():
    issues = cp.validate_checkpoint("tiny", expected_token="T",
                                       expected_slot="A", expected_issue_num=100)
    assert any("too small" in i for i in issues)


def test_validate_checkpoint_rejects_too_large():
    body = "X" * 250_000
    issues = cp.validate_checkpoint(body, expected_token="T",
                                       expected_slot="A", expected_issue_num=100)
    assert any("too large" in i for i in issues)


# ---------------------------------------------------------------------------
# checkpoint() happy path
# ---------------------------------------------------------------------------


def test_checkpoint_happy_path(cp_env, monkeypatch):
    """Above threshold + valid file written: prompt sent, /clear issued,
    re-dispatch called with the checkpoint path, audit log entry written."""
    _write_session(cp_env, used_tokens=850_000)  # 85% > 70% threshold

    # Race the file-write: spawn a thread that watches for the prompt to be
    # sent (proxy: backend got submit_return), then writes the checkpoint.
    backend = cp_env["backend"]
    ckpt_path = cp_env["ckpt_dir"] / "wfm-checkpoint-A-100.md"

    def writer():
        # Wait for prompt to be sent
        for _ in range(50):
            if any(c[0] == "submit_return" for c in backend.calls):
                # Extract token from the prompt the backend received
                prompt = next(c[2] for c in backend.calls if c[0] == "send_text")
                # Token is on a line containing "Token (echo this back in the file verbatim):"
                import re
                m = re.search(r"Token \(echo this back in the file verbatim\):\*?\*? `([0-9a-f]+)`", prompt)
                token = m.group(1) if m else "MISSING"
                ckpt_path.write_text(_checkpoint_body(slot="A", issue=100, token=token))
                return
            time.sleep(0.01)

    t = threading.Thread(target=writer, daemon=True)
    t.start()

    monkeypatch.setenv("OTTO_CHECKPOINT_TIMEOUT_S", "5")
    cp.checkpoint(slot="A", backend=backend)

    t.join(timeout=2)

    # Prompt was sent
    assert any(c[0] == "send_text" for c in backend.calls)
    # /clear was issued
    assert cp_env["send_calls"] == [{"slot": "A", "by_pane": "manager"}]
    # Re-dispatch was called with the checkpoint path
    assert len(cp_env["dispatch_calls"]) == 1
    d = cp_env["dispatch_calls"][0]
    assert d["num"] == 100 and d["slot"] == "A"
    assert d["checkpoint_path"] == str(ckpt_path)


def test_checkpoint_below_threshold_refuses_without_force(cp_env):
    _write_session(cp_env, used_tokens=200_000)  # 20% << 70%
    with pytest.raises(cp.CheckpointError, match="below threshold"):
        cp.checkpoint(slot="A", backend=cp_env["backend"])
    # Nothing happened
    assert cp_env["dispatch_calls"] == []
    assert cp_env["send_calls"] == []


def test_checkpoint_below_threshold_proceeds_with_force(cp_env, monkeypatch):
    """--force lets you rotate proactively even when not over threshold."""
    _write_session(cp_env, used_tokens=200_000)
    backend = cp_env["backend"]
    ckpt_path = cp_env["ckpt_dir"] / "wfm-checkpoint-A-100.md"

    def writer():
        for _ in range(50):
            if any(c[0] == "submit_return" for c in backend.calls):
                prompt = next(c[2] for c in backend.calls if c[0] == "send_text")
                import re
                m = re.search(r"Token \(echo this back in the file verbatim\):\*?\*? `([0-9a-f]+)`", prompt)
                ckpt_path.write_text(_checkpoint_body(slot="A", issue=100, token=m.group(1)))
                return
            time.sleep(0.01)
    threading.Thread(target=writer, daemon=True).start()
    monkeypatch.setenv("OTTO_CHECKPOINT_TIMEOUT_S", "5")

    cp.checkpoint(slot="A", backend=backend, force=True)
    assert len(cp_env["dispatch_calls"]) == 1


def test_checkpoint_idle_slot_errors(cp_env):
    """Slot with no active worker errors cleanly."""
    with pytest.raises(cp.CheckpointError, match="no active worker"):
        cp.checkpoint(slot="B", backend=cp_env["backend"])


# ---------------------------------------------------------------------------
# Failure modes
# ---------------------------------------------------------------------------


def test_checkpoint_timeout_pushes_and_aborts(cp_env, monkeypatch):
    """File never appears: Pushbullet sent, no /clear, no re-dispatch."""
    _write_session(cp_env, used_tokens=850_000)
    monkeypatch.setenv("OTTO_CHECKPOINT_TIMEOUT_S", "1")  # short, no writer thread

    with pytest.raises(cp.CheckpointError, match="did not appear"):
        cp.checkpoint(slot="A", backend=cp_env["backend"])

    assert cp_env["send_calls"] == []  # no /clear
    assert cp_env["dispatch_calls"] == []
    assert len(cp_env["push_calls"]) == 1
    assert "checkpoint" in cp_env["push_calls"][0]["message"].lower()


def test_checkpoint_malformed_pushes_and_aborts(cp_env, monkeypatch):
    """File appears but missing required sections: Pushbullet, no /clear."""
    _write_session(cp_env, used_tokens=850_000)
    ckpt_path = cp_env["ckpt_dir"] / "wfm-checkpoint-A-100.md"

    backend = cp_env["backend"]
    def writer():
        for _ in range(50):
            if any(c[0] == "submit_return" for c in backend.calls):
                # Missing the version marker AND most sections
                ckpt_path.write_text("# garbage\n" + "x" * 300)
                return
            time.sleep(0.01)
    threading.Thread(target=writer, daemon=True).start()
    monkeypatch.setenv("OTTO_CHECKPOINT_TIMEOUT_S", "5")

    with pytest.raises(cp.CheckpointError, match="schema invalid|malformed"):
        cp.checkpoint(slot="A", backend=backend)

    assert cp_env["send_calls"] == []
    assert cp_env["dispatch_calls"] == []
    assert len(cp_env["push_calls"]) == 1


def test_checkpoint_recursion_guard(cp_env, monkeypatch):
    """If checkpoint_count is already at the cap, abort + Pushbullet + mark manual."""
    monkeypatch.setenv("OTTO_CHECKPOINT_MAX_RECURSIONS", "3")
    s = state.load()
    s["active_workers"]["A"]["checkpoint_count"] = 3
    state.save(s)
    _write_session(cp_env, used_tokens=850_000)

    with pytest.raises(cp.CheckpointError, match="max recursion|recursion"):
        cp.checkpoint(slot="A", backend=cp_env["backend"])

    # No prompt sent, no /clear, no re-dispatch
    assert cp_env["backend"].calls == []
    assert cp_env["send_calls"] == []
    assert cp_env["dispatch_calls"] == []
    # Pushbullet fired
    assert len(cp_env["push_calls"]) == 1
    # Slot marked manual
    s = state.load()
    assert s["active_workers"]["A"].get("manual") is True


def test_checkpoint_increments_counter_even_on_timeout(cp_env, monkeypatch):
    """A timed-out attempt still counts toward the recursion cap so we don't
    loop forever on a worker that ignores checkpoint requests."""
    monkeypatch.setenv("OTTO_CHECKPOINT_TIMEOUT_S", "1")
    _write_session(cp_env, used_tokens=850_000)

    with pytest.raises(cp.CheckpointError):
        cp.checkpoint(slot="A", backend=cp_env["backend"])

    s = state.load()
    assert s["active_workers"]["A"].get("checkpoint_count") == 1


# ---------------------------------------------------------------------------
# _dispatch_resume — the resume-kickoff path
# ---------------------------------------------------------------------------


def test_dispatch_resume_renders_resume_template_with_checkpoint_path(
    cp_env, monkeypatch, tmp_path,
):
    """The resume kickoff must mention the checkpoint path verbatim and use
    the resume template (not the standard worker-kickoff)."""
    from otto.commands import dispatch as dispatch_mod
    from otto import gh as gh_mod

    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")

    # Stub out gh + label edits — we're testing prompt rendering, not GH I/O.
    monkeypatch.setattr(
        gh_mod, "issue_view",
        lambda num, repo, fields=None: {
            "labels": [{"name": "otto:state:in-progress"}],
            "title": "test issue",
            "body": (
                "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
                "## Brief\nbrief text\n\n"
                "## Acceptance criteria\n- AC1\n- AC2\n\n"
                "## Notes / context\nnote text\n"
            ),
        },
    )
    monkeypatch.setattr(gh_mod, "issue_edit", lambda *a, **kw: None)

    # Stub UUID capture so we don't actually poll.
    monkeypatch.setattr(
        dispatch_mod, "_capture_claude_session_uuid",
        lambda fingerprint, after, timeout=12.0: "new-resumed-uuid",
    )

    # Phase 4 — the real resume template carries the six project tokens; supply
    # vars so they resolve (empty vars would fail the guard — see below).
    monkeypatch.setattr(cp, "PROJECT_VARS", {
        "PROJECT_NAME": "Acme", "APP_URL": "https://acme.example.com",
        "DEV_URL": "https://dev.acme.example.com", "TEST_COMMAND": "make test",
        "DEPLOY_STEP": "make deploy", "REPOS": "app",
    })

    backend = cp_env["backend"]
    ckpt_path = cp_env["ckpt_dir"] / "wfm-checkpoint-A-100.md"
    ckpt_path.write_text(_checkpoint_body(slot="A", issue=100, token="TOK"))

    # Use the REAL _dispatch_resume from cp module (un-monkeypatch).
    monkeypatch.setattr(cp, "_dispatch_resume", cp._real_dispatch_resume)

    cp._real_dispatch_resume(
        num=100, slot="A", checkpoint_path=ckpt_path, backend=backend,
        by_pane="manager",
    )

    # Backend received a send_text whose body uses the resume template
    sent = next(c[2] for c in backend.calls if c[0] == "send_text")
    assert "RESUMING" in sent
    assert "FIRST ACTION — load the checkpoint" in sent
    assert str(ckpt_path) in sent
    # And the standard issue brief is preserved
    assert "brief text" in sent
    assert "AC1" in sent
    # Phase 4: project vars filled; no unresolved {{token}} survives.
    assert "{{" not in sent
    assert "Acme" in sent

    # State gets the new claude_session_uuid
    s = state.load()
    assert s["active_workers"]["A"]["claude_session_uuid"] == "new-resumed-uuid"


def test_dispatch_resume_fails_loud_on_unresolved_token(cp_env, monkeypatch, tmp_path):
    """Phase 4: the resume kickoff must fail loud (not dispatch a corrupt
    prompt) if a project token has no value in config/profile vars. Surfaced as
    a CheckpointError (this module's error convention)."""
    from otto.commands import dispatch as dispatch_mod
    from otto import gh as gh_mod

    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(gh_mod, "issue_view", lambda num, repo, fields=None: {
        "labels": [{"name": "otto:state:in-progress"}],
        "title": "t",
        "body": "## Brief\nb\n",
    })
    monkeypatch.setattr(gh_mod, "issue_edit", lambda *a, **kw: None)
    monkeypatch.setattr(
        dispatch_mod, "_capture_claude_session_uuid",
        lambda fingerprint, after, timeout=12.0: "u",
    )
    monkeypatch.setattr(cp, "PROJECT_VARS", {})  # six project tokens unset

    backend = cp_env["backend"]
    ckpt_path = cp_env["ckpt_dir"] / "wfm-checkpoint-A-100.md"
    ckpt_path.write_text(_checkpoint_body(slot="A", issue=100, token="TOK"))
    monkeypatch.setattr(cp, "_dispatch_resume", cp._real_dispatch_resume)

    with pytest.raises(cp.CheckpointError):
        cp._real_dispatch_resume(
            num=100, slot="A", checkpoint_path=ckpt_path, backend=backend,
            by_pane="manager",
        )
