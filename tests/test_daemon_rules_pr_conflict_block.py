"""Tests for the pr_conflict_block rule (workspace#751).

Catches workers polling ``gh pr view``/``gh pr merge --auto`` on a PR
whose ``mergeStateStatus`` is ``DIRTY`` or ``BEHIND``. Today's classifier
treats the JSONL activity as genuine progress, so ``detect_stuck`` never
fires even though the PR will never auto-merge without manual rebase.

Detection signal: cross-cut worker activity (PR URL extraction from
JSONL) with cross-cutting GH state (``gh pr view``).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from otto.daemon.actions import (
    PrConflictNudgeAction,
    PrConflictPushAction,
)
from otto.daemon.rules import pr_conflict_block


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _state(active_workers):
    """Build a minimal state dict with three pane slots."""
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active_workers,
    }


def _write_jsonl(jsonl_path: Path, lines: list[dict]) -> None:
    """Write a Claude Code-style JSONL transcript."""
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with open(jsonl_path, "w") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")


def _assistant_turn_with_bash(command: str, text: str = "") -> dict:
    """Build a `type=assistant` JSONL entry with a Bash tool_use block."""
    content = []
    if text:
        content.append({"type": "text", "text": text})
    content.append({
        "type": "tool_use",
        "name": "Bash",
        "input": {"command": command},
    })
    return {
        "type": "assistant",
        "message": {"content": content, "stop_reason": "tool_use"},
        "timestamp": "2026-05-02T18:00:00.000Z",
    }


def _polling_transcript(repo: str, pr_num: int) -> list[dict]:
    """A transcript that's actively polling auto-merge on a specific PR."""
    pr_url = f"https://github.com/{repo}/pull/{pr_num}"
    return [
        _assistant_turn_with_bash(
            f"gh pr merge {pr_num} --repo {repo} --auto --squash",
            text=f"Setting auto-merge on {pr_url}",
        ),
        _assistant_turn_with_bash(
            f"gh pr view {pr_num} --repo {repo} --json mergeable,mergeStateStatus,state",
        ),
        _assistant_turn_with_bash(
            f"gh pr checks {pr_num} --repo {repo}",
        ),
        _assistant_turn_with_bash(
            f"gh pr view {pr_num} --repo {repo} --json state",
        ),
    ]


def _make_pr_view_fn(responses: dict[tuple[str, int], dict]):
    """Build a stub ``pr_view_fn(num, *, repo)`` returning canned responses.

    Keyed by (repo, pr_num). Missing keys raise to surface accidental
    queries the test didn't account for.
    """
    def fn(num: int, *, repo: str) -> dict:
        if (repo, num) not in responses:
            raise AssertionError(
                f"unexpected gh.pr_view call for {repo}#{num}; "
                f"available: {list(responses.keys())}"
            )
        return responses[(repo, num)]
    return fn


def _active_worker(
    *,
    issue_num: int,
    uuid: str,
    elapsed_minutes: float = 30,
    now: float | None = None,
) -> dict:
    """Build an active_workers entry whose ``started_at`` is `elapsed_minutes` ago."""
    now = now if now is not None else time.time()
    started_ts = now - elapsed_minutes * 60
    return {
        "issue_num": issue_num,
        "claude_session_uuid": uuid,
        "started_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_ts),
        ),
    }


# ---------------------------------------------------------------------------
# Negative paths — no actions
# ---------------------------------------------------------------------------


def test_no_active_workers_no_action(tmp_path):
    """Nothing dispatched → no actions, empty detail."""
    actions, current = pr_conflict_block.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=_make_pr_view_fn({}),
    )
    assert actions == []
    assert current == []


