"""Tests for the stale-prompts daemon rule (issue #82).

The Notification hook is the primary path — it runs synchronously and pushes
within seconds. The daemon's stale-prompts rule is a retry / observability
fallback: if an entry was logged as 'escalated' more than 5 minutes ago and
the worker hasn't resumed (no later 'auto-handled' / 'duplicate' / etc.),
re-Pushbullet so Alice sees it again. Cap one repeat per fingerprint.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from otto.daemon.rules import stale_prompts


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt: datetime.datetime) -> str:
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def test_no_prompts_log_returns_empty(tmp_path):
    actions = stale_prompts.decide(
        prompts_log=tmp_path / "no.jsonl",
        previously_pushed=set(),
        threshold_seconds=300,
    )
    assert actions == []


def test_recent_escalated_entry_does_not_trigger(tmp_path):
    """5-min threshold: an entry from 1 min ago is NOT stale yet."""
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=60)),
        "slot": "A",
        "issue_num": 82,
        "fingerprint": "abc123",
        "result": "escalated",
    }])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert actions == []


def test_stale_escalated_entry_triggers(tmp_path):
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=400)),
        "slot": "A",
        "issue_num": 82,
        "fingerprint": "abc123",
        "result": "escalated",
        "pane_tail": "Some prompt body...",
    }])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert len(actions) == 1
    a = actions[0]
    assert a.slot == "A"
    assert a.issue_num == 82
    assert a.fingerprint == "abc123"


def test_stale_entry_already_pushed_is_skipped(tmp_path):
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=400)),
        "slot": "A",
        "issue_num": 82,
        "fingerprint": "abc123",
        "result": "escalated",
    }])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed={"abc123"}, threshold_seconds=300,
    )
    assert actions == []


def test_auto_handled_entries_ignored(tmp_path):
    """Auto-handled entries are not stale by definition — the worker resumed."""
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=600)),
        "slot": "A",
        "issue_num": 82,
        "fingerprint": "abc123",
        "result": "auto-handled",
    }])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert actions == []


def test_unresolved_entries_ignored(tmp_path):
    """Unresolved (manager pane) entries should not retry — they're noise."""
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=400)),
        "slot": None,
        "fingerprint": "abc123",
        "result": "unresolved",
    }])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert actions == []


def test_resolved_entries_ignored(tmp_path):
    """An entry with a later resolution event is not stale."""
    log = tmp_path / "prompts.jsonl"
    base = _now() - datetime.timedelta(seconds=600)
    _write_jsonl(log, [
        {
            "ts": _iso(base),
            "slot": "A",
            "issue_num": 82,
            "fingerprint": "abc123",
            "result": "escalated",
        },
        # Later, the same fingerprint was auto-handled (e.g. catalog updated mid-flight).
        {
            "ts": _iso(base + datetime.timedelta(seconds=100)),
            "slot": "A",
            "issue_num": 82,
            "fingerprint": "abc123",
            "result": "auto-handled",
        },
    ])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert actions == []


def test_only_inspects_last_n_entries(tmp_path):
    """Performance guard: do not scan unbounded history."""
    log = tmp_path / "prompts.jsonl"
    entries: list[dict] = []
    base = _now() - datetime.timedelta(seconds=400)
    # 500 stale entries — far more than the inspection window.
    for i in range(500):
        entries.append({
            "ts": _iso(base + datetime.timedelta(seconds=i * 0.1)),
            "slot": "A",
            "issue_num": 82,
            "fingerprint": f"old-{i}",
            "result": "escalated",
        })
    _write_jsonl(log, entries)
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300, max_entries=100,
    )
    # Only the most-recent 100 entries are considered.
    assert len(actions) <= 100
    # And those should be the ones with the LARGEST i (newest in the file).
    fingerprints = {a.fingerprint for a in actions}
    assert all(int(fp.split("-")[1]) >= 400 for fp in fingerprints)


def test_malformed_lines_are_skipped(tmp_path):
    log = tmp_path / "prompts.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(
        "this is not json\n" +
        json.dumps({
            "ts": _iso(_now() - datetime.timedelta(seconds=400)),
            "slot": "A",
            "issue_num": 82,
            "fingerprint": "good",
            "result": "escalated",
        }) + "\n" +
        "{not closed\n"
    )
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert len(actions) == 1
    assert actions[0].fingerprint == "good"


# ---------------------------------------------------------------------------
# Workspace#166 — slots in cooling / pending_verify must NOT trigger stale-prompt
# ---------------------------------------------------------------------------


def _stale_entry(slot: str, fp: str = "abc123") -> dict:
    return {
        "ts": _iso(_now() - datetime.timedelta(seconds=400)),
        "slot": slot,
        "issue_num": 173,
        "fingerprint": fp,
        "result": "escalated",
        "pane_tail": "Some prompt body...",
    }


def _state_with_slot(slot: str, *, cooling=False, pending_verify=False) -> dict:
    """Minimal state.json snapshot with one active worker on ``slot``."""
    from otto import state as state_mod
    s = state_mod.empty_state()
    state_mod.register_pane(s, slot, iterm_session_uuid=f"uuid-{slot}", name=slot)
    state_mod.set_active_worker(
        s, slot, issue_num=173, issue_title="t",
        claude_session_uuid=f"claude-{slot}",
    )
    if cooling or pending_verify:
        state_mod.set_cooling(s, slot)
    if pending_verify:
        state_mod.set_pending_verify(s, slot)
    return s


def test_skips_slots_in_cooling(tmp_path):
    """Right after otto complete, the slot enters cooling; the worker's
    success message lingers in the prompt log. Stale-prompt must not fire.
    """
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [_stale_entry("A")])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
        current_state=_state_with_slot("A", cooling=True),
    )
    assert actions == []


