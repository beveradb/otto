"""Action dataclasses emitted by daemon rules and consumed by the apply layer.

Each rule returns `list[Action]`. The apply layer maps each Action to a single
existing otto subcommand call. Keeping rules pure (no side effects) is what
makes the daemon deterministic and testable.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Union


@dataclass(frozen=True)
class DispatchAction:
    slot: str
    issue_num: int

    def to_log_dict(self) -> dict:
        return {"type": "dispatch", "slot": self.slot, "issue": self.issue_num}


@dataclass(frozen=True)
class StuckPushbulletAction:
    slot: str
    issue_num: int
    silent_minutes: int
    fingerprint: str = ""  # f"{slot}:{issue_num}" — issue #122 dedup

    def to_log_dict(self) -> dict:
        return {
            "type": "stuck-pushbullet",
            "slot": self.slot,
            "issue": self.issue_num,
            "silent_minutes": self.silent_minutes,
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class GhostPushbulletAction:
    slot: str
    issue_num: int

    def to_log_dict(self) -> dict:
        return {"type": "ghost-pushbullet", "slot": self.slot, "issue": self.issue_num}


@dataclass(frozen=True)
class TriageAction:
    issue_num: int

    def to_log_dict(self) -> dict:
        return {"type": "triage", "issue": self.issue_num}


@dataclass(frozen=True)
class ReTriageAction:
    issue_num: int
    # ISO-8601 createdAt of the comment that triggered the action, e.g.
    # "2026-04-28T04:25:23Z". Was an int comment id pre-workspace#217;
    # gh's `--json comments` shortcut returns GraphQL global node ids
    # (IC_...) not ints, and createdAt is in the same default shape and
    # is lex-sortable.
    new_comment_marker: str

    def to_log_dict(self) -> dict:
        return {
            "type": "re-triage",
            "issue": self.issue_num,
            "new_comment_marker": self.new_comment_marker,
        }


@dataclass(frozen=True)
class RedispatchOnApproveAction:
    """Workspace#1229: route an awaiting-input issue back to backlog when an
    authorized reviewer's ``/approve`` lands on the issue or one of its linked
    PRs.

    Distinct from ``ReTriageAction``: that rule invokes the LLM auto-triage
    runner and is the right tool for "Alice posted a clarifying comment that
    needs interpretation." This action is the deterministic short-circuit for
    the specific signal "an authorized reviewer said /approve" — no LLM, just
    a label flip + per-channel marker advance.
    """
    issue_num: int
    # ISO-8601 createdAt of the /approve comment, used as the dedup marker
    # stored in the issue body's ``last_approve_seen_comment`` slot.
    new_comment_marker: str
    # Where the /approve was seen, for forensic logs. Format:
    # ``"issue"`` | ``"pr:<repo>#<num>"`` | ``"label"`` (wfm:plan-approved).
    source: str
    # GitHub login that authored the /approve (or that the apply layer should
    # log when source == ``"label"``).
    approver: str

    def to_log_dict(self) -> dict:
        return {
            "type": "redispatch-on-approve",
            "issue": self.issue_num,
            "new_comment_marker": self.new_comment_marker,
            "source": self.source,
            "approver": self.approver,
        }


@dataclass(frozen=True)
class CheckpointAction:
    """Issue #70: rotate a worker whose context exceeds the threshold."""
    slot: str
    issue_num: int

    def to_log_dict(self) -> dict:
        return {"type": "checkpoint", "slot": self.slot, "issue": self.issue_num}


@dataclass(frozen=True)
class StalePromptPushbulletAction:
    """Issue #82: re-Pushbullet a prompt escalated >threshold ago that hasn't resolved."""
    slot: str
    issue_num: int
    fingerprint: str
    age_s: int
    pane_tail: str

    def to_log_dict(self) -> dict:
        return {
            "type": "stale-prompt-pushbullet",
            "slot": self.slot,
            "issue": self.issue_num,
            "fingerprint": self.fingerprint,
            "age_s": self.age_s,
        }


@dataclass(frozen=True)
class VerifyAction:
    """Issue #99: re-fire `otto verify-completion` for a stuck pending_verify slot."""
    slot: str
    issue_num: int
    age_s: int

    def to_log_dict(self) -> dict:
        return {
            "type": "verify-completion",
            "slot": self.slot,
            "issue": self.issue_num,
            "age_s": self.age_s,
        }


@dataclass(frozen=True)
class AutoResolveContentBlockAction:
    """Workspace#436: dismiss a TUI overlay in a worker pane via a safe keystroke.

    Emitted by ``detect_content_block`` when a worker is content-blocked
    AND the visible content matches a pattern with an Esc-class
    resolution (``safe_keystroke``) or a digit-menu pick
    (``safe_response``). The apply layer dispatches to
    ``backend.send_key`` or ``backend.send_text`` + ``submit_return``
    accordingly, then logs the action to ``runtime/log.jsonl`` for
    forensic review.
    """

    slot: str
    issue_num: int
    kind: str  # BlockKind value as string ("auto-update-modal", etc.)
    fingerprint: str
    pattern_id: str | None  # safe_prompts.Pattern.id, or None for built-in heuristic
    safe_response: str | None  # text + Enter (digit-menu picks). None if keystroke path.
    safe_keystroke: str | None  # raw key (Esc-dismiss). None if response path.

    def to_log_dict(self) -> dict:
        return {
            "type": "auto-resolve-content-block",
            "slot": self.slot,
            "issue": self.issue_num,
            "kind": self.kind,
            "fingerprint": self.fingerprint,
            "pattern_id": self.pattern_id,
            "safe_response": self.safe_response,
            "safe_keystroke": self.safe_keystroke,
        }


