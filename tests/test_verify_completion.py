"""Tests for `otto verify-completion` (#99) — judge-application CLI."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from otto import config, state, verify
from otto.commands import verify_completion as vc


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "verify"


@pytest.fixture
def tmp_runtime(tmp_path, monkeypatch):
    """Redirect runtime + state paths to a tmp dir."""
    rt = tmp_path / "runtime"
    rt.mkdir()
    monkeypatch.setattr(state, "STATE_PATH", rt / "state.json")
    monkeypatch.setattr(vc, "COMPLETION_VERIFY_LOG", rt / "completion-verify.jsonl")
    monkeypatch.setattr(vc, "VERIFY_LOCK_DIR", rt)
    monkeypatch.setattr(config, "RUNTIME_DIR", rt)
    monkeypatch.setattr(config, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    (tmp_path / "claude").mkdir()
    return rt


@pytest.fixture
def pending_verify_slot(tmp_runtime, tmp_path):
    """Slot A in pending-verify state, with a transcript file in CLAUDE_PROJECT_DIR."""
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=99, issue_title="completion-verify",
        claude_session_uuid="test-uuid-A",
    )
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.save(s)
    # Drop a transcript into CLAUDE_PROJECT_DIR.
    transcript_dest = tmp_path / "claude" / "test-uuid-A.jsonl"
    transcript_dest.write_bytes((FIXTURE_DIR / "clean_done.jsonl").read_bytes())
    return s


@pytest.fixture
def mock_pushbullet(monkeypatch):
    pushes = []
    def fake_push(*, message, title, reason=None):
        pushes.append({"title": title, "message": message, "reason": reason})
    monkeypatch.setattr(vc, "_pushbullet", fake_push)
    return pushes


@pytest.fixture
def mock_judge(monkeypatch):
    """Returns a verdict-stub setter; tests configure it as needed."""
    box = {"value": None}
    def fake_judge(**kwargs):
        return box["value"]
    monkeypatch.setattr(verify, "judge", fake_judge)
    return box


def _read_log(rt: Path):
    p = rt / "completion-verify.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Decision matrix
# ---------------------------------------------------------------------------


def test_clean_done_releases_slot(tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet):
    mock_judge["value"] = verify.Verdict(
        decision="clean-done", reasoning="all done", evidence_quote="merged",
        duration_ms=100,
    )
    rc = vc.process("A")
    assert rc == 0

    s = state.load()
    assert s["active_workers"]["A"] is None
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "released-to-idle"
    assert mock_pushbullet == []


def test_needs_attention_escalates_and_keeps_slot(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="asked a Q",
        evidence_quote="should I bundle?",
        duration_ms=100,
    )
    rc = vc.process("A")
    assert rc == 0

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "needs-attention"
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "escalated"
    assert len(mock_pushbullet) == 1
    push = mock_pushbullet[0]
    assert "needs attention" in push["title"]
    assert "should I bundle?" in push["message"]
    assert "asked a Q" in push["message"]
    assert "otto advance-cooling A --force" in push["message"]


def test_ambiguous_first_attempt_requeues(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    mock_judge["value"] = verify.Verdict(
        decision="ambiguous", reasoning="mixed",
        evidence_quote="mixed signals", duration_ms=100,
    )
    vc.process("A")

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "ambiguous"
    assert s["active_workers"]["A"]["verify_attempts"] == 1
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "requeued"
    assert mock_pushbullet == []


def test_ambiguous_second_attempt_escalates(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    mock_judge["value"] = verify.Verdict(
        decision="ambiguous", reasoning="mixed",
        evidence_quote="mixed", duration_ms=100,
    )
    vc.process("A")  # first
    vc.process("A")  # second

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_attempts"] == 2
    log_entries = _read_log(tmp_runtime)
    assert log_entries[0]["action_taken"] == "requeued"
    assert log_entries[1]["action_taken"] == "escalated"
    assert len(mock_pushbullet) == 1
    assert "ambiguous" in mock_pushbullet[0]["title"]


# ---------------------------------------------------------------------------
# Failmode
# ---------------------------------------------------------------------------


def test_judge_error_failclosed_first_attempt_requeues(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """workspace#166: non-transient errors no longer push on first attempt.

    The daemon's verify_pending rule retries with exponential backoff up to
    OTTO_VERIFY_MAX_ATTEMPTS (default 5). Until the budget is exhausted we
    requeue silently — Alice should not be paged for recoverable transients.
    """
    monkeypatch.delenv("OTTO_VERIFY_FAILMODE", raising=False)
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="api failed", evidence_quote="",
        duration_ms=100, error="URLError",
    )
    vc.process("A")

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_attempts"] == 1
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "transient-error-requeued"
    assert mock_pushbullet == []


def test_judge_error_failclosed_pushes_after_budget_exhausted(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """workspace#166: failclosed pushes once after the retry budget runs out."""
    monkeypatch.delenv("OTTO_VERIFY_FAILMODE", raising=False)
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "3")
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="api failed", evidence_quote="",
        duration_ms=100, error="URLError",
    )
    # Budget = 3. First two attempts requeue silently; third exhausts the
    # budget and pushes once. Subsequent calls are deduped.
    for _ in range(4):
        vc.process("A")

    s = state.load()
    # Slot stays pending_verify in failclosed; only one push fires.
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_attempts"] >= 3
    assert len(mock_pushbullet) == 1
    push = mock_pushbullet[0]
    from otto.commands import push as push_cmd
    assert push["reason"] is push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES
    assert "budget exhausted" in push["title"]


