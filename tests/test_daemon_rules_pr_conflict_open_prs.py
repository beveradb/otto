"""Tests for the pr_conflict_open_prs rule (workspace#944).

Orthogonal axis to workspace#751's transcript-axis rule. Catches open
worker PRs that go DIRTY/BEHIND/CONFLICTING regardless of whether an
active worker is polling them — closes the bot#150/#152/#154 hole
(2026-05-09 monitoring-loop incident).
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from otto.daemon.actions import (
    PrConflictCommentAction,
    PrConflictLogAction,
    PrConflictNudgeAction,
    PrConflictPushAction,
    PrConflictRedispatchAction,
)
from otto.daemon.rules import pr_conflict_open_prs


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_WORKER_FOOTER = (
    "Co-Authored-By: Claude Opus 4.7 <noreply@anthropic.com>\n"
    "🤖 Generated with [Claude Code](https://claude.com/claude-code)"
)


def _state(active_workers, panes=None):
    """Build a minimal state dict."""
    return {
        "panes": panes
        or {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active_workers,
    }


def _assistant_turn_with_bash(command: str, text: str = "") -> dict:
    content: list[dict] = []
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
        "timestamp": "2026-05-09T18:33:00.000Z",
    }


def _write_jsonl_with_pr_create(
    jsonl_path: Path, repo: str, pr_num: int,
) -> None:
    """Write a JSONL containing a `gh pr create` event whose stdout
    includes the canonical PR URL — the natural signal a worker
    opened the PR."""
    pr_url = f"https://github.com/{repo}/pull/{pr_num}"
    lines = [
        _assistant_turn_with_bash(
            f"gh pr create --title 'fix: thing' --body '...' --repo {repo}",
            text=f"Opening PR. Created at {pr_url}",
        ),
    ]
    jsonl_path.parent.mkdir(parents=True, exist_ok=True)
    with open(jsonl_path, "w") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")


def _make_pr_view_fn(responses: dict[tuple[str, int], dict]):
    """Stub for ``pr_view_fn(num, *, repo)``."""
    def fn(num: int, *, repo: str) -> dict:
        if (repo, num) not in responses:
            raise AssertionError(
                f"unexpected pr_view call for {repo}#{num}; "
                f"available: {list(responses.keys())}"
            )
        return responses[(repo, num)]
    return fn


def _dirty_pr_view(
    *,
    files: list[str] | None = None,
    body_extra: str = "",
    created_offset_s: float = -3600.0,
    state: str = "OPEN",
    mss: str = "DIRTY",
    mergeable: str = "CONFLICTING",
    parent_close_keyword: str = "Closes #944",
) -> dict:
    """Helper that builds a minimal `gh pr view` response shape."""
    created_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ",
        time.gmtime(time.time() + created_offset_s),
    )
    return {
        "state": state,
        "mergeStateStatus": mss,
        "mergeable": mergeable,
        "createdAt": created_iso,
        "files": [{"path": p} for p in (files or ["src/foo.py", "src/bar.py"])],
        "body": f"## Summary\nthing.\n\n{parent_close_keyword}\n\n{_WORKER_FOOTER}\n{body_extra}",
    }


def _active_worker(
    *, issue_num: int, uuid: str, started_minutes_ago: float = 30,
) -> dict:
    """Build an active_workers entry pegged to ``uuid``."""
    started_ts = time.time() - started_minutes_ago * 60
    return {
        "issue_num": issue_num,
        "claude_session_uuid": uuid,
        "started_at": time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(started_ts),
        ),
    }


# ---------------------------------------------------------------------------
# AC#i — DIRTY while worker active vs. exited
# ---------------------------------------------------------------------------


def test_dirty_with_active_worker_emits_comment_plus_nudge(tmp_path):
    """Worker still holding the slot → comment + in-pane nudge."""
    repo = "acme/bot"
    pr_num = 150
    uuid = "session-active-A"
    now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})

    # Two ticks: warm-up + act.
    prior: list[dict] = []
    for tick in range(2):
        now_t = now + tick * (pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 60)
        actions, prior = pr_conflict_open_prs.decide(
            state=_state({
                "A": _active_worker(issue_num=944, uuid=uuid),
                "B": None,
                "C": None,
            }),
            claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            previously_detail=prior,
            pr_view_fn=pr_view,
            now=now_t,
        )

    types = [type(a) for a in actions]
    assert PrConflictCommentAction in types
    assert PrConflictNudgeAction in types
    # No exited-path action since slot is live.
    assert PrConflictRedispatchAction not in types

    comment = next(a for a in actions if isinstance(a, PrConflictCommentAction))
    assert comment.repo == repo
    assert comment.pr_num == pr_num
    assert comment.conflict_state == "DIRTY"
    # Conflicting files captured from `files` field.
    assert "src/foo.py" in comment.conflicting_files
    assert "src/bar.py" in comment.conflicting_files
    # Fingerprint includes conflict state for DIRTY → clean → DIRTY.
    assert comment.fingerprint == (
        f"pr-conflict-open:{repo}#{pr_num}:DIRTY"
    )


def test_dirty_with_exited_worker_emits_comment_plus_redispatch(tmp_path):
    """Worker has exited the slot → comment + parent-issue redispatch."""
    repo = "acme/bot"
    pr_num = 152
    uuid = "session-exited-A"
    now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})

    prior: list[dict] = []
    # NO active worker on this UUID — slot already released.
    for tick in range(2):
        now_t = now + tick * (pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 60)
        actions, prior = pr_conflict_open_prs.decide(
            state=_state({"A": None, "B": None, "C": None}),
            claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            previously_detail=prior,
            pr_view_fn=pr_view,
            now=now_t,
        )
    types = [type(a) for a in actions]
    assert PrConflictCommentAction in types
    assert PrConflictRedispatchAction in types
    assert PrConflictNudgeAction not in types
    re = next(a for a in actions if isinstance(a, PrConflictRedispatchAction))
    assert re.parent_issue_num == 944
    assert re.repo == repo
    assert re.pr_num == pr_num
    assert "src/foo.py" in re.conflicting_files


# ---------------------------------------------------------------------------
# AC#ii — dedup of comment+log for steady DIRTY state across 5 ticks
# ---------------------------------------------------------------------------


def test_steady_dirty_5_ticks_fires_exactly_once(tmp_path):
    """5 consecutive DIRTY ticks → 1 comment + 1 redispatch + 1 surface log."""
    repo = "acme/bot"
    pr_num = 154
    uuid = "session-exited-B"
    base_now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})

    prior: list[dict] = []
    comment_count = 0
    redispatch_count = 0
    nudge_count = 0
    for tick in range(5):
        # Tick 1 = warm-up. Tick 2 = action. Ticks 3-5 = dedup-silent.
        if tick == 0:
            now_t = base_now
        else:
            now_t = (
                base_now
                + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S
                + 60 * tick
            )
        actions, prior = pr_conflict_open_prs.decide(
            state=_state({"A": None, "B": None, "C": None}),
            claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            previously_detail=prior,
            pr_view_fn=pr_view,
            now=now_t,
        )
        for a in actions:
            if isinstance(a, PrConflictCommentAction):
                comment_count += 1
            elif isinstance(a, PrConflictRedispatchAction):
                redispatch_count += 1
            elif isinstance(a, PrConflictNudgeAction):
                nudge_count += 1
    assert comment_count == 1, (
        f"comment fired {comment_count}× across 5 ticks; expected exactly 1"
    )
    assert redispatch_count == 1
    assert nudge_count == 0


# ---------------------------------------------------------------------------
# AC#iii — DIRTY → clean → DIRTY produces two distinct fingerprints
# ---------------------------------------------------------------------------


def test_dirty_clean_dirty_produces_two_comments(tmp_path):
    """Flip DIRTY → clean → DIRTY → two distinct fingerprints, two comments."""
    repo = "acme/bot"
    pr_num = 160
    uuid = "session-clean-flip"
    base_now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)

    # Three different `pr_view_fn` instances modelling the GH-state
    # sequence: DIRTY then CLEAN then DIRTY again.
    dirty_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})
    clean_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view(
        mss="CLEAN", mergeable="MERGEABLE",
    )})

    prior: list[dict] = []
    state = _state({"A": None, "B": None, "C": None})
    comments_seen: list[PrConflictCommentAction] = []

    def _tick(now_t, view_fn):
        nonlocal prior
        actions, prior = pr_conflict_open_prs.decide(
            state=state, claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            previously_detail=prior, pr_view_fn=view_fn, now=now_t,
        )
        for a in actions:
            if isinstance(a, PrConflictCommentAction):
                comments_seen.append(a)

    # Phase 1: DIRTY for two ticks (warm-up + action).
    _tick(base_now, dirty_view)
    _tick(
        base_now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 60,
        dirty_view,
    )
    # Phase 2: PR cleaned (DIRTY entry drops from detail).
    _tick(
        base_now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 120,
        clean_view,
    )
    # Phase 3: DIRTY again — fresh warm-up + action.
    _tick(
        base_now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S * 2 + 240,
        dirty_view,
    )
    _tick(
        base_now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S * 3 + 300,
        dirty_view,
    )

    assert len(comments_seen) == 2, (
        f"expected exactly 2 comments across flip; got {len(comments_seen)}"
    )
    # Both fingerprints carry conflict_state=DIRTY but they're separate
    # detection events.
    assert all(c.conflict_state == "DIRTY" for c in comments_seen)


# ---------------------------------------------------------------------------
# AC#iv — cross-worker cascade guard delays nudge by exactly one tick
# ---------------------------------------------------------------------------


def test_cascade_guard_delays_action_by_one_tick(tmp_path):
    """A peer PR merged within the cascade window defers the action by 1 tick."""
    repo = "acme/bot"
    pr_num = 200
    uuid = "session-cascade"
    base_now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})

    # Peer PR merged 60s before this PR's first-DIRTY observation.
    recent_merges = [{
        "repo": "acme/workspace",
        "pr_num": 888,
        "merged_ts": base_now - 60,
    }]

    prior: list[dict] = []
    state = _state({"A": None, "B": None, "C": None})

    # Tick 1: warm-up (no cascade check yet — it only runs post-warmup).
    actions, prior = pr_conflict_open_prs.decide(
        state=state, claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=prior, pr_view_fn=pr_view,
        recent_pr_merges=recent_merges, now=base_now,
    )
    assert all(isinstance(a, PrConflictLogAction) for a in actions)

    # Tick 2: warm-up done, cascade applies → another log entry, no surface.
    second_tick_now = (
        base_now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 60
    )
    actions, prior = pr_conflict_open_prs.decide(
        state=state, claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=prior, pr_view_fn=pr_view,
        recent_pr_merges=recent_merges, now=second_tick_now,
    )
    assert all(isinstance(a, PrConflictLogAction) for a in actions), (
        f"cascade-guard tick should be log-only; got {[type(a).__name__ for a in actions]}"
    )
    cascade_log = next(
        a for a in actions if a.reason == "cascade-guard-delay"
    )
    assert cascade_log.correlated_with_pr == "acme/workspace#888"

    # Tick 3: cascade exhausted → surface actions fire.
    third_tick_now = second_tick_now + 60
    actions, prior = pr_conflict_open_prs.decide(
        state=state, claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=prior, pr_view_fn=pr_view,
        recent_pr_merges=recent_merges, now=third_tick_now,
    )
    types = [type(a) for a in actions]
    assert PrConflictCommentAction in types
    assert PrConflictRedispatchAction in types


# ---------------------------------------------------------------------------
# AC#v — pr-review-required pause routes via push not pane
# ---------------------------------------------------------------------------


def test_pr_review_required_autonomy_routes_via_push(tmp_path):
    """An active slot in ``awaiting_review_slots`` → push, not pane nudge."""
    repo = "acme/bot"
    pr_num = 250
    uuid = "session-paused-B"
    now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): _dirty_pr_view()})

    prior: list[dict] = []
    state = _state({
        "A": None,
        "B": _active_worker(issue_num=944, uuid=uuid),
        "C": None,
    })
    for tick in range(2):
        now_t = (
            now if tick == 0
            else now + pr_conflict_open_prs._DEFAULT_WARMUP_WINDOW_S + 60
        )
        actions, prior = pr_conflict_open_prs.decide(
            state=state,
            claude_dir=tmp_path,
            live_uuids={"U-A", "U-B", "U-C"},
            awaiting_review_slots={"B"},
            previously_detail=prior,
            pr_view_fn=pr_view,
            now=now_t,
        )

    types = [type(a) for a in actions]
    assert PrConflictPushAction in types
    assert PrConflictNudgeAction not in types
    # Comment still fires regardless of worker state.
    assert PrConflictCommentAction in types
    push = next(a for a in actions if isinstance(a, PrConflictPushAction))
    assert push.slot == "B"
    assert push.repo == repo
    assert push.pr_num == pr_num


# ---------------------------------------------------------------------------
# AC#vi — JSONL log entry shape matches otto web UI consumer
# ---------------------------------------------------------------------------


def test_log_entry_shape_matches_web_ui_consumer(tmp_path, monkeypatch):
    """Apply layer's ``audit_log.append`` carries the AC#3 fields.

    Verifies the args dict written to ``runtime/log.jsonl`` contains:
    pr_url, conflict_state, conflicting_files, action_taken, fingerprint
    — exactly what ``web.activity._normalize_log`` will surface in the
    activity timeline.
    """
    from otto.daemon import apply as apply_mod
    audit_calls: list[dict] = []
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    repo = "acme/bot"
    pr_num = 270
    fp = pr_conflict_open_prs.open_pr_fingerprint(
        repo=repo, pr_num=pr_num, conflict_state="DIRTY",
    )
    action = PrConflictLogAction(
        repo=repo, pr_num=pr_num, conflict_state="DIRTY",
        fingerprint=fp, reason="warmup-tick",
    )
    apply_mod.apply_pr_conflict_log(action)

    assert len(audit_calls) == 1
    entry = audit_calls[0]
    assert entry["cmd"] == "daemon.pr_conflict.observed"
    args = entry["args"]
    # AC#3 canonical fields:
    assert args["pr_url"] == f"https://github.com/{repo}/pull/{pr_num}"
    assert args["conflict_state"] == "DIRTY"
    assert args["conflicting_files"] == []
    assert args["action_taken"] == "observed"
    assert args["fingerprint"] == fp
    # Sanity: web.activity._normalize_log reads `cmd`, `args`, `by_pane`.
    assert entry["by_pane"] == "daemon"
    # Sanity: it must be JSON-serialisable (log.jsonl writes via
    # `json.dumps`).
    json.dumps(entry)


# ---------------------------------------------------------------------------
# Negative paths — filters and guards
# ---------------------------------------------------------------------------


def test_non_worker_pr_skipped(tmp_path):
    """An operator-authored PR (no Claude footer) → no action."""
    repo = "acme/workspace"
    pr_num = 100
    uuid = "session-operator"
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({(repo, pr_num): {
        "state": "OPEN",
        "mergeStateStatus": "DIRTY",
        "mergeable": "CONFLICTING",
        "createdAt": "2025-12-01T00:00:00Z",
        "files": [{"path": "Makefile"}],
        "body": "## Summary\nManual fix by Alice.",  # no footer
    }})
    actions, current = pr_conflict_open_prs.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=[],
        pr_view_fn=pr_view,
        now=time.time(),
    )
    assert actions == []
    assert current == []


def test_freshly_opened_pr_skipped(tmp_path):
    """PR < freshness threshold old → skip (mergeable=UNKNOWN window)."""
    repo = "acme/bot"
    pr_num = 300
    uuid = "session-fresh"
    now = time.time()
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({
        (repo, pr_num): _dirty_pr_view(created_offset_s=-30),
    })
    actions, current = pr_conflict_open_prs.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=[],
        pr_view_fn=pr_view,
        now=now,
    )
    assert actions == []


def test_pr_view_failure_swallowed(tmp_path):
    """A `pr_view_fn` raising shouldn't crash the tick."""
    repo = "acme/bot"
    pr_num = 400
    uuid = "session-bad-gh"
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)

    def bad_view(num, *, repo):
        raise RuntimeError("rate limit")

    actions, current = pr_conflict_open_prs.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=[],
        pr_view_fn=bad_view,
        now=time.time(),
    )
    assert actions == []
    assert current == []