@dataclass(frozen=True)
class ContentBlockPushbulletAction:
    """Workspace#436: structured stuck-event for a content-blocked worker
    that the daemon does NOT auto-resolve.

    Distinct from ``StuckPushbulletAction`` (which fires on transcript
    silence): this fires when the JSONL transcript may still look
    "running" (mid ``stop_reason=tool_use``) but the visible pane shows
    an unresolved overlay (permission classifier, unknown overlay) we
    can't safely auto-handle. The Pushbullet body carries the BlockKind
    + a tail of the pane text so Alice can decide the right response
    without re-reading the pane.

    Workspace#553: ``re_escalation_age_s`` is set when this is a re-push
    for a block that has been continuously held past a ladder threshold
    (30min/1h/2h/4h). The apply layer uses it to title the push as
    "Still blocked: <Nh>+" instead of the first-detection title, so the
    same block can fire multiple pushes over its lifetime without losing
    the dedup-by-fingerprint discipline.
    """

    slot: str
    issue_num: int
    kind: str  # BlockKind value as string
    fingerprint: str
    pane_tail: str
    re_escalation_age_s: int | None = None

    def to_log_dict(self) -> dict:
        d = {
            "type": "content-block-pushbullet",
            "slot": self.slot,
            "issue": self.issue_num,
            "kind": self.kind,
            "fingerprint": self.fingerprint,
        }
        if self.re_escalation_age_s is not None:
            d["re_escalation_age_s"] = self.re_escalation_age_s
        return d


@dataclass(frozen=True)
class ArchiveAndClearAction:
    """Issue #211: backstop retry of an archive_and_clear upload that hit
    archive_status: deferred. Replays the upload to the same dispatch_at-keyed
    GCS object names recorded in the on-disk metadata sidecar."""
    metadata_path: str
    issue_num: int
    slot: str
    attempt: int  # 1-indexed: this is the Nth backstop attempt for this sidecar.

    def to_log_dict(self) -> dict:
        return {
            "type": "archive-retry",
            "metadata_path": self.metadata_path,
            "issue": self.issue_num,
            "slot": self.slot,
            "attempt": self.attempt,
        }


@dataclass(frozen=True)
class RecycleIdleWorkerAction:
    """Workspace#518: kill an idle worker's claude process + MCP children
    and respawn a fresh claude in the same pane.

    Emitted by ``recycle_idle.decide`` when a worker slot has been idle
    (no ``active_workers`` entry) past
    ``OTTO_WORKER_IDLE_RECYCLE_SECONDS``. Closes orphaned Chromium tabs
    (Playwright MCP children die with their parent's process group) and
    picks up claude CLI auto-updates that accumulated as a banner on
    every long-running pane.
    """

    slot: str
    idle_seconds: int

    def to_log_dict(self) -> dict:
        return {
            "type": "recycle-idle-worker",
            "slot": self.slot,
            "idle_seconds": self.idle_seconds,
        }


@dataclass(frozen=True)
class ReleaseClosedSlotAction:
    """Workspace#1119: free a worker slot whose tracking issue has already
    been CLOSED on GitHub.

    Emitted by ``release_closed_slot.decide`` when ``active_workers[slot]``
    points at an issue that ``gh`` reports as CLOSED — the worker either
    skipped ``otto complete`` (panic, classifier block) or Alice used the
    pane manually and forgot to release. ``dispatch_to_idle`` treats a
    non-null ``active_workers`` entry as "busy", so the slot dangles
    indefinitely until something releases it. This is the inverse of
    ``detect_stale_in_progress``: that rule fires when the GH label says
    in-progress but no slot owns the issue; this one fires when a slot
    owns an issue but GH says the issue is already closed.

    Apply layer behaviour:
      1. Call ``archive_and_clear`` (same path as ``otto release --force``)
         with release_path ``daemon-closed-slot-auto-release`` so the
         transcript is preserved and forensic miners can filter on the
         release reason.
      2. Clear ``active_workers[slot]`` under flock with a re-check that
         the slot still points at the same issue (concurrency-safe).
      3. Append a ``daemon.release-closed-slot`` entry to ``runtime/log.jsonl``
         carrying ``slot``, ``closed_issue_num``, ``closed_at``, and
         ``elapsed_since_close_s`` so the next stagnation post-mortem has
         a paper trail.
    """

    slot: str
    closed_issue_num: int
    closed_at: str  # ISO-8601 UTC ("...Z") from gh's closedAt field
    elapsed_since_close_s: int

    def to_log_dict(self) -> dict:
        return {
            "type": "release-closed-slot",
            "slot": self.slot,
            "closed_issue_num": self.closed_issue_num,
            "closed_at": self.closed_at,
            "elapsed_since_close_s": self.elapsed_since_close_s,
        }


