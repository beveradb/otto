"""Tests for detect_rate_limit + auto_resume_rate_limit rules (workspace#615)."""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from otto import safe_prompts
from otto.daemon.actions import RateLimitPauseAction, RateLimitResumeAction
from otto.daemon.rules import auto_resume_rate_limit, detect_rate_limit


SUBSCRIPTION_LIMIT_BANNER = """\
Some prior tool output.

⏺ Bash(echo hello)
  ⎿ hello

Claude usage limit reached. Your usage will reset at 14:00 (UTC).

  ⏵⏵ auto mode on · 1 shell
"""

NORMAL_PANE = """\
Tool output and a working spinner.
* Galloping… (running tests · 1m 12s)
"""


def _state(panes_overrides: dict | None = None, active: dict | None = None):
    panes = {
        "A": {"iterm_session_uuid": "U-A"},
        "B": {"iterm_session_uuid": "U-B"},
        "C": {"iterm_session_uuid": "U-C"},
    }
    if panes_overrides:
        for slot, extras in panes_overrides.items():
            panes[slot] = {**panes[slot], **extras}
    return {
        "panes": panes,
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


def _backend(text_per_uuid: dict[str, str]):
    backend = MagicMock()
    backend.read_contents = lambda uuid: text_per_uuid.get(uuid, "")
    return backend


def _catalog():
    return safe_prompts.Catalog(version=1, patterns=[])


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# detect_rate_limit
# ---------------------------------------------------------------------------


def test_detect_no_action_when_no_active_workers(tmp_path):
    backend = _backend({})
    actions, paused = detect_rate_limit.decide(
        state=_state(), backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert actions == []
    assert paused == set()


def test_detect_pane_rate_limit_emits_pause_action(tmp_path):
    """Worker pane shows the rate-limit banner → emit RateLimitPauseAction.
    Currently_paused includes the slot so the daemon's stuck-detection skip
    set is populated even on the same tick.
    """
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(active={"A": None, "B": {"issue_num": 615, "claude_session_uuid": "uB"}, "C": None})
    now = 1000000.0
    actions, paused = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60, now=now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, RateLimitPauseAction)
    assert a.slot == "B"
    assert a.issue_num == 615
    assert a.detected_at_ts == now
    assert a.reset_at_ts == now + 60 * 60
    assert a.reset_minutes == 60
    assert a.signal_source == "pane"
    assert "B" in paused


def test_detect_dedup_when_already_paused(tmp_path):
    """Once state.panes[slot].rate_limit_paused_at is set, the rule does
    not re-emit. This is the same-tick / next-tick dedup path."""
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(
        panes_overrides={"B": {"rate_limit_paused_at": _iso(time.time())}},
        active={"A": None, "B": {"issue_num": 615, "claude_session_uuid": "uB"}, "C": None},
    )
    actions, paused = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert actions == []  # NOT emitted again
    assert paused == {"B"}  # but still in the paused set so detect_stuck skips


def test_detect_idle_slot_skipped(tmp_path):
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(active={"A": None, "B": None, "C": None})
    actions, paused = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert actions == []
    assert paused == set()


def test_detect_manual_slot_skipped(tmp_path):
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(active={"A": None, "B": {"issue_num": 1, "manual": True}, "C": None})
    actions, _ = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert actions == []


def test_detect_ghost_pane_skipped(tmp_path):
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(active={"A": None, "B": {"issue_num": 1}, "C": None})
    actions, _ = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-C"},  # B is ghost
        reset_minutes=60,
    )
    assert actions == []


def test_detect_awaiting_review_slot_skipped(tmp_path):
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    s = _state(active={"A": None, "B": {"issue_num": 1}, "C": None})
    actions, _ = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
        awaiting_review_slots={"B"},
    )
    assert actions == []


def test_detect_normal_pane_no_action(tmp_path):
    backend = _backend({"U-B": NORMAL_PANE})
    s = _state(active={"A": None, "B": {"issue_num": 1, "claude_session_uuid": "uB"}, "C": None})
    actions, _ = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert actions == []


def test_detect_transcript_signal_alone_triggers(tmp_path):
    """If pane is normal but transcript JSONL has a recent Claude Code
    synthetic rate-limit error, the rule still pauses — defends against
    fast-scrolling panes. Workspace#779: only ``isApiErrorMessage: true``
    entries are valid signals (plain prose mentioning rate limits no
    longer fires)."""
    jsonl = tmp_path / "uB.jsonl"
    jsonl.write_text(json.dumps({
        "type": "assistant",
        "isApiErrorMessage": True,
        "apiErrorStatus": 429,
        "error": "rate_limit_error",
        "timestamp": _iso(time.time()),
        "message": {
            "model": "<synthetic>",
            "role": "assistant",
            "content": [{"type": "text",
                         "text": "API Error: 429 rate_limit_exceeded"}],
            "stop_reason": "stop_sequence",
        },
    }) + "\n")
    backend = _backend({"U-B": NORMAL_PANE})
    s = _state(active={"A": None, "B": {"issue_num": 1, "claude_session_uuid": "uB"}, "C": None})
    actions, paused = detect_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        reset_minutes=60,
    )
    assert len(actions) == 1
    assert actions[0].signal_source == "transcript"
    assert "B" in paused


