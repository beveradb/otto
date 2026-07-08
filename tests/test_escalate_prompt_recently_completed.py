"""Tests for the recently-completed log-based backstop in
``otto escalate-prompt`` (workspace#215).

Concrete failure mode the backstop guards against (verbatim from runtime
log on 2026-04-28):

  04:26:14Z  cmd=complete  args.num=196  result.released_slot=A
  04:26:14Z  cmd=release    args.slot=B   force=true
  04:26:20Z  cmd=worker-idle slot=A was_cooling=false  ← cooling flag missing
  04:27:21Z  cmd=push        title="otto pause: pane A on #196" by_pane=hook
  04:27:21Z  cmd=escalate-prompt slot=A issue_num=196 result=escalated

Root cause: ``release()`` does a non-locked read-modify-write on
state.json — its ``state.save(s)`` after ``archive_and_clear`` clobbers
any concurrent flock-protected mutations (set_cooling, set_pending_verify)
made during the 8-second ``/clear`` wait window. After the clobber,
``active_workers[A]`` retains ``issue_num`` but loses ``cooling`` /
``pending_verify``, so the lifecycle predicate at #185 falls through.

These tests construct the race-clobbered state shape directly and assert
that escalate_prompt's recently-completed backstop suppresses the push
based on the runtime log entry — which is append-only and immune to the
read-modify-write race.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock

import pytest

from otto import log, state
from otto.commands import escalate_prompt as ep_mod


def _now_iso(offset_s: float = 0.0) -> str:
    t = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset_s)
    return t.isoformat(timespec="seconds").replace("+00:00", "Z")


@pytest.fixture
def populated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="iterm-B", name="wfm-worker-B")
    state.set_active_worker(
        s, "A", issue_num=196, issue_title="otto web UI deployment infra",
        claude_session_uuid="claude-A-uuid", session_kind="triage",
    )
    state.save(s)
    return s


@pytest.fixture
def empty_catalog(tmp_path):
    p = tmp_path / "safe-prompts.yaml"
    p.write_text("version: 1\npatterns: []\n")
    return p


@pytest.fixture
def prompts_jsonl(tmp_path, monkeypatch):
    p = tmp_path / "prompts.jsonl"
    monkeypatch.setattr(ep_mod, "PROMPTS_LOG_PATH", p)
    return p


@pytest.fixture
def mock_backend():
    b = MagicMock()
    b.read_contents = MagicMock(return_value="prompt text")
    b.send_text = MagicMock()
    b.submit_return = MagicMock()
    return b


def _read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _write_complete_log_entry(*, num: int, released_slot: str, ts_offset_s: float = -30.0) -> None:
    """Append a `otto complete` entry to the runtime log at now+ts_offset_s.

    Mirrors the on-disk shape produced by ``log.append`` in commands/complete.py.
    """
    entry = {
        "ts": _now_iso(ts_offset_s),
        "cmd": "complete",
        "args": {"num": num, "triage_outcome": "commit"},
        "result": {"status": "triage-done", "released_slot": released_slot},
        "by_pane": "unknown",
        "wfm_pid": 22082,
    }
    log.LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with log.LOG_PATH.open("a") as f:
        f.write(json.dumps(entry) + "\n")


# ---------------------------------------------------------------------------
# The #215 reproducer: race-clobbered state, recent `complete` in log
# ---------------------------------------------------------------------------


def test_race_clobbered_state_recent_complete_suppresses(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """Reproduces the 2026-04-28T04:27:21Z false positive.

    State at hook fire time: ``active_workers["A"] = {issue_num: 196, ...}``
    with NO ``cooling`` flag and NO ``pending_verify`` flag (the
    release-writeback race clobbered them). Runtime log has a recent
    ``complete`` entry for (slot=A, num=196). Predicate must suppress.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    s = state.load()
    assert not state.is_cooling(s, "A"), "precondition: race-clobbered state has no cooling flag"
    assert not state.is_pending_verify(s, "A"), "precondition: race-clobbered state has no pending_verify flag"
    assert s["active_workers"]["A"]["issue_num"] == 196, "precondition: issue_num still set"

    _write_complete_log_entry(num=196, released_slot="A", ts_offset_s=-30.0)

    pane_text = (
        "otto complete 196 --triage-outcome=commit\n"
        "#196: triage-done (commit) (slot A cooling)\n"
        "Slot A released, cooling.\n"
    )
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_not_called()
    mock_backend.send_text.assert_not_called()

    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["slot"] == "A"
    assert entries[0]["issue_num"] == 196
    assert entries[0]["result"] == "lifecycle-idle-skipped"
    assert entries[0]["lifecycle_state"] == "recently-completed"