def test_judge_error_failopen_first_attempt_requeues(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """workspace#166: failopen also requeues on first attempt; budget gates release."""
    monkeypatch.setenv("OTTO_VERIFY_FAILMODE", "open")
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="api failed", evidence_quote="",
        duration_ms=100, error="URLError",
    )
    vc.process("A")

    s = state.load()
    # Slot still pending_verify; not yet released as clean-done.
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_attempts"] == 1
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "transient-error-requeued"
    assert mock_pushbullet == []


def test_judge_error_failopen_releases_after_budget_exhausted(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """workspace#166: failopen releases as clean-done after budget exhaustion.

    The push still fires (with RESILIENT_FAILURE_AFTER_RETRIES) so Alice
    knows the judge was unavailable for ~30 min and the slot fell through to
    failopen — useful signal even though no manual action is required.
    """
    monkeypatch.setenv("OTTO_VERIFY_FAILMODE", "open")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "3")
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="api failed", evidence_quote="",
        duration_ms=100, error="URLError",
    )
    for _ in range(3):
        vc.process("A")

    s = state.load()
    # Slot released — failopen treats budget-exhausted error as clean-done.
    assert s["active_workers"]["A"] is None
    # Exactly one push at budget-exhaustion; subsequent retries are deduped
    # by the (issue, error-budget-exhausted) fingerprint.
    assert len(mock_pushbullet) == 1
    from otto.commands import push as push_cmd
    assert mock_pushbullet[0]["reason"] is push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES


def test_judge_error_missing_api_key_is_quiet(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """Stop-hook-fired verify in worker context can't see ANTHROPIC_API_KEY.

    The daemon-tick verify_pending rule retries from the daemon's own env
    (which has the key) within ~60s and succeeds. So the Stop-hook failure
    is self-healing and must NOT push — per the otto principle that pushes
    are reserved for cases where Alice's input is the only way forward.

    Workspace#446: it must also NOT write to ``runtime/log.jsonl``. The
    completion-verify.jsonl entry above is the forensic record; the
    journal-side log entry was deterministic mechanical noise that fired
    once per issue completion and crowded the manager check-in tail.
    """
    from otto import log
    journal = tmp_runtime / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)

    monkeypatch.delenv("OTTO_VERIFY_FAILMODE", raising=False)  # default failclosed
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="ANTHROPIC_API_KEY not set",
        evidence_quote="", duration_ms=100, error="missing-api-key",
    )
    vc.process("A")

    s = state.load()
    # Slot stays pending_verify so the daemon-tick retry path runs.
    assert state.is_pending_verify(s, "A")
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "transient-error-requeued"
    # NO pushbullet — that's the whole point.
    assert mock_pushbullet == []
    # Workspace#446: journal log.jsonl must be silent for the deterministic
    # missing-api-key transient. completion-verify.jsonl above is the
    # forensic record.
    assert not journal.exists() or journal.read_text() == ""


def test_judge_error_generic_transient_still_writes_journal(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """Workspace#446 only suppresses the deterministic missing-api-key
    transient. Generic transient errors (URLError, JSON parse, etc.) still
    write a journal entry so the manager tail can spot a real outage."""
    from otto import log
    journal = tmp_runtime / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)

    monkeypatch.delenv("OTTO_VERIFY_FAILMODE", raising=False)
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="api failed", evidence_quote="",
        duration_ms=100, error="URLError",
    )
    vc.process("A")

    journal_entries = [
        json.loads(line) for line in journal.read_text().splitlines() if line.strip()
    ]
    assert len(journal_entries) == 1
    assert journal_entries[0]["cmd"] == "verify-completion"
    assert journal_entries[0]["result"] == "transient-error-requeued"


