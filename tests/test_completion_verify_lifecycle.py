"""End-to-end lifecycle test for completion-verify (#99).

dispatch → otto complete → cooling → Stop hook → idle-pending-verify →
mocked judge returns clean-done → idle → next dispatch succeeds.

Lifecycle test mirrors test_strict_clear_cooling_lifecycle.py but adds
the new judge step. We stub the judge directly (no real Anthropic call,
no real subprocess) so the test is hermetic and fast.
"""
from __future__ import annotations

import shutil
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from otto import config, gh, state, verify
from otto.commands import (
    complete as complete_cmd,
    dispatch as dispatch_mod,
    verify_completion as vc,
    worker_idle as wi_mod,
)


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "verify"


@pytest.fixture
def lifecycle_env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(config, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(vc, "COMPLETION_VERIFY_LOG", tmp_path / "runtime" / "completion-verify.jsonl")
    monkeypatch.setattr(vc, "VERIFY_LOCK_DIR", tmp_path / "runtime")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(config, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")

    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "worker-kickoff.md").write_text("Slot {{slot}} #{{issue_num}}: {{title}}")
    monkeypatch.setattr(dispatch_mod, "KICKOFF_TEMPLATE", templates_dir / "worker-kickoff.md")

    # Pre-register slots.
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="A")
    state.save(s)

    # Avoid hitting GH from these tests.
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: None)
    monkeypatch.setattr(gh, "issue_close", lambda *a, **kw: None)

    return tmp_path


def _install_transcript(claude_dir: Path, uuid: str, fixture: str) -> Path:
    dest = claude_dir / f"{uuid}.jsonl"
    shutil.copyfile(FIXTURE_DIR / fixture, dest)
    return dest


def test_full_lifecycle_clean_done_releases_slot(
    lifecycle_env, monkeypatch,
):
    """Complete → cooling → Stop hook → pending-verify → judge clean-done → idle."""
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    # Slot A is already actively working on #99; install fixture transcript
    # for its claude session.
    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=99, issue_title="completion-verify",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "clean_done.jsonl")

    # 1) otto complete → cooling.
    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "completion-verify", "body": "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n## Brief\nx\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"},
                   {"name": "otto:repo:workspace"}],
    })
    complete_cmd.complete(
        num=99, prs={"workspace": "acme/workspace#103"}, by_pane="A",
    )
    s = state.load()
    assert state.is_cooling(s, "A")

    # 2) Stop hook fires → cooling → pending-verify (verify subprocess mocked
    #    out so we don't actually exec otto CLI).
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", lambda slot: (True, None))
    wi_mod.process(slot=None, stdin_payload={"session_id": "claude-A-uuid"})
    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert not state.is_cooling(s, "A")

    # 3) Run the judge synchronously (mocked clean-done verdict).
    monkeypatch.setattr(verify, "judge", lambda **kw: verify.Verdict(
        decision="clean-done", reasoning="PR merged + cleanup ran",
        evidence_quote="Cleanup complete. Branch deleted, slot released.",
        duration_ms=42, model="claude-haiku-4-5",
    ))
    rc = vc.process("A")
    assert rc == 0

    # 4) Slot is now fully idle; next dispatch could claim it.
    s = state.load()
    assert s["active_workers"]["A"] is None


def test_full_lifecycle_needs_attention_keeps_slot(
    lifecycle_env, monkeypatch,
):
    """Judge says needs-attention → slot stays in pending_verify, Pushbullet fires."""
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=99, issue_title="completion-verify",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "awaiting_input.jsonl")

    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "x", "body": "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n## Brief\nx\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"},
                   {"name": "otto:repo:workspace"}],
    })
    complete_cmd.complete(
        num=99, prs={"workspace": "acme/workspace#103"}, by_pane="A",
    )
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", lambda slot: (True, None))
    wi_mod.process(slot=None, stdin_payload={"session_id": "claude-A-uuid"})

    pushes = []
    monkeypatch.setattr(vc, "_pushbullet",
                        lambda *, message, title: pushes.append({"title": title, "message": message}))
    monkeypatch.setattr(verify, "judge", lambda **kw: verify.Verdict(
        decision="needs-attention",
        reasoning="worker is asking the user to choose between two PR strategies",
        evidence_quote="Which would you prefer? Let me know and I'll proceed.",
        duration_ms=42, model="claude-haiku-4-5",
    ))
    rc = vc.process("A")
    assert rc == 0

    # Slot is NOT released; Pushbullet was sent.
    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "needs-attention"
    assert len(pushes) == 1
    assert "needs attention" in pushes[0]["title"]
    assert "Let me know" in pushes[0]["message"]


def test_full_lifecycle_force_release_after_needs_attention(
    lifecycle_env, monkeypatch,
):
    """After a needs-attention verdict, `otto advance-cooling A --force`
    releases the slot to idle (the manual escape hatch)."""
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=99, issue_title="x",
        claude_session_uuid="claude-A-uuid",
    )
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.record_verify_decision(
        s, "A", decision="needs-attention", reasoning="r", evidence_quote="q",
    )
    state.save(s)

    # Simulate the human running `otto advance-cooling A --force`.
    def mutator(s):
        if state.is_cooling(s, "A"):
            state.clear_cooling(s, "A")
        elif state.is_pending_verify(s, "A"):
            state.clear_pending_verify(s, "A")
    state.locked_update(mutator)

    s = state.load()
    assert s["active_workers"]["A"] is None


