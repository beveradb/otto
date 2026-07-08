import json
from pathlib import Path

import pytest

from otto import state


@pytest.fixture
def tmp_state_path(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    monkeypatch.setattr(state, "STATE_PATH", p)
    return p


def test_load_returns_empty_when_missing(tmp_state_path):
    s = state.load()
    assert s["schema_version"] == "1"
    assert s["panes"] == {}
    assert s["active_workers"] == {"A": None, "B": None, "C": None}
    assert s["manager_pane"] is None


def test_save_then_load_round_trip(tmp_state_path):
    s = state.load()
    s["panes"]["A"] = {
        "iterm_session_uuid": "ABC-123",
        "name": "wfm-worker-A",
        "registered_at": "2026-04-25T18:30:00Z",
    }
    state.save(s)
    again = state.load()
    assert again["panes"]["A"]["iterm_session_uuid"] == "ABC-123"


def test_save_creates_runtime_dir(tmp_path, monkeypatch):
    runtime = tmp_path / "runtime"
    monkeypatch.setattr(state, "STATE_PATH", runtime / "state.json")
    s = state.empty_state()
    state.save(s)
    assert runtime.exists()
    assert (runtime / "state.json").exists()


def test_set_active_worker(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=712, issue_title="Fix X", claude_session_uuid=None)
    assert s["active_workers"]["A"]["issue_num"] == 712
    assert s["active_workers"]["A"]["issue_title"] == "Fix X"
    assert "started_at" in s["active_workers"]["A"]
    # Issue #149: session_kind defaults to "impl" when caller omits it.
    assert s["active_workers"]["A"]["session_kind"] == "impl"


def test_set_active_worker_session_kind_triage(tmp_state_path):
    """Issue #149: dispatch path can mark a slot as a triage worker so
    `otto complete --triage-outcome` knows whether to allow it."""
    s = state.empty_state()
    state.set_active_worker(
        s, "A",
        issue_num=720, issue_title="ambiguous",
        claude_session_uuid=None,
        session_kind="triage",
    )
    assert s["active_workers"]["A"]["session_kind"] == "triage"


def test_set_active_worker_session_kind_validates(tmp_state_path):
    s = state.empty_state()
    with pytest.raises(state.StateError, match="unknown session_kind"):
        state.set_active_worker(
            s, "A",
            issue_num=720, issue_title="x",
            claude_session_uuid=None,
            session_kind="bogus",
        )


def test_clear_active_worker(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=712, issue_title="Fix X", claude_session_uuid=None)
    state.clear_active_worker(s, "A")
    assert s["active_workers"]["A"] is None


def test_idle_panes(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=712, issue_title="X", claude_session_uuid=None)
    assert state.idle_panes(s) == ["B", "C"]


def test_load_rejects_unknown_schema(tmp_state_path):
    tmp_state_path.write_text(json.dumps({"schema_version": "999"}))
    with pytest.raises(state.StateError):
        state.load()


def test_find_slot_by_issue_num_hit(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "B", issue_num=712, issue_title="X", claude_session_uuid=None)
    assert state.find_slot_by_issue_num(s, 712) == "B"


def test_find_slot_by_issue_num_miss(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=100, issue_title="X", claude_session_uuid=None)
    assert state.find_slot_by_issue_num(s, 999) is None


def test_find_slot_by_issue_num_empty(tmp_state_path):
    s = state.empty_state()
    assert state.find_slot_by_issue_num(s, 1) is None


def test_find_slot_by_claude_session_uuid_hit(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="claude-uuid-A")
    state.set_active_worker(s, "C", issue_num=20, issue_title="Y", claude_session_uuid="claude-uuid-C")
    assert state.find_slot_by_claude_session_uuid(s, "claude-uuid-A") == "A"
    assert state.find_slot_by_claude_session_uuid(s, "claude-uuid-C") == "C"


def test_find_slot_by_claude_session_uuid_miss(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="some-uuid")
    assert state.find_slot_by_claude_session_uuid(s, "different-uuid") is None


def test_find_slot_by_claude_session_uuid_empty_state(tmp_state_path):
    s = state.empty_state()
    assert state.find_slot_by_claude_session_uuid(s, "any-uuid") is None


def test_find_slot_by_claude_session_uuid_ignores_idle_slots(tmp_state_path):
    """Slots with no active worker (or no claude_session_uuid yet) must not match.

    Critical: when no UUID is set yet for a freshly-dispatched worker, the
    Notification hook's payload.session_id must not collide with stale data.
    """
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid=None)
    assert state.find_slot_by_claude_session_uuid(s, "any") is None
    assert state.find_slot_by_claude_session_uuid(s, "") is None


