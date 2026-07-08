"""Smoke test (workspace#166): zero Pushbullets on the happy path.

The acceptance criterion for the human-input-only audit is that a worker's
normal dispatch → complete → cooling → pending-verify → judge=clean-done →
idle cycle must produce zero ``push.push`` calls. This test wires a
recording fake for the canonical ``push_cmd.push`` entry point, exercises
the full lifecycle end-to-end (mirroring ``test_completion_verify_lifecycle``),
and asserts the recorder is empty.

Why a separate file rather than augmenting the lifecycle test: the
lifecycle test is concerned with state transitions; this test is concerned
with the side-effect contract. Keeping them apart means a future test
author who breaks the lifecycle gets a state-transition failure, while a
regression that adds a stray push gets the explicit zero-pushes failure.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from otto import config, gh, state, verify
from otto.commands import (
    complete as complete_cmd,
    dispatch as dispatch_mod,
    escalate_prompt as ep_mod,
    push as push_cmd,
    verify_completion as vc,
    worker_idle as wi_mod,
)
from otto.daemon.rules import stale_prompts


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "verify"


@pytest.fixture
def lifecycle_env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(config, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(
        vc, "COMPLETION_VERIFY_LOG", tmp_path / "runtime" / "completion-verify.jsonl",
    )
    monkeypatch.setattr(vc, "VERIFY_LOCK_DIR", tmp_path / "runtime")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(config, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")

    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "worker-kickoff.md").write_text(
        "Slot {{slot}} #{{issue_num}}: {{title}}",
    )
    monkeypatch.setattr(dispatch_mod, "KICKOFF_TEMPLATE", templates_dir / "worker-kickoff.md")

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="A")
    state.save(s)

    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: None)
    monkeypatch.setattr(gh, "issue_close", lambda *a, **kw: None)

    return tmp_path


def _install_transcript(claude_dir: Path, uuid: str, fixture: str) -> None:
    dest = claude_dir / f"{uuid}.jsonl"
    shutil.copyfile(FIXTURE_DIR / fixture, dest)


@pytest.fixture
def recording_push(monkeypatch):
    """Capture every call to ``push_cmd.push`` across all sites.

    Patches at the module-level entry point so tests fail fast if a new
    push site is added that bypasses the indirections (``vc._pushbullet``,
    ``checkpoint._push``, ``archive._safe_push``, etc.). ``TRANSIENT_NO_PUSH``
    short-circuits at the top of ``push.push`` and so is captured here too —
    that's intentional: we record *every* attempted push and assert the list
    is empty on the happy path.
    """
    captured: list[dict] = []

    def fake_push(*, message, title="Otto Input Needed",
                  by_pane="manager", reason):
        captured.append({
            "title": title, "message": message,
            "reason": reason, "by_pane": by_pane,
        })

    monkeypatch.setattr(push_cmd, "push", fake_push)
    return captured


def test_dispatch_complete_verify_clean_done_emits_zero_pushes(
    lifecycle_env, recording_push, monkeypatch,
):
    """The happy-path lifecycle (worker completes cleanly, judge says
    clean-done, slot releases) must NOT emit any ``push_cmd.push`` calls.

    Workspace#166 acceptance criterion: zero pushes on the happy path.
    """
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=173, issue_title="zero-push smoke",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "clean_done.jsonl")

    monkeypatch.setattr(gh, "issue_view", lambda n, **kw: {
        "title": "zero-push smoke",
        "body": (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n"
            "\n## Brief\nx\n"
        ),
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:repo:workspace"},
        ],
    })

    # Skip the actual archive/clear so we don't need GCS or backend pieces;
    # the production code calls archive_and_clear which has its own push
    # sites — those are tested separately with explicit reason assertions.
    from otto.commands import archive_and_clear as archive_mod
    monkeypatch.setattr(
        archive_mod, "archive_and_clear",
        lambda **kw: {"archive_status": "skipped", "clear_status": "skipped",
                      "issue_num": 173, "slot": "A", "release_path": kw.get("release_path"),
                      "archive_attempts": 0, "archive_error": None,
                      "gcs_jsonl_uri": None, "gcs_metadata_uri": None,
                      "clear_error": None},
    )

    # 1) otto complete → cooling.
    complete_cmd.complete(
        num=173, prs={"workspace": "acme/workspace#999"}, by_pane="A",
    )
    s = state.load()
    assert state.is_cooling(s, "A")

    # 2) Stop hook fires → cooling → pending-verify (skip the actual subprocess).
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", lambda slot: (True, None))
    wi_mod.process(slot=None, stdin_payload={"session_id": "claude-A-uuid"})
    s = state.load()
    assert state.is_pending_verify(s, "A")

    # 3) Judge returns clean-done → archive (mocked) → /clear (skipped) → idle.
    monkeypatch.setattr(verify, "judge", lambda **kw: verify.Verdict(
        decision="clean-done", reasoning="PR merged + cleanup ran",
        evidence_quote="Cleanup complete. Branch deleted, slot released.",
        duration_ms=42, model="claude-haiku-4-5",
    ))
    rc = vc.process("A")
    assert rc == 0

    # 4) Slot is now idle.
    s = state.load()
    assert s["active_workers"]["A"] is None

    # 5) THE assertion: no Pushbullets fired anywhere across the lifecycle.
    assert recording_push == [], (
        "Happy-path lifecycle must emit zero pushes. "
        f"Captured: {recording_push}"
    )


def test_stale_prompts_does_not_fire_during_cooling_window(
    lifecycle_env, monkeypatch,
):
    """Sub-task from issue#166: the daemon's stale-prompts rule must skip
    slots in cooling/pending_verify so the post-complete cooling window
    doesn't generate a "otto still paused" false positive.
    """
    tmp_path = lifecycle_env
    claude_dir = tmp_path / "claude"

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=173, issue_title="cooling-window",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    _install_transcript(claude_dir, "claude-A-uuid", "clean_done.jsonl")

    # Drop a stale escalated entry into the prompts log — this would
    # have fired a stale-prompt Pushbullet under the pre-#166 behavior.
    import datetime
    import json
    prompts_log = tmp_path / "runtime" / "prompts.jsonl"
    prompts_log.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=600)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    prompts_log.write_text(json.dumps({
        "ts": stale_ts,
        "slot": "A",
        "issue_num": 173,
        "fingerprint": "cooling-fp",
        "result": "escalated",
        "pane_tail": "Worker just finished its task.",
    }) + "\n")

    # Move the slot into cooling (the post-complete window).
    state.locked_update(lambda s_: state.set_cooling(s_, "A"))

    s = state.load()
    actions = stale_prompts.decide(
        prompts_log=prompts_log,
        previously_pushed=set(),
        threshold_seconds=300,
        current_state=s,
    )
    assert actions == [], (
        "stale-prompt rule must not fire on a slot in the cooling window."
    )


def test_stale_prompts_does_not_fire_during_verify_needs_attention(
    lifecycle_env, monkeypatch,
):
    """Workspace#182: the stale-prompts rule must skip slots whose judge
    has classified the session as needs-attention.

    verify-needs-attention is a sub-state of pending_verify
    (``record_verify_decision`` sets ``verify_decision="needs-attention"``
    but does NOT clear ``pending_verify``), so the existing
    ``is_pending_verify`` branch in ``_slots_with_lifecycle_idle`` already
    catches this case on current main. This test pins the invariant so a
    future refactor that splits needs-attention into its own state cannot
    silently drop coverage.
    """
    tmp_path = lifecycle_env

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=178, issue_title="needs-attention-window",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)

    # Drive the slot through cooling → pending-verify → judge=needs-attention.
    state.locked_update(lambda s_: state.set_cooling(s_, "A"))
    state.locked_update(lambda s_: state.set_pending_verify(s_, "A"))
    state.locked_update(lambda s_: state.record_verify_decision(
        s_, "A",
        decision="needs-attention",
        reasoning="judge flagged worker turn for human review",
        evidence_quote="...",
    ))

    import datetime
    import json
    prompts_log = tmp_path / "runtime" / "prompts.jsonl"
    prompts_log.parent.mkdir(parents=True, exist_ok=True)
    stale_ts = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=600)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    prompts_log.write_text(json.dumps({
        "ts": stale_ts,
        "slot": "A",
        "issue_num": 178,
        "fingerprint": "verify-needs-attention-fp",
        "result": "escalated",
        "pane_tail": "Worker just finished its task.",
    }) + "\n")

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "needs-attention"

    actions = stale_prompts.decide(
        prompts_log=prompts_log,
        previously_pushed=set(),
        threshold_seconds=300,
        current_state=s,
    )
    assert actions == [], (
        "stale-prompt rule must not fire on a slot in verify-needs-attention. "
        f"Got: {actions}"
    )


def test_escalate_prompt_does_not_push_during_cooling_or_pending_verify(
    lifecycle_env, recording_push, monkeypatch,
):
    """Workspace#185: the synchronous Notification hook is the parallel
    code path to the daemon stale-prompts rule. Both must skip slots in
    cooling/pending-verify. The recording_push fixture captures every
    ``push_cmd.push`` call across all sites — this test fires the hook
    twice during the lifecycle window with a non-safe-catalog prompt
    that would otherwise escalate, and asserts the recorder stays empty.
    """
    from unittest.mock import MagicMock
    tmp_path = lifecycle_env

    s = state.load()
    state.set_active_worker(
        s, "A", issue_num=185, issue_title="hook-zero-push",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)

    # Empty safe-prompts catalog → the prompt would otherwise escalate.
    catalog_path = tmp_path / "safe-prompts.yaml"
    catalog_path.write_text("version: 1\npatterns: []\n")

    monkeypatch.setattr(ep_mod, "PROMPTS_LOG_PATH", tmp_path / "runtime" / "prompts.jsonl")

    backend = MagicMock()
    backend.read_contents = MagicMock(return_value="Worker just finished its task.\n")
    backend.send_text = MagicMock()
    backend.submit_return = MagicMock()

    # 1) Cooling phase.
    state.locked_update(lambda s_: state.set_cooling(s_, "A"))
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=catalog_path, backend=backend, notification_type=None,
    )

    # 2) Pending-verify phase.
    state.locked_update(lambda s_: state.set_pending_verify(s_, "A"))
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=catalog_path, backend=backend, notification_type=None,
    )

    assert recording_push == [], (
        "Synchronous Notification hook must not push during cooling or "
        f"pending-verify. Captured: {recording_push}"
    )