# ---------------------------------------------------------------------------
# Regression guard: log entry for a different issue must NOT suppress
# ---------------------------------------------------------------------------


def test_recent_complete_for_different_issue_still_escalates(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """If the recent ``complete`` log entry is for a different issue, the
    backstop must NOT suppress — that would mask genuine pauses on a
    freshly-dispatched worker that happens to share a slot.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    _write_complete_log_entry(num=195, released_slot="A", ts_offset_s=-30.0)

    pane_text = "Do you want to proceed? 1. Yes 2. No"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"


# ---------------------------------------------------------------------------
# Regression guard: log entry for a different slot must NOT suppress
# ---------------------------------------------------------------------------


def test_recent_complete_for_different_slot_still_escalates(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """If the recent ``complete`` log entry's released_slot != our slot,
    the backstop must NOT suppress.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    _write_complete_log_entry(num=196, released_slot="B", ts_offset_s=-30.0)

    pane_text = "Do you want to proceed?"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"


# ---------------------------------------------------------------------------
# Regression guard: log entry outside the 5-minute window must NOT suppress
# ---------------------------------------------------------------------------


def test_complete_outside_window_still_escalates(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """A ``complete`` log entry older than 5 minutes is not evidence the
    slot is in the post-complete window any more — backstop must not
    suppress, otherwise we'd suppress legitimate prompts hours after a
    completed task on the same slot+issue.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    _write_complete_log_entry(num=196, released_slot="A", ts_offset_s=-400.0)

    pane_text = "Permission prompt"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"


# ---------------------------------------------------------------------------
# No log file at all (fresh setup) — must not crash, must escalate normally
# ---------------------------------------------------------------------------


def test_no_log_file_falls_through_normally(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """Brand-new install with no runtime/log.jsonl yet — the predicate
    must not crash, and falls through to normal escalation."""
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    assert not log.LOG_PATH.exists()

    pane_text = "Permission prompt"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_called_once()


# ---------------------------------------------------------------------------
# AC: full lifecycle suppression — same slot+issue gets repeat hook fires
# during the cooling → pending_verify → idle window. None of them push.
# ---------------------------------------------------------------------------


def test_repeat_fires_in_post_complete_window_all_suppressed(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """AC restated: 'no otto pause Pushbullet fires for that slot+issue at
    any point during the cooling → pending_verify → idle lifecycle,
    regardless of how long it takes for the slot to fully release.'

    Simulate three hook fires in the post-complete window — at +5s, +30s,
    +60s after `otto complete`. None of them should push.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    _write_complete_log_entry(num=196, released_slot="A", ts_offset_s=-5.0)

    mock_backend.read_contents.return_value = "post-complete worker output"
    for _ in range(3):
        # Vary pane_tail slightly to dodge the cooldown-fingerprint dedup
        # so we exercise the recently-completed predicate on each fire.
        mock_backend.read_contents.return_value += "\nmore output"
        ep_mod.process(
            slot="A", stdin_payload=None, text=None,
            catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
        )

    push.assert_not_called()
    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 3
    for e in entries:
        assert e["result"] == "lifecycle-idle-skipped"
        assert e["lifecycle_state"] == "recently-completed"


# ---------------------------------------------------------------------------
# Result code is non-terminal — does not pollute future cooldowns / stale rule
# ---------------------------------------------------------------------------


def test_recently_completed_result_is_not_terminal_in_stale_rule():
    """`recently-completed` shares the `lifecycle-idle-skipped` result
    code which is intentionally NOT in stale_prompts._TERMINAL_RESULTS,
    so a real escalation after the slot returns to active work is not
    suppressed by a stale fingerprint.
    """
    from otto.daemon.rules import stale_prompts

    assert "lifecycle-idle-skipped" not in stale_prompts._TERMINAL_RESULTS