@dataclass(frozen=True)
class ReleaseIdleInTerminalStateAction:
    """Workspace#1222: free a worker slot bound to an OPEN issue that is in
    a *terminal* worker state (``wfm:state:awaiting-input``,
    ``wfm:state:triage-blocked``, or ``wfm:state:done``) and whose JSONL
    has been idle past the configured threshold.

    Sibling to ``ReleaseClosedSlotAction`` (workspace#1119). That action
    fires when the issue is CLOSED; this one fires when the issue is
    still OPEN but the worker has finished its turn (or self-released
    via the workspace#1120 auto-release flow without clearing
    ``active_workers``). Distinct action type — and distinct
    ``daemon.release-idle-in-terminal-state`` audit log entry — keeps
    forensic filtering cleanly separable from the CLOSED case.

    Apply layer behaviour mirrors ``apply_release_closed_slot``:
      1. ``archive_and_clear`` with release_path
         ``daemon-terminal-state-auto-release`` so the worker's
         transcript lands in GCS and the metadata sidecar carries the
         distinct reason.
      2. Clear ``active_workers[slot]`` under flock with a re-check
         that the slot still points at the same ``issue_num``.
      3. Append ``daemon.release-idle-in-terminal-state`` to
         ``runtime/log.jsonl`` carrying slot/issue/label/idle_seconds.
    """

    slot: str
    issue_num: int
    terminal_label: str  # one of wfm:state:{awaiting-input,triage-blocked,done}
    idle_seconds: int

    def to_log_dict(self) -> dict:
        return {
            "type": "release-idle-in-terminal-state",
            "slot": self.slot,
            "issue_num": self.issue_num,
            "terminal_label": self.terminal_label,
            "idle_seconds": self.idle_seconds,
        }


@dataclass(frozen=True)
class RateLimitPauseAction:
    """Workspace#615: pause a worker slot whose pane shows a Claude rate-limit signal.

    Emitted by ``detect_rate_limit.decide`` when classify() returns
    ``BlockKind.CLAUDE_RATE_LIMIT`` for a worker pane (or the transcript
    JSONL has a recent rate-limit error) AND the slot is not already
    paused.

    Apply layer behaviour:
      1. Add ``wfm:rate-limit-pause`` label to the tracking issue (idempotent).
      2. Comment on the issue summarising in-flight state (current task,
         files touched, last meaningful action from transcript).
      3. Persist ``state.panes[slot].rate_limit_paused_at`` so dedup +
         auto-resume can read it on subsequent ticks.
      4. Append a structured ``rate_limit_pause`` event to the daemon log
         (forensic record for the future multi-VM dashboard, AC#7).
    """

    slot: str
    issue_num: int
    detected_at_ts: float
    reset_at_ts: float
    reset_minutes: int
    signal_source: str  # "pane" | "transcript" | "both"
    summary: str

    def to_log_dict(self) -> dict:
        return {
            "type": "rate_limit_pause",
            "slot": self.slot,
            "issue": self.issue_num,
            "detected_at_ts": self.detected_at_ts,
            "reset_at_ts": self.reset_at_ts,
            "reset_minutes": self.reset_minutes,
            "signal_source": self.signal_source,
            "summary": self.summary,
        }


@dataclass(frozen=True)
class RelabelAnyToPeerAction:
    """Plan D PR-7 (workspace#722): hand off a saturated default-VM
    ``wfm:assignee:any`` issue to the next untried peer.

    Apply layer:
      - Atomic ``gh issue edit`` removing ``wfm:assignee:any`` and adding
        both ``wfm:assignee:<peer>`` and ``wfm:any-rebalance:tried-<peer>``.
        The peer's daemon picks the issue up on its next tick (its scope
        includes ``wfm:assignee:<self>``).
      - One audit-log entry recording the handoff.

    The rule emits one of these per any-issue per tick — saturation is
    rare and the inner work is one ``gh`` API call, so no per-tick cap
    is needed beyond what the rule's natural iteration already provides.
    """

    issue_num: int
    next_peer: str  # e.g. "bob". Must not equal self-engineer.

    def to_log_dict(self) -> dict:
        return {
            "type": "relabel-any-to-peer",
            "issue": self.issue_num,
            "next_peer": self.next_peer,
        }


@dataclass(frozen=True)
class ParkSaturationAction:
    """Plan D PR-7 (workspace#722): park an any-issue when every peer
    has been tried and the default VM has no idle slots.

    Apply layer:
      - ``gh issue edit`` removing the dispatch state label
        (``wfm:state:backlog`` or ``wfm:state:needs-triage``) and adding
        ``wfm:state:stuck-on-saturation``. Removing the dispatch state
        is what actually parks it — the daemon's GH list query filters
        by state.
      - ``gh issue comment`` naming every peer in ``peers_tried`` and
        listing three recovery paths: free a worker slot, manual
        reassign via the team dashboard, or clear the
        ``wfm:any-rebalance:tried-*`` labels for a fresh round.
      - One audit-log entry.

    Idempotency: the rule guards against re-emitting this action when
    the issue already carries ``wfm:state:stuck-on-saturation``, so the
    apply layer does not need to re-check.
    """

    issue_num: int
    peers_tried: tuple[str, ...]  # ordered tuple — frozen dataclass needs hashable

    def to_log_dict(self) -> dict:
        return {
            "type": "park-saturation",
            "issue": self.issue_num,
            "peers_tried": list(self.peers_tried),
        }


@dataclass(frozen=True)
class RateLimitResumeAction:
    """Workspace#615: resume a previously rate-limit-paused slot.

    Emitted by ``auto_resume_rate_limit.decide()`` when:
      - elapsed since pause >= ``OTTO_RATE_LIMIT_RESET_MINUTES``, AND
      - the rate-limit signal is no longer present in the pane (re-check
        immediately before clearing — guards against premature resume
        when the upstream limit hasn't actually reset).

    Apply layer behaviour:
      1. Remove ``wfm:rate-limit-pause`` label from the tracking issue.
      2. Clear ``state.panes[slot].rate_limit_paused_at``.
      3. Append a structured ``rate_limit_resume`` event to the daemon log.
    """

    slot: str
    issue_num: int
    paused_for_s: int
    signal_clear_method: str = "auto-resume"  # "auto-resume" | "manual" (future)

    def to_log_dict(self) -> dict:
        return {
            "type": "rate_limit_resume",
            "slot": self.slot,
            "issue": self.issue_num,
            "paused_for_s": self.paused_for_s,
            "signal_clear_method": self.signal_clear_method,
        }