# ---------------------------------------------------------------------------
# Disable kill-switch
# ---------------------------------------------------------------------------


def test_disable_releases_without_calling_judge(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "1")
    # Set judge to error so we'd notice if it were called.
    mock_judge["value"] = verify.Verdict(
        decision="error", reasoning="should not be called", evidence_quote="",
        duration_ms=0, error="X",
    )
    vc.process("A")
    s = state.load()
    assert s["active_workers"]["A"] is None
    [entry] = _read_log(tmp_runtime)
    assert entry["action_taken"] == "released-disabled"
    assert mock_pushbullet == []


# ---------------------------------------------------------------------------
# Misuse paths
# ---------------------------------------------------------------------------


def test_not_pending_verify_returns_1(tmp_runtime, monkeypatch):
    """Calling on an idle slot is a no-op with rc=1 (caller bug)."""
    s = state.empty_state()
    state.save(s)
    rc = vc.process("A")
    assert rc == 1
    [entry] = _read_log(tmp_runtime)
    assert entry["result"] == "not-pending-verify"


def test_dry_run_does_not_apply(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, capsys,
):
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="x", evidence_quote="y",
        duration_ms=10,
    )
    rc = vc.process("A", dry_run=True)
    assert rc == 0

    s = state.load()
    assert state.is_pending_verify(s, "A")
    # Decision NOT recorded (dry run).
    assert "verify_decision" not in s["active_workers"]["A"]
    assert mock_pushbullet == []
    out = capsys.readouterr().out
    assert "needs-attention" in out


# ---------------------------------------------------------------------------
# Per-slot lock
# ---------------------------------------------------------------------------


def test_concurrent_invocation_drops_second_call(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """Per-slot flock prevents Stop-hook + daemon-backstop double-judging."""
    mock_judge["value"] = verify.Verdict(
        decision="clean-done", reasoning="ok", evidence_quote="ok",
        duration_ms=10,
    )
    fh = vc._acquire_slot_lock("A")
    try:
        rc = vc.cli("A")
        assert rc == 0  # Second caller is a no-op (lock-busy is logged).
        # Slot still pending_verify because the first holder hasn't run.
        s = state.load()
        assert state.is_pending_verify(s, "A")
        log = _read_log(tmp_runtime)
        assert any(e.get("result") == "skipped-lock-busy" for e in log)
    finally:
        vc._release_slot_lock(fh)


# ---------------------------------------------------------------------------
# Issue #122: per-fingerprint Pushbullet dedup
# ---------------------------------------------------------------------------


def test_needs_attention_dedup_suppresses_second_push(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """Repeated `needs-attention` verdicts for the same (slot, issue) tuple
    push exactly once. Second invocation logs `deduped` and does NOT push.
    """
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="asked Q", evidence_quote="?",
        duration_ms=100,
    )
    vc.process("A")
    vc.process("A")  # second tick — same fingerprint

    assert len(mock_pushbullet) == 1
    log = _read_log(tmp_runtime)
    assert log[0]["action_taken"] == "escalated"
    assert log[1]["action_taken"] == "deduped"
    s = state.load()
    assert s["active_workers"]["A"]["verify_last_pushed_fingerprint"] == (
        "99:needs-attention"
    )


def test_decision_flip_resets_dedup(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """needs-attention → ambiguous (different fingerprint) → push fires again."""
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="asked Q", evidence_quote="?",
        duration_ms=100,
    )
    vc.process("A")  # push #1: needs-attention

    # Flip to ambiguous; need 2 attempts to escalate ambiguous (first is requeue).
    mock_judge["value"] = verify.Verdict(
        decision="ambiguous", reasoning="mixed", evidence_quote="mixed",
        duration_ms=100,
    )
    vc.process("A")  # requeued — no push
    vc.process("A")  # 2nd ambiguous → escalates → push #2 fires (different fp)

    assert len(mock_pushbullet) == 2
    s = state.load()
    assert s["active_workers"]["A"]["verify_last_pushed_fingerprint"] == (
        "99:ambiguous"
    )


def test_clear_active_worker_resets_dedup(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """When the slot is released and re-dispatched (PR merged), the fingerprint
    is gone — a fresh needs-attention on the new issue pushes."""
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="r", evidence_quote="q",
        duration_ms=100,
    )
    vc.process("A")
    assert len(mock_pushbullet) == 1

    # Force-release then re-dispatch a different issue to the same slot.
    s = state.load()
    state.clear_active_worker(s, "A")
    state.set_active_worker(
        s, "A", issue_num=200, issue_title="next",
        claude_session_uuid="test-uuid-A",  # reuse the fixture's transcript
    )
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.save(s)

    vc.process("A")  # different issue → fresh fingerprint → push fires
    assert len(mock_pushbullet) == 2


def test_failed_push_does_not_record_fingerprint(
    tmp_runtime, pending_verify_slot, mock_judge, monkeypatch,
):
    """If the Pushbullet API raises, fingerprint stays unset — next attempt
    can retry the push."""
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="r", evidence_quote="q",
        duration_ms=100,
    )

    def boom(**kwargs):
        raise RuntimeError("network down")
    monkeypatch.setattr(vc, "_pushbullet", boom)

    vc.process("A")
    s = state.load()
    assert "verify_last_pushed_fingerprint" not in s["active_workers"]["A"]
    log = _read_log(tmp_runtime)
    assert log[0]["action_taken"] == "escalated-push-failed"


