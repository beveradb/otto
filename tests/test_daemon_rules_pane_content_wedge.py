"""Tests for the detect_pane_content_wedge rule (workspace#797).

The rule is the structural backstop for ``detect_content_block`` — it
fires on pure stagnation (pane fingerprint unchanged across ticks) and
doesn't depend on overlay classification. The reference incident is the
Claude Code "Enable auto mode?" opt-in dialog which the existing
classifier didn't recognise as a known overlay.

Tests cover:
- empty / negative paths (no active workers, no backend, idle slot)
- exemption set (ghost / manual / awaiting-review / rate-limited)
- fingerprint-changed → progress, slot drops from tracked set
- fingerprint-stable below threshold → tracked, no action
- fingerprint-stable past threshold → action emitted, journal records detail
- re-escalation ladder fires at 30 / 60 / 120 / 240 minutes
- transient backend exception → no crash, no action
"""
from __future__ import annotations

import time
from unittest.mock import MagicMock

from otto.daemon.actions import PaneContentWedgePushAction
from otto.daemon.rules import detect_pane_content_wedge


# Two distinct pane snapshots used to verify fingerprint-change semantics.
PANE_A = "Some long pane content " * 60 + "\n❯ \n"
PANE_A_DIFFERENT = "Some long pane content " * 60 + "\n❯ progress \n"

# The actual auto-mode opt-in dialog from the workspace#797 reference
# incident. Captured via tmux capture-pane during reproduction.
AUTO_MODE_DIALOG = """\

────────────────────────────────────────────────────────────────────────────────
  Enable auto mode?

  Auto mode lets Claude handle permission prompts automatically — Claude
  checks each tool call for risky actions and prompt injection before
  executing. Actions Claude identifies as safe are executed, while actions
  Claude identifies as risky are blocked and Claude may try a different
  approach. Ideal for long-running tasks. Sessions are slightly more
  expensive. Claude can make mistakes that allow harmful commands to run,
  it's recommended to only use in isolated environments. Shift+Tab to
  change mode.

  https://code.claude.com/docs/en/security

  ❯ 1. Yes, and make it my default mode
    2. Yes, enable auto mode
    3. No, exit

  Enter to confirm · Esc to cancel
"""


def _state(active):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active,
    }


def _backend_returning(text_per_uuid: dict[str, str]):
    backend = MagicMock()
    backend.read_contents = lambda uuid: text_per_uuid.get(uuid, "")
    return backend


# --- Empty / negative paths ---


def test_no_active_workers_no_action():
    backend = _backend_returning({})
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": None, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == []


def test_no_backend_returns_empty():
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}}),
        backend=None,
        live_uuids={"U-A"},
    )
    assert actions == []
    assert current == []


def test_ghost_slot_skipped():
    backend = _backend_returning({"U-A": PANE_A})
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        live_uuids=set(),  # U-A not in live → ghost
    )
    assert actions == []
    assert current == []


def test_manual_worker_skipped():
    backend = _backend_returning({"U-A": PANE_A})
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA", "manual": True}, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A"},
    )
    assert actions == []
    assert current == []


def test_awaiting_review_slot_skipped():
    backend = _backend_returning({"U-A": PANE_A})
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A"},
        awaiting_review_slots={"A"},
    )
    assert actions == []
    assert current == []


def test_rate_limited_slot_skipped():
    backend = _backend_returning({"U-A": PANE_A})
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A"},
        rate_limited_slots={"A"},
    )
    assert actions == []
    assert current == []


def test_backend_exception_no_crash():
    backend = MagicMock()
    backend.read_contents = MagicMock(side_effect=RuntimeError("transient"))
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A"},
    )
    assert actions == []
    assert current == []


def test_non_string_pane_text_skipped():
    backend = MagicMock()
    backend.read_contents = lambda uuid: None
    actions, current = detect_pane_content_wedge.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        live_uuids={"U-A"},
    )
    assert actions == []
    assert current == []


# --- Tracking + threshold semantics ---


