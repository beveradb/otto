"""Tests for the daemon's verify_pending backstop rule (#99)."""
from __future__ import annotations

import datetime

import pytest

from otto import state
from otto.daemon.actions import VerifyAction
from otto.daemon.rules import verify_pending


def _state_with_pending_verify(slot: str = "A", started_at: str | None = None):
    s = state.empty_state()
    state.set_active_worker(s, slot, issue_num=99, issue_title="x", claude_session_uuid="u")
    state.set_cooling(s, slot)
    state.set_pending_verify(s, slot)
    if started_at is not None:
        s["active_workers"][slot]["pending_verify_started_at"] = started_at
    return s


def _ts(seconds_ago: float, *, now: float) -> str:
    return datetime.datetime.fromtimestamp(
        now - seconds_ago, tz=datetime.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def test_no_pending_verify_emits_nothing():
    s = state.empty_state()
    assert verify_pending.decide(state=s, now=1000.0) == []


def test_recent_pending_verify_below_threshold(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10, now=now))
    assert verify_pending.decide(state=s, now=now) == []


def test_stale_pending_verify_emits_action(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=120, now=now))
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1
    assert isinstance(actions[0], VerifyAction)
    assert actions[0].slot == "A"
    assert actions[0].issue_num == 99
    assert 100 <= actions[0].age_s <= 140


def test_threshold_configurable(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "10")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=15, now=now))
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1


def test_invalid_threshold_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "garbage")
    assert verify_pending.backstop_threshold_s() == 60.0


def test_missing_started_at_treated_as_stale():
    """A pending_verify slot without a started_at timestamp is degenerate;
    treat as infinitely stale so the backstop fires.
    """
    s = _state_with_pending_verify()
    s["active_workers"]["A"]["pending_verify_started_at"] = None
    actions = verify_pending.decide(state=s, now=1000.0)
    assert len(actions) == 1


def test_multiple_pending_verify_slots(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    now = 1000.0
    s = state.empty_state()
    for slot in ("A", "B", "C"):
        state.set_active_worker(s, slot, issue_num=int(ord(slot)), issue_title="x", claude_session_uuid=f"u-{slot}")
        state.set_cooling(s, slot)
        state.set_pending_verify(s, slot)
    s["active_workers"]["A"]["pending_verify_started_at"] = _ts(seconds_ago=120, now=now)
    s["active_workers"]["B"]["pending_verify_started_at"] = _ts(seconds_ago=10, now=now)
    s["active_workers"]["C"]["pending_verify_started_at"] = _ts(seconds_ago=200, now=now)

    actions = verify_pending.decide(state=s, now=now)
    slots = sorted(a.slot for a in actions)
    assert slots == ["A", "C"]  # B is recent, others stale


# ---------------------------------------------------------------------------
# Retry budget + exponential backoff (workspace#148)
# ---------------------------------------------------------------------------


def test_max_attempts_default():
    assert verify_pending.max_attempts() == 5


def test_max_attempts_configurable(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "3")
    assert verify_pending.max_attempts() == 3


def test_max_attempts_invalid_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "not-a-number")
    assert verify_pending.max_attempts() == 5
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "0")
    assert verify_pending.max_attempts() == 5


def test_attempts_at_cap_emits_nothing(monkeypatch):
    """Once verify_attempts reaches OTTO_VERIFY_MAX_ATTEMPTS the rule stops
    re-firing — slot stays in pending_verify but Alice handles manually.
    """
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=9999, now=now)
    assert verify_pending.decide(state=s, now=now) == []


def test_attempts_above_cap_emits_nothing(monkeypatch):
    """Defensive: if verify_attempts somehow exceeds the cap (e.g. older
    state.json from before this change) we still suppress."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 1540
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=9999, now=now)
    assert verify_pending.decide(state=s, now=now) == []


def test_first_attempt_uses_started_at_not_last_at(monkeypatch):
    """attempt 0 (no verify_last_at yet — Stop hook may have crashed) gates
    on pending_verify_started_at age vs the initial backstop threshold.
    """
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=120, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 0
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1


def test_backoff_below_threshold_suppresses(monkeypatch):
    """attempt 1 → next retry after threshold * 2^0 = 60s. last_at 30s ago ⇒ no fire."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 1
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=30, now=now)
    assert verify_pending.decide(state=s, now=now) == []


def test_backoff_above_threshold_emits(monkeypatch):
    """attempt 1 → next retry after 60s. last_at 90s ago ⇒ fire."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 1
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=90, now=now)
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1


@pytest.mark.parametrize("attempts,wait_s,expect_fire", [
    (1, 50, False),    # < 60
    (1, 70, True),     # ≥ 60
    (2, 100, False),   # < 120
    (2, 130, True),    # ≥ 120
    (3, 200, False),   # < 240
    (3, 250, True),    # ≥ 240
    (4, 470, False),   # < 480
    (4, 490, True),    # ≥ 480
])
def test_backoff_schedule(monkeypatch, attempts, wait_s, expect_fire):
    """Each attempt doubles the wait: 60 → 120 → 240 → 480 → 960s."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "10")  # don't gate on cap here
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = attempts
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=wait_s, now=now)
    actions = verify_pending.decide(state=s, now=now)
    assert (len(actions) == 1) is expect_fire


def test_missing_verify_last_at_is_treated_as_stale(monkeypatch):
    """attempts > 0 but no verify_last_at recorded — degenerate, fire so we
    don't strand the slot."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 2
    # no verify_last_at set
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1


def test_attempts_one_below_cap_still_fires(monkeypatch):
    """Boundary: cap=5, attempts=4 with backoff satisfied → still fire."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 4
    # attempt 4 → wait 60 * 2^3 = 480s; 600s ago ⇒ due
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)
    actions = verify_pending.decide(state=s, now=now)
    assert len(actions) == 1


