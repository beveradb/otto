"""Tests for the release_idle_in_terminal_state rule (workspace#1222).

The rule fires when:
  * ``active_workers[slot]`` is populated,
  * AND the bound ``issue_num`` is present in ``terminal_state_info``
    (caller has confirmed OPEN + one of the 3 otto:state:* terminal labels),
  * AND the slot's JSONL has been idle for at least
    ``idle_threshold_seconds``.

AC#3 calls out test coverage for each of the 3 terminal states; the
``parametrize``-driven tests below cover that, plus negatives and the
recycle_idle-style "missing JSONL → fall back to registered_at" path.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from otto.daemon.actions import ReleaseIdleInTerminalStateAction
from otto.daemon.rules import release_idle_in_terminal_state as rule


TERMINAL_LABELS = (
    "otto:state:awaiting-input",
    "otto:state:triage-blocked",
    "otto:state:done",
)

NOW = 1779311111.0  # arbitrary fixed epoch for deterministic idle_seconds
IDLE_THRESHOLD_S = 300  # match production default


def _state_with_worker(*, slot: str = "A", issue_num: int = 2222,
                      session_uuid: str = "u-2222"):
    """Minimal state snapshot — one slot bound to ``issue_num`` with a
    JSONL session uuid, the others idle."""
    panes = {
        "A": {
            "iterm_session_uuid": "U-A",
            "registered_at": "2026-05-20T19:00:00Z",
        },
        "B": {
            "iterm_session_uuid": "U-B",
            "registered_at": "2026-05-20T19:00:00Z",
        },
        "C": {
            "iterm_session_uuid": "U-C",
            "registered_at": "2026-05-20T19:00:00Z",
        },
    }
    panes[slot]["last_claude_session_uuid"] = session_uuid
    return {
        "panes": panes,
        "active_workers": {
            "A": None, "B": None, "C": None,
            slot: {
                "issue_num": issue_num,
                "claude_session_uuid": session_uuid,
                "started_at": "2026-05-20T19:00:00Z",
            },
        },
    }


def _touch_jsonl(claude_dir: Path, uuid: str, *, age_s: float) -> None:
    """Create a fake JSONL whose mtime is ``age_s`` seconds before ``NOW``."""
    p = claude_dir / f"{uuid}.jsonl"
    p.write_text("{}\n")
    mtime = NOW - age_s
    os.utime(p, (mtime, mtime))


# AC#3(a/b/c) — one test per terminal state. JSONL idle > threshold → action.
@pytest.mark.parametrize("label", TERMINAL_LABELS)
def test_terminal_state_idle_emits_action(tmp_path, label):
    s = _state_with_worker(issue_num=2222, session_uuid="u-2222")
    _touch_jsonl(tmp_path, "u-2222", age_s=600.0)  # 10min idle

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: label},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )

    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, ReleaseIdleInTerminalStateAction)
    assert a.slot == "A"
    assert a.issue_num == 2222
    assert a.terminal_label == label
    assert a.idle_seconds == 600


def test_polling_worker_under_threshold_emits_nothing(tmp_path):
    """A still-polling worker writes to JSONL every ~5min. Within the
    threshold window (here 60s idle) the rule MUST NOT release the slot."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-poll")
    _touch_jsonl(tmp_path, "u-poll", age_s=60.0)

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:awaiting-input"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_open_non_terminal_state_emits_nothing(tmp_path):
    """Issue is OPEN with otto:state:in-progress (not in terminal_state_info).
    Even with a long-idle JSONL the rule does nothing — that's recycle_idle's
    job, not ours."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-2222")
    _touch_jsonl(tmp_path, "u-2222", age_s=1800.0)  # 30min idle

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={},  # in-progress → caller omits from map
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_gh_lookup_failure_emits_nothing(tmp_path):
    """Failed gh.issue_view → caller doesn't add to terminal_state_info →
    rule reads the same as 'open non-terminal' → no action. Fail-safe;
    next tick retries."""
    s = _state_with_worker(issue_num=9999, session_uuid="u-9999")
    _touch_jsonl(tmp_path, "u-9999", age_s=3600.0)

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_all_idle_slots_emits_nothing(tmp_path):
    """No active_workers entries at all → no actions regardless of
    terminal_state_info contents."""
    s = {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": {"A": None, "B": None, "C": None},
    }
    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_missing_active_workers_field(tmp_path):
    """Defensive: state with no active_workers key doesn't crash."""
    actions = rule.decide(
        state={"panes": {}},
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_malformed_issue_num_skipped(tmp_path):
    """Defensive: active_workers entry without parseable issue_num is
    skipped without crashing."""
    s = {
        "panes": {"A": {"iterm_session_uuid": "U-A"}},
        "active_workers": {
            "A": {"claude_session_uuid": "u"},  # no issue_num
            "B": None, "C": None,
        },
    }
    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_missing_jsonl_falls_back_to_registered_at(tmp_path):
    """recycle_idle parity: when the JSONL file is missing on disk (log
    rotation / manual cleanup), the rule falls back to
    ``panes[slot].registered_at``. If registered_at is older than the
    threshold AND the issue is in a terminal state, the slot is
    released."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-missing")
    # Stale registered_at: 1h ago in ISO form.
    import datetime as _dt
    stale = _dt.datetime.fromtimestamp(
        NOW - 3600, tz=_dt.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    s["panes"]["A"]["registered_at"] = stale
    # NOTE: JSONL file is intentionally NOT created.

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:triage-blocked"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )

    assert len(actions) == 1
    a = actions[0]
    assert a.slot == "A"
    assert a.idle_seconds == 3600  # exactly registered_at delta


def test_missing_jsonl_and_no_registered_at_skipped(tmp_path):
    """If neither the JSONL exists nor ``registered_at`` parses, the rule
    skips rather than releasing blindly (defensive — pane record is too
    malformed to derive any signal)."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-vanished")
    s["panes"]["A"]["registered_at"] = ""  # unparseable

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert actions == []


