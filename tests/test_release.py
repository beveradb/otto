import pytest

from otto import state
from otto.commands import release


def _seed(slot: str | None = None, *, issue_num: int = 712) -> None:
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UB", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UC", name="wfm-worker-C")
    if slot is not None:
        state.set_active_worker(
            s, slot,
            issue_num=issue_num,
            issue_title="X",
            claude_session_uuid=None,
        )
    state.save(s)


def test_release_unknown_slot_errors():
    _seed()
    with pytest.raises(release.ReleaseError):
        release.release(slot="Z")


def test_release_already_idle_is_noop(capsys):
    _seed()
    release.release(slot="A")
    s = state.load()
    assert s["active_workers"]["A"] is None
    err = capsys.readouterr().err
    assert "already idle" in err


def test_release_busy_without_force_errors():
    _seed("A", issue_num=712)
    with pytest.raises(release.ReleaseError) as exc:
        release.release(slot="A")
    assert "712" in str(exc.value)
    # Slot still busy.
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 712


def test_release_busy_with_force_clears_slot():
    _seed("A", issue_num=712)
    release.release(slot="A", force=True)
    s = state.load()
    assert s["active_workers"]["A"] is None
    # Pane registry untouched.
    assert s["panes"]["A"]["iterm_session_uuid"] == "UA"


def test_release_does_not_touch_other_slots():
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UB", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UC", name="wfm-worker-C")
    state.set_active_worker(s, "A", issue_num=1, issue_title="a", claude_session_uuid=None)
    state.set_active_worker(s, "B", issue_num=2, issue_title="b", claude_session_uuid=None)
    state.save(s)

    release.release(slot="A", force=True)

    s = state.load()
    assert s["active_workers"]["A"] is None
    assert s["active_workers"]["B"]["issue_num"] == 2


def test_release_logs_event(tmp_path):
    """Smoke check: log entry is appended for the release."""
    from otto import log
    _seed("B", issue_num=42)
    release.release(slot="B", force=True)
    entries = log.tail(n=10)
    release_entries = [e for e in entries if e["cmd"] == "release"]
    assert release_entries, "expected a release log entry"
    last = release_entries[-1]
    assert last["args"]["slot"] == "B"
    assert last["result"]["status"] == "released"
    assert last["result"]["issue_num"] == 42


# --- Issue #69 ---


def test_release_force_preserves_last_claude_session_uuid():
    """`otto release --force` must persist the released worker's session UUID
    to ``panes[slot].last_claude_session_uuid`` — same plumbing as the
    auto-release path in `otto complete`, so the next dispatch's /clear probe
    knows which JSONL to ignore."""
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.set_active_worker(
        s, "A",
        issue_num=42, issue_title="X",
        claude_session_uuid="ABANDONED-SESSION-UUID",
    )
    state.save(s)

    release.release(slot="A", force=True)

    s = state.load()
    assert s["active_workers"]["A"] is None
    assert s["panes"]["A"]["last_claude_session_uuid"] == "ABANDONED-SESSION-UUID"


# --- Workspace#210: release_path inference based on prior verdict ---


def _seed_with_verdict(*, slot: str = "A", issue_num: int = 712,
                       decision: str | None = None) -> None:
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid=f"U{slot}", name=f"wfm-worker-{slot}")
    state.set_active_worker(
        s, slot, issue_num=issue_num, issue_title="X",
        claude_session_uuid=None,
    )
    if decision is not None:
        state.set_cooling(s, slot)
        state.set_pending_verify(s, slot)
        state.record_verify_decision(
            s, slot,
            decision=decision,
            reasoning="judge said so",
            evidence_quote="...",
        )
    state.save(s)


def _capture_archive_calls(monkeypatch):
    calls = []

    def fake_archive(**kwargs):
        calls.append(kwargs)
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 2,
            "gcs_jsonl_uri": "gs://x/y.jsonl",
            "gcs_metadata_uri": "gs://x/y.metadata.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": kwargs.get("release_path"),
            "slot": kwargs.get("slot"), "issue_num": 712,
        }

    monkeypatch.setattr(release.archive_mod, "archive_and_clear", fake_archive)
    monkeypatch.setattr(
        release, "detect_backend",
        lambda: (_ for _ in ()).throw(release.NoSupportedBackend("test")),
    )
    return calls


def test_release_force_after_needs_attention_uses_resolved_release_path(monkeypatch):
    """workspace#210: pattern-miner #209 needs to distinguish 'human cleaned
    up after needs-attention' from generic force-release."""
    _seed_with_verdict(decision="needs-attention")
    calls = _capture_archive_calls(monkeypatch)

    release.release(slot="A", force=True)

    assert len(calls) == 1
    assert calls[0]["release_path"] == "verify-needs-attention-resolved"


def test_release_force_after_ambiguous_uses_resolved_release_path(monkeypatch):
    _seed_with_verdict(decision="ambiguous")
    calls = _capture_archive_calls(monkeypatch)

    release.release(slot="A", force=True)

    assert len(calls) == 1
    assert calls[0]["release_path"] == "verify-ambiguous-resolved"


def test_release_force_no_verdict_uses_force_release(monkeypatch):
    """The original behaviour — slot was killed mid-run, judge never
    rendered a verdict — must still tag the archive as force-release."""
    _seed_with_verdict(decision=None)
    calls = _capture_archive_calls(monkeypatch)

    release.release(slot="A", force=True)

    assert len(calls) == 1
    assert calls[0]["release_path"] == "force-release"


def test_release_force_clean_done_falls_through_to_default(monkeypatch):
    """Defensive — clean-done shouldn't normally reach release --force
    (clean-done releases via _apply_clean_done), but if it does the
    archive tag must not silently flip to verify-clean-done; the helper
    only re-tags failed-verify decisions."""
    _seed_with_verdict(decision="clean-done")
    calls = _capture_archive_calls(monkeypatch)

    release.release(slot="A", force=True)

    assert len(calls) == 1
    assert calls[0]["release_path"] == "force-release"