@dataclass(frozen=True)
class PrConflictNudgeAction:
    """Workspace#751: nudge a worker that's polling auto-merge on a conflict-blocked PR.

    Detected by ``pr_conflict_block.decide()`` when a worker's recent
    JSONL transcript references a PR URL whose ``mergeStateStatus`` is
    ``DIRTY`` or ``BEHIND`` (or ``mergeable=CONFLICTING``) AND the worker
    has been on its issue for ≥20min. The nudge is sent into the worker
    pane via ``backend.send_text`` + ``submit_return`` (same path as
    safe-prompts auto-resolve) so the worker sees the suggested rebase
    flow without operator intervention.

    First detection is a 1-tick warm-up (no nudge); the nudge fires on
    the second consecutive tick where the same fingerprint holds. Subsequent
    ticks within the 1h dedup window are suppressed; persistence past
    30min/1h/2h/4h escalates to ``PrConflictPushAction``.
    """

    slot: str
    issue_num: int
    repo: str   # "owner/name", e.g. "acme/backend"
    pr_num: int
    merge_state_status: str  # "DIRTY" | "BEHIND" (CONFLICTING mergeable also triggers)
    fingerprint: str  # "<slot>:<issue>:pr-conflict:<repo>#<N>"

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-conflict-nudge",
            "slot": self.slot,
            "issue": self.issue_num,
            "repo": self.repo,
            "pr_num": self.pr_num,
            "merge_state_status": self.merge_state_status,
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class PrConflictPushAction:
    """Workspace#751: re-escalate an unresolved PR-conflict block to Alice.

    Emitted by ``pr_conflict_block.decide()`` after a fingerprint has
    been continuously held past one of the ladder thresholds
    (30min/1h/2h/4h) and the prior nudge clearly didn't unblock the
    worker. Routed through the existing ``push_cmd.push`` path with
    ``HUMAN_INPUT_REQUIRED`` so it lands as an audit-log + Web Push
    fan-out.

    Capped at 4h — beyond that further pushes assume Alice is afk and
    are noise.
    """

    slot: str
    issue_num: int
    repo: str
    pr_num: int
    merge_state_status: str
    fingerprint: str
    age_s: int

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-conflict-push",
            "slot": self.slot,
            "issue": self.issue_num,
            "repo": self.repo,
            "pr_num": self.pr_num,
            "merge_state_status": self.merge_state_status,
            "fingerprint": self.fingerprint,
            "age_s": self.age_s,
        }


@dataclass(frozen=True)
class PrConflictCommentAction:
    """Workspace#944: post a one-time PR comment naming conflicting files.

    Emitted by ``pr_conflict_open_prs.decide`` after the warm-up window
    on the orthogonal axis to workspace#751: open worker PRs whose
    ``mergeStateStatus`` is DIRTY/BEHIND/CONFLICTING regardless of any
    worker actively polling them.

    The apply layer:

    1. Posts a comment to the PR via ``gh.pr_comment``. The body lists
       conflicting files and the suggested ``git fetch + rebase + push
       --force-with-lease`` recipe.
    2. Embeds an HTML-comment fingerprint marker
       (``<!-- wfm-pr-conflict-fingerprint:<fp> -->``) so subsequent
       ticks (across daemon restarts, across VMs) can detect the prior
       comment via ``gh.issue_comments_list`` and skip re-posting.
    3. Writes a ``daemon.pr_conflict.comment_posted`` entry to
       ``runtime/log.jsonl`` with the AC#3 fields (``pr_url``,
       ``conflict_state``, ``conflicting_files``, ``action_taken``,
       ``fingerprint``, ``ts``).

    ``conflicting_files`` is the touched-files list from
    ``gh pr view --json files`` — GitHub's REST/GraphQL surfaces don't
    expose a 'just the conflict subset' field cheaply, and the touched
    list is a strict superset that is still actionable for the reader.
    ``correlated_with_pr`` carries the cascade-guard's correlation
    metadata when set (``"<owner/repo>#<N>"`` of the recently-merged
    peer PR that delayed this nudge by one tick).
    """

    repo: str  # "acme/<repo>"
    pr_num: int
    conflict_state: str  # "DIRTY" | "BEHIND" | "CONFLICTING"
    conflicting_files: tuple[str, ...]
    fingerprint: str  # "pr-conflict-open:<repo>#<N>:<state>"
    correlated_with_pr: str | None = None

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-conflict-comment",
            "repo": self.repo,
            "pr_num": self.pr_num,
            "conflict_state": self.conflict_state,
            "conflicting_files": list(self.conflicting_files),
            "fingerprint": self.fingerprint,
            "correlated_with_pr": self.correlated_with_pr,
        }