def test_multiple_terminal_slots_one_action_per_slot_sorted(tmp_path):
    """Three slots, three different terminal labels, all idle past the
    threshold → three actions, in slot order A/B/C."""
    panes = {}
    active = {}
    for slot, label in zip(("A", "B", "C"), TERMINAL_LABELS):
        uuid = f"u-{slot}"
        _touch_jsonl(tmp_path, uuid, age_s=600.0)
        panes[slot] = {
            "iterm_session_uuid": f"U-{slot}",
            "last_claude_session_uuid": uuid,
            "registered_at": "2026-05-20T19:00:00Z",
        }
        active[slot] = {
            "issue_num": 1000 + ord(slot),
            "claude_session_uuid": uuid,
            "started_at": "2026-05-20T19:00:00Z",
        }
    s = {"panes": panes, "active_workers": active}
    terminal_state_info = {
        1000 + ord("A"): TERMINAL_LABELS[0],
        1000 + ord("B"): TERMINAL_LABELS[1],
        1000 + ord("C"): TERMINAL_LABELS[2],
    }

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info=terminal_state_info,
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )

    assert [a.slot for a in actions] == ["A", "B", "C"]
    assert [a.terminal_label for a in actions] == list(TERMINAL_LABELS)


def test_now_defaults_to_time_dot_time(tmp_path):
    """now=None branch: rule uses time.time() and reports a
    non-negative idle_seconds."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-2222")
    # JSONL mtime explicitly old enough to definitely cross 300s.
    p = tmp_path / "u-2222.jsonl"
    p.write_text("{}\n")
    old = p.stat().st_mtime - 3600
    os.utime(p, (old, old))

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        # now omitted on purpose
    )

    assert len(actions) == 1
    assert actions[0].idle_seconds >= 0


def test_cooling_slot_in_terminal_state_is_released(tmp_path):
    """A slot stuck in ``cooling`` (active_workers populated with the
    ``cooling: true`` flag) whose issue is in a terminal state SHOULD
    still get released by this rule — the normal cooling→pending_verify
    pipeline is what's broken, and the slot has been dangling for >5min
    past JSONL activity. Subsumes the ``otto:state:done`` race captured
    in the issue brief."""
    s = _state_with_worker(issue_num=2222, session_uuid="u-cool")
    s["active_workers"]["A"]["cooling"] = True
    s["active_workers"]["A"]["cooling_started_at"] = "2026-05-20T19:00:00Z"
    _touch_jsonl(tmp_path, "u-cool", age_s=600.0)

    actions = rule.decide(
        state=s,
        claude_dir=tmp_path,
        terminal_state_info={2222: "otto:state:done"},
        idle_threshold_seconds=IDLE_THRESHOLD_S,
        now=NOW,
    )
    assert len(actions) == 1
    assert actions[0].slot == "A"