def test_recent_dispatch_skipped(tmp_path):
    """A worker dispatched 5 min ago is under the 20min elapsed gate."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=5, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=_make_pr_view_fn({}),  # empty — must not be queried
        now=now,
    )
    assert actions == []
    assert current == []


def test_no_pr_in_transcript_skipped(tmp_path):
    """Worker on backend code with no PR URLs → no GH query."""
    now = time.time()
    uuid = "uA"
    # Plain assistant turn with a non-PR bash command.
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        [_assistant_turn_with_bash("ls -la backend/services")],
    )
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=_make_pr_view_fn({}),
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_clean_no_action(tmp_path):
    """``mergeStateStatus=CLEAN`` → no nudge."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_blocked_on_checks_skipped(tmp_path):
    """``mergeStateStatus=BLOCKED`` with ``mergeable=MERGEABLE`` =
    waiting on required checks. Worker is correctly waiting; do NOT nudge."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "BLOCKED",  # by required checks, not conflicts
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_closed_skipped(tmp_path):
    """A closed/merged PR is done — no nudge."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "MERGED",
            "mergeStateStatus": "CLEAN",
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_freshly_opened_skipped(tmp_path):
    """PR < 2 min old → ``mergeable=UNKNOWN`` is racy. Skip."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    # createdAt 30s ago.
    fresh_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 30),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",  # genuinely DIRTY but the PR is fresh
            "mergeable": "CONFLICTING",
            "createdAt": fresh_iso,
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_autonomy_pr_review_required_skipped(tmp_path):
    """workspace#207: slot in ``awaiting_review_slots`` is exempt."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({})  # not queried — short-circuit before lookup
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        awaiting_review_slots={"A"},
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_ghost_pane_skipped(tmp_path):
    """A ghost pane (UUID not in live_uuids) → no actions."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids=set(),  # all panes are ghost
        pr_view_fn=_make_pr_view_fn({}),
        now=now,
    )
    assert actions == []
    assert current == []


def test_manual_worker_skipped(tmp_path):
    """An operator-driven worker (manual=True) is exempt."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": {**_active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
                  "manual": True},
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=_make_pr_view_fn({}),
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_view_failure_swallowed(tmp_path):
    """``gh pr view`` raises (e.g. 404, network) → rule no-ops cleanly."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )

    def bad_pr_view(num, *, repo):
        raise RuntimeError("gh: 404 not found")

    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        pr_view_fn=bad_pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


# ---------------------------------------------------------------------------
# Positive paths — first detection + nudge
# ---------------------------------------------------------------------------


def test_pr_dirty_first_tick_warm_up(tmp_path):
    """First tick on a DIRTY PR: detail recorded but NO nudge yet (warm-up)."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",  # 1h ago
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=[],
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == [], "warm-up tick must not emit a nudge"
    assert len(current) == 1
    detail = current[0]
    assert detail["slot"] == "A"
    assert detail["issue_num"] == 751
    assert detail["repo"] == "acme/backend"
    assert detail["pr_num"] == 835
    assert detail["merge_state_status"] == "DIRTY"
    assert detail["last_pushed_threshold_s"] == 0
    assert detail["nudged_at"] is None
    # Fingerprint shape is the public golden:
    assert detail["fingerprint"] == "A:751:pr-conflict:acme/backend#835"


def test_pr_dirty_second_tick_emits_nudge(tmp_path):
    """Second consecutive tick same fingerprint → ``PrConflictNudgeAction``."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T18:00:00Z",
        "first_seen_ts": now - 60,
        "last_pushed_threshold_s": 0,
        "nudged_at": None,
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, PrConflictNudgeAction)
    assert a.slot == "A"
    assert a.issue_num == 751
    assert a.repo == "acme/backend"
    assert a.pr_num == 835
    assert a.merge_state_status == "DIRTY"
    assert a.fingerprint == "A:751:pr-conflict:acme/backend#835"
    # Detail entry now has nudged_at set.
    assert len(current) == 1
    assert current[0]["nudged_at"] is not None


def test_pr_behind_emits_nudge(tmp_path):
    """``mergeStateStatus=BEHIND`` triggers the same nudge path."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "BEHIND",
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "BEHIND",
        "first_seen_at": "2026-05-02T18:00:00Z",
        "first_seen_ts": now - 60,
        "last_pushed_threshold_s": 0,
        "nudged_at": None,
    }]
    actions, _ = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    assert len(actions) == 1
    assert isinstance(actions[0], PrConflictNudgeAction)
    assert actions[0].merge_state_status == "BEHIND"