def test_skips_slots_in_pending_verify(tmp_path):
    """Pending-verify slots have the verify_pending rule as their exit
    path; stale-prompt re-firing on them is a false positive.
    """
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [_stale_entry("A")])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
        current_state=_state_with_slot("A", pending_verify=True),
    )
    assert actions == []


def test_does_not_skip_when_slot_is_idle(tmp_path):
    """If the slot has no active worker (idle), the rule still fires —
    that's a genuine case of an unresolved Pushbullet that needs Alice.
    """
    from otto import state as state_mod
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [_stale_entry("A")])
    s = state_mod.empty_state()
    state_mod.register_pane(s, "A", iterm_session_uuid="uuid-A", name="A")
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
        current_state=s,
    )
    assert len(actions) == 1


def test_does_not_skip_other_slots_when_one_is_cooling(tmp_path):
    """Slot A in cooling must not affect slot B's stale-prompt eligibility."""
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [
        _stale_entry("A", fp="cooling-fp"),
        _stale_entry("B", fp="active-fp"),
    ])
    s = _state_with_slot("A", cooling=True)
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
        current_state=s,
    )
    assert len(actions) == 1
    assert actions[0].slot == "B"
    assert actions[0].fingerprint == "active-fp"


def test_legacy_callers_without_current_state_still_work(tmp_path):
    """Backward-compat: omitting current_state means no lifecycle filter."""
    log = tmp_path / "prompts.jsonl"
    _write_jsonl(log, [_stale_entry("A")])
    actions = stale_prompts.decide(
        prompts_log=log, previously_pushed=set(), threshold_seconds=300,
    )
    assert len(actions) == 1


# ---------------------------------------------------------------------------
# Workspace#215 — recently-completed log-based backstop
# ---------------------------------------------------------------------------


def _write_log_jsonl(path: Path, entries: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def test_skips_slot_with_recent_complete_log_entry_even_when_state_clobbered(
    tmp_path, monkeypatch,
):
    """Workspace#215 reproducer at the daemon-rule level.

    The race in release.py can leave state.json with active_workers[A]
    populated but no cooling/pending_verify flags. The daemon-side
    backstop reads runtime/log.jsonl (append-only, race-free) for a
    recent ``cmd: complete`` matching slot+issue and adds the slot to
    the lifecycle-idle set anyway.
    """
    from otto import log as log_mod

    prompts_log = tmp_path / "prompts.jsonl"
    _write_jsonl(prompts_log, [_stale_entry("A")])

    # Simulate the clobbered state: active_workers[A] is set with issue_num=173
    # but no cooling/pending_verify flag (race-clobbered).
    s = _state_with_slot("A", cooling=False, pending_verify=False)
    assert s["active_workers"]["A"] is not None
    assert s["active_workers"]["A"].get("cooling") is None
    assert s["active_workers"]["A"].get("pending_verify") is None

    # Recent `otto complete` log entry for the same slot+issue.
    runtime_log = tmp_path / "log.jsonl"
    monkeypatch.setattr(log_mod, "LOG_PATH", runtime_log)
    _write_log_jsonl(runtime_log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=30)),
        "cmd": "complete",
        "args": {"num": 173, "triage_outcome": "commit"},
        "result": {"status": "triage-done", "released_slot": "A"},
        "by_pane": "unknown",
    }])

    actions = stale_prompts.decide(
        prompts_log=prompts_log, previously_pushed=set(), threshold_seconds=300,
        current_state=s,
    )
    assert actions == []


def test_recent_complete_for_different_issue_does_not_suppress(tmp_path, monkeypatch):
    """If runtime/log.jsonl shows complete for a DIFFERENT issue on the same
    slot, the backstop must NOT suppress — slot may be on a fresh worker."""
    from otto import log as log_mod

    prompts_log = tmp_path / "prompts.jsonl"
    _write_jsonl(prompts_log, [_stale_entry("A")])  # for issue 173

    s = _state_with_slot("A", cooling=False, pending_verify=False)
    runtime_log = tmp_path / "log.jsonl"
    monkeypatch.setattr(log_mod, "LOG_PATH", runtime_log)
    _write_log_jsonl(runtime_log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=30)),
        "cmd": "complete",
        "args": {"num": 999, "triage_outcome": "commit"},
        "result": {"status": "triage-done", "released_slot": "A"},
        "by_pane": "unknown",
    }])

    actions = stale_prompts.decide(
        prompts_log=prompts_log, previously_pushed=set(), threshold_seconds=300,
        current_state=s,
    )
    assert len(actions) == 1


def test_complete_outside_5min_window_does_not_suppress(tmp_path, monkeypatch):
    """A `complete` log entry older than 5 minutes does not count."""
    from otto import log as log_mod

    prompts_log = tmp_path / "prompts.jsonl"
    _write_jsonl(prompts_log, [_stale_entry("A")])

    s = _state_with_slot("A", cooling=False, pending_verify=False)
    runtime_log = tmp_path / "log.jsonl"
    monkeypatch.setattr(log_mod, "LOG_PATH", runtime_log)
    _write_log_jsonl(runtime_log, [{
        "ts": _iso(_now() - datetime.timedelta(seconds=400)),
        "cmd": "complete",
        "args": {"num": 173, "triage_outcome": "commit"},
        "result": {"status": "triage-done", "released_slot": "A"},
        "by_pane": "unknown",
    }])

    actions = stale_prompts.decide(
        prompts_log=prompts_log, previously_pushed=set(), threshold_seconds=300,
        current_state=s,
    )
    assert len(actions) == 1