# ---------------------------------------------------------------------------
# Transcript-advance re-fire past cap (workspace#921)
#
# Reference incident: pane C on workspace#921 received 5 ``needs-attention``
# verdicts in an 18-minute window — all looking at the same transcript
# snippet ("3 minutes in, all 10 still running. I'll wait..."). The verdict
# was correct *for that snapshot*. The worker resumed shortly after, finished
# the work, and called otto complete — but the slot stayed pending_verify
# because the cap had been reached and no further verifies fired.
#
# Fix: when ``verify_attempts >= cap`` AND the transcript file's mtime is
# newer than ``verify_last_at`` by at least ``OTTO_VERIFY_RECHECK_MIN_AGE_S``
# (default 60s), the rule fires one more verify so the LLM judge can
# re-evaluate the post-resume content. Bounded by definition: each fresh
# fire still records a verdict (advancing verify_last_at), so the next
# re-fire requires another mtime advance past the new floor.
# ---------------------------------------------------------------------------


def _touch_transcript(path, *, mtime: float, content: str = "{}\n") -> None:
    """Create a fake JSONL transcript file with a controlled mtime.

    The daemon rule resolves transcripts by ``claude_dir / f"{uuid}.jsonl"``
    (mirroring the live verify-completion path), so the test sets up the
    file at that location and pokes its mtime to simulate ``last write`` ages.
    """
    path.write_text(content)
    import os as _os
    _os.utime(path, (mtime, mtime))


def test_at_cap_with_transcript_advance_fires(monkeypatch, tmp_path):
    """Reference incident: cap reached, transcript has fresh content past
    the last verdict timestamp → rule re-fires so the worker's post-resume
    progress can be re-judged."""
    monkeypatch.setenv("OTTO_VERIFY_BACKSTOP_S", "60")
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = "u-A"

    # Transcript modified 120s ago — well past verify_last_at (600s ago) plus
    # the 60s throttle window.
    _touch_transcript(tmp_path / "u-A.jsonl", mtime=now - 120)

    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert len(actions) == 1
    assert actions[0].slot == "A"


def test_at_cap_no_advance_skips(monkeypatch, tmp_path):
    """Cap reached, transcript mtime predates the last verdict → no fire.
    Otherwise the rule would loop on the same dead snapshot the cap was
    introduced to silence."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=300, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = "u-A"

    # Transcript untouched since well before last verdict (verify_last_at was
    # 300s ago; mtime is 600s ago).
    _touch_transcript(tmp_path / "u-A.jsonl", mtime=now - 600)

    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert actions == []


def test_at_cap_advance_within_throttle_skips(monkeypatch, tmp_path):
    """Throttle: transcript advanced AFTER the last verdict but the gap is
    smaller than the throttle window. Don't fire — worker may still be
    mid-stream and we'd thrash the LLM judge on every new tool turn."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    monkeypatch.setenv("OTTO_VERIFY_RECHECK_MIN_AGE_S", "60")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=120, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = "u-A"

    # Transcript modified 90s ago. verify_last_at was 120s ago. Gap is 30s,
    # below the 60s throttle.
    _touch_transcript(tmp_path / "u-A.jsonl", mtime=now - 90)

    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert actions == []


def test_at_cap_no_claude_dir_kwarg_keeps_old_behaviour(monkeypatch):
    """Backwards compat: callers that don't pass ``claude_dir`` (e.g. older
    test fixtures) get the pre-fix behaviour — cap reached → no fire. Tick.py
    is updated separately to pass the kwarg."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)

    actions = verify_pending.decide(state=s, now=now)  # no claude_dir
    assert actions == []


def test_at_cap_missing_jsonl_skips(monkeypatch, tmp_path):
    """Defensive: if claude_dir is provided but the transcript file doesn't
    exist (claude_session_uuid drift, file deleted, etc.), don't fire — we
    can't reason about advance and shouldn't gamble on a re-judge."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = "missing-uuid"

    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert actions == []


def test_at_cap_missing_uuid_skips(monkeypatch, tmp_path):
    """Defensive: no claude_session_uuid → no transcript path to reason about.
    Skip rather than fire blindly."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = None
    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert actions == []


def test_at_cap_with_advance_action_age_reflects_transcript_gap(
    monkeypatch, tmp_path,
):
    """When firing past cap on a transcript advance, the action's reported
    ``age_s`` should reflect the time since the last verdict (i.e.
    ``verify_last_at`` age) rather than the slot's pending_verify_started_at
    — the latter would mis-report a slot that's been gated for hours as a
    fresh post-cooling fire."""
    monkeypatch.setenv("OTTO_VERIFY_MAX_ATTEMPTS", "5")
    now = 1000.0
    s = _state_with_pending_verify(started_at=_ts(seconds_ago=10000, now=now))
    s["active_workers"]["A"]["verify_attempts"] = 5
    s["active_workers"]["A"]["verify_last_at"] = _ts(seconds_ago=600, now=now)
    s["active_workers"]["A"]["claude_session_uuid"] = "u-A"
    _touch_transcript(tmp_path / "u-A.jsonl", mtime=now - 120)

    actions = verify_pending.decide(state=s, now=now, claude_dir=tmp_path)
    assert len(actions) == 1
    # ~600s since last verdict, allow ±20s slop for ts truncation.
    assert 580 <= actions[0].age_s <= 620