# ---------------------------------------------------------------------------
# Dedup + escalation ladder
# ---------------------------------------------------------------------------


def test_dedup_within_hour_after_nudge(tmp_path):
    """A second tick within 1h of the nudge → no second nudge."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    # Detail says nudged 5 min ago, no escalation threshold yet.
    nudged_5m_ago_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 300),
    )
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T17:55:00Z",
        "first_seen_ts": now - 360,
        "last_pushed_threshold_s": 0,
        "nudged_at": nudged_5m_ago_iso,
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    # Within the dedup window — no nudge AND no push yet.
    assert actions == []
    assert len(current) == 1
    # Detail carries forward unchanged.
    assert current[0]["nudged_at"] == nudged_5m_ago_iso


def test_escalation_at_30min_emits_push(tmp_path):
    """30 min after nudge with same fingerprint still held → ``PrConflictPushAction``."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    nudged_31m_ago = now - 31 * 60
    nudged_31m_ago_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(nudged_31m_ago),
    )
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T17:30:00Z",
        "first_seen_ts": nudged_31m_ago - 60,
        "last_pushed_threshold_s": 0,
        "nudged_at": nudged_31m_ago_iso,
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=60, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    push_actions = [a for a in actions if isinstance(a, PrConflictPushAction)]
    assert len(push_actions) == 1
    p = push_actions[0]
    assert p.slot == "A"
    assert p.issue_num == 751
    assert p.repo == "acme/backend"
    assert p.pr_num == 835
    assert p.merge_state_status == "DIRTY"
    # Age accounts for time since first_seen — should be ~32 min.
    assert p.age_s >= 30 * 60
    # Detail's last_pushed_threshold_s advanced to 30min.
    assert current[0]["last_pushed_threshold_s"] == 30 * 60


