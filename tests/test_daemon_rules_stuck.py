"""Tests for the detect_stuck rule."""
import os
import time

from otto.daemon.rules import detect_stuck


def _state(active):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active,
    }


def _make_jsonl(dir_, uuid: str, age_seconds: float):
    p = dir_ / f"{uuid}.jsonl"
    p.write_text("{}\n")
    mtime = time.time() - age_seconds
    os.utime(p, (mtime, mtime))
    return p


def test_no_silent_panes_no_action(tmp_path):
    _make_jsonl(tmp_path, "uA", 60)
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == set()


def test_one_silent_pane_emits_pushbullet(tmp_path):
    _make_jsonl(tmp_path, "uA", 60 * 45)  # 45 minutes ago
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(actions) == 1
    assert actions[0].slot == "A"
    assert actions[0].issue_num == 100
    assert actions[0].silent_minutes >= 45
    assert actions[0].fingerprint == "A:100"
    assert current == {"A:100"}


def test_idle_pane_skipped(tmp_path):
    s = _state({"A": None, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == set()


def test_manual_pane_skipped(tmp_path):
    _make_jsonl(tmp_path, "uA", 60 * 45)
    s = _state({
        "A": {"issue_num": 100, "claude_session_uuid": "uA", "manual": True},
        "B": None, "C": None,
    })
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == set()


def test_ghost_pane_skipped(tmp_path):
    _make_jsonl(tmp_path, "uA", 60 * 45)
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-B", "U-C"},
    )
    assert actions == []
    assert current == set()


def test_session_uuid_missing_no_action(tmp_path):
    """If active worker has no claude_session_uuid yet (just dispatched), skip."""
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": None}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == set()


def test_threshold_honored(tmp_path):
    """A 20-min-silent transcript with a 15-min threshold fires; with 30-min doesn't."""
    _make_jsonl(tmp_path, "uA", 60 * 20)
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    fired, _ = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=15,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    quiet, _ = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(fired) == 1
    assert quiet == []


# ---------------------------------------------------------------------------
# Issue #122: per-fingerprint dedup
# ---------------------------------------------------------------------------


def test_dedup_suppresses_repeated_stuck(tmp_path):
    """A stuck slot fires ONCE; the same fingerprint on the next tick is suppressed."""
    _make_jsonl(tmp_path, "uA", 60 * 45)
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    # Tick 1
    actions1, current1 = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"}, previously_stuck=set(),
    )
    assert len(actions1) == 1
    assert current1 == {"A:100"}

    # Tick 2 — same situation, fingerprint already in previously_stuck → no action
    actions2, current2 = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"}, previously_stuck=current1,
    )
    assert actions2 == []
    assert current2 == {"A:100"}  # still stuck, still tracked


def test_dedup_resets_when_issue_changes(tmp_path):
    """A different issue on the same slot is a new fingerprint → push fires."""
    _make_jsonl(tmp_path, "uA", 60 * 45)
    # Worker on A:100 was stuck and pushed last tick.
    previously = {"A:100"}
    # Now A is on a different issue.
    s = _state({"A": {"issue_num": 200, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"}, previously_stuck=previously,
    )
    assert len(actions) == 1
    assert actions[0].fingerprint == "A:200"
    assert current == {"A:200"}


def test_dedup_drops_fingerprint_when_slot_recovers(tmp_path):
    """When the worker emits text (transcript fresh), the fingerprint drops out
    of current_stuck — so the *next* re-stuck event after recovery pushes again.
    """
    _make_jsonl(tmp_path, "uA", 60 * 5)  # 5 min ago, well below 30-min threshold
    previously = {"A:100"}
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"}, previously_stuck=previously,
    )
    assert actions == []
    assert current == set()  # fingerprint pruned — re-stuck would push again


def test_dedup_default_arg_is_empty_set(tmp_path):
    """previously_stuck defaults to None → treated as empty (back-compat)."""
    _make_jsonl(tmp_path, "uA", 60 * 45)
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(actions) == 1
    assert current == {"A:100"}


# ---------------------------------------------------------------------------
# workspace#207: autonomy-checkpoint exemption
# ---------------------------------------------------------------------------


def test_awaiting_review_slot_skipped(tmp_path):
    """A worker paused at an autonomy review checkpoint (e.g.
    pr-review-required) is intentionally silent. detect_stuck must NOT
    Pushbullet AND must NOT add the slot to current_stuck — so the moment
    the worker resumes, it goes through the normal silent-transcript path
    with a fresh fingerprint instead of being suppressed by the dedup gate.
    """
    _make_jsonl(tmp_path, "uA", 60 * 45)  # silent for 45 min, past 30-min threshold
    s = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
        awaiting_review_slots={"A"},
    )
    assert actions == []
    assert current == set()


def test_awaiting_review_only_exempts_listed_slots(tmp_path):
    """Other slots (not in awaiting_review_slots) still trip stuck-detection."""
    _make_jsonl(tmp_path, "uA", 60 * 45)
    _make_jsonl(tmp_path, "uB", 60 * 45)
    s = _state({
        "A": {"issue_num": 100, "claude_session_uuid": "uA"},
        "B": {"issue_num": 200, "claude_session_uuid": "uB"},
        "C": None,
    })
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
        awaiting_review_slots={"A"},  # only A is paused for review
    )
    fingerprints = {a.fingerprint for a in actions}
    assert fingerprints == {"B:200"}
    assert current == {"B:200"}


# ---------------------------------------------------------------------------
# Workspace#615 — rate_limited_slots exemption (mirror of awaiting_review_slots).
# ---------------------------------------------------------------------------


def test_rate_limited_slot_skipped(tmp_path):
    """A slot in rate_limited_slots is exempt — no Pushbullet, not in current_stuck."""
    _make_jsonl(tmp_path, "uA", 60 * 45)  # 45 min silent
    s = _state({"A": {"issue_num": 615, "claude_session_uuid": "uA"}, "B": None, "C": None})
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
        rate_limited_slots={"A"},
    )
    assert actions == []
    assert current == set()


def test_other_slots_still_fire_when_one_is_rate_limited(tmp_path):
    """Symmetric to the awaiting_review_slots equivalent above."""
    _make_jsonl(tmp_path, "uA", 60 * 45)
    _make_jsonl(tmp_path, "uB", 60 * 45)
    s = _state({
        "A": {"issue_num": 615, "claude_session_uuid": "uA"},
        "B": {"issue_num": 200, "claude_session_uuid": "uB"},
        "C": None,
    })
    actions, current = detect_stuck.decide(
        state=s, claude_dir=tmp_path, threshold_minutes=30,
        live_uuids={"U-A", "U-B", "U-C"},
        rate_limited_slots={"A"},
    )
    fingerprints = {a.fingerprint for a in actions}
    assert fingerprints == {"B:200"}
    assert current == {"B:200"}