def test_detect_no_backend_returns_only_paused_set(tmp_path):
    """Without a backend (e.g. NoSupportedBackend upstream) we still report
    the persisted paused set so detect_stuck's skip filter works."""
    s = _state(
        panes_overrides={"B": {"rate_limit_paused_at": _iso(time.time())}},
        active={"A": None, "B": {"issue_num": 1, "claude_session_uuid": "uB"}, "C": None},
    )
    actions, paused = detect_rate_limit.decide(
        state=s, backend=None, catalog=_catalog(),
        claude_dir=tmp_path, live_uuids=set(),
        reset_minutes=60,
    )
    assert actions == []
    assert paused == {"B"}


# ---------------------------------------------------------------------------
# auto_resume_rate_limit
# ---------------------------------------------------------------------------


def test_resume_no_paused_slots_no_action():
    actions = auto_resume_rate_limit.decide(
        state=_state(), backend=None, catalog=_catalog(),
        live_uuids={"U-A", "U-B", "U-C"}, reset_minutes=60,
    )
    assert actions == []


def test_resume_within_cooldown_no_action():
    """Pause was 30 min ago, reset window is 60 min → no resume."""
    now = 1000000.0
    paused_at = now - 30 * 60
    s = _state(
        panes_overrides={"B": {
            "rate_limit_paused_at": _iso(paused_at),
            "rate_limit_paused_issue": 615,
        }},
        active={"A": None, "B": {"issue_num": 615, "claude_session_uuid": "uB"}, "C": None},
    )
    backend = _backend({"U-B": NORMAL_PANE})
    actions = auto_resume_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        live_uuids={"U-A", "U-B", "U-C"}, reset_minutes=60, now=now,
    )
    assert actions == []


def test_resume_after_cooldown_with_clear_pane_emits_resume():
    """Pause was 65 min ago + pane no longer matches → resume."""
    now = 1000000.0
    paused_at = now - 65 * 60
    s = _state(
        panes_overrides={"B": {
            "rate_limit_paused_at": _iso(paused_at),
            "rate_limit_paused_issue": 615,
        }},
        active={"A": None, "B": {"issue_num": 615, "claude_session_uuid": "uB"}, "C": None},
    )
    backend = _backend({"U-B": NORMAL_PANE})
    actions = auto_resume_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        live_uuids={"U-A", "U-B", "U-C"}, reset_minutes=60, now=now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, RateLimitResumeAction)
    assert a.slot == "B"
    assert a.issue_num == 615
    assert a.paused_for_s == 65 * 60
    assert a.signal_clear_method == "auto-resume"


def test_resume_after_cooldown_but_signal_still_present_keeps_paused():
    """65 min elapsed but pane STILL shows the banner → no resume.

    Critical safety gate: subscription limits often last longer than the
    configured reset window; the re-check prevents premature dispatch."""
    now = 1000000.0
    paused_at = now - 65 * 60
    s = _state(
        panes_overrides={"B": {
            "rate_limit_paused_at": _iso(paused_at),
            "rate_limit_paused_issue": 615,
        }},
        active={"A": None, "B": {"issue_num": 615, "claude_session_uuid": "uB"}, "C": None},
    )
    backend = _backend({"U-B": SUBSCRIPTION_LIMIT_BANNER})
    actions = auto_resume_rate_limit.decide(
        state=s, backend=backend, catalog=_catalog(),
        live_uuids={"U-A", "U-B", "U-C"}, reset_minutes=60, now=now,
    )
    assert actions == []  # held — signal present


def test_resume_when_slot_now_idle_resumes_anyway():
    """If the pause record is stale (slot since released) we still emit
    resume so the label gets cleared. The issue_num is read from the
    pane state's rate_limit_paused_issue so we know who to unpause."""
    now = 1000000.0
    paused_at = now - 65 * 60
    s = _state(
        panes_overrides={"B": {
            "rate_limit_paused_at": _iso(paused_at),
            "rate_limit_paused_issue": 615,
        }},
        active={"A": None, "B": None, "C": None},
    )
    actions = auto_resume_rate_limit.decide(
        state=s, backend=None, catalog=_catalog(),
        live_uuids={"U-A", "U-B", "U-C"}, reset_minutes=60, now=now,
    )
    assert len(actions) == 1
    assert actions[0].issue_num == 615


def test_resume_corrupt_paused_at_self_heals():
    """A garbage paused_at value emits a resume so apply.py can clean it up."""
    now = 1000000.0
    s = _state(
        panes_overrides={"B": {
            "rate_limit_paused_at": "not-a-timestamp",
            "rate_limit_paused_issue": 615,
        }},
        active={"A": None, "B": None, "C": None},
    )
    actions = auto_resume_rate_limit.decide(
        state=s, backend=None, catalog=_catalog(),
        live_uuids=set(), reset_minutes=60, now=now,
    )
    assert len(actions) == 1