def test_lifecycle_needs_attention_then_advance_cooling_archives_with_resolved_path(
    lifecycle_env, monkeypatch,
):
    """workspace#210: end-to-end — needs-attention verdict → human runs
    `otto advance-cooling A --force` → exactly one archive lands with
    release_path=verify-needs-attention-resolved.

    This is the e2e acceptance criterion: 'dispatch a worker that yields
    a needs-attention verdict, resolve via otto release --force, confirm
    exactly one archive lands in gs://otto-archive with
    release_path=verify-needs-attention-resolved.'

    We stub ``archive_and_clear`` so we don't shell out to gcloud, but
    the full path through `_cmd_advance_cooling` is exercised.
    """
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=210, issue_title="forensics test",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "awaiting_input.jsonl")

    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "forensics", "body": "## Repos affected\n- [ ] workspace — _x_\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"},
                   {"name": "otto:repo:workspace"}],
    })
    complete_cmd.complete(
        num=210, prs={"workspace": "acme/workspace#272"}, by_pane="A",
    )
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", lambda slot: (True, None))
    wi_mod.process(slot=None, stdin_payload={"session_id": "claude-A-uuid"})

    monkeypatch.setattr(vc, "_pushbullet", lambda **kw: None)
    monkeypatch.setattr(verify, "judge", lambda **kw: verify.Verdict(
        decision="needs-attention",
        reasoning="worker is asking the user a question",
        evidence_quote="Should I bundle?",
        duration_ms=42, model="claude-haiku-4-5",
    ))
    vc.process("A")
    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "needs-attention"

    # Now drive `otto advance-cooling A --force` end-to-end via the CLI handler.
    from otto.cli import _cmd_advance_cooling
    from otto.commands import archive_and_clear as archive_mod

    archive_calls = []

    def fake_archive_and_clear(**kwargs):
        archive_calls.append(kwargs)
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 1,
            "gcs_jsonl_uri": (
                f"gs://otto-archive/test/210-A.jsonl"
            ),
            "gcs_metadata_uri": (
                f"gs://otto-archive/test/210-A.metadata.json"
            ),
            "clear_status": "skipped", "clear_error": None,
            "release_path": kwargs.get("release_path"),
            "slot": kwargs.get("slot"), "issue_num": 210,
        }

    monkeypatch.setattr(archive_mod, "archive_and_clear", fake_archive_and_clear)

    class FakeArgs:
        slot = "A"
        force = True

    rc = _cmd_advance_cooling(FakeArgs())
    assert rc == 0

    # Exactly one archive call, tagged with the failed-verify forensics path.
    assert len(archive_calls) == 1, f"expected one archive, got {archive_calls!r}"
    assert archive_calls[0]["release_path"] == "verify-needs-attention-resolved"
    assert archive_calls[0]["slot"] == "A"

    # And the slot is now idle.
    s = state.load()
    assert s["active_workers"]["A"] is None


def test_lifecycle_repeated_needs_attention_then_advance_cooling_archives_once(
    lifecycle_env, monkeypatch,
):
    """workspace#210 dedup: a slot that cycles through multiple
    needs-attention verdicts before force-release archives exactly once
    on the final release event — not once per intermediate verdict."""
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=210, issue_title="dedup test",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "awaiting_input.jsonl")

    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "x", "body": "## Repos affected\n- [ ] workspace — _x_\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"},
                   {"name": "otto:repo:workspace"}],
    })
    complete_cmd.complete(
        num=210, prs={"workspace": "acme/workspace#272"}, by_pane="A",
    )
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", lambda slot: (True, None))
    wi_mod.process(slot=None, stdin_payload={"session_id": "claude-A-uuid"})

    monkeypatch.setattr(vc, "_pushbullet", lambda **kw: None)

    from otto.commands import archive_and_clear as archive_mod
    archive_calls = []
    monkeypatch.setattr(
        archive_mod, "archive_and_clear",
        lambda **kw: archive_calls.append(kw)
        or {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 1,
            "gcs_jsonl_uri": "gs://test/210-A.jsonl",
            "gcs_metadata_uri": "gs://test/210-A.metadata.json",
            "clear_status": "skipped", "clear_error": None,
            "release_path": kw.get("release_path"),
            "slot": kw.get("slot"), "issue_num": 210,
        },
    )

    # 3 consecutive needs-attention verdicts (worker keeps asking).
    monkeypatch.setattr(verify, "judge", lambda **kw: verify.Verdict(
        decision="needs-attention", reasoning="r", evidence_quote="q",
        duration_ms=42, model="claude-haiku-4-5",
    ))
    for _ in range(3):
        vc.process("A")

    # No archive yet — intermediate verdicts must not trigger upload.
    assert archive_calls == [], (
        f"intermediate verdicts archived {len(archive_calls)} times "
        "— archive should only fire on slot release"
    )

    # Now the human force-releases.
    from otto.cli import _cmd_advance_cooling

    class FakeArgs:
        slot = "A"
        force = True

    _cmd_advance_cooling(FakeArgs())

    # Exactly one archive — proves the dedup property even after 3
    # intermediate verdicts.
    assert len(archive_calls) == 1
    assert archive_calls[0]["release_path"] == "verify-needs-attention-resolved"