def test_old_jsonl_skipped(tmp_path):
    """A JSONL older than the recency cutoff is not scanned."""
    import os
    repo = "acme/bot"
    pr_num = 500
    uuid = "session-ancient"
    jsonl = tmp_path / f"{uuid}.jsonl"
    _write_jsonl_with_pr_create(jsonl, repo, pr_num)
    # Backdate the file's mtime to 30 days ago.
    old_mtime = time.time() - 30 * 24 * 60 * 60
    os.utime(jsonl, (old_mtime, old_mtime))

    pr_view = _make_pr_view_fn({})  # must not be called
    actions, current = pr_conflict_open_prs.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=[],
        pr_view_fn=pr_view,
        now=time.time(),
    )
    assert actions == []


def test_blocked_on_checks_not_conflict(tmp_path):
    """mergeStateStatus=BLOCKED (waiting on checks) does NOT trigger."""
    repo = "acme/bot"
    pr_num = 600
    uuid = "session-blocked"
    _write_jsonl_with_pr_create(tmp_path / f"{uuid}.jsonl", repo, pr_num)
    pr_view = _make_pr_view_fn({
        (repo, pr_num): _dirty_pr_view(mss="BLOCKED", mergeable="MERGEABLE"),
    })
    actions, current = pr_conflict_open_prs.decide(
        state=_state({"A": None, "B": None, "C": None}),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        previously_detail=[],
        pr_view_fn=pr_view,
        now=time.time(),
    )
    assert actions == []