def test_first_sighting_records_no_action():
    """First time we see a slot's pane content: record fingerprint +
    first_seen_ts, but emit no action — the wedge has to be stable past
    the threshold first.
    """
    backend = _backend_returning({"U-A": PANE_A})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[],
        now=t0,
    )
    assert actions == []
    assert len(current) == 1
    entry = current[0]
    assert entry["slot"] == "A"
    assert entry["issue_num"] == 797
    assert entry["last_pushed_threshold_s"] == 0
    assert entry["first_seen_ts"] == t0
    assert entry["pane_fingerprint"]  # truthy hash


def test_fingerprint_changed_resets_tracking():
    """Pane content shifted between ticks → genuine progress signal.
    Drop the prior wedge entry; restart tracking with the new fingerprint
    and a fresh first_seen_ts.
    """
    backend = _backend_returning({"U-A": PANE_A_DIFFERENT})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t1 = t0 + 30

    # Prior tick saw PANE_A. Compute its fingerprint via the same helper
    # the rule uses.
    prior_fp = detect_pane_content_wedge._pane_fingerprint(PANE_A)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": prior_fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 0,
        }],
        now=t1,
    )
    assert actions == []
    assert len(current) == 1
    assert current[0]["pane_fingerprint"] != prior_fp
    assert current[0]["first_seen_ts"] == t1  # reset
    assert current[0]["last_pushed_threshold_s"] == 0


def test_stable_below_threshold_no_action():
    """Pane fingerprint stable but age < threshold → carry forward,
    no action.
    """
    backend = _backend_returning({"U-A": PANE_A})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 600  # 10 min — under the 60-min default

    fp = detect_pane_content_wedge._pane_fingerprint(PANE_A)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 0,
        }],
        now=t_now,
    )
    assert actions == []
    assert len(current) == 1
    assert current[0]["first_seen_ts"] == t0  # carried forward
    assert current[0]["last_pushed_threshold_s"] == 0


def test_stable_past_threshold_emits_action():
    """Pane fingerprint stable and age >= threshold → emit
    PaneContentWedgePushAction.
    """
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 60 * 60  # exactly 60 min

    fp = detect_pane_content_wedge._pane_fingerprint(AUTO_MODE_DIALOG)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 0,
        }],
        now=t_now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, PaneContentWedgePushAction)
    assert a.slot == "A"
    assert a.issue_num == 797
    assert a.pane_fingerprint == fp
    assert a.age_s == 60 * 60
    assert "Enable auto mode" in a.pane_tail
    assert a.re_escalation_age_s == 0  # first push

    # Journal entry advances last_pushed_threshold_s to mark the rung.
    assert len(current) == 1
    assert current[0]["last_pushed_threshold_s"] == 60 * 60


def test_already_pushed_no_repeat_until_next_ladder():
    """Pane stable past threshold AND we've already pushed at the 60-min
    rung → no new action until the wedge crosses 120 min.
    """
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 75 * 60  # 75 min — past 60-min push, before 120-min rung

    fp = detect_pane_content_wedge._pane_fingerprint(AUTO_MODE_DIALOG)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 60 * 60,
        }],
        now=t_now,
    )
    assert actions == []
    assert len(current) == 1
    assert current[0]["last_pushed_threshold_s"] == 60 * 60  # unchanged


def test_re_escalation_at_120_min():
    """Pane stable past 120-min rung → fresh action with
    re_escalation_age_s set.
    """
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 130 * 60  # 130 min — past 120-min rung

    fp = detect_pane_content_wedge._pane_fingerprint(AUTO_MODE_DIALOG)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 60 * 60,
        }],
        now=t_now,
    )
    assert len(actions) == 1
    assert actions[0].age_s == 130 * 60
    assert actions[0].re_escalation_age_s == 130 * 60  # marks re-escalation
    assert current[0]["last_pushed_threshold_s"] == 120 * 60