@dataclass(frozen=True)
class PrConflictRedispatchAction:
    """Workspace#944: file a kickoff-prefixed comment on the parent
    workspace issue so the next dispatch tick picks it up.

    Emitted by ``pr_conflict_open_prs.decide`` when the original worker
    has already exited (no slot in ``active_workers`` holds the parent
    issue). The apply layer:

    1. Posts a comment to the parent issue
       (``acme/workspace#<parent_issue_num>``). The body
       opens with a ``## wfm-daemon: PR conflict — please rebase``
       kickoff prefix and lists the PR URL + conflicting files.
    2. Writes a ``daemon.pr_conflict.redispatch_filed`` entry to
       ``runtime/log.jsonl`` with the AC#3 fields plus
       ``parent_issue_num``.

    The next ``dispatch_to_idle.decide()`` tick picks up the issue
    (its ``wfm:state:in-progress`` label remains, the PR section in
    the body still references the un-merged PR) and the kickoff
    prompt for the new worker carries the rebase instruction.

    Note: the rule does NOT itself flip the issue state label —
    that would race against ``stale_in_progress`` and other lifecycle
    rules. The kickoff prefix is enough for the dispatching session
    to know the priority.
    """

    parent_issue_num: int  # workspace issue
    repo: str  # PR repo (not workspace), e.g. "acme/bot"
    pr_num: int
    conflict_state: str
    conflicting_files: tuple[str, ...]
    fingerprint: str
    correlated_with_pr: str | None = None

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-conflict-redispatch",
            "parent_issue_num": self.parent_issue_num,
            "repo": self.repo,
            "pr_num": self.pr_num,
            "conflict_state": self.conflict_state,
            "conflicting_files": list(self.conflicting_files),
            "fingerprint": self.fingerprint,
            "correlated_with_pr": self.correlated_with_pr,
        }


@dataclass(frozen=True)
class PrConflictLogAction:
    """Workspace#944: forensic log entry with no GH side effect.

    Emitted by ``pr_conflict_open_prs.decide`` when the rule observed
    a DIRTY PR but is not yet ready to act on it: warm-up tick, or
    cascade-guard delay. The activity timeline in the otto web UI
    surfaces the log so operators can see WHY a tick did nothing
    for a known-DIRTY PR.

    The apply layer writes exactly one entry to ``runtime/log.jsonl``
    with ``cmd="daemon.pr_conflict.observed"`` and the standard AC#3
    field set.
    """

    repo: str
    pr_num: int
    conflict_state: str
    fingerprint: str
    reason: str  # "warmup-tick" | "cascade-guard-delay"
    correlated_with_pr: str | None = None

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-conflict-observed",
            "repo": self.repo,
            "pr_num": self.pr_num,
            "conflict_state": self.conflict_state,
            "fingerprint": self.fingerprint,
            "reason": self.reason,
            "correlated_with_pr": self.correlated_with_pr,
        }


@dataclass(frozen=True)
class SilentStarvationPushAction:
    """Workspace#704: open backlog issues exist but the daemon's in-scope
    view is empty AND idle slots are available — the workspace#703
    failure mode where escalations sat unpicked for ~16h while
    ``queue_depth: 0`` was reported on every tick.

    The action is daemon-level (not slot- or issue-bound) — it signals
    that the daemon's filtered view of the queue and the actual GitHub
    backlog have diverged. The apply layer routes this through
    ``push_cmd.push(... reason=HUMAN_INPUT_REQUIRED)``: no automated
    retry will move it forward, only Alice's investigation can.

    Dedup is by ``(in_scope_count, total_open_backlog_count)``
    fingerprint — see ``detect_silent_starvation.decide`` for the state
    machine.
    """

    in_scope_count: int
    total_open_backlog_count: int
    consecutive_ticks: int

    def to_log_dict(self) -> dict:
        return {
            "type": "silent-starvation-pushbullet",
            "in_scope_count": self.in_scope_count,
            "total_open_backlog_count": self.total_open_backlog_count,
            "consecutive_ticks": self.consecutive_ticks,
        }


@dataclass(frozen=True)
class PaneContentWedgePushAction:
    """Workspace#797: a non-idle worker slot's pane content has been
    byte-identical for ``OTTO_DAEMON_PANE_WEDGE_MINUTES`` (default 60).

    Orthogonal to ``ContentBlockPushbulletAction`` — that one fires when
    classification recognises a known overlay (permission classifier,
    survey, auto-update modal). This one fires for *any* stagnation,
    regardless of whether the pane content matches a known pattern.
    Reference incident: 2026-05-02 / 2026-05-03 — workers wedged on the
    Claude Code "Enable auto mode?" opt-in dialog after the binary's
    in-process auto-update succeeded; the existing classifier did not
    catch it (the dialog text doesn't match the auto-update-modal
    phrases) so the wedge silently absorbed all worker capacity.

    Routed through ``push_cmd.push(... reason=HUMAN_INPUT_REQUIRED)``:
    by definition the worker is not making progress and only an
    operator can decide whether to ``otto pane recover <slot>`` or kill
    + redispatch.

    Dedup is by ``(slot, issue_num, pane_fingerprint)`` plus a
    ``last_pushed_threshold_s`` ladder — same shape as
    ``ContentBlockPushbulletAction`` so logs/journal stay readable.
    """

    slot: str
    issue_num: int
    pane_fingerprint: str
    age_s: int
    pane_tail: str
    re_escalation_age_s: int = 0  # 0 on first push; later thresholds use this

    def to_log_dict(self) -> dict:
        return {
            "type": "pane-content-wedge-pushbullet",
            "slot": self.slot,
            "issue": self.issue_num,
            "pane_fingerprint": self.pane_fingerprint,
            "age_s": self.age_s,
            "re_escalation_age_s": self.re_escalation_age_s,
        }