# ---------------------------------------------------------------------------
# Workspace#210: completion-verify.jsonl records projected GCS archive URI
# ---------------------------------------------------------------------------


def test_verdict_log_records_projected_gcs_jsonl_uri_for_needs_attention(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """The projected URI must be written even on intermediate verdicts
    (where no upload happens) so the retro pattern-miner can join the
    verdict log to the eventual archive when force-release runs."""
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="r", evidence_quote="q",
        duration_ms=100,
    )
    vc.process("A")

    [entry] = _read_log(tmp_runtime)
    uri = entry["gcs_jsonl_uri"]
    assert uri is not None
    assert uri.startswith("gs://otto-archive/")
    assert uri.endswith("99-A-" + _expected_ts_for_filename(pending_verify_slot) + ".jsonl")


def test_verdict_log_records_projected_gcs_jsonl_uri_for_clean_done(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet, monkeypatch,
):
    """Clean-done writes the verdict log entry too; the URI must match
    where the actual upload landed."""
    mock_judge["value"] = verify.Verdict(
        decision="clean-done", reasoning="all done", evidence_quote="merged",
        duration_ms=100,
    )
    # Stub archive_and_clear so it doesn't try to gcloud-cp during the test.
    monkeypatch.setattr(
        vc.archive_mod, "archive_and_clear",
        lambda **kw: {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 1,
            "gcs_jsonl_uri": "gs://otto-archive/x.jsonl",
            "gcs_metadata_uri": "gs://otto-archive/x.metadata.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": "verify-clean-done",
            "slot": "A", "issue_num": 99,
        },
    )
    vc.process("A")

    [entry] = _read_log(tmp_runtime)
    assert entry["gcs_jsonl_uri"] is not None
    assert entry["gcs_jsonl_uri"].startswith("gs://otto-archive/")


def test_verdict_log_records_projected_gcs_jsonl_uri_stable_across_attempts(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    """Multiple verdicts for the same dispatch must all project the same
    URI — the path is keyed on dispatch_at, so a re-judge doesn't alter
    where the eventual archive lands."""
    mock_judge["value"] = verify.Verdict(
        decision="ambiguous", reasoning="mixed", evidence_quote="?",
        duration_ms=100,
    )
    vc.process("A")
    vc.process("A")

    log = _read_log(tmp_runtime)
    assert len(log) == 2
    assert log[0]["gcs_jsonl_uri"] == log[1]["gcs_jsonl_uri"]


def test_verdict_log_records_gcs_jsonl_uri_in_dry_run(
    tmp_runtime, pending_verify_slot, mock_judge, mock_pushbullet,
):
    mock_judge["value"] = verify.Verdict(
        decision="needs-attention", reasoning="r", evidence_quote="q",
        duration_ms=100,
    )
    vc.process("A", dry_run=True)
    [entry] = _read_log(tmp_runtime)
    assert "gcs_jsonl_uri" in entry
    assert entry["gcs_jsonl_uri"] is not None


def _expected_ts_for_filename(state_snapshot: dict) -> str:
    """Helper: pluck dispatch_at from the seeded state and convert it to
    the filesystem-safe form used in the GCS object name."""
    started_at = state_snapshot["active_workers"]["A"]["started_at"]
    return started_at.replace(":", "-")