def test_re_escalation_ladder_capped_at_4h():
    """Past the 240-min rung — the ladder is capped, no further action."""
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 8 * 60 * 60  # 8h — well past 4h cap

    fp = detect_pane_content_wedge._pane_fingerprint(AUTO_MODE_DIALOG)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 240 * 60,  # we already pushed at 4h
        }],
        now=t_now,
    )
    assert actions == []
    assert current[0]["last_pushed_threshold_s"] == 240 * 60


def test_multiple_slots_independent_tracking():
    """Two active slots: one wedged, one progressing → only the wedged
    one fires.
    """
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG, "U-B": PANE_A_DIFFERENT})
    state = _state({
        "A": {"issue_num": 797, "claude_session_uuid": "uA"},
        "B": {"issue_num": 100, "claude_session_uuid": "uB"},
        "C": None,
    })
    t0 = 1_000_000.0
    t_now = t0 + 65 * 60  # 65 min

    fp_a = detect_pane_content_wedge._pane_fingerprint(AUTO_MODE_DIALOG)
    fp_b_old = detect_pane_content_wedge._pane_fingerprint(PANE_A)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A", "U-B"},
        threshold_minutes=60,
        previously_wedged_detail=[
            {
                "slot": "A", "issue_num": 797, "pane_fingerprint": fp_a,
                "first_seen_at": "2026-05-03T00:00:00Z", "first_seen_ts": t0,
                "last_pushed_threshold_s": 0,
            },
            {
                "slot": "B", "issue_num": 100, "pane_fingerprint": fp_b_old,
                "first_seen_at": "2026-05-03T00:00:00Z", "first_seen_ts": t0,
                "last_pushed_threshold_s": 0,
            },
        ],
        now=t_now,
    )
    assert len(actions) == 1
    assert actions[0].slot == "A"
    # Slot B got a fresh tracking entry (its fingerprint changed → reset)
    assert len(current) == 2
    by_slot = {e["slot"]: e for e in current}
    assert by_slot["A"]["last_pushed_threshold_s"] == 60 * 60
    assert by_slot["B"]["first_seen_ts"] == t_now  # reset


def test_issue_change_starts_fresh_tracking():
    """Slot's active worker switched issues mid-flight (e.g. pane was
    released and re-dispatched) → prior detail's (slot, issue_num) key
    no longer matches; the new issue starts a fresh first_seen_ts.
    """
    backend = _backend_returning({"U-A": AUTO_MODE_DIALOG})
    state = _state({"A": {"issue_num": 999, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 60 * 60

    fp_old = detect_pane_content_wedge._pane_fingerprint(PANE_A)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=60,
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,  # different issue
            "pane_fingerprint": fp_old,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 0,
        }],
        now=t_now,
    )
    # New issue → fresh first sighting → no action this tick.
    assert actions == []
    assert len(current) == 1
    assert current[0]["issue_num"] == 999
    assert current[0]["first_seen_ts"] == t_now


def test_default_now_uses_real_time():
    """When ``now`` is not passed, the rule uses ``time.time()`` —
    smoke-test that the default path doesn't crash."""
    backend = _backend_returning({"U-A": PANE_A})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
    )
    assert actions == []  # first sighting
    assert len(current) == 1


def test_threshold_zero_fires_immediately():
    """Operator-tunable threshold — setting it to 0 means any held
    fingerprint past one tick fires. Useful for testing in production.
    (Not the production default; just a tunability check.)
    """
    backend = _backend_returning({"U-A": PANE_A})
    state = _state({"A": {"issue_num": 797, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = 1_000_000.0
    t_now = t0 + 60  # one tick

    fp = detect_pane_content_wedge._pane_fingerprint(PANE_A)

    actions, current = detect_pane_content_wedge.decide(
        state=state,
        backend=backend,
        live_uuids={"U-A"},
        threshold_minutes=0,  # any stagnation fires
        previously_wedged_detail=[{
            "slot": "A",
            "issue_num": 797,
            "pane_fingerprint": fp,
            "first_seen_at": "2026-05-03T00:00:00Z",
            "first_seen_ts": t0,
            "last_pushed_threshold_s": 0,
        }],
        now=t_now,
    )
    assert len(actions) == 1
    assert actions[0].age_s == 60