def test_escalation_ladder_4h_cap(tmp_path):
    """Beyond the 4h ladder rung → no further pushes."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T13:00:00Z",
        },
    })
    # 5 hours since first_seen; last_pushed_threshold_s already at 4h.
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T13:00:00Z",
        "first_seen_ts": now - 5 * 3600,
        "last_pushed_threshold_s": 4 * 3600,
        "nudged_at": "2026-05-02T13:01:00Z",
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=300, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    # Capped — no further pushes.
    assert all(not isinstance(a, PrConflictPushAction) for a in actions)


def test_resolved_pr_drops_detail(tmp_path):
    """If the PR is no longer DIRTY (e.g. worker rebased), drop the detail entry."""
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",  # was DIRTY, now resolved
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T17:55:00Z",
        "first_seen_ts": now - 360,
        "last_pushed_threshold_s": 0,
        "nudged_at": "2026-05-02T17:56:00Z",
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    # Detail dropped — recovery is implicit by absence.
    assert current == []


# ---------------------------------------------------------------------------
# Multi-PR + extraction edge cases
# ---------------------------------------------------------------------------


def test_multiple_prs_only_dirty_one_nudges(tmp_path):
    """Worker references PRs 835 (DIRTY) and 836 (CLEAN); only 835 nudges."""
    now = time.time()
    uuid = "uA"
    transcript = (
        _polling_transcript("acme/backend", 835)
        + _polling_transcript("acme/frontend", 836)
    )
    _write_jsonl(tmp_path / f"{uuid}.jsonl", transcript)
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
        ("acme/frontend", 836): {
            "state": "OPEN",
            "mergeStateStatus": "CLEAN",
            "mergeable": "MERGEABLE",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    # Provide warm-up detail for 835 so the second tick fires the nudge.
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T17:55:00Z",
        "first_seen_ts": now - 60,
        "last_pushed_threshold_s": 0,
        "nudged_at": None,
    }]
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    nudges = [a for a in actions if isinstance(a, PrConflictNudgeAction)]
    assert len(nudges) == 1
    assert nudges[0].pr_num == 835
    # Only the dirty PR carries forward in detail.
    assert len(current) == 1
    assert current[0]["pr_num"] == 835


def test_pr_url_in_text_without_polling_skipped(tmp_path):
    """A PR URL mentioned only in assistant text (e.g. quoting a CHANGELOG)
    with NO ``gh pr`` invocation in scope is NOT enough to trigger the rule.

    Without this gate the rule would scan PRs the worker only read about,
    which would (a) waste GH API quota and (b) risk surfacing genuine
    conflicts on PRs the worker has nothing to do with — no nudge of
    that flavour is actionable. The polling-loop signal is the operative
    gate.
    """
    now = time.time()
    uuid = "uA"
    _write_jsonl(tmp_path / f"{uuid}.jsonl", [{
        "type": "assistant",
        "message": {
            "content": [{
                "type": "text",
                "text": (
                    "Looking at https://github.com/acme/backend/pull/835 "
                    "in the CHANGELOG."
                ),
            }],
            "stop_reason": "end_turn",
        },
        "timestamp": "2026-05-02T18:00:00.000Z",
    }])
    # If the rule queried, this would assert — but it shouldn't.
    pr_view = _make_pr_view_fn({})
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=[],
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []
    assert current == []


def test_pr_url_in_text_plus_polling_in_bash_counts(tmp_path):
    """A PR URL in text + a separate ``gh pr view`` invocation IS enough.

    This covers the realistic case where the worker pasted the PR URL in
    one assistant turn, then the polling loop fired in subsequent turns
    (the polling shell often abbreviates: ``gh pr view 835`` without the
    full URL).
    """
    now = time.time()
    uuid = "uA"
    _write_jsonl(tmp_path / f"{uuid}.jsonl", [
        {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "text",
                    "text": (
                        "I opened https://github.com/acme/backend/pull/835 "
                        "and set auto-merge."
                    ),
                }],
                "stop_reason": "end_turn",
            },
            "timestamp": "2026-05-02T18:00:00.000Z",
        },
        _assistant_turn_with_bash(
            "gh pr view 835 --repo acme/backend "
            "--json mergeable,mergeStateStatus,state",
        ),
    ])
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=[],
        pr_view_fn=pr_view,
        now=now,
    )
    # First tick = warm-up. Detail recorded but no nudge yet.
    assert actions == []
    assert len(current) == 1
    assert current[0]["pr_num"] == 835


def test_prior_detail_keyed_by_issue_num_avoids_slot_reuse_carryover(tmp_path):
    """When slot A transitions from issue 751 to issue 800 and the new
    worker happens to reference the same (repo, pr_num), the prior tick's
    detail entry from issue 751 must NOT carry over — the lookup key
    includes ``issue_num`` (mirroring detect_content_block).

    Regression guard: code review (workspace#751 conflict_block) flagged
    that without ``issue_num`` in the prior_index key, two consecutive
    issues on the same slot polling the same PR could inherit the wrong
    warm-up state.
    """
    now = time.time()
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })
    # Prior detail belongs to a DIFFERENT issue (#751) — already nudged.
    prior = [{
        "fingerprint": "A:751:pr-conflict:acme/backend#835",
        "slot": "A",
        "issue_num": 751,
        "repo": "acme/backend",
        "pr_num": 835,
        "merge_state_status": "DIRTY",
        "first_seen_at": "2026-05-02T17:55:00Z",
        "first_seen_ts": now - 60,
        "last_pushed_threshold_s": 0,
        "nudged_at": "2026-05-02T17:56:00Z",
    }]
    # Slot A is now on issue 800 (different issue, same PR ref).
    actions, current = pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=800, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=prior,
        pr_view_fn=pr_view,
        now=now,
    )
    # New issue → fresh warm-up. No nudge yet, fresh detail entry with
    # issue_num=800 and nudged_at=None.
    assert actions == []
    assert len(current) == 1
    assert current[0]["issue_num"] == 800
    assert current[0]["nudged_at"] is None
    assert current[0]["fingerprint"] == "A:800:pr-conflict:acme/backend#835"


def test_simulated_polling_loop_across_32_ticks(tmp_path):
    """End-to-end (in-process): reproduce the workspace#744 wedge across
    32 simulated ticks of 60s each, asserting:

    1. Tick 1: warm-up → no nudge, detail recorded.
    2. Tick 2: nudge fires.
    3. Ticks 3-31 (within 30min after first_seen): no further actions (dedup).
    4. Tick 32 (≥30min after first_seen): push fires (re-escalation rung 1).
    """
    uuid = "uA"
    _write_jsonl(
        tmp_path / f"{uuid}.jsonl",
        _polling_transcript("acme/backend", 835),
    )
    pr_view = _make_pr_view_fn({
        ("acme/backend", 835): {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    })

    detail: list[dict] = []
    nudge_ticks: list[int] = []
    push_ticks: list[int] = []

    # Use a fixed start time so the 30min boundary is deterministic.
    base_now = time.time()
    state_dict = _state({
        "A": _active_worker(
            issue_num=751, uuid=uuid, elapsed_minutes=30, now=base_now,
        ),
        "B": None, "C": None,
    })

    for tick in range(1, 33):
        # Each tick is 60s of simulated wall time.
        now_t = base_now + (tick - 1) * 60
        actions, detail = pr_conflict_block.decide(
            state=state_dict,
            claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            previously_pr_conflict_detail=detail,
            pr_view_fn=pr_view,
            now=now_t,
        )
        for a in actions:
            if isinstance(a, PrConflictNudgeAction):
                nudge_ticks.append(tick)
            elif isinstance(a, PrConflictPushAction):
                push_ticks.append(tick)

    # AC#5 from the plan doc — no nudge on tick 1 (warm-up).
    assert 1 not in nudge_ticks
    # First nudge on tick 2.
    assert 2 in nudge_ticks
    # No further nudges across the 32-tick window (per-fingerprint dedup).
    assert nudge_ticks == [2], f"unexpected nudge ticks: {nudge_ticks}"
    # Push fires when age crosses 1800s. With first_seen at tick 1
    # (now=base_now) the age at tick N is (N-1)*60. age=1800 first
    # appears at tick 31, so that's where the 30-min ladder rung crosses.
    assert push_ticks, "expected a push within the first 32 ticks"
    assert push_ticks == [31], f"expected single push at tick 31, got {push_ticks}"
    # And the rule advanced last_pushed_threshold_s.
    assert detail[0]["last_pushed_threshold_s"] == 30 * 60


def test_pr_url_dedup_within_transcript(tmp_path):
    """Same PR mentioned 5 times in transcript → ONE pr_view call."""
    now = time.time()
    uuid = "uA"
    transcript = _polling_transcript("acme/backend", 835) * 3
    _write_jsonl(tmp_path / f"{uuid}.jsonl", transcript)

    call_count = {"n": 0}

    def counting_pr_view(num, *, repo):
        call_count["n"] += 1
        return {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        }

    pr_conflict_block.decide(
        state=_state({
            "A": _active_worker(issue_num=751, uuid=uuid, elapsed_minutes=30, now=now),
            "B": None,
            "C": None,
        }),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_pr_conflict_detail=[],
        pr_view_fn=counting_pr_view,
        now=now,
    )
    assert call_count["n"] == 1, "should dedup PR queries within a single tick"