@dataclass(frozen=True)
class AutoUpdateWedgePushAction:
    """Workspace#766: ``wfm-auto-update.service`` has bailed N consecutive
    times without a successful deploy intervening — origin/main can advance
    arbitrarily and the VM stays on stale code.

    The action is daemon-level (not slot- or issue-bound) — it signals
    that the deploy side has wedged. Routed through ``push_cmd.push(...
    reason=HUMAN_INPUT_REQUIRED)``: a tracked-file diff or other dirty
    state needs human investigation; the daemon can't safely auto-recover.

    Dedup is by ``reason`` of the most recent bail — same reason re-bailing
    doesn't re-push. A successful ``deployed`` event resets the dedup
    fingerprint so a fresh wedge after recovery can re-push.
    """

    consecutive_bails: int
    reason: str
    last_bail_ts: str

    def to_log_dict(self) -> dict:
        return {
            "type": "auto-update-wedge-pushbullet",
            "consecutive_bails": self.consecutive_bails,
            "reason": self.reason,
            "last_bail_ts": self.last_bail_ts,
        }


@dataclass(frozen=True)
class SuppressedRateLimitDispatchAction:
    """Workspace#849: dispatch_to_idle declined to claim an idle slot because
    Claude.ai weekly usage is at/above the configured threshold.

    Distinct from ``RateLimitPauseAction`` (workspace#615) which fires AFTER a
    running worker hits a 429 — this fires BEFORE the slot is claimed, as
    pre-flight admission control. The intent is to protect the residual budget
    in-flight workers need to land their tasks gracefully.

    The apply layer's only side effect is one entry to ``runtime/log.jsonl`` —
    no GH labels, no state mutation, no push fan-out. The forensic record lets
    operators answer "why did the daemon sit idle at 2am?" by grep, and lets
    the manager check-in surface "PAUSED — N suppressions this hour" if it
    wants to in future.

    Auto-resume is automatic: the daemon's UsageFetcher refreshes on its TTL,
    and the next tick after ``utilization`` drops below ``threshold`` runs
    normal dispatch — no label flip, no state cleanup, no operator action.
    """

    all_models_pct: float
    threshold_pct: float
    reset_at: datetime | None
    would_have_dispatched_issue_num: int
    would_have_used_slot: str

    def to_log_dict(self) -> dict:
        return {
            "type": "dispatch.suppressed-rate-limit",
            "all_models_pct": self.all_models_pct,
            "threshold_pct": self.threshold_pct,
            "reset_at": self.reset_at.isoformat() if self.reset_at else None,
            "would_have_dispatched_issue_num": self.would_have_dispatched_issue_num,
            "would_have_used_slot": self.would_have_used_slot,
        }


@dataclass(frozen=True)
class AutoUngateAction:
    """Workspace#848: auto-ungate a wfm:state:gated issue whose gating
    target has closed.

    Emitted by ``auto_ungate.decide`` when an open ``wfm:state:gated``
    issue's body marker (``gating: #N``) references an issue in state
    CLOSED. The apply layer:

      1. Strips the ``gating: #N`` marker from the body.
      2. Flips the state label ``gated`` → ``backlog`` (or
         ``needs-triage`` if the issue was gated mid-triage and never
         carried a priority+repo label pair).
      3. Posts a structured audit comment naming the now-closed gating
         issue.

    Pure GH-state-driven — no LLM, no slot work. Safe to run every tick.
    Closes the reverse direction of the workspace#290 / #317 gating
    loop (the forward direction was shipped; the reverse was manual).
    """

    issue_num: int
    gating_num: int
    target_state: str  # "backlog" | "needs-triage"

    def to_log_dict(self) -> dict:
        return {
            "type": "auto-ungate",
            "issue": self.issue_num,
            "gating_num": self.gating_num,
            "target_state": self.target_state,
        }


@dataclass(frozen=True)
class WfmHeartbeatProbeAction:
    """Workspace#863. Periodic probe push (default every 8h) that fans
    out via Web Push exactly so Alice can confirm his subscription is
    alive end-to-end. If 9+ hours pass with no heartbeat arriving, the
    subscription is dead and the daemon's silence on real alerts is no
    longer a meaningful signal of health.

    No action required by the receiver — the message itself is the
    signal. Routed via ``PushReason.HEARTBEAT_PROBE`` (fans out same as
    ``HUMAN_INPUT_REQUIRED`` but semantically distinct so the receiving
    UI can render it differently if it cares to).

    Distinct from the control-plane heartbeat (workspace#213,
    ``_publish_heartbeat`` in ``tick.py``) which posts JSON to the WFM
    web UI for live dashboard rendering — that's telemetry, not a
    user-facing notification.

    Dedup: timestamp-bucketed ``fingerprint`` (e.g.
    ``"heartbeat-2026-05-03T08"``) — two probes within the same hour
    bucket would dedup naturally if a daemon restart re-fires inside
    the interval window. The interval is enforced upstream in
    ``emit_heartbeat_probe.decide`` against the prior tick's timestamp.
    """

    panes_summary: str  # e.g. "A:idle B:#234 C:idle"
    queue_depth: int
    uptime_label: str  # human-readable, e.g. "4d 16h"
    fingerprint: str  # timestamp bucket, used by apply for dedup attribution

    def to_log_dict(self) -> dict:
        return {
            "type": "wfm-heartbeat-probe",
            "panes_summary": self.panes_summary,
            "queue_depth": self.queue_depth,
            "uptime_label": self.uptime_label,
            "fingerprint": self.fingerprint,
        }