def test_recent_pr_merges_from_log_parses_complete_events(tmp_path):
    """`_recent_pr_merges_from_log` extracts (repo, pr_num, ts) from
    `cmd=complete` entries within the cascade window."""
    now = time.time()
    log_path = tmp_path / "log.jsonl"
    recent_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 60),
    )
    old_iso = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600),
    )
    with open(log_path, "w") as fh:
        # Recent — should be picked up.
        fh.write(json.dumps({
            "ts": recent_iso,
            "cmd": "complete",
            "args": {"num": 944, "prs": {"workspace": "754"}},
            "result": {"status": "all-ticked"},
            "by_pane": "manager",
        }) + "\n")
        # Out of window — should be ignored.
        fh.write(json.dumps({
            "ts": old_iso,
            "cmd": "complete",
            "args": {"num": 700, "prs": {"backend": "999"}},
            "result": {"status": "all-ticked"},
            "by_pane": "manager",
        }) + "\n")
        # Different cmd — should be ignored.
        fh.write(json.dumps({
            "ts": recent_iso,
            "cmd": "dispatch",
            "args": {"num": 800},
            "result": "ok",
            "by_pane": "daemon",
        }) + "\n")
    merges = pr_conflict_open_prs._recent_pr_merges_from_log(
        log_path, now=now, cascade_window_s=120,
    )
    assert len(merges) == 1
    assert merges[0]["repo"] == "acme/workspace"
    assert merges[0]["pr_num"] == 754


def test_extract_parent_issue_num_same_repo():
    body = "## Summary\nfix.\n\nCloses #944\n\nGenerated with [Claude Code]"
    assert pr_conflict_open_prs._extract_parent_issue_num(body) == 944


def test_extract_parent_issue_num_cross_repo():
    body = (
        "Cross-repo PR.\n\nCloses acme/workspace#751\n\n"
        "Generated with Claude Code"
    )
    assert pr_conflict_open_prs._extract_parent_issue_num(body) == 751


def test_extract_parent_issue_num_missing():
    body = "intermediate PR in bundle — no close keyword."
    assert pr_conflict_open_prs._extract_parent_issue_num(body) is None
