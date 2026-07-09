"""One synchronous tick of the daemon: snapshot → decide → apply → log.

`tick_once()` is the testability lever — every test exercises one tick
against fixture state. `run_forever()` is just `while not shutdown: tick;
sleep(interval)`. Process model is in process.py.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import time
from pathlib import Path

from otto import (
    config,
    context as context_mod,
    control_plane_client,
    gh,
    issue,
    log as audit_log,
    pane_state,
    safe_prompts,
    state,
)
from otto._engineer import assignee_scope as _engineer_assignee_scope
from otto._engineer import engineer_name as _engineer_name
from otto.backends.base import detect_backend, NoSupportedBackend
from otto.commands import escalate_prompt as escalate_prompt_cmd
from otto.config import WORKSPACE_REPO, state_label
from otto.daemon import apply as apply_mod
from otto.daemon import host_facts
from otto.daemon.actions import (
    Action,
    AutoUpdateWedgePushAction,
    ContentBlockPushbulletAction,
    GhostPushbulletAction,
    PrConflictPushAction,
    SilentStarvationPushAction,
    StalePromptPushbulletAction,
    StuckPushbulletAction,
)
from otto.daemon.rate_limiter import RollingHourLimiter
from otto.daemon import wake as wake_mod
from otto.daemon.rules import (
    archive_deferred,
    auto_checkpoint,
    auto_resume_rate_limit,
    auto_ungate,
    close_on_dev_merge,
    detect_auto_update_wedge,
    detect_content_block,
    detect_ghost,
    detect_pane_content_wedge,
    detect_rate_limit,
    detect_silent_starvation,
    detect_stale_in_progress,
    detect_stuck,
    disable_premature_plan_automerge,
    emit_heartbeat_probe,
    dispatch_to_idle,
    orphan_to_triage,
    pr_conflict_block,
    pr_conflict_open_prs,
    pr_review_auto_release,
    recover_stale_in_progress,
    redispatch_on_approve,
    re_triage,
    recycle_idle,
    release_closed_slot,
    release_idle_in_terminal_state,
    stale_prompts,
    verify_pending,
)
# Issue #149: the standalone `triage` rule has been deleted. Needs-triage
# issues now feed `dispatch_to_idle` alongside backlog and run through the
# same worker-slot dispatch path. The legacy daemon-side `claude --print`
# triage subprocess (`apply_triage` / `triage_runner`) is kept only as the
# fallback `re_triage` path until PR 7 retires it.


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


# Workspace#849 — claude.ai usage helper. Re-exported from
# ``otto.usage_client`` so both the daemon and the CLI override path share one
# implementation. Re-bound here as ``_read_seven_day_usage`` so the existing
# test fixture in ``tests/conftest.py`` (which monkeypatches this attribute)
# keeps working.
def _read_seven_day_usage() -> tuple[float | None, datetime.datetime | None]:
    from otto.usage_client import get_seven_day_usage  # noqa: PLC0415
    return get_seven_day_usage()


def _load_journal_state(log_path: Path) -> dict:
    """Reconstruct previously-ghost set + rate-limiter timestamps from the latest tick line."""
    empty = {
        "previously_ghost": set(),
        "push_timestamps": [],
        "tick_num": 0,
        "previously_pushed_prompts": set(),
        "previously_stuck": set(),
        "previously_seen_queue": set(),
        "previously_idle_slots": set(),
        "previously_ghost_tick_counts": {},
        "previously_rebuild_since_tick": None,
        "previously_rebuild_since_ts": None,
        # workspace#436 — content-block dedup, same shape as previously_stuck
        "previously_blocked": set(),
        # workspace#553 — structured per-block detail (slot, issue_num, kind,
        # fingerprint, first_seen_at, first_seen_ts, last_pushed_threshold_s,
        # pane_fingerprint). Used by detect_content_block for the re-escalation
        # ladder + pane-fingerprint liveness gate. Empty list when starting
        # fresh.
        "previously_blocked_detail": [],
        # workspace#751 — structured per-PR-conflict detail (slot, issue_num,
        # repo, pr_num, merge_state_status, fingerprint, first_seen_at,
        # first_seen_ts, last_pushed_threshold_s, nudged_at). Used by
        # pr_conflict_block for the warm-up gate + re-escalation ladder.
        # Empty list when starting fresh / on rolling upgrade.
        "previously_pr_conflict_detail": [],
        # workspace#944 — open-PR conflict detail (orthogonal to #751).
        # Same carry-forward shape but keyed by (PR, conflict-state)
        # fingerprint rather than slot; used for the warm-up gate +
        # cascade-guard delay + dedup of one-time PR comment.
        "previously_pr_conflict_open_detail": [],
        # workspace#704 — silent-starvation debounce + dedup state.
        # ``previously_silent_starvation_consecutive_ticks`` is the run
        # length of the predicate (open backlog exists + in-scope empty
        # + idle slot exists); 0 when the predicate is currently false.
        # ``previously_silent_starvation_pushed_fingerprint`` is the
        # ``(in_scope, total)`` tuple we last pushed for, or None if we
        # haven't pushed yet in this run.
        "previously_silent_starvation_consecutive_ticks": 0,
        "previously_silent_starvation_pushed_fingerprint": None,
        # workspace#766 — auto-update wedge dedup. The reason string of
        # the most recent bail we already pushed for, or None if we
        # haven't pushed (or a deploy has reset it). detect_auto_update_wedge
        # gates re-pushes by exact-string match on this.
        "previously_auto_update_wedge_fingerprint": None,
        # workspace#797 — pane-content wedge detail. List of dicts:
        # {slot, issue_num, pane_fingerprint, first_seen_at, first_seen_ts,
        # last_pushed_threshold_s}. Empty list when starting fresh / on
        # rolling upgrade.
        "previously_pane_wedge_detail": [],
        # workspace#860 — set of issue numbers we've already pushed
        # about for stale-in-progress (label set, no live slot). Per-issue
        # dedup; entries drop out automatically when the issue exits the
        # stale state (label transitions away, or a slot picks it up).
        "previously_stale_in_progress_issue_nums": set(),
        # workspace#1473 — per-issue debounce clock for the orphan-recovery
        # rule. List of {issue_num, first_seen_at, first_seen_ts} dicts; an
        # issue carries forward while it remains stale, and drops out once it
        # recovers / a slot picks it up / the label flips (re-arming the
        # debounce). Empty on cold-start / rolling upgrade.
        "previously_stale_in_progress_detail": [],
        # workspace#863 — epoch timestamp of the last heartbeat probe
        # emission. None on cold-start so the first tick after a daemon
        # bounce emits immediately (Alice gets confirmation the
        # restart didn't break the push channel).
        "previously_heartbeat_probe_emitted_ts": None,
    }
    if not log_path.exists():
        return empty
    last_line = None
    with open(log_path) as fh:
        for line in fh:
            if line.strip():
                last_line = line
    if not last_line:
        return empty
    try:
        entry = json.loads(last_line)
    except json.JSONDecodeError:
        return empty
    return {
        "previously_ghost": set(entry.get("ghost_panes", [])),
        "push_timestamps": entry.get("push_timestamps", []),
        "tick_num": entry.get("tick_num", 0),
        "previously_pushed_prompts": set(entry.get("previously_pushed_prompts", [])),
        "previously_stuck": set(entry.get("stuck_panes", [])),
        # workspace#208 — wake-pipe edge-detection. Track which queue items and
        # which idle slots we saw last tick so we can fire wake events only on
        # transitions (not every tick a slot has been idle).
        "previously_seen_queue": set(entry.get("seen_queue", [])),
        "previously_idle_slots": set(entry.get("idle_slots", [])),
        # workspace#324 — per-slot consecutive ghost-tick counter for the
        # rebuild-alert escalation. detect_ghost emits a one-shot Pushbullet
        # on transition, but doesn't track persistence; without this, the
        # 2026-04-28 incident (1962 ticks of "ghost_panes": ["A","B","C"])
        # would have repeated invisibly.
        "previously_ghost_tick_counts": dict(
            entry.get("ghost_tick_counts", {}) or {}
        ),
        # workspace#324 — first-crossing tick + timestamp for the active
        # rebuild alert. Set on the tick where the threshold is first
        # crossed, preserved while the alert remains active, cleared when
        # all slots drop below threshold. Without this the alert would
        # report the *current* tick as the onset, hiding the persistence
        # duration the manager actually needs to see (the 2026-04-28
        # incident's 3.5h would have read as "1 minute").
        "previously_rebuild_since_tick": (
            entry.get("needs_rebuild", {}) or {}
        ).get("since_tick"),
        "previously_rebuild_since_ts": (
            entry.get("needs_rebuild", {}) or {}
        ).get("since_ts"),
        # workspace#436 — preserved across paused ticks too (see _paused
        # branch below) so a re-blocked pane after unpause re-fires only
        # on real transitions.
        "previously_blocked": set(entry.get("content_blocks", []) or []),
        # workspace#553 — structured per-block detail. Empty list when the
        # daemon's prior tick predates this field (rolling upgrade).
        "previously_blocked_detail": list(
            entry.get("content_blocks_detail", []) or []
        ),
        # workspace#751 — structured per-PR-conflict detail.
        "previously_pr_conflict_detail": list(
            entry.get("pr_conflict_detail", []) or []
        ),
        # workspace#944 — open-PR conflict detail (orthogonal axis).
        "previously_pr_conflict_open_detail": list(
            entry.get("pr_conflict_open_detail", []) or []
        ),
        # workspace#704 — silent-starvation debounce + dedup. Both
        # default to the no-starvation state (counter=0, fingerprint=None)
        # when the journal predates these fields (rolling upgrade) so a
        # fresh starvation episode after the deploy starts a clean
        # 5-tick window.
        "previously_silent_starvation_consecutive_ticks": int(
            entry.get("silent_starvation_consecutive_ticks", 0) or 0
        ),
        "previously_silent_starvation_pushed_fingerprint": (
            tuple(entry["silent_starvation_pushed_fingerprint"])
            if isinstance(
                entry.get("silent_starvation_pushed_fingerprint"), list
            )
            else None
        ),
        # workspace#766 — auto-update wedge dedup. Stored as a plain
        # string in the journal (the bail's reason field, e.g.
        # "tracked_diff"). Defaults to None on rolling upgrade.
        "previously_auto_update_wedge_fingerprint": (
            entry.get("auto_update_wedge_fingerprint") or None
        ),
        # workspace#797 — per-slot pane-content wedge detail. Carries
        # forward across ticks so the rule can compute fingerprint
        # stagnation age. Empty list when journal predates this field.
        "previously_pane_wedge_detail": list(
            entry.get("pane_wedge_detail", []) or []
        ),
        # workspace#860 — issue numbers we've already pushed about for
        # stale-in-progress. Stored as a list in the journal (JSON has
        # no native set) and rehydrated here.
        "previously_stale_in_progress_issue_nums": set(
            entry.get("stale_in_progress_pushed_issue_nums", []) or []
        ),
        # workspace#1473 — orphan-recovery debounce clock. List of detail
        # dicts; empty when the journal predates this field (rolling upgrade).
        "previously_stale_in_progress_detail": list(
            entry.get("stale_in_progress_detail", []) or []
        ),
        # workspace#863 — epoch ts of last heartbeat probe emission.
        "previously_heartbeat_probe_emitted_ts": (
            entry.get("heartbeat_probe_emitted_ts") or None
        ),
    }


def _compute_ghost_tick_counts(
    *, current_ghosts: set[str], previous_counts: dict[str, int],
) -> dict[str, int]:
    """Workspace#324 — track consecutive-tick persistence for ghost slots.

    Slots currently ghost: increment by 1 (or start at 1 if newly ghost).
    Slots that recovered (no longer in ``current_ghosts``): drop from the
    map entirely so the journal entry stays sparse and the count resets
    cleanly when they go ghost again.
    """
    return {slot: previous_counts.get(slot, 0) + 1 for slot in current_ghosts}


def _needs_rebuild_alert(
    *,
    ghost_tick_counts: dict[str, int],
    threshold: int,
    tick_num: int,
    now_iso: str,
    previous_since_tick: int | None,
    previous_since_ts: str | None,
) -> dict | None:
    """Workspace#324 — escalate when any slot crosses the consecutive-tick threshold.

    Returns a structured alert dict suitable for embedding in the daemon
    tick journal entry, or ``None`` if no slot has crossed the threshold.
    The alert is a leading indicator the manager (`/wfm-check-in`) reads
    to surface ``otto setup --rebuild`` as the next step — exactly the
    signal that was missing during the 2026-04-28 incident.

    ``since_tick`` / ``since_ts`` reflect the *first* tick the alert went
    active in this persistence window — preserved across subsequent ticks
    via ``previous_since_tick`` / ``previous_since_ts`` from the journal.
    On the first crossing both previous_* args will be ``None`` and the
    current tick is used. When all slots drop below threshold the alert
    returns ``None`` and the next persistence window starts fresh.
    """
    over = sorted(slot for slot, count in ghost_tick_counts.items() if count >= threshold)
    if not over:
        return None
    since_tick = previous_since_tick if previous_since_tick is not None else tick_num
    since_ts = previous_since_ts if previous_since_ts is not None else now_iso
    return {
        "since_tick": since_tick,
        "since_ts": since_ts,
        "ghost_slots": over,
        "consecutive_ticks": max(ghost_tick_counts[slot] for slot in over),
        "threshold": threshold,
        "reason": f"ghost panes persisted ≥ {threshold} consecutive ticks",
        "recovery": "otto setup --rebuild",
    }


def _is_pushbullet_action(a: Action) -> bool:
    return isinstance(
        a,
        (
            StuckPushbulletAction,
            GhostPushbulletAction,
            StalePromptPushbulletAction,
            ContentBlockPushbulletAction,
            PrConflictPushAction,
            SilentStarvationPushAction,
            AutoUpdateWedgePushAction,
        ),
    )


# workspace#207 — autonomy levels that pause the worker for human review.
# Centralised so any future review-flavoured level extends the exemption set
# automatically.
_AWAITING_REVIEW_AUTONOMIES: frozenset[str] = frozenset(
    {"pr-review-required", "plan-review-required"}
)


def _awaiting_review_slots(s: dict) -> set[str]:
    """Slots whose worker is intentionally paused at an autonomy checkpoint.

    Returns slot letters (subset of A/B/C). Used by the daemon to exempt
    those slots from stuck-detection (workspace#207). Does at most one
    `gh issue view` per active slot — capped at 3 calls per tick.

    Tolerant of GH errors: a failed lookup returns the slot OUT of the set
    (i.e. stuck-detection still fires) rather than masking a real stuck
    worker. The cost of a false push is one Pushbullet; the cost of a
    suppressed push is silent loss of oversight.
    """
    out: set[str] = set()
    active = s.get("active_workers") or {}
    for slot, worker in active.items():
        if not worker:
            continue
        if worker.get("manual"):
            continue  # operator-driven; daemon stays out anyway
        num = worker.get("issue_num")
        if not num:
            continue
        try:
            data = gh.issue_view(num, repo=WORKSPACE_REPO, fields=("labels",))
        except Exception:
            continue
        level = issue.get_autonomy(data.get("labels", []))
        if level in _AWAITING_REVIEW_AUTONOMIES:
            out.add(slot)
    return out


def _fetch_full_awaiting_input(awaiting_input_summaries: list[dict]) -> list[dict]:
    """For each awaiting-input issue, fetch full body + comments + labels.

    Workspace#1229: ``labels`` is required so ``redispatch_on_approve.decide``
    can read the issue's autonomy label off ``raw.get("labels", [])``.
    Dropping labels here makes the autonomy filter resolve to ``None`` for
    every issue and the rule silently skips them all.
    """
    out: list[dict] = []
    for q in awaiting_input_summaries:
        full = gh.issue_view(
            q["number"],
            repo=WORKSPACE_REPO,
            fields=("body", "title", "comments", "labels"),
        )
        full["number"] = q["number"]
        out.append(full)
    return out


def tick_once(*, log_path: Path | None = None) -> dict:
    """Run one tick. Returns the journal entry written to the tick log."""
    log_path = log_path or config.DAEMON_LOG_PATH
    log_path.parent.mkdir(parents=True, exist_ok=True)

    journal = _load_journal_state(log_path)
    tick_num = journal["tick_num"] + 1
    rl = RollingHourLimiter(
        limit=config.daemon_push_rate_limit(),
        load=journal["push_timestamps"],
    )

    s = state.load()
    if not s.get("daemon_enabled", True):
        entry = {
            "ts": _now_iso(),
            "tick_num": tick_num,
            "paused": True,
            "action_count": 0,
            "ghost_panes": sorted(journal["previously_ghost"]),
            "push_timestamps": rl.dump(),
            "previously_pushed_prompts": sorted(journal["previously_pushed_prompts"]),
            # workspace#208 — preserve wake-pipe edge-detection state across
            # paused ticks so the resume tick fires only on real transitions.
            "seen_queue": sorted(journal["previously_seen_queue"]),
            "idle_slots": sorted(journal["previously_idle_slots"]),
            # workspace#324 — preserve ghost-tick counts across pauses so the
            # alert state survives a temporary daemon disable/enable.
            "ghost_tick_counts": dict(journal["previously_ghost_tick_counts"]),
            # workspace#436 — preserve content-block dedup state across
            # pauses for the same reason; without this every unpause
            # would re-fire content-block Pushbullets for any blocks
            # held during the pause.
            "content_blocks": sorted(journal["previously_blocked"]),
            # workspace#553 — preserve structured detail too so first_seen_at
            # and the re-escalation ladder survive an unpause without rolling
            # the clock back.
            "content_blocks_detail": list(journal["previously_blocked_detail"]),
            # workspace#751 — preserve PR-conflict dedup state across pauses
            # for the same reason; without this every unpause would re-fire
            # nudges + pushes for any conflict held during the pause.
            "pr_conflict_detail": list(journal["previously_pr_conflict_detail"]),
            # workspace#944 — preserve open-PR conflict dedup across pauses.
            "pr_conflict_open_detail": list(
                journal["previously_pr_conflict_open_detail"]
            ),
            # workspace#704 — preserve silent-starvation debounce + dedup
            # state across pauses for the same reason. Without this an
            # ongoing silent-starvation episode would re-fire at the
            # threshold every time the daemon is bounced.
            "silent_starvation_consecutive_ticks": journal[
                "previously_silent_starvation_consecutive_ticks"
            ],
            "silent_starvation_pushed_fingerprint": (
                list(journal["previously_silent_starvation_pushed_fingerprint"])
                if journal["previously_silent_starvation_pushed_fingerprint"]
                is not None
                else None
            ),
            # workspace#766 — preserve auto-update wedge dedup state across
            # paused ticks for the same reason as silent_starvation: an
            # ongoing wedge surviving a daemon bounce should not re-push.
            "auto_update_wedge_fingerprint": journal[
                "previously_auto_update_wedge_fingerprint"
            ],
            # workspace#797 — preserve pane-wedge dedup state across paused
            # ticks. Without this, a wedge that persists through a daemon
            # bounce would re-fire the first push on the next live tick.
            "pane_wedge_detail": list(journal["previously_pane_wedge_detail"]),
            # workspace#860 — preserve stale-in-progress dedup state across
            # paused ticks. Without this, a stale issue that persists
            # through a daemon bounce would re-fire on the next live tick.
            "stale_in_progress_pushed_issue_nums": sorted(
                journal["previously_stale_in_progress_issue_nums"]
            ),
            # workspace#1473 — preserve the orphan-recovery debounce clock
            # across paused ticks so an orphan that goes stale during a pause
            # doesn't reset its first_seen on unpause (which would re-arm the
            # full debounce window and delay recovery).
            "stale_in_progress_detail": list(
                journal["previously_stale_in_progress_detail"]
            ),
            # workspace#863 — preserve heartbeat probe ts across paused
            # ticks. Without this, every unpause would re-fire a probe
            # regardless of how recent the last one was.
            "heartbeat_probe_emitted_ts": journal[
                "previously_heartbeat_probe_emitted_ts"
            ],
        }
        # workspace#213 — keep publishing the heartbeat while paused. A
        # paused daemon is still alive; if it goes silent the control plane
        # (and the Team View) cannot tell "intentionally paused" from
        # "dead/offline" and shows ✗ Offline for a perfectly healthy VM.
        # Best-effort: failures are swallowed by the client. We don't have
        # live_uuids here (no tmux scan on a paused tick), so pass an empty
        # set — in_flight uuid_alive degrades to False, which is correct for
        # a daemon that isn't running liveness checks.
        paused_active = s.get("active_workers") or {}
        _publish_heartbeat(
            idle_slots={slot for slot, a in paused_active.items() if not a},
            active_workers=paused_active,
            live_uuids=set(),
            daemon_enabled=False,
            dispatch_enabled=not s.get("dispatch_paused", False),
        )
        with open(log_path, "a") as fh:
            fh.write(json.dumps(entry) + "\n")
        return entry

    # Snapshot the world. Issue #72: do NOT filter by assignee at the GH
    # query — escalations are stamped wfm:assignee:any (formerly :unassigned
    # pre-Plan-A) and would be silently skipped. Fetch the whole backlog by
    # state, then post-filter to this VM's dispatch scope. Plan A: the scope
    # comes from _engineer.assignee_scope() — (engineer, "any") on the
    # default VM, (engineer,) on non-default VMs.
    backlog_raw = gh.issue_list(
        repo=WORKSPACE_REPO,
        labels=[state_label("backlog")],
    )
    dispatch_scope = set(_engineer_assignee_scope())
    backlog = [
        it for it in backlog_raw
        if (issue.get_assignee(it.get("labels", [])) or "any") in dispatch_scope
    ]
    needs_triage_q = gh.issue_list(
        repo=WORKSPACE_REPO, labels=[state_label("needs-triage")],
    )
    awaiting_input_q = gh.issue_list(
        repo=WORKSPACE_REPO, labels=[state_label("awaiting-input")],
    )
    awaiting_input_full = _fetch_full_awaiting_input(awaiting_input_q)
    # workspace#506 — surface the triage-blocked count so compose_summary
    # can escalate the banner to ATTENTION on it. Every triage-blocked
    # issue is parked waiting on Alice's reply on the GH thread, so the
    # depth alone is a sufficient signal — no per-issue body fetch needed
    # (unlike awaiting_input, which is consumed by re_triage).
    triage_blocked_q = gh.issue_list(
        repo=WORKSPACE_REPO, labels=[state_label("triage-blocked")],
    )

    backend_kind: str | None = None
    backend = None
    try:
        backend = detect_backend()
        live_uuids = backend.live_session_uuids()
        backend_kind = backend.kind
    except NoSupportedBackend:
        # No iTerm2 / tmux available — daemon can't dispatch or ghost-detect,
        # but can still triage. Treat all panes as ghost.
        live_uuids = set()

    actions: list[Action] = []

    ghost_actions, current_ghosts = detect_ghost.decide(
        state=s, live_uuids=live_uuids, previously_ghost=journal["previously_ghost"],
    )
    actions.extend(ghost_actions)

    # Workspace#1119 + workspace#1222 — auto-release any slot whose bound
    # issue is either (a) already CLOSED on GH (workspace#1119) or
    # (b) OPEN but in a terminal worker state (workspace#1222 —
    # awaiting-input / triage-blocked / done) with an idle JSONL.
    #
    # Inverse of detect_stale_in_progress: that rule fires when the GH
    # label says in-progress but no slot owns the issue (and pushes to
    # Alice because the worker might still be running); these rules
    # fire when a slot owns an issue that has stopped being meaningful
    # work for the worker, and auto-release.
    #
    # Runs BEFORE dispatch_to_idle so a freed slot is dispatchable in
    # the same tick. Fail-safe: GH lookup failures simply drop out of
    # both info dicts so the rules emit no action for those slots; the
    # next tick retries. Single ``gh.issue_view`` per unique issue
    # covers both rules — labels come along for free with state +
    # closedAt.
    TERMINAL_STATE_LABELS = (
        state_label("done"),            # priority order: done >
        state_label("triage-blocked"),  # triage-blocked >
        state_label("awaiting-input"),  # awaiting-input
    )
    closed_issue_info: dict[int, str] = {}
    terminal_state_info: dict[int, str] = {}
    active_workers_snapshot = (s.get("active_workers") or {})
    seen_issue_nums: set[int] = set()
    for slot_worker in active_workers_snapshot.values():
        if slot_worker is None:
            continue
        try:
            num = int(slot_worker.get("issue_num"))
        except (TypeError, ValueError):
            continue
        if num in seen_issue_nums:
            continue
        seen_issue_nums.add(num)
        try:
            raw = gh.issue_view(
                num, repo=WORKSPACE_REPO,
                fields=("state", "closedAt", "labels"),
            )
        except Exception:
            continue  # AC#1(d): fail-safe — let next tick retry.
        if raw.get("state") == "CLOSED":
            closed_at = raw.get("closedAt")
            if closed_at:
                closed_issue_info[num] = closed_at
            # else: CLOSED with no closedAt is malformed; skip defensively.
        else:
            # OPEN — check for terminal-state labels (workspace#1222).
            label_names = {
                lab.get("name") for lab in (raw.get("labels") or [])
                if isinstance(lab, dict) and lab.get("name")
            }
            for term in TERMINAL_STATE_LABELS:
                if term in label_names:
                    terminal_state_info[num] = term
                    break

    actions.extend(release_closed_slot.decide(
        state=s,
        closed_issue_info=closed_issue_info,
    ))

    actions.extend(release_idle_in_terminal_state.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        terminal_state_info=terminal_state_info,
        idle_threshold_seconds=config.terminal_state_idle_release_seconds(),
    ))

    # workspace#1381 — daemon-enforced 1h auto-release for paused
    # pr-review-required / plan-review-required workers. The in-progress
    # counterpart to release_idle_in_terminal_state: that rule catches slots
    # whose issue already reached a terminal state; this one reproduces the
    # workspace#1120 worker self-release timer DAEMON-side so a wedged or
    # exited worker (poll loop stopped firing, or a survey overlay blocked
    # its turn) no longer holds its slot past the 1h mark. Runs BEFORE
    # dispatch_to_idle so a freed slot is dispatchable in the same tick.
    # Fail-safe: per-slot gh lookup failures inside the injected fetchers are
    # caught by the rule, so a transient outage drops the slot from this
    # tick's actions and the next tick retries.
    def _issue_fetcher_for_review(issue_num: int) -> dict:
        return gh.issue_view(
            issue_num,
            repo=WORKSPACE_REPO,
            fields=("state", "labels", "body", "comments"),
        )

    def _pr_info_for_review(full_repo: str, pr_num: int) -> dict | None:
        # full_repo is the ``owner/repo`` discovered from the worker's
        # transcript by pr_conflict_block._extract_pr_refs.
        try:
            view = gh.pr_view(pr_num, repo=full_repo, fields=("createdAt", "state"))
        except Exception:
            return None
        try:
            raw = gh.pr_comments_list(pr_num, repo=full_repo)
        except Exception:
            raw = []
        comments = [
            {
                "author": {"login": (c.get("user") or {}).get("login", "")},
                "createdAt": c.get("created_at", ""),
                "body": c.get("body", ""),
            }
            for c in (raw or [])
        ]
        return {
            "createdAt": view.get("createdAt", ""),
            "state": view.get("state", ""),
            "comments": comments,
        }

    actions.extend(pr_review_auto_release.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        approve_authors=config.approve_authors(),
        issue_fetcher=_issue_fetcher_for_review,
        pr_info_fetcher=_pr_info_for_review,
        timeout_seconds=config.review_required_timeout_seconds(),
        max_wait_seconds=config.review_required_max_wait_seconds(),
    ))

    # workspace#1494 — mechanical backstop for the plan-review gate: strip a
    # pending auto-merge from a plan-review-required worker's plan PR so green
    # CI can't land the plan ahead of review. Reuses the same transcript-based
    # PR discovery + issue fetcher as pr_review_auto_release; the PR fetcher
    # additionally reports auto-merge state + PR-thread comments (for the
    # /approve check). Best-effort vs the CI race; a structural no-op on repos
    # where auto-merge is disallowed (e.g. workspace). Runs BEFORE
    # dispatch_to_idle, like its review-pause sibling.
    def _pr_info_for_plan_automerge(full_repo: str, pr_num: int) -> dict | None:
        try:
            view = gh.pr_view(
                pr_num, repo=full_repo, fields=("state", "autoMergeRequest")
            )
        except Exception:
            return None
        try:
            raw = gh.pr_comments_list(pr_num, repo=full_repo)
        except Exception:
            raw = []
        comments = [
            {
                "author": {"login": (c.get("user") or {}).get("login", "")},
                "body": c.get("body", ""),
            }
            for c in (raw or [])
        ]
        return {
            "state": view.get("state", ""),
            # autoMergeRequest is null when auto-merge is not pending, else an
            # object — coerce to a bool the rule can read.
            "autoMergeEnabled": view.get("autoMergeRequest") is not None,
            "comments": comments,
        }

    actions.extend(disable_premature_plan_automerge.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        approve_authors=config.approve_authors(),
        issue_fetcher=_issue_fetcher_for_review,
        pr_info_fetcher=_pr_info_for_plan_automerge,
    ))

    # workspace#207 — workers paused at an autonomy review checkpoint are
    # intentionally silent. detect_stuck must NOT push for them. Compute
    # the exempt-slot set once per tick by looking up the autonomy label on
    # each active worker's issue.
    awaiting_review_slots = _awaiting_review_slots(s)

    # workspace#615 — Claude rate-limit detection. MUST run BEFORE
    # detect_stuck so rate-limited slots feed into the stuck-detection
    # skip set on the same tick (otherwise we Pushbullet the generic
    # "stuck worker" alert seconds before the rate-limit-pause action
    # lands). The catalog is loaded once below for content-block; we
    # lazy-load it here too via the same path.
    catalog_path = (
        escalate_prompt_cmd.SAFE_PROMPTS_RUNTIME_PATH
        if escalate_prompt_cmd.SAFE_PROMPTS_RUNTIME_PATH.exists()
        else escalate_prompt_cmd.SAFE_PROMPTS_TEMPLATE_PATH
    )
    catalog = safe_prompts.load(catalog_path)
    rate_limit_reset_minutes = config.rate_limit_reset_minutes()
    rate_limit_pause_actions, rate_limited_slots = detect_rate_limit.decide(
        state=s,
        backend=backend,
        catalog=catalog,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        live_uuids=live_uuids,
        reset_minutes=rate_limit_reset_minutes,
        awaiting_review_slots=awaiting_review_slots,
    )
    actions.extend(rate_limit_pause_actions)

    stuck_actions, current_stuck = detect_stuck.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        threshold_minutes=config.daemon_stuck_minutes(),
        live_uuids=live_uuids,
        previously_stuck=journal["previously_stuck"],
        awaiting_review_slots=awaiting_review_slots,
        rate_limited_slots=rate_limited_slots,
    )
    actions.extend(stuck_actions)

    # workspace#436 — capture each active worker's pane content and
    # classify against the safe-prompts catalog. Auto-Esc's known-safe
    # overlays (auto-update modal, survey, /btw tip) and surfaces unknown
    # ones via Pushbullet so the manager loop sees a structured stuck
    # event instead of a "still on N" running classification.
    # NOTE: ``catalog`` was loaded above for detect_rate_limit; reuse it.
    content_block_actions, current_blocked_detail = detect_content_block.decide(
        state=s,
        backend=backend,
        catalog=catalog,
        live_uuids=live_uuids,
        previously_blocked_detail=journal["previously_blocked_detail"],
        awaiting_review_slots=awaiting_review_slots,
    )
    # Workspace#553 — derive the legacy ``content_blocks`` (sorted opaque
    # fingerprint list) from the new structured detail so any reader still
    # on the old shape keeps working through the rolling upgrade window.
    current_blocked: set[str] = {d["fingerprint"] for d in current_blocked_detail}
    actions.extend(content_block_actions)

    # workspace#797 — pane-content wedge backstop. Catches wedges that
    # ``detect_content_block`` doesn't recognise (e.g. the Claude Code
    # auto-mode opt-in dialog). Pure-stagnation rule: no classification,
    # just "pane fingerprint hasn't changed in N minutes". Same exemption
    # set as detect_stuck / detect_content_block — ghost / manual /
    # awaiting-review / rate-limited slots are skipped.
    pane_wedge_actions, current_pane_wedge_detail = detect_pane_content_wedge.decide(
        state=s,
        backend=backend,
        live_uuids=live_uuids,
        threshold_minutes=config.daemon_pane_wedge_minutes(),
        previously_wedged_detail=journal["previously_pane_wedge_detail"],
        awaiting_review_slots=awaiting_review_slots,
        rate_limited_slots=rate_limited_slots,
    )
    actions.extend(pane_wedge_actions)

    # workspace#751 — detect workers polling auto-merge on a conflict-blocked
    # PR. Cross-cuts JSONL transcript (PR URL extraction) with cross-cutting
    # GH state (gh pr view --json mergeStateStatus,mergeable,state). Emits a
    # structured nudge into the worker pane on the second consecutive tick,
    # then ladders to otto push at 30min/1h/2h/4h.
    pr_conflict_actions, current_pr_conflict_detail = pr_conflict_block.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        live_uuids=live_uuids,
        awaiting_review_slots=awaiting_review_slots,
        previously_pr_conflict_detail=journal["previously_pr_conflict_detail"],
    )
    actions.extend(pr_conflict_actions)

    # workspace#944 — orthogonal axis: open worker PRs that go DIRTY/BEHIND
    # *regardless* of whether the worker is actively polling them. Catches
    # the bot#150/#152/#154 failure mode (2026-05-09): PRs that sat 1h+
    # blocked on a behind-main rebase because the worker had moved on.
    pr_conflict_open_merges = (
        pr_conflict_open_prs._recent_pr_merges_from_log(
            log_path=config.LOG_PATH,
            now=time.time(),
            cascade_window_s=pr_conflict_open_prs._DEFAULT_CASCADE_WINDOW_S,
        )
    )
    pr_conflict_open_actions, current_pr_conflict_open_detail = (
        pr_conflict_open_prs.decide(
            state=s,
            claude_dir=config.CLAUDE_PROJECT_DIR,
            live_uuids=live_uuids,
            awaiting_review_slots=awaiting_review_slots,
            previously_detail=journal["previously_pr_conflict_open_detail"],
            recent_pr_merges=pr_conflict_open_merges,
        )
    )
    actions.extend(pr_conflict_open_actions)

    # workspace#1152 — auto-detect orphan issues (open + no ``wfm:state:*``
    # label) and label them ``wfm:state:needs-triage`` so the dispatch
    # path below picks them up on the NEXT tick. Catches issues that
    # slip past ``otto task add`` / ``otto escalate`` (the two paths that
    # normally stamp ``wfm:state:*`` at file time) and any issue Alice
    # (or an external actor) files via the GH UI without a label. One
    # extra ``gh issue list`` call per tick (no label filter, default
    # limit=200); fires at most one ``gh issue edit`` per tick.
    open_issues_unfiltered = gh.issue_list(
        repo=WORKSPACE_REPO, labels=None, limit=200,
    )
    actions.extend(orphan_to_triage.decide(
        open_issues=open_issues_unfiltered,
    ))

    # Issue #149 — composite queue: backlog ∪ needs-triage. Triage items get
    # a half-rank shift so backlog wins ties at equal priority, but a higher-
    # priority triage item still beats a lower-priority backlog item. Apply
    # picks the right kickoff template (worker-kickoff vs triage-kickoff) by
    # inspecting the issue's state label at apply time.
    #
    # workspace#559 — operator-toggleable dispatch pause. ``dispatch_paused``
    # short-circuits ``dispatch_to_idle.decide()`` while leaving everything
    # else in this tick alive (content-block detection, ghost detection,
    # push fan-out). In-flight workers keep being monitored; the daemon
    # just stops picking new backlog items. Distinct from
    # ``daemon_enabled=False`` which no-ops the entire tick.
    #
    # workspace#213 (Plan D PR-6) — cross-VM emergency stop. Read team
    # config from the control plane and short-circuit dispatch when set.
    # Identical scope to dispatch_paused (don't pick new work; keep
    # monitoring in-flight). Fail-soft: control-plane unreachable →
    # safe defaults (emergency_stop=False) so an outage doesn't halt
    # all dispatch on every VM.
    team_control = control_plane_client.get_team_control()
    team_emergency_stop = bool(team_control.get("emergency_stop", False))
    # workspace#723 (Plan D PR-8) — per-VM dispatch toggle. The team-control
    # doc carries a sparse ``vm_dispatch_overrides`` map written by the admin
    # route POST /vms/{engineer}/dispatch. Default-true (missing key = enabled)
    # so the map only encodes deviations from the default. Same scope as
    # ``dispatch_paused`` and ``team_emergency_stop`` — block new dispatches,
    # keep in-flight monitoring + heartbeat publish alive.
    vm_overrides = team_control.get("vm_dispatch_overrides") or {}
    team_vm_dispatch_enabled = bool(
        vm_overrides.get(_engineer_name(), True)
    )
    dispatch_enabled = (
        config.daemon_dispatch_enabled()
        and not s.get("dispatch_paused", False)
        and not team_emergency_stop
        and team_vm_dispatch_enabled
    )
    # workspace#722 (Plan D PR-7) — peers list for the saturation handoff
    # branch in dispatch_to_idle. Sourced from the team-control doc the
    # control plane already returns each tick. Empty list (control plane
    # unreachable, doc missing, single-engineer setup) cleanly disables
    # the handoff branch — the rule no-ops and the default VM keeps
    # queueing any-issues locally.
    peers = list(team_control.get("registered_engineers") or [])
    # workspace#849 — pre-dispatch admission gate. Read seven_day usage from
    # the daemon's own UsageFetcher (separate from the web app's; shares
    # only the env-derived secrets). Fail-soft: ``(None, None)`` when not
    # configured, cold-boot, or network error → gate disabled.
    seven_day_pct, seven_day_resets_at = _read_seven_day_usage()
    rate_limit_threshold = config.daemon_dispatch_rate_limit_threshold()
    # Overage override: when the operator has flipped the allow-usage-overage
    # toggle (state.json, set from /admin), disable the weekly-usage gate
    # entirely by pushing the threshold to +inf. The gate condition
    # (pct >= threshold) AND the rate_limit_pause journal ``active`` flag both
    # derive from this value, so a single override both lets dispatch proceed
    # AND clears the PAUSED banner. The claude.ai monthly overage cap is the
    # real backstop. ``s`` is the already-loaded tick state dict (no 2nd flock).
    if state.get_allow_usage_overage(s):
        rate_limit_threshold = float("inf")
    actions.extend(dispatch_to_idle.decide(
        state=s, backlog=backlog, live_uuids=live_uuids,
        dispatch_enabled=dispatch_enabled,
        needs_triage_q=needs_triage_q,
        peers=peers,
        # workspace#331 once gated wfm-self issues by backend_kind here;
        # workspace#359 removed that gate. ``backend_kind`` is still passed
        # for backwards compat — the rule accepts but ignores it.
        backend_kind=backend_kind,
        seven_day_utilization=seven_day_pct,
        seven_day_resets_at=seven_day_resets_at,
        rate_limit_threshold=rate_limit_threshold,
    ))

    # workspace#704 — out-of-scope sanity probe. Fires when the daemon's
    # in-scope view of the queue is empty BUT the un-filtered backlog has
    # at least one open issue AND there's an idle slot — i.e. the
    # workspace#703 failure mode where escalations sat at queue_depth: 0
    # for ~16h while panes idled. 5-tick debounce + (in_scope, total)
    # fingerprint dedup so the push fires once per starvation episode and
    # re-fires only when the numbers change. Runs after dispatch_to_idle
    # so a real dispatch this tick (which would set in_scope > 0 next
    # tick) isn't shadowed.
    silent_starvation_actions, silent_starvation_ticks, silent_starvation_fp = (
        detect_silent_starvation.decide(
            state=s,
            live_uuids=live_uuids,
            in_scope_count=len(backlog),
            total_open_backlog_count=len(backlog_raw),
            previous_consecutive_ticks=journal[
                "previously_silent_starvation_consecutive_ticks"
            ],
            previously_pushed_fingerprint=journal[
                "previously_silent_starvation_pushed_fingerprint"
            ],
            threshold_ticks=config.daemon_silent_starvation_threshold(),
        )
    )
    actions.extend(silent_starvation_actions)

    in_progress_q = gh.issue_list(
        repo=WORKSPACE_REPO, labels=[state_label("in-progress")],
    )

    # workspace#1423 — auto-close backstop (workspace#1417 §3C). For each open
    # in-progress / awaiting-input issue whose linked PR(s) are ALL merged AND
    # the `<!-- wfm:dev-validated -->` marker is present, run the `otto complete`
    # close path as a daemon safety net. Catches the edge where a fix shipped to
    # `dev` but the worker never reached `otto complete` (crash, manual merge,
    # monitor-merged PR) — `Closes #N` only auto-closes on merge to `main`, and
    # the `dev → main` release batch-merge drops the keyword. Reuses the
    # already-fetched in-progress + awaiting-input summary pools (no extra
    # issue_list call); the rule does one `gh issue view` (for comments) + one
    # `gh pr view` per referenced PR, and every fetcher exception is caught
    # per-issue so a transient gh outage can't crash the tick nor wrongly close.
    #
    # Runs BEFORE detect_stale_in_progress: a backstop-eligible issue is in
    # exactly the stale state that rule detects (in-progress label, no live
    # slot), so we feed the to-be-closed issue numbers in as an exclusion set —
    # otherwise the daemon would push Alice a "stale, investigate" alert for an
    # issue it is simultaneously auto-closing.
    def _issue_fetcher_close_on_dev_merge(issue_num: int) -> dict:
        return gh.issue_view(
            issue_num,
            repo=WORKSPACE_REPO,
            fields=("state", "labels", "body", "comments"),
        )

    def _pr_state_for_close_on_dev_merge(full_repo: str, pr_num: int) -> str | None:
        try:
            return gh.pr_view(
                pr_num, repo=full_repo, fields=("state",),
            ).get("state")
        except Exception:
            return None  # fail-safe — treated as not-merged; next tick retries

    # Phase 5 — this backstop is dev-first-only. Under `trunk`, GitHub's native
    # `Closes #N` auto-closes on the default-branch merge and the dev-validated
    # marker is never posted, so the completion policy switches the rule off.
    if config.COMPLETION_POLICY.runs_close_on_dev_merge_backstop:
        close_on_dev_merge_actions = close_on_dev_merge.decide(
            candidate_issues=list(in_progress_q) + list(awaiting_input_q),
            issue_fetcher=_issue_fetcher_close_on_dev_merge,
            pr_state_fetcher=_pr_state_for_close_on_dev_merge,
        )
    else:
        close_on_dev_merge_actions = []
    actions.extend(close_on_dev_merge_actions)
    closing_issue_nums = {a.issue_num for a in close_on_dev_merge_actions}

    # workspace#1473 — auto-recover provably-orphaned in-progress issues. Runs
    # BEFORE detect_stale_in_progress (mirroring close_on_dev_merge): an issue
    # that's in-progress with no live slot, continuously stale past the debounce
    # window, AND with no OPEN referenced PR is provably safe to reset →
    # `backlog` for re-dispatch. The rule's `managed_nums` (issues it is
    # recovering this tick + ones it's optimistically shepherding toward
    # auto-heal) are fed into detect_stale_in_progress's exclude set so the
    # daemon never both auto-heals AND fires a "stale, investigate" push for the
    # same issue. Genuinely-ambiguous orphans (open PR / unknown PR state, past
    # debounce) are deliberately left OUT of `managed_nums` so they still flow to
    # the human-alert push. Reuses the close_on_dev_merge fetchers (same shape).
    def _issue_body_fetcher_recover(issue_num: int) -> dict:
        return gh.issue_view(
            issue_num, repo=WORKSPACE_REPO, fields=("body", "comments"),
        )

    # workspace#1503 — discover PRs that reference the issue ONLY via the GitHub
    # cross-reference timeline (PR-body `Refs #N` / `Closes #N`), which the
    # body/comment scan above misses. Without this, an actively-worked issue
    # whose open PR references it only via the PR body is wrongly recovered —
    # exactly the #1494 false-recovery this fixes. Raises GhError on failure;
    # the rule catches it per-issue and fails safe (no recovery).
    def _xref_pr_fetcher_recover(issue_num: int) -> list[tuple[str, int]]:
        return gh.issue_cross_referenced_prs(issue_num, repo=WORKSPACE_REPO)

    # Multi-VM dispatch-scope guard (gate 6). Only the VM that owns an issue's
    # dispatch may recover it — otherwise a non-default VM would reset an `any`
    # issue actively held by the default VM's worker (the label carries no
    # owning-VM marker, and each daemon sees only its OWN active_workers). Reuse
    # the exact scope `dispatch_to_idle` filters backlog with: (engineer, "any")
    # on the default VM, (engineer,) on non-default; a no-assignee issue resolves
    # to "any" inside the rule, same as the backlog filter above.
    recoverable_assignees = frozenset(_engineer_assignee_scope())

    recover_actions, current_stale_in_progress_detail, recover_managed_nums = (
        recover_stale_in_progress.decide(
            state=s,
            in_progress_issues=in_progress_q,
            issue_body_fetcher=_issue_body_fetcher_recover,
            pr_state_fetcher=_pr_state_for_close_on_dev_merge,
            xref_pr_fetcher=_xref_pr_fetcher_recover,
            recoverable_assignees=recoverable_assignees,
            previously_detail=journal["previously_stale_in_progress_detail"],
            exclude_issue_nums=closing_issue_nums,
            min_stale_seconds=config.recover_stale_in_progress_min_seconds(),
        )
    )
    actions.extend(recover_actions)

    # workspace#860 — surface issues with `wfm:state:in-progress` whose
    # slot is no longer holding them (typically after `otto release
    # --force` or a worker process death without `otto complete`). Per-issue
    # dedup: once we've pushed about a stale issue we don't re-push until
    # the label transitions away or a slot picks it up. Issues the backstop
    # above is auto-closing this tick are excluded (workspace#1423), and ones
    # the recover rule is auto-healing (or shepherding) this tick are excluded
    # (workspace#1473), so the daemon doesn't alert + auto-resolve the same
    # issue at once — only the genuinely-ambiguous orphans still push.
    stale_in_progress_actions, current_stale_in_progress_pushed = (
        detect_stale_in_progress.decide(
            state=s,
            in_progress_issues=in_progress_q,
            previously_pushed_issue_nums=journal[
                "previously_stale_in_progress_issue_nums"
            ],
            exclude_issue_nums=closing_issue_nums | recover_managed_nums,
        )
    )
    actions.extend(stale_in_progress_actions)

    # Workspace#863 — periodic Web Push heartbeat probe (default every
    # 8h) so Alice can verify his subscription is alive end-to-end.
    # Cold-start emits immediately so a daemon bounce is itself
    # confirmed; subsequent emissions are interval-gated.
    heartbeat_actions, current_heartbeat_emitted_ts = (
        emit_heartbeat_probe.decide(
            state=s,
            queue_depth=len(backlog),
            daemon_started_ts=_get_process_start_ts(),
            previously_last_emitted_ts=journal[
                "previously_heartbeat_probe_emitted_ts"
            ],
            interval_seconds=config.daemon_heartbeat_interval_seconds(),
        )
    )
    actions.extend(heartbeat_actions)

    # workspace#766 — auto-update wedge probe. Reads recent vm.auto_update
    # events from runtime/log.jsonl; pushes once if the last 3 are all
    # "bailed" with no intervening "deployed". Dedup by reason string —
    # the same dirty-tree reason re-bailing every 60s shouldn't re-push.
    auto_update_wedge_actions, auto_update_wedge_fp = (
        detect_auto_update_wedge.decide(
            log_path=config.LOG_PATH,
            previously_pushed_fingerprint=journal[
                "previously_auto_update_wedge_fingerprint"
            ],
        )
    )
    actions.extend(auto_update_wedge_actions)

    # Issue #70 — measure each active worker's context window from its
    # JSONL and rotate via checkpoint+resume when over threshold.
    ctx_readings: dict[str, context_mod.ContextReading | None] = {}
    pane_states_now: dict[str, pane_state.PaneState] = {}
    for slot, active in (s.get("active_workers") or {}).items():
        if not active:
            continue
        uuid = active.get("claude_session_uuid")
        if not uuid:
            ctx_readings[slot] = None
            pane_states_now[slot] = pane_state.PaneState(
                name="unknown", reason="no claude_session_uuid recorded",
            )
            continue
        jsonl = config.CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"
        ctx_readings[slot] = context_mod.read_context(jsonl)
        pane_states_now[slot] = pane_state.infer_pane_state(
            jsonl_path=jsonl,
            log_path=config.LOG_PATH,
            issue_num=active["issue_num"],
        )

    actions.extend(auto_checkpoint.decide(
        state=s,
        ctx_readings=ctx_readings,
        pane_states=pane_states_now,
        live_uuids=live_uuids,
        threshold_pct=context_mod.context_threshold_pct(),
    ))

    # Issue #149 — `triage.decide(...)` removed. Needs-triage items are
    # dispatched through `dispatch_to_idle` above and run as worker-slot
    # sessions instead of the daemon-side `claude --print` subprocess.

    # Workspace#1229 — fire BEFORE re_triage so the deterministic /approve
    # detector pre-empts the LLM-based fallback for the specific signal
    # re_triage can't handle reliably. The new rule advances both the
    # approve marker AND the triage marker on success, so a same-tick
    # re_triage pass sees "no new comment since last triage view" and
    # skips. Per-PR fetcher closure keeps the rule pure / dependency-free.
    _workspace_owner = WORKSPACE_REPO.split("/", 1)[0]

    def _pr_comments_for_tick(repo: str, pr_num: int) -> list[dict]:
        """Normalize REST → GraphQL comment shape so the rule sees the
        same field names as ``gh issue view --json comments`` (which is
        what ``awaiting_input_full`` already carries). ``pr_comments_list``
        wraps ``gh api`` which returns the raw REST payload —
        ``user.login`` + ``created_at`` — whereas the rule uses
        ``author.login`` + ``createdAt``.
        """
        raw = gh.pr_comments_list(pr_num, repo=f"{_workspace_owner}/{repo}")
        return [
            {
                "author": {"login": (c.get("user") or {}).get("login", "")},
                "createdAt": c.get("created_at", ""),
                "body": c.get("body", ""),
            }
            for c in (raw or [])
        ]

    actions.extend(redispatch_on_approve.decide(
        awaiting_input=awaiting_input_full,
        approve_authors=config.approve_authors(),
        pr_comments_fetcher=_pr_comments_for_tick,
    ))
    actions.extend(re_triage.decide(awaiting_input=awaiting_input_full))

    # workspace#848 — sweep open ``wfm:state:gated`` issues for closed
    # gating refs and auto-ungate. Cheap per-tick (typical pool: 0–3
    # issues; one ``gh issue view`` per gated issue). Closes the reverse
    # direction of the workspace#290 / #317 gating loop, manual until now.
    gated_open = gh.issue_list(
        repo=WORKSPACE_REPO, labels=[config.state_label("gated")],
    )
    actions.extend(auto_ungate.decide(gated_open=gated_open))

    # Issue #82 — re-Pushbullet escalations that have aged past threshold
    # without resolving (synchronous hook may have missed it).
    # Workspace#166: pass ``current_state`` so the rule can skip slots that
    # are intentionally idle (cooling, pending_verify) — those have their
    # own exit path and re-Pushbulleting is a false positive.
    prompts_log_path = config.RUNTIME_DIR / "prompts.jsonl"
    stale_prompt_actions = stale_prompts.decide(
        prompts_log=prompts_log_path,
        previously_pushed=journal["previously_pushed_prompts"],
        current_state=s,
    )
    actions.extend(stale_prompt_actions)

    # Issue #99 — backstop pending_verify slots whose Stop-hook-spawned
    # verify subprocess crashed or never landed. ``claude_dir`` enables the
    # post-cap transcript-advance re-fire path (workspace#921) — when a
    # cap-exhausted slot's transcript picks up new content past the last
    # verdict, the rule fires once more so the LLM judge can re-evaluate
    # the post-resume work (bug fix for the workspace#921 incident).
    actions.extend(verify_pending.decide(
        state=s, claude_dir=config.CLAUDE_PROJECT_DIR,
    ))

    # Issue #211 — backstop deferred archive uploads. Scans
    # runtime/archive-*.metadata.json sidecars in archive_status: deferred
    # and proposes an ArchiveAndClearAction once the next-attempt window
    # has elapsed. Schedule defaults to 5min/30min/2hr → abandon (one push).
    actions.extend(archive_deferred.decide(runtime_dir=config.RUNTIME_DIR))

    # Workspace#518 — recycle idle worker claude processes. Slots that have
    # been idle (no active worker) past OTTO_WORKER_IDLE_RECYCLE_SECONDS get
    # their claude process killed (SIGTERM with SIGKILL fallback) and
    # respawned in-place. This closes orphaned Chromium tabs from the
    # Playwright MCP child server (workspace#434) and picks up claude CLI
    # auto-updates. Tmux-only (laptop iTerm2 fallback is no-op'd via
    # backend_kind gate inside the rule).
    actions.extend(recycle_idle.decide(
        state=s,
        claude_dir=config.CLAUDE_PROJECT_DIR,
        idle_threshold_seconds=config.worker_idle_recycle_seconds(),
        live_uuids=live_uuids,
        backend_kind=backend_kind,
    ))

    # Workspace#615 — auto-resume rate-limit-paused slots. Runs LATE in
    # the tick (after dispatch) so a freshly-resumed slot is picked up on
    # the NEXT tick, not the same one — keeps the action graph easy to
    # reason about. The rule re-checks the pane signal before emitting
    # the resume; a paused slot whose pane still shows the rate-limit
    # banner stays paused regardless of the elapsed cooldown.
    actions.extend(auto_resume_rate_limit.decide(
        state=s,
        backend=backend,
        catalog=catalog,
        live_uuids=live_uuids,
        reset_minutes=rate_limit_reset_minutes,
    ))

    # Filter Pushbullet actions through the rate limiter
    final_actions: list[Action] = []
    suppressed = 0
    for a in actions:
        if _is_pushbullet_action(a):
            if rl.try_consume():
                final_actions.append(a)
            else:
                suppressed += 1
        else:
            final_actions.append(a)

    apply_results: list[dict] = []
    for a in final_actions:
        try:
            r = apply_mod.apply(a)
            apply_results.append({**a.to_log_dict(), "result": r})
        except Exception as e:
            apply_results.append({**a.to_log_dict(), "error": str(e)})
            audit_log.append(
                cmd="daemon.apply",
                args=a.to_log_dict(),
                result={"error": str(e)},
                by_pane="daemon",
            )

    # Issue #82 — record fingerprints we just (or previously) pushed for
    # stale escalations so we never repeat the same one.
    pushed_fp = set(journal["previously_pushed_prompts"])
    for a in final_actions:
        if isinstance(a, StalePromptPushbulletAction):
            pushed_fp.add(a.fingerprint)

    # workspace#208 — wake-pipe writer. Edge-detect (a) new queue items
    # appearing since last tick, (b) panes that just transitioned to idle
    # (typically post-/clear after worker completion). Re-load state here
    # so cooling slots advanced to idle by this tick's apply loop are
    # visible. ``poke()`` self-gates on agent_mode and silently no-ops in
    # the default ``"attended"`` mode — zero behaviour change for today's
    # users.
    s_post = state.load()
    queue_union = list(backlog) + list(needs_triage_q)
    new_queue_items, current_seen_queue = wake_mod.detect_new_queue_items(
        queue=queue_union,
        previously_seen=journal["previously_seen_queue"],
    )
    new_idle_slots, current_idle_slots = wake_mod.detect_pane_idle_transitions(
        state_now=s_post,
        previously_idle=journal["previously_idle_slots"],
    )
    wake_writes: list[dict] = []
    for num in new_queue_items:
        wake_writes.append(wake_mod.poke(
            reason="new-queue-item", source="daemon",
            issue_num=num, state_dict=s_post,
        ))
    for slot in new_idle_slots:
        wake_writes.append(wake_mod.poke(
            reason="pane-idle", source="daemon",
            slot=slot, state_dict=s_post,
        ))

    # workspace#324 — track consecutive-tick ghost persistence and emit a
    # ``needs_rebuild`` alert in the journal entry when any slot crosses
    # the threshold. detect_ghost already handled the one-shot Pushbullet on
    # the transition; this is the *escalation* signal the manager surfaces
    # via /wfm-check-in. Without it the 2026-04-28 incident (1962 ticks
    # logging the same ghost set) would repeat invisibly.
    ghost_tick_counts = _compute_ghost_tick_counts(
        current_ghosts=current_ghosts,
        previous_counts=journal["previously_ghost_tick_counts"],
    )
    needs_rebuild = _needs_rebuild_alert(
        ghost_tick_counts=ghost_tick_counts,
        threshold=config.daemon_ghost_rebuild_threshold(),
        tick_num=tick_num,
        now_iso=_now_iso(),
        previous_since_tick=journal["previously_rebuild_since_tick"],
        previous_since_ts=journal["previously_rebuild_since_ts"],
    )

    # workspace#849 — surface the admission-gate decision for the banner
    # state machine. ``active=true`` iff the gate would suppress dispatch
    # NOW (utilization >= threshold AND data is present). ``compose_summary``
    # reads this off ``last_tick`` to render the tri-state banner without
    # having to re-fetch the usage endpoint itself.
    rate_limit_pause_journal = {
        "active": bool(
            seven_day_pct is not None and seven_day_pct >= rate_limit_threshold
        ),
        "all_models_pct": seven_day_pct,
        "threshold_pct": rate_limit_threshold,
        "reset_at": (
            seven_day_resets_at.isoformat() if seven_day_resets_at else None
        ),
    }

    entry = {
        "ts": _now_iso(),
        "tick_num": tick_num,
        "paused": False,
        "action_count": len(final_actions),
        "actions": apply_results,
        "suppressed_pushbullets": suppressed,
        "ghost_panes": sorted(current_ghosts),
        "ghost_tick_counts": ghost_tick_counts,
        "stuck_panes": sorted(current_stuck),
        # workspace#849 — admission-gate decision for the banner.
        "rate_limit_pause": rate_limit_pause_journal,
        # workspace#436 — content-block dedup state. Same shape as
        # stuck_panes (sorted list of opaque fingerprint strings); read
        # by ``compose_summary`` to surface as ATTENTION reasons in the
        # next manager check-in.
        "content_blocks": sorted(current_blocked),
        # workspace#553 — structured per-block detail (slot, issue_num,
        # kind, fingerprint, first_seen_at, first_seen_ts,
        # last_pushed_threshold_s, pane_fingerprint). compose_summary
        # reads this for age info on each held block; detect_content_block
        # reads it back next tick for the re-escalation ladder + pane-
        # fingerprint liveness gate.
        "content_blocks_detail": list(current_blocked_detail),
        # workspace#797 — structured per-slot pane-wedge detail (slot,
        # issue_num, pane_fingerprint, first_seen_at, first_seen_ts,
        # last_pushed_threshold_s). detect_pane_content_wedge reads it
        # back next tick to compute fingerprint stagnation age.
        "pane_wedge_detail": list(current_pane_wedge_detail),
        # workspace#751 — structured per-PR-conflict detail. Used by
        # pr_conflict_block on the next tick for the warm-up gate +
        # re-escalation ladder.
        "pr_conflict_detail": list(current_pr_conflict_detail),
        # workspace#944 — open-PR conflict detail (orthogonal axis).
        # pr_conflict_open_prs reads this back next tick for warm-up
        # gating + cascade-guard one-tick deferral.
        "pr_conflict_open_detail": list(current_pr_conflict_open_detail),
        "push_timestamps": rl.dump(),
        "previously_pushed_prompts": sorted(pushed_fp),
        "queue_depth": len(backlog),
        "needs_triage_depth": len(needs_triage_q),
        "awaiting_input_depth": len(awaiting_input_full),
        # workspace#704 — un-filtered backlog count (all assignees) so the
        # daemon journal carries both numbers and the divergence can be
        # spotted by eye even if the rule doesn't fire (e.g. predicate broke
        # at tick 4 so the pushbullet didn't go out, but the counts are
        # still useful forensic evidence).
        "total_open_backlog_count": len(backlog_raw),
        # workspace#704 — silent-starvation debounce + dedup state.
        # ``silent_starvation_consecutive_ticks`` is the current run length
        # of the predicate (0 when false). ``silent_starvation_pushed_fingerprint``
        # is ``[in_scope, total]`` — a list, JSON-serialisable, decoded back
        # to a tuple by ``_load_journal_state`` on the next tick.
        "silent_starvation_consecutive_ticks": silent_starvation_ticks,
        "silent_starvation_pushed_fingerprint": (
            list(silent_starvation_fp) if silent_starvation_fp is not None
            else None
        ),
        # workspace#766 — auto-update wedge dedup fingerprint (the bail's
        # `reason` string). Persisted across ticks so a same-reason re-bail
        # doesn't re-push. Reset to None when a deploy lands.
        "auto_update_wedge_fingerprint": auto_update_wedge_fp,
        # workspace#860 — set of issue numbers we've pushed about for
        # stale-in-progress this tick. JSON-serialisable list (decoded back
        # to a set on the next tick by ``_load_journal_state``).
        "stale_in_progress_pushed_issue_nums": sorted(
            current_stale_in_progress_pushed
        ),
        # workspace#1473 — orphan-recovery debounce clock: one
        # {issue_num, first_seen_at, first_seen_ts} dict per still-stale
        # candidate. Carried forward so the N-minute staleness is measured
        # continuously across ticks; entries drop out automatically once an
        # issue recovers / a slot picks it up / the label flips.
        "stale_in_progress_detail": current_stale_in_progress_detail,
        # workspace#863 — epoch ts of the most recent heartbeat probe
        # emission. None until first emission; persists thereafter so
        # the next interval check has a baseline.
        "heartbeat_probe_emitted_ts": current_heartbeat_emitted_ts,
        # workspace#506 — every triage-blocked issue is awaiting Alice's
        # answer on the GH thread; compose_summary escalates the banner
        # on this count so the digest agrees with the dashboard.
        "triage_blocked_depth": len(triage_blocked_q),
        # workspace#208 — wake-pipe state for next tick's edge-detection,
        # plus the writes we attempted (each {"reason", "source", "outcome"}).
        "seen_queue": sorted(current_seen_queue),
        "idle_slots": sorted(current_idle_slots),
        "wake_writes": wake_writes,
    }
    if needs_rebuild is not None:
        entry["needs_rebuild"] = needs_rebuild

    # workspace#213 (Plan D PR-6) — publish heartbeat to control plane.
    # Idempotent upsert; control-plane unreachability is logged + swallowed.
    # current_idle_slots is the set of slot names with no active worker
    # (computed earlier); active_workers is the per-slot in-flight detail.
    _publish_heartbeat(
        idle_slots=current_idle_slots,
        active_workers=s.get("active_workers") or {},
        live_uuids=live_uuids,
        daemon_enabled=True,  # if we reached here, we weren't paused
        dispatch_enabled=dispatch_enabled,
    )

    with open(log_path, "a") as fh:
        fh.write(json.dumps(entry) + "\n")
    return entry


def _publish_heartbeat(
    *,
    idle_slots: set[str] | list[str],
    active_workers: dict,
    live_uuids: set[str],
    daemon_enabled: bool,
    dispatch_enabled: bool,
) -> None:
    """Compute the heartbeat payload and POST it to the control plane.

    Best-effort. Failures are swallowed by the client (logged at
    WARNING) so a control-plane outage cannot derail a tick.
    """
    in_flight: list[dict] = []
    for slot, active in active_workers.items():
        if not active:
            continue
        uuid = active.get("claude_session_uuid", "")
        in_flight.append({
            "slot": slot,
            "issue": active.get("issue_num"),
            "uuid_alive": uuid in live_uuids if uuid else False,
            "since": active.get("dispatched_at", ""),
        })
    free_panes = len(idle_slots) if isinstance(idle_slots, (set, list)) else 0
    workspace = os.environ.get("OTTO_WORKSPACE_ROOT", "")
    facts = host_facts.collect(workspace)
    control_plane_client.post_heartbeat(
        free_panes=free_panes,
        in_flight=in_flight,
        daemon_enabled=daemon_enabled,
        dispatch_enabled=dispatch_enabled,
        rate_limit={},  # PR-6 stub; PR-7 / workspace#615 fill in
        uptime_seconds=facts["uptime_seconds"],
        kernel=facts["kernel"],
        disk=facts["disk"],
        git_head=facts["git_head"],
        bootstrap_state=facts["bootstrap_state"],
        tmux_pane_count=facts["tmux_pane_count"],
        claude_pids=facts["claude_pids"],
        env_vars=facts["env_vars"],
    )


# Workspace#863: process-start timestamp for the heartbeat probe's uptime
# label. Set by ``run_forever`` on daemon start; defaults to lazy
# ``time.time()`` for one-shot ``tick_once`` callers (tests, manual
# invocations) so the rule can still compute a (zero) uptime without
# crashing.
_PROCESS_START_TS: float | None = None


def _get_process_start_ts() -> float:
    global _PROCESS_START_TS
    if _PROCESS_START_TS is None:
        _PROCESS_START_TS = time.time()
    return _PROCESS_START_TS


def run_forever() -> None:
    """Tick every OTTO_DAEMON_TICK_SECONDS until SIGTERM/SIGINT."""
    import signal
    global _PROCESS_START_TS
    _PROCESS_START_TS = time.time()
    shutdown = {"flag": False}

    def handler(signum, frame):
        shutdown["flag"] = True

    signal.signal(signal.SIGTERM, handler)
    signal.signal(signal.SIGINT, handler)

    interval = config.daemon_tick_seconds()
    while not shutdown["flag"]:
        try:
            tick_once()
        except Exception as e:
            print(f"daemon tick error: {e}", file=sys.stderr)
        # Sleep in 1-second slices so SIGTERM is responsive
        for _ in range(interval):
            if shutdown["flag"]:
                break
            time.sleep(1)