@dataclass(frozen=True)
class OrphanToTriageAction:
    """Workspace#1152: an open issue carries no ``wfm:state:*`` label.

    Emitted by ``orphan_to_triage.decide``. The apply layer attaches
    ``wfm:state:needs-triage`` so the existing ``dispatch_to_idle``
    pipeline picks the issue up on the next tick. Author / title /
    created metadata is forensic context only — recorded in
    ``runtime/log.jsonl`` so the manager can review what was
    auto-triaged without re-querying GH after the fact.
    """

    issue_num: int
    issue_title: str
    author_login: str  # GH user login, or "" if absent
    created_at: str    # ISO-8601 from gh, or "" if absent

    def to_log_dict(self) -> dict:
        return {
            "type": "orphan-to-triage",
            "issue": self.issue_num,
            "title": self.issue_title,
            "author": self.author_login,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class StaleInProgressPushAction:
    """Workspace#860: an issue carries ``wfm:state:in-progress`` but no
    slot in ``state.json`` is currently holding it. Structural error —
    typically caused by ``otto release --force`` (which clears
    ``active_workers[slot]`` but does NOT touch the issue's GH labels)
    or by a worker dying without ``otto complete``.

    The action is per-issue. Routed through ``push_cmd.push(...
    reason=HUMAN_INPUT_REQUIRED)``: no automated remediation will fix
    this — only an operator can decide whether to re-dispatch (flip the
    label back to ``backlog``) or manually finish the work and mark the
    issue done. The push includes the exact ``gh issue edit`` invocation
    so the recovery is one copy-paste away.

    Dedup is by issue number — once we've pushed about a stale issue
    we don't push again until either the label transitions away (user
    fixed it) or a slot picks it up. Both transitions reset the dedup,
    so a future re-stale of the same issue fires fresh.
    """

    issue_num: int
    issue_title: str

    def to_log_dict(self) -> dict:
        return {
            "type": "stale-in-progress-pushbullet",
            "issue": self.issue_num,
            "issue_title": self.issue_title,
        }


@dataclass(frozen=True)
class PrReviewAutoReleaseAction:
    """Workspace#1381: daemon-enforced auto-release of a paused
    ``pr-review-required`` / ``plan-review-required`` worker slot whose 1h
    silence window has elapsed.

    The ``in-progress`` counterpart to ``ReleaseIdleInTerminalStateAction``
    (workspace#1222): that action fires when the issue is already in a
    terminal state; this one fires when the issue is still ``in-progress``
    but the worker has paused at a review checkpoint (PR open) and Alice
    has been silent past ``timeout_seconds``. Emitted by
    ``pr_review_auto_release.decide``.

    Apply layer behaviour (``apply_pr_review_auto_release``) — order matters
    so ``detect_stale_in_progress`` doesn't fire a spurious push:
      1. ``gh.issue_comment`` — auto-release note (``/approve`` backtick-quoted
         so ``redispatch_on_approve`` doesn't self-trigger).
      2. ``gh.issue_edit`` — remove ``wfm:state:in-progress``, add
         ``wfm:state:awaiting-input``.
      3. ``archive_and_clear`` (release_path ``daemon-pr-review-auto-release``)
         + clear ``active_workers[slot]`` under flock with an issue_num re-check.
      4. ``daemon.pr-review-auto-release`` audit log + ``runtime/log.jsonl``.
    """

    slot: str
    issue_num: int
    autonomy: str  # pr-review-required | plan-review-required
    pr_ref: str    # "<repo>#<num>" of the most-recently-opened linked PR
    timeout_seconds: int
    elapsed_seconds: int

    def to_log_dict(self) -> dict:
        return {
            "type": "pr-review-auto-release",
            "slot": self.slot,
            "issue_num": self.issue_num,
            "autonomy": self.autonomy,
            "pr_ref": self.pr_ref,
            "timeout_seconds": self.timeout_seconds,
            "elapsed_seconds": self.elapsed_seconds,
        }


@dataclass(frozen=True)
class CloseOnDevMergeAction:
    """Workspace#1423: auto-close backstop for a tracking issue whose fix
    shipped to ``dev`` but whose worker never reached ``otto complete``.

    Part of the workspace#1417 autonomy-posture redesign (§3C). The
    belt-and-suspenders complement to the keystone (workers reach
    ``otto complete``) + the error-monitor→``full`` change: those close most
    issues on the happy path, this one closes the remaining edge (worker
    crash, manual merge, monitor-merged PR) where a fix is merged to ``dev``
    AND validated there but the issue sits ``in-progress`` / ``awaiting-input``
    forever — ``Closes #N`` only auto-closes on merge to the default branch
    (``main``), and the ``dev → main`` release batch-merge drops the keyword.

    Emitted by ``close_on_dev_merge.decide`` only when ALL referenced PRs are
    ``MERGED`` AND the ``<!-- wfm:dev-validated -->`` marker (posted by
    ``otto validate``) is present. The apply layer
    (``apply_close_on_dev_merge``) runs the ``otto complete`` close path as a
    safety net: re-check (TOCTOU / multi-VM), tick ``## Repos affected``, flip
    state → ``done``, ``gh issue close`` with an audit comment carrying the
    ``<!-- wfm:close-on-dev-merge -->`` dedup marker.
    """

    issue_num: int
    # Rendered "<repo>#<num>" refs of the merged PRs, e.g.
    # ("backend#1330", "frontend#1070"). Ordered tuple — a frozen dataclass
    # needs hashable fields. Forensic context for the audit comment + log.
    merged_pr_refs: tuple[str, ...]
    # html_url of the ``✅ dev-validated:`` marker comment, or "" when the
    # marker was found in the issue body rather than a comment.
    validated_marker_url: str

    def to_log_dict(self) -> dict:
        return {
            "type": "close-on-dev-merge",
            "issue": self.issue_num,
            "merged_pr_refs": list(self.merged_pr_refs),
            "validated_marker_url": self.validated_marker_url,
        }


@dataclass(frozen=True)
class RecoverStaleInProgressAction:
    """Workspace#1473: auto-recover an orphaned ``wfm:state:in-progress`` issue.

    The healing counterpart to ``StaleInProgressPushAction`` (workspace#860),
    which only *alerts a human*. An issue carries ``wfm:state:in-progress``
    but: (1) no live slot in ``state.json`` owns it, (2) it has been
    continuously stale for longer than the debounce window
    (``config.recover_stale_in_progress_min_seconds``), AND (3) no referenced
    PR is OPEN. In that *provably-safe* sub-case there is nothing for a human
    to decide — the work was never in flight (no open PR) and no worker is on
    it — so the daemon resets it to ``backlog`` and ``dispatch_to_idle``
    re-picks it up on the next tick.

    Emitted by ``recover_stale_in_progress.decide`` (which runs BEFORE
    ``detect_stale_in_progress`` and feeds its recovered issue-nums into that
    rule's ``exclude_issue_nums`` so the alert and the auto-heal never both
    fire for one issue — the same pattern ``close_on_dev_merge`` established).

    The apply layer (``apply_recover_stale_in_progress``) re-checks under flock
    (still OPEN, still ``in-progress``, still no live slot — TOCTOU / multi-VM
    safety), relabels ``in-progress`` → ``backlog``, posts a forensic recovery
    comment carrying the ``<!-- wfm:recover-stale-in-progress -->`` dedup
    marker, and audit-logs ``daemon.recover-stale-in-progress``. It does NOT
    push: a successful auto-recovery requires zero human action, so under the
    workspace#166 human-input-only principle it must stay quiet (mirrors
    ``apply_orphan_to_triage`` / ``apply_close_on_dev_merge``).
    """

    issue_num: int
    issue_title: str
    # Whole seconds the issue had been continuously stale when recovered —
    # forensic context for the audit log + recovery comment.
    stale_seconds: int
    # Rendered "<repo>#<num>" refs of referenced PRs that were MERGED/CLOSED
    # (i.e. did NOT block the reset). Ordered tuple — a frozen dataclass needs
    # hashable fields. Empty when the issue referenced no PRs at all.
    dropped_pr_refs: tuple[str, ...]

    def to_log_dict(self) -> dict:
        return {
            "type": "recover-stale-in-progress",
            "issue": self.issue_num,
            "issue_title": self.issue_title,
            "stale_seconds": self.stale_seconds,
            "dropped_pr_refs": list(self.dropped_pr_refs),
        }


@dataclass(frozen=True)
class DisablePlanAutoMergeAction:
    """Workspace#1494: disable auto-merge on a ``plan-review-required`` worker's
    plan PR before CI can merge it ahead of plan review.

    The mechanical (non-prompt) half of the plan-review gate hardening. The
    dispatch-time prose (``autonomy._PLAN_REVIEW_PLAN_PR_MERGE``) tells a
    compliant worker not to merge its plan PR; this rule is the backstop for a
    worker that enables ``--auto`` anyway. Emitted by
    ``disable_premature_plan_automerge.decide`` for an OPEN plan PR (discovered
    from the worker's transcript) whose ``autoMergeRequest`` is set, when the
    bound issue is in-progress, ``plan-review-required``, and carries no
    approval signal yet (``/approve`` comment / ``wfm:plan-approved`` label).

    Best-effort: it races CI (60 s tick vs ~2–3 min docs CI) and is a no-op on
    repos where auto-merge is disallowed (e.g. workspace — ``autoMergeRequest``
    is always null there). The apply layer runs ``gh pr merge --disable-auto``
    and tolerates an already-merged/closed PR (records ``skipped``).

    Idempotency is structural: once auto-merge is off, the next tick sees
    ``autoMergeRequest == null`` and does not re-emit — no journal state needed.
    """

    slot: str
    issue_num: int
    repo: str  # "owner/repo" of the plan PR
    pr_num: int

    def to_log_dict(self) -> dict:
        return {
            "type": "disable-plan-automerge",
            "slot": self.slot,
            "issue": self.issue_num,
            "repo": self.repo,
            "pr_num": self.pr_num,
        }


Action = Union[
    DispatchAction,
    StuckPushbulletAction,
    GhostPushbulletAction,
    TriageAction,
    ReTriageAction,
    CheckpointAction,
    StalePromptPushbulletAction,
    VerifyAction,
    AutoResolveContentBlockAction,
    ContentBlockPushbulletAction,
    ArchiveAndClearAction,
    RecycleIdleWorkerAction,
    ReleaseIdleInTerminalStateAction,
    RateLimitPauseAction,
    RateLimitResumeAction,
    PrConflictNudgeAction,
    PrConflictPushAction,
    PrConflictCommentAction,
    PrConflictRedispatchAction,
    PrConflictLogAction,
    SilentStarvationPushAction,
    AutoUpdateWedgePushAction,
    PaneContentWedgePushAction,
    RelabelAnyToPeerAction,
    ParkSaturationAction,
    AutoUngateAction,
    SuppressedRateLimitDispatchAction,
    OrphanToTriageAction,
    StaleInProgressPushAction,
    WfmHeartbeatProbeAction,
    PrReviewAutoReleaseAction,
    CloseOnDevMergeAction,
    RecoverStaleInProgressAction,
    DisablePlanAutoMergeAction,
]