def test_find_slot_by_claude_session_uuid_skips_manager(tmp_state_path):
    """The manager pane has its own claude session; we must NEVER resolve to 'manager'.

    The escalate-prompt path is for worker pauses only. A Notification fired
    from the manager session should yield slot=None and be no-op'd by the CLI.
    """
    s = state.empty_state()
    s["manager_pane"] = {
        "iterm_session_uuid": "iterm-mgr",
        "name": "wfm-manager",
        "registered_at": "2026-04-26T00:00:00Z",
        # Hypothetical future field — even if present, must not match.
        "claude_session_uuid": "claude-mgr-uuid",
    }
    assert state.find_slot_by_claude_session_uuid(s, "claude-mgr-uuid") is None


# ---------------------------------------------------------------------------
# Cooling state (issue #91)
# ---------------------------------------------------------------------------


def test_set_cooling_marks_active_worker(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    assert not state.is_cooling(s, "A")
    state.set_cooling(s, "A")
    assert state.is_cooling(s, "A")
    assert s["active_workers"]["A"]["issue_num"] == 10  # history preserved
    assert s["active_workers"]["A"]["cooling"] is True
    assert s["active_workers"]["A"]["cooling_started_at"]


def test_set_cooling_on_idle_slot_errors(tmp_state_path):
    s = state.empty_state()
    with pytest.raises(state.StateError):
        state.set_cooling(s, "A")


def test_clear_cooling_transitions_to_idle(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="prev-uuid")
    s["panes"]["A"] = {"iterm_session_uuid": "iterm-A", "name": "A", "registered_at": "now"}
    state.set_cooling(s, "A")
    state.clear_cooling(s, "A")
    assert s["active_workers"]["A"] is None
    # Diagnostics preserved on the pane registry, mirroring clear_active_worker (#69).
    assert s["panes"]["A"]["last_claude_session_uuid"] == "prev-uuid"


def test_is_cooling_false_for_idle_and_in_progress(tmp_state_path):
    s = state.empty_state()
    assert state.is_cooling(s, "A") is False  # idle
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    assert state.is_cooling(s, "A") is False  # in-progress without cooling flag


def test_cooling_slots_returns_only_cooling(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    state.set_active_worker(s, "B", issue_num=20, issue_title="Y", claude_session_uuid="v")
    state.set_cooling(s, "B")
    assert state.cooling_slots(s) == ["B"]


def test_idle_panes_excludes_cooling(tmp_state_path):
    s = state.empty_state()
    # A: idle, B: cooling, C: in-progress
    state.set_active_worker(s, "B", issue_num=20, issue_title="Y", claude_session_uuid="v")
    state.set_cooling(s, "B")
    state.set_active_worker(s, "C", issue_num=30, issue_title="Z", claude_session_uuid="w")
    assert state.idle_panes(s) == ["A"]


def test_legacy_state_without_cooling_field_is_in_progress(tmp_state_path):
    """A pre-#91 state.json (no `cooling` key) loads cleanly and is treated as in-progress."""
    s = state.empty_state()
    s["active_workers"]["A"] = {
        "issue_num": 10,
        "issue_title": "X",
        "claude_session_uuid": "u",
        "started_at": "2026-04-26T00:00:00Z",
    }
    assert state.is_cooling(s, "A") is False
    assert "A" not in state.idle_panes(s)
    assert state.cooling_slots(s) == []


# ---------------------------------------------------------------------------
# idle-pending-verify state (issue #99)
# ---------------------------------------------------------------------------


def test_set_pending_verify_requires_cooling(tmp_state_path):
    """set_pending_verify is only valid as a cooling → pending-verify transition."""
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    # in-progress (not cooling) → error
    with pytest.raises(state.StateError):
        state.set_pending_verify(s, "A")
    # idle → error
    state.clear_active_worker(s, "A")
    with pytest.raises(state.StateError):
        state.set_pending_verify(s, "A")


def test_set_pending_verify_clears_cooling_and_sets_flags(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    a = s["active_workers"]["A"]
    assert a["cooling"] is False
    assert a["pending_verify"] is True
    assert a["pending_verify_started_at"]
    assert a["verify_attempts"] == 0
    # History preserved.
    assert a["issue_num"] == 10
    assert a["claude_session_uuid"] == "u"


def test_is_pending_verify_helper(tmp_state_path):
    s = state.empty_state()
    assert state.is_pending_verify(s, "A") is False  # idle
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    assert state.is_pending_verify(s, "A") is False  # in-progress
    state.set_cooling(s, "A")
    assert state.is_pending_verify(s, "A") is False  # cooling
    state.set_pending_verify(s, "A")
    assert state.is_pending_verify(s, "A") is True


def test_pending_verify_slots_helper(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    state.set_active_worker(s, "B", issue_num=20, issue_title="Y", claude_session_uuid="v")
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    assert state.pending_verify_slots(s) == ["A"]
    assert state.cooling_slots(s) == []


def test_clear_pending_verify_resolves_to_idle(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="prev")
    s["panes"]["A"] = {"iterm_session_uuid": "iterm-A", "name": "A", "registered_at": "now"}
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.clear_pending_verify(s, "A")
    assert s["active_workers"]["A"] is None
    # Diagnostics preserved (mirrors clear_active_worker).
    assert s["panes"]["A"]["last_claude_session_uuid"] == "prev"


def test_idle_panes_excludes_pending_verify(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "B", issue_num=20, issue_title="Y", claude_session_uuid="v")
    state.set_cooling(s, "B")
    state.set_pending_verify(s, "B")
    assert state.idle_panes(s) == ["A", "C"]
    assert "B" not in state.idle_panes(s)


def test_record_verify_decision_persists_fields(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.record_verify_decision(
        s, "A",
        decision="needs-attention",
        reasoning="worker asked a question",
        evidence_quote="Should I bundle?",
    )
    a = s["active_workers"]["A"]
    assert a["verify_decision"] == "needs-attention"
    assert a["verify_reasoning"] == "worker asked a question"
    assert a["verify_evidence_quote"] == "Should I bundle?"
    assert a["verify_attempts"] == 1
    assert a["verify_last_at"]


def test_record_verify_decision_increments_attempts(tmp_state_path):
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=10, issue_title="X", claude_session_uuid="u")
    state.set_cooling(s, "A")
    state.set_pending_verify(s, "A")
    state.record_verify_decision(
        s, "A", decision="ambiguous", reasoning="r1", evidence_quote="q1",
    )
    state.record_verify_decision(
        s, "A", decision="ambiguous", reasoning="r2", evidence_quote="q2",
    )
    assert s["active_workers"]["A"]["verify_attempts"] == 2


def test_record_verify_decision_on_idle_errors(tmp_state_path):
    s = state.empty_state()
    with pytest.raises(state.StateError):
        state.record_verify_decision(
            s, "A", decision="clean-done", reasoning="", evidence_quote="",
        )


def test_set_dispatch_paused_round_trip(tmp_state_path):
    """workspace#559 — set_dispatch_paused persists the flag under flock."""
    state.save_atomic(state.empty_state())
    s1 = state.set_dispatch_paused(True, by="alice@example.com")
    assert s1["dispatch_paused"] is True
    assert s1["dispatch_paused_at"] is not None
    assert s1["dispatch_paused_at"].endswith("Z")
    assert s1["dispatch_paused_by"] == "alice@example.com"

    # Reload from disk to confirm atomic-write landed.
    s2 = state.load()
    assert s2["dispatch_paused"] is True
    assert s2["dispatch_paused_by"] == "alice@example.com"

    # Resume clears both at + by — no operator owns a non-paused state.
    s3 = state.set_dispatch_paused(False)
    assert s3["dispatch_paused"] is False
    assert s3["dispatch_paused_at"] is None
    assert s3["dispatch_paused_by"] is None


def test_set_dispatch_paused_distinct_from_daemon_enabled(tmp_state_path):
    """workspace#559 — dispatch_paused does NOT touch daemon_enabled.

    The flags are deliberately separate: daemon_enabled controls the whole
    tick, dispatch_paused is the narrower operator-toggleable subset.
    """
    s = state.empty_state()
    s["daemon_enabled"] = True
    state.save_atomic(s)

    state.set_dispatch_paused(True, by="x@y.z")
    after = state.load()
    assert after["daemon_enabled"] is True
    assert after["dispatch_paused"] is True

    state.set_daemon_enabled(False)
    after2 = state.load()
    assert after2["daemon_enabled"] is False
    assert after2["dispatch_paused"] is True


# --- workspace#1417: authoritative review-pause stamp -----------------------

def test_mark_review_paused_stamps_when_active(tmp_state_path):
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=1417, issue_title="t", claude_session_uuid="u",
    )
    assert state.mark_review_paused(s, "A") is True
    assert s["active_workers"]["A"]["review_paused_at"]  # ISO stamp present


def test_mark_review_paused_first_write_wins(tmp_state_path):
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=1417, issue_title="t", claude_session_uuid="u",
    )
    assert state.mark_review_paused(s, "A") is True
    first = s["active_workers"]["A"]["review_paused_at"]
    # Second call must NOT reset the clock — otherwise a worker re-running
    # `otto pause-mark` on every poll would restart the hard-cap timer forever
    # (the exact #1417 failure mode the stamp exists to prevent).
    assert state.mark_review_paused(s, "A") is False
    assert s["active_workers"]["A"]["review_paused_at"] == first


def test_mark_review_paused_no_active_worker_returns_false(tmp_state_path):
    s = state.empty_state()
    assert state.mark_review_paused(s, "A") is False


def test_mark_review_paused_unknown_slot_raises(tmp_state_path):
    s = state.empty_state()
    with pytest.raises(state.StateError):
        state.mark_review_paused(s, "Z")
