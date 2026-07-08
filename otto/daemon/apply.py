"""Map each Action to an existing otto subcommand call.

The apply layer is the only place in the daemon where side effects happen.
Rules emit Actions; apply translates each Action into one otto subcommand
invocation, reusing all of Phase 1's locking + label invariants.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from otto import claude_consent, config, discord_lifecycle, gh
from otto import issue as issue_mod
from otto import log as audit_log
from otto import state as state_mod
from otto.commands import archive_and_clear as archive_cmd
from otto.commands import checkpoint as checkpoint_cmd
from otto.commands import dispatch as dispatch_cmd
from otto.commands import push as push_cmd
from otto.commands import task as task_cmd
from otto.config import LABEL_PREFIX, WORKSPACE_REPO, state_label
from otto.backends.base import detect_backend
from otto.daemon import triage_context, triage_runner
from otto.commands.validate import DEV_VALIDATED_MARKER
from otto.daemon.actions import (
    Action,
    ArchiveAndClearAction,
    AutoResolveContentBlockAction,
    AutoUngateAction,
    CloseOnDevMergeAction,
    AutoUpdateWedgePushAction,
    PaneContentWedgePushAction,
    CheckpointAction,
    ContentBlockPushbulletAction,
    DisablePlanAutoMergeAction,
    DispatchAction,
    GhostPushbulletAction,
    ParkSaturationAction,
    PrConflictNudgeAction,
    PrConflictPushAction,
    PrConflictCommentAction,
    PrConflictRedispatchAction,
    PrConflictLogAction,
    OrphanToTriageAction,
    PrReviewAutoReleaseAction,
    RateLimitPauseAction,
    RateLimitResumeAction,
    RecoverStaleInProgressAction,
    RecycleIdleWorkerAction,
    RedispatchOnApproveAction,
    RelabelAnyToPeerAction,
    ReleaseClosedSlotAction,
    ReleaseIdleInTerminalStateAction,
    ReTriageAction,
    SilentStarvationPushAction,
    StaleInProgressPushAction,
    StalePromptPushbulletAction,
    StuckPushbulletAction,
    SuppressedRateLimitDispatchAction,
    TriageAction,
    VerifyAction,
    WfmHeartbeatProbeAction,
)


class ApplyError(RuntimeError):
    pass


# Workspace#1500: label form of the plan-approval signal (kickoff approval
# surface #3). Mirrors the rule-side constant in
# ``redispatch_on_approve._PLAN_APPROVED_LABEL`` and
# ``disable_premature_plan_automerge._PLAN_APPROVED_LABEL``. Consumed (removed)
# on redispatch so it can't infinite-loop.
_PLAN_APPROVED_LABEL = f"{LABEL_PREFIX}plan-approved"


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def apply_dispatch(action: DispatchAction) -> dict:
    """Issue #149: route the dispatch by the issue's current state label.

    ``needs-triage`` → triage-kickoff template + flip to ``triaging``.
    ``backlog`` → worker-kickoff template + flip to ``in-progress`` (the
    legacy impl path).

    The state-label inspection happens here on the freshest GH view, so a
    stale snapshot in the rule input can't cause us to send the wrong
    kickoff. ``dispatch_cmd.dispatch`` itself re-validates the current
    state and refuses if it has changed since.

    workspace#1221 — also PATCHes the error-monitor Discord alert (if any)
    to its 🟡 In progress state on the backlog → in-progress transition.
    Silent no-op for issues without an error-monitor marker in their body.
    """
    raw = gh.issue_view(
        action.issue_num, repo=WORKSPACE_REPO, fields=("labels",),
    )
    current_state = issue_mod.get_state(raw.get("labels", []))
    if current_state == "needs-triage":
        kind = dispatch_cmd.DISPATCH_KIND_TRIAGE
    elif current_state == "backlog":
        kind = dispatch_cmd.DISPATCH_KIND_IMPL
    else:
        raise ApplyError(
            f"#{action.issue_num} is in state {current_state!r}; "
            f"apply_dispatch requires 'backlog' or 'needs-triage'."
        )
    backend = detect_backend()
    dispatch_cmd.dispatch(
        num=action.issue_num,
        slot=action.slot,
        backend=backend,
        by_pane="daemon",
        kind=kind,
    )
    if kind == dispatch_cmd.DISPATCH_KIND_IMPL:
        # discord_lifecycle is best-effort and self-contained: it logs its
        # own failures, swallows all exceptions, and returns False for
        # non-error-monitor issues. Don't let it derail dispatch journalling.
        try:
            discord_lifecycle.edit_alert_for_issue(
                action.issue_num, "in_progress",
            )
        except Exception as exc:  # noqa: BLE001 — boundary; must not bubble.
            audit_log.append(
                cmd="discord_lifecycle.in_progress",
                args={"issue_num": action.issue_num},
                result={"status": "error", "error": str(exc)},
                by_pane="daemon",
            )
    return {"status": "ok", "kind": kind}


def apply_checkpoint(action: CheckpointAction) -> dict:
    """Issue #70: rotate the worker's context via checkpoint+resume.

    Checkpoint failures (timeout, malformed, recursion-capped) raise
    CheckpointError; we let them bubble to apply()'s exception handler so
    the daemon journals the failure as ``error`` and moves on without
    halting.
    """
    backend = detect_backend()
    checkpoint_cmd.checkpoint(slot=action.slot, backend=backend, by_pane="daemon")
    return {"status": "ok"}


def apply_stuck_pushbullet(action: StuckPushbulletAction) -> dict:
    msg = (
        f"[wfm] pane {action.slot} silent {action.silent_minutes}min "
        f"on #{action.issue_num} — investigate via `otto tail {action.slot}`"
    )
    # Worker is genuinely silent past threshold; fingerprint dedup in
    # detect_stuck ensures one push per stuck event (workspace#166).
    push_cmd.push(
        message=msg, title="Otto worker stuck",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    return {"status": "ok"}


def apply_ghost_pushbullet(action: GhostPushbulletAction) -> dict:
    msg = (
        f"[wfm] pane {action.slot} disappeared while running #{action.issue_num} "
        f"— re-register via `otto pane register {action.slot}` "
        f"or `otto setup --rebuild`"
    )
    push_cmd.push(
        message=msg, title="Otto worker pane lost",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    return {"status": "ok"}


def apply_stale_prompt_pushbullet(action: StalePromptPushbulletAction) -> dict:
    """Issue #82: re-Pushbullet a still-unresolved escalation."""
    age_min = max(1, action.age_s // 60)
    title = f"otto still paused: pane {action.slot} on #{action.issue_num}"
    body = (
        f"Pane {action.slot} on #{action.issue_num} has been awaiting input "
        f"for {age_min} minute(s) — first Pushbullet may have been missed.\n"
        f"--\n{action.pane_tail}\n--\n"
        f"Reply via the worker pane or `otto send {action.slot} \"<response>\"`."
    )
    # Re-fire of an unresolved HUMAN_INPUT_REQUIRED escalation (workspace#166).
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    return {"status": "ok"}


def apply_triage(action: TriageAction) -> dict:
    raw = gh.issue_view(
        action.issue_num,
        repo=WORKSPACE_REPO,
        fields=("body", "title", "labels", "comments"),
    )
    dedup = gh.issue_search(
        repo=WORKSPACE_REPO,
        query=raw.get("title", ""),
        labels=[state_label("backlog")],
        limit=10,
    )
    # Surface a project "vision"/roadmap doc from DOCS_DIR if one exists. Otto
    # is brand-agnostic: rather than a hardcoded roadmap filename, pick the
    # first Markdown doc directly under DOCS_DIR (the archive subdir is
    # surfaced separately as archive_index). Absent → assemble() yields an
    # empty excerpt (assemble is guarded by roadmap_path.exists()).
    docs_dir = config.DOCS_DIR
    top_docs = (
        sorted(p for p in docs_dir.glob("*.md") if p.is_file())
        if docs_dir.exists()
        else []
    )
    roadmap_path = top_docs[0] if top_docs else docs_dir / "_missing_.md"
    bundle = triage_context.assemble(
        raw_issue={
            "number": action.issue_num,
            "title": raw.get("title", ""),
            "body": raw.get("body", ""),
        },
        triage_template_path=config.TRIAGE_LLM_TEMPLATE,
        dedup_candidates=[
            {"number": d["number"], "title": d["title"], "url": d.get("url", "")}
            for d in dedup
        ],
        roadmap_path=roadmap_path,
        archive_dir=config.DOCS_ARCHIVE_DIR,
        archive_limit=20,
    )
    template = config.TRIAGE_LLM_TEMPLATE.read_text()
    decision = triage_runner.run(context=bundle, prompt_template=template)
    _record_triage_decision(action.issue_num, decision)
    _apply_triage_outcome(action.issue_num, decision)
    return {"status": "ok", "outcome": decision["outcome"]}


def _record_triage_decision(issue_num: int, decision: dict) -> None:
    config.RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": _now_iso(),
        "issue_num": issue_num,
        "outcome": decision.get("outcome"),
        "confidence": decision.get("confidence"),
        "confidence_reason": decision.get("confidence_reason"),
        "rationale": decision.get("rationale"),
    }
    with open(config.TRIAGE_DECISIONS_PATH, "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def _apply_triage_outcome(num: int, decision: dict) -> None:
    outcome = decision.get("outcome")
    if outcome == "commit":
        task_cmd.commit(
            num=num,
            title=decision["title"],
            brief=decision["brief"],
            acceptance_criteria=decision["acceptance_criteria"],
            repos=decision["repos"],
            priority=decision["priority"],
            notes=decision.get("notes", ""),
            wfm_self=bool(decision.get("wfm_self", False)),
            by_pane="daemon",
        )
    elif outcome == "dedup-of":
        task_cmd.dedup_of(
            num=num,
            of=decision["dup_of"],
            note=decision.get("note", ""),
            by_pane="daemon",
        )
    elif outcome == "needs-input":
        questions = decision.get("questions", "(no questions provided)")
        # Surface what_was_investigated (new field — see templates/triage-llm.md)
        # so Alice can see what the triage agent checked before escalating.
        # Helps catch the "lazy escalation" anti-pattern at review time.
        what_was_investigated = decision.get("what_was_investigated", "")
        if what_was_investigated:
            questions = f"{questions}\n\n_What was investigated before escalating:_ {what_was_investigated}"
        task_cmd.needs_input(
            num=num,
            questions=questions,
            by_pane="daemon",
        )
    else:
        raise ApplyError(f"unknown triage outcome: {outcome!r}")


def apply_re_triage(action: ReTriageAction) -> dict:
    """Bump the last_triage_seen_comment marker, transition state
    awaiting-input → needs-triage, then re-run triage.

    The state flip is required because ``apply_triage`` calls into
    ``task.commit`` / ``task.needs_input`` / ``task.dedup_of``, which
    all assert ``current_state in {"needs-triage", "triaging"}`` to
    avoid corrupting the workflow. Without the flip every re-triage
    action terminates with ``TaskError("issue #N is in state
    'awaiting-input'")`` and only the marker advances — the actual
    re-triage is silently dropped.

    This was masked for the entire history of the rule by the int(id)
    crash (workspace#217) which prevented the action from ever being
    emitted in production.

    Workspace#1229 idempotency guard: when ``redispatch_on_approve``
    also fired on the same ``/approve`` comment, it runs first in the
    apply order and advances ``last_triage_seen_comment`` past this
    action's marker. Without this guard, the subsequent re-triage
    apply would re-edit labels to add ``needs-triage`` on top of the
    fresh ``backlog`` state and invoke the LLM redundantly. The
    marker-already-past check makes this race-safe.
    """
    raw = gh.issue_view(
        action.issue_num,
        repo=WORKSPACE_REPO,
        fields=("body", "title", "labels", "comments"),
    )
    parsed = issue_mod.parse_body(raw.get("body", ""))
    last_seen = issue_mod.get_last_triage_seen_comment(parsed)
    if last_seen and last_seen >= action.new_comment_marker:
        return {"status": "skipped", "reason": "already-advanced"}

    issue_mod.set_last_triage_seen_comment(parsed, action.new_comment_marker)
    new_body = issue_mod.render_body(parsed)
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label("needs-triage")],
        remove_labels=[state_label("awaiting-input")],
    )
    return apply_triage(TriageAction(issue_num=action.issue_num))


def apply_redispatch_on_approve(action: RedispatchOnApproveAction) -> dict:
    """Workspace#1229: flip ``wfm:state:awaiting-input`` → ``wfm:state:backlog``
    and advance BOTH the approve marker AND the triage marker past the
    ``/approve`` comment.

    Advancing ``last_triage_seen_comment`` in the same edit prevents the
    existing ``re_triage`` rule from also firing on the same comment in
    a subsequent tick — the two markers are per-channel for dedup
    cleanliness, but the approve signal definitively consumes the
    comment for both purposes.

    Idempotent: if ``last_approve_seen_comment`` is already at or past
    the action's marker, skip the GH edit. Guards against stale action
    records that survive daemon restarts; the cap-1-per-tick + frozen
    actions make this corner case rare but harmless to defend.

    Autonomy label is PRESERVED. The redispatched worker re-runs the
    same review-required kickoff — it's the same issue, the gate still
    applies, the worker stops again at the next review checkpoint.

    Workspace#1500: the ``wfm:plan-approved`` LABEL is a third approval
    surface (kickoff approval surface #3). A label has no ``createdAt``,
    so its idempotency can't ride the comment marker — instead the label
    is CONSUMED (removed) on redispatch:

    - ``source == "label"``: idempotency is label presence. If the label
      is already gone (a prior tick consumed it), skip. No timestamp
      marker is advanced (there is no comment).
    - comment sources: unchanged marker idempotency, but a lingering
      ``wfm:plan-approved`` label is ALSO stripped in the same edit so a
      "comment + label both present" issue can't re-fire as a label
      redispatch on a later tick.

    Net invariant: the label is always removed when present, regardless
    of which surface won — that single rule closes every loop variant.
    """
    raw = gh.issue_view(
        action.issue_num,
        repo=WORKSPACE_REPO,
        fields=("body", "title", "labels"),
    )
    label_names = {
        lbl.get("name")
        for lbl in (raw.get("labels") or [])
        if isinstance(lbl, dict) and lbl.get("name")
    }
    label_present = _PLAN_APPROVED_LABEL in label_names
    is_label_source = action.source == "label"

    parsed = issue_mod.parse_body(raw.get("body", ""))

    remove_labels = [state_label("awaiting-input")]
    if label_present:
        remove_labels.append(_PLAN_APPROVED_LABEL)

    if is_label_source:
        # Label path: the label IS the dedup token. Once consumed it can't
        # re-fire, so a stale label-sourced action with the label already
        # gone is a no-op. No comment marker to advance.
        if not label_present:
            return {"status": "skipped", "reason": "label-already-consumed"}
        new_body = None
    else:
        last_seen = issue_mod.get_last_approve_seen_comment(parsed)
        if last_seen and last_seen >= action.new_comment_marker:
            # Comment already consumed. A lingering plan-approved label
            # could still re-fire the rule next tick, so strip it if present
            # rather than leaving it to loop.
            if label_present:
                gh.issue_edit(
                    action.issue_num,
                    repo=WORKSPACE_REPO,
                    remove_labels=[_PLAN_APPROVED_LABEL],
                )
                return {"status": "ok", "reason": "consumed-stale-label"}
            return {"status": "skipped", "reason": "already-advanced"}

        issue_mod.set_last_approve_seen_comment(parsed, action.new_comment_marker)
        # Also bump the triage marker so re_triage doesn't double-fire on
        # the same /approve comment.
        issue_mod.set_last_triage_seen_comment(parsed, action.new_comment_marker)
        new_body = issue_mod.render_body(parsed)

    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label("backlog")],
        remove_labels=remove_labels,
    )
    return {"status": "ok"}


def apply_auto_ungate(action: AutoUngateAction) -> dict:
    """Workspace#848: strip gating marker, flip state label, post audit comment.

    Runs after the rule has confirmed via ``gh issue view`` that the
    gating issue is CLOSED. Pure GH state mutation — no LLM, no slot
    work. The body strip + label flip happen in a single ``gh issue
    edit`` so a partial failure doesn't leave the issue in a half-flipped
    state (gated label removed but body marker still present, or vice
    versa).
    """
    raw = gh.issue_view(
        action.issue_num,
        repo=WORKSPACE_REPO,
        fields=("body", "title", "labels"),
    )
    parsed = issue_mod.parse_body(raw.get("body", ""))
    issue_mod.clear_gating(parsed)
    new_body = issue_mod.render_body(parsed)
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label(action.target_state)],
        remove_labels=[state_label("gated")],
    )
    gh.issue_comment(
        action.issue_num,
        repo=WORKSPACE_REPO,
        body=(
            f"## otto auto-ungate\n\n"
            f"Gating issue #{action.gating_num} has closed. The "
            f"`gating: #{action.gating_num}` marker has been stripped "
            f"from this issue's body and the state label flipped to "
            f"`{LABEL_PREFIX}state:{action.target_state}` so the daemon can resume "
            f"normal handling on the next tick (workspace#848)."
        ),
    )
    audit_log.append(
        cmd="daemon.auto-ungate",
        args={
            "issue": action.issue_num,
            "gating_num": action.gating_num,
            "target_state": action.target_state,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok", "target_state": action.target_state}


# Workspace#1423 — dedup token the close audit comment carries. Defined in the
# rule module (its canonical owner); re-imported lazily inside the apply to
# avoid an import cycle at module load (the rule imports actions, apply imports
# actions; importing the rule at top-level is fine, but keeping it local keeps
# the apply layer's import surface minimal and matches the lazy-import style
# used elsewhere in this file for command modules).
_CLOSE_ON_DEV_MERGE_OWNER = WORKSPACE_REPO.split("/", 1)[0]


def _render_close_on_dev_merge_comment(
    action: CloseOnDevMergeAction, *, audit_marker: str,
) -> str:
    """Audit comment for the workspace#1423 backstop close.

    Carries the hidden ``audit_marker`` so a subsequent tick / another VM's
    daemon detects the prior close and skips (belt-and-suspenders on top of the
    CLOSED-state guard). Names the merged PRs + the dev-validation marker so the
    issue's timeline records exactly why the daemon closed it.
    """
    pr_list = ", ".join(action.merged_pr_refs) or "(none recorded)"
    lines = [
        "## otto auto-close (dev-merge backstop)",
        "",
        "This issue's fix shipped to `dev` — all referenced PR(s) are "
        f"**merged** ({pr_list}) and the `dev-validated` marker is present — "
        "but the worker never reached `otto complete` (crash, manual merge, or "
        "monitor-merged PR). Closing it here as the workspace#1417 §3C "
        "belt-and-suspenders backstop, since `Closes #N` only auto-closes on "
        "merge to `main` and the `dev → main` release batch-merge drops the "
        "keyword.",
    ]
    if action.validated_marker_url:
        lines += ["", f"dev-validated: {action.validated_marker_url}"]
    lines += [
        "",
        "Repos-affected checkboxes have been ticked and the state label "
        "flipped to `wfm:state:done`. If this close was premature, reopen and "
        "remove the `wfm:state:done` label.",
        "",
        f"— posted by the `close_on_dev_merge` daemon rule\n\n{audit_marker}",
    ]
    return "\n".join(lines)


def apply_close_on_dev_merge(action: CloseOnDevMergeAction) -> dict:
    """Workspace#1423: run the ``otto complete`` close path as a daemon backstop.

    The rule decided on a snapshot; this re-fetches and re-checks before any
    mutation so two VMs racing the same tick (or a human acting in between)
    don't double-close. Bails as a no-op ``{"status": "skipped", ...}`` when the
    issue has since gone CLOSED, left the in-progress/awaiting-input states,
    lost its dev-validated marker, or already carries this rule's audit marker.

    On the happy path it mirrors ``otto complete``'s terminal branch: tick the
    ``## Repos affected`` checkboxes for the merged PRs, flip the state label to
    ``done``, and ``gh issue close`` with the dedup-marked audit comment. It does
    NOT touch worker-slot state — the backstop fires precisely when no live
    worker owns the issue (``release_closed_slot`` frees any dangling slot on the
    next tick once the issue is CLOSED). The error-monitor Discord alert (if any)
    is PATCHed to ``fixed_in_dev`` best-effort, matching ``otto complete``.
    """
    from otto.daemon.rules.close_on_dev_merge import CLOSE_AUDIT_MARKER

    num = action.issue_num
    raw = gh.issue_view(
        num, repo=WORKSPACE_REPO,
        fields=("state", "labels", "body", "comments"),
    )

    if (raw.get("state") or "").upper() == "CLOSED":
        return {"status": "skipped", "reason": "already-closed", "issue": num}

    labels = raw.get("labels") or []
    current_state = issue_mod.get_state(labels)
    if current_state not in ("in-progress", "awaiting-input"):
        return {"status": "skipped", "reason": f"state={current_state}", "issue": num}

    body = raw.get("body", "") or ""
    comments = raw.get("comments") or []

    if any(CLOSE_AUDIT_MARKER in (c.get("body", "") or "") for c in comments):
        return {"status": "skipped", "reason": "already-auto-closed", "issue": num}

    marker_present = DEV_VALIDATED_MARKER in body or any(
        DEV_VALIDATED_MARKER in (c.get("body", "") or "") for c in comments
    )
    if not marker_present:
        return {"status": "skipped", "reason": "marker-gone", "issue": num}

    # Tick the Repos-affected boxes for the merged PRs. Best-effort per repo:
    # a discovered PR whose repo isn't listed in the body (found only in a
    # comment) raises ValueError from set_pr_for_repo — skip ticking it, the
    # close decision was already the rule's to make.
    parsed = issue_mod.parse_body(body)
    for ref in action.merged_pr_refs:
        repo_short, _, pr_num = ref.partition("#")
        if not repo_short or not pr_num:
            continue
        pr_url = (
            f"https://github.com/{_CLOSE_ON_DEV_MERGE_OWNER}/"
            f"{repo_short}/pull/{pr_num}"
        )
        try:
            issue_mod.set_pr_for_repo(parsed, repo=repo_short, pr_url=pr_url)
        except ValueError:
            continue
    new_body = issue_mod.render_body(parsed)

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label("done")],
        remove_labels=[state_label(current_state)],
    )

    comment = _render_close_on_dev_merge_comment(action, audit_marker=CLOSE_AUDIT_MARKER)
    gh.issue_close(num, repo=WORKSPACE_REPO, comment=comment)

    audit_log.append(
        cmd="daemon.close-on-dev-merge",
        args={
            "issue": num,
            "merged_pr_refs": list(action.merged_pr_refs),
            "prior_state": current_state,
            "validated_marker_url": action.validated_marker_url,
        },
        result="closed",
        by_pane="daemon",
    )

    # workspace#1221 parity — flip the error-monitor Discord alert (if any) to
    # its 🟢 Fixed-in-dev state. Best-effort: any failure is swallowed so it
    # never breaks the close.
    try:
        discord_lifecycle.edit_alert_for_issue(
            num, "fixed_in_dev", pr_lines=list(action.merged_pr_refs),
        )
    except Exception as exc:  # noqa: BLE001 — boundary, must not bubble.
        audit_log.append(
            cmd="daemon.close-on-dev-merge.discord",
            args={"issue": num},
            result={"status": "error", "error": str(exc)},
            by_pane="daemon",
        )

    return {"status": "closed", "merged_pr_refs": list(action.merged_pr_refs)}


# ---------------------------------------------------------------------------
# Workspace#1473 — auto-recover orphaned in-progress issues
# ---------------------------------------------------------------------------

RECOVER_STALE_IN_PROGRESS_MARKER = f"<!-- {LABEL_PREFIX}recover-stale-in-progress -->"
_RECOVER_OWNER = WORKSPACE_REPO.split("/", 1)[0]


def _slot_holds_issue(active_workers: dict, issue_num: int) -> bool:
    for w in (active_workers or {}).values():
        if w is None:
            continue
        if w.get("issue_num") == issue_num:
            return True
    return False


def _render_recover_stale_in_progress_comment(action: RecoverStaleInProgressAction) -> str:
    """Forensic recovery comment carrying the dedup marker.

    The marker lets a subsequent tick / another VM's daemon detect a prior
    recovery and skip (belt-and-suspenders on top of the no-longer-in-progress
    state guard). The human line records why the daemon reset the issue.
    """
    mins = max(1, action.stale_seconds // 60)
    pr_note = ""
    if action.dropped_pr_refs:
        pr_note = (
            f" Referenced PR(s) {', '.join(action.dropped_pr_refs)} were "
            "already merged/closed, so re-dispatch is safe."
        )
    return "\n".join([
        "## otto auto-recovery (orphaned `in-progress`)",
        "",
        f"This issue carried `{LABEL_PREFIX}state:in-progress` for ~{mins}min with **no "
        "live worker slot** owning it and **no open PR** referencing it — an "
        "orphan (worker process death, `otto release --force`, a VM reboot, or a "
        "worker auto-release that left the label dangling). It was invisible to "
        "`dispatch_to_idle`, so it would have sat stalled forever.",
        "",
        "Reset to `wfm:state:backlog` for re-dispatch (workspace#1473)."
        + pr_note,
        "",
        f"— posted by the `recover_stale_in_progress` daemon rule\n\n"
        f"{RECOVER_STALE_IN_PROGRESS_MARKER}",
    ])


def apply_recover_stale_in_progress(action: RecoverStaleInProgressAction) -> dict:
    """Workspace#1473: reset a provably-orphaned ``in-progress`` issue → ``backlog``.

    The rule decided on a snapshot; this re-fetches and re-checks every guard
    before mutating so a worker that picked the issue up, a human acting in
    between, or a second VM racing the same tick can't cause a double-dispatch.
    Bails as a no-op ``{"status": "skipped", ...}`` when the issue has since gone
    CLOSED, left ``in-progress``, gained a live worker slot, gained an OPEN PR,
    or already carries this rule's recovery marker.

    On the happy path it relabels ``in-progress`` → ``backlog`` (so the unchanged
    ``dispatch_to_idle`` path re-picks-it-up next tick) and posts a marked
    recovery comment. It does NOT push: a successful auto-recovery needs zero
    human action, so under the workspace#166 human-input-only principle it stays
    quiet — visibility is the on-issue comment + the ``runtime/log.jsonl`` audit
    line + the next manager ``/wfm-check-in`` tick (mirrors
    ``apply_orphan_to_triage`` / ``apply_close_on_dev_merge``, both audit-only).
    """
    num = action.issue_num
    raw = gh.issue_view(
        num, repo=WORKSPACE_REPO,
        fields=("state", "labels", "body", "comments"),
    )

    if (raw.get("state") or "").upper() == "CLOSED":
        return {"status": "skipped", "reason": "already-closed", "issue": num}

    labels = raw.get("labels") or []
    current_state = issue_mod.get_state(labels)
    if current_state != "in-progress":
        return {"status": "skipped", "reason": f"state={current_state}", "issue": num}

    comments = raw.get("comments") or []
    if any(
        RECOVER_STALE_IN_PROGRESS_MARKER in (c.get("body", "") or "")
        for c in comments
    ):
        return {"status": "skipped", "reason": "already-recovered", "issue": num}

    # Double-dispatch guard, re-checked at apply time: a live slot now owns it.
    s = state_mod.load()
    if _slot_holds_issue(s.get("active_workers", {}) or {}, num):
        return {"status": "skipped", "reason": "live-worker", "issue": num}

    # Double-dispatch guard, re-checked: an OPEN PR appeared since the rule ran.
    # Re-discover + re-query; any OPEN or unknown state → bail (next tick retries).
    parsed = issue_mod.parse_body(raw.get("body", "") or "")
    pr_refs = issue_mod.extract_pr_urls(parsed, comments=comments)
    for repo_short, pr_num in pr_refs:
        full_repo = f"{_RECOVER_OWNER}/{repo_short}"
        try:
            pr_state = gh.pr_view(pr_num, repo=full_repo, fields=("state",)).get("state")
        except Exception:
            return {"status": "skipped", "reason": "pr-state-unknown", "issue": num}
        if (pr_state or "").upper() == "OPEN":
            return {"status": "skipped", "reason": "open-pr", "issue": num}

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        add_labels=[state_label("backlog")],
        remove_labels=[state_label("in-progress")],
    )

    gh.issue_comment(
        num, repo=WORKSPACE_REPO,
        body=_render_recover_stale_in_progress_comment(action),
    )

    audit_log.append(
        cmd="daemon.recover-stale-in-progress",
        args={
            "issue": num,
            "issue_title": action.issue_title,
            "stale_seconds": action.stale_seconds,
            "dropped_pr_refs": list(action.dropped_pr_refs),
        },
        result="recovered",
        by_pane="daemon",
    )
    return {
        "status": "recovered",
        "issue": num,
        "dropped_pr_refs": list(action.dropped_pr_refs),
    }


def apply_orphan_to_triage(action: OrphanToTriageAction) -> dict:
    """Workspace#1152: attach ``wfm:state:needs-triage`` to an orphan issue.

    Pure GH state mutation — one ``gh issue edit`` + one audit-log
    entry. Mirrors ``apply_auto_ungate`` in shape but does NOT post an
    issue comment: the audit-log entry is the durable forensic
    record, and unlike auto-ungate (which strips body content) there's
    nothing the next reader of the issue needs to know that the labels
    alone don't convey.

    Note: the rule's predicate (no ``wfm:state:*`` label) was true at
    rule-evaluation time. By the time we apply, another actor may have
    raced us and added a state label. ``gh issue edit --add-label`` is
    additive; the issue ends up with both labels. The cosmetic
    fallout (e.g. an issue with both ``needs-triage`` and ``backlog``)
    is recoverable via ``gh issue edit --remove-label``; we don't
    pre-check because the race window is small and a CAS-style guard
    would double the gh-call rate.
    """
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        add_labels=[state_label("needs-triage")],
    )
    audit_log.append(
        cmd="daemon.orphan-to-triage",
        args={
            "issue": action.issue_num,
            "title": action.issue_title,
            "author": action.author_login,
            "created_at": action.created_at,
            "age_s": _age_seconds(action.created_at),
        },
        result="ok",
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "label_applied": state_label("needs-triage"),
    }


def _age_seconds(created_at: str) -> int | None:
    """Compute the age of an ISO-8601 ``createdAt`` value in whole seconds.

    Returns ``None`` for malformed / empty inputs so the audit-log
    entry degrades gracefully rather than raising — the timestamp is
    forensic context, not a correctness invariant.
    """
    if not created_at:
        return None
    try:
        created = datetime.datetime.fromisoformat(
            created_at.replace("Z", "+00:00"),
        )
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.timezone.utc)
    now = datetime.datetime.now(datetime.timezone.utc)
    return max(0, int((now - created).total_seconds()))


def apply_verify(action: VerifyAction) -> dict:
    """Issue #99: spawn a detached `otto verify-completion <slot>` subprocess.

    The subprocess applies the verdict on its own. We don't wait for it —
    blocking the daemon tick on an Anthropic call would lock up the entire
    backlog drain. Per-slot flock in the verify-completion CLI prevents
    races with the Stop-hook-spawned subprocess.
    """
    import subprocess
    from otto import config as cfg
    wfm_bin = cfg.OTTO_ROOT / "bin" / "otto"
    if not wfm_bin.exists():
        raise ApplyError(f"otto bin not found at {wfm_bin}")
    subprocess.Popen(
        [str(wfm_bin), "verify-completion", action.slot],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    return {"status": "ok", "spawned": True}


def apply_auto_resolve_content_block(action: AutoResolveContentBlockAction) -> dict:
    """Workspace#436: dispatch a safe keystroke or response into the worker pane.

    ``safe_response`` (text-with-Enter) is preferred when both fields are
    set — that path mirrors the Notification-hook auto-handle (workspace#82).
    Otherwise the ``safe_keystroke`` path uses the new
    ``backend.send_key`` raw named-key dispatch added for this rule.

    Logs to the audit log with the matched pattern id (or
    ``built-in`` when no catalog pattern matched) so operators can
    grep ``runtime/log.jsonl`` for forensic review of which overlays the
    daemon dismissed automatically.
    """
    s = state_mod.load()
    pane = s.get("panes", {}).get(action.slot, {})
    iterm_uuid = pane.get("iterm_session_uuid")
    if not iterm_uuid:
        raise ApplyError(
            f"slot {action.slot} has no iterm_session_uuid registered"
        )
    backend = detect_backend()
    if action.safe_response:
        backend.send_text(iterm_uuid, action.safe_response)
        backend.submit_return(iterm_uuid)
        method = "send_text+submit_return"
        sent = action.safe_response
    elif action.safe_keystroke:
        backend.send_key(iterm_uuid, action.safe_keystroke)
        method = "send_key"
        sent = action.safe_keystroke
    else:
        raise ApplyError(
            "AutoResolveContentBlockAction has neither safe_response nor "
            "safe_keystroke — daemon rule emitted an inconsistent action"
        )
    audit_log.append(
        cmd="daemon.auto-resolve-content-block",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "kind": action.kind,
            "pattern_id": action.pattern_id or "built-in",
            "method": method,
            "sent": sent,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok", "method": method, "sent": sent}


def _format_age_compact(age_s: int) -> str:
    """Compact age string for Pushbullet titles (workspace#553).

    30min/1h/2h/4h ladder values render as "30m+", "1h+", "2h+", "4h+".
    Falls back to "<N>m+" for unusual values; the "+" suffix signals
    that the age is bucketed (the ladder rung crossed) rather than a
    precise instantaneous reading.
    """
    if age_s >= 3600:
        return f"{age_s // 3600}h+"
    return f"{max(1, age_s // 60)}m+"


def apply_content_block_pushbullet(action: ContentBlockPushbulletAction) -> dict:
    """Workspace#436: escalate an unresolvable content-block to Alice.

    Distinct from ``apply_stuck_pushbullet``: that fires on transcript
    silence; this fires on visible-pane content the daemon won't
    auto-dismiss (permission classifier without a whitelisted command,
    unrecognised overlay). Body includes the BlockKind + a short tail
    of the pane so Alice sees the prompt without re-reading the pane.

    Workspace#553: when ``re_escalation_age_s`` is set this is a re-push
    fired by the daemon's ladder (30min/1h/2h/4h). Title and body call
    that out so Alice can tell at a glance whether the block is fresh
    or has rotted past a threshold.
    """
    if action.re_escalation_age_s is not None:
        age_str = _format_age_compact(action.re_escalation_age_s)
        title = (
            f"otto still blocked {age_str}: pane {action.slot} on "
            f"#{action.issue_num} ({action.kind})"
        )
        lead = (
            f"Pane {action.slot} on #{action.issue_num} is STILL "
            f"content-blocked ({action.kind}) after {age_str} — "
            f"first push may have been missed."
        )
    else:
        title = (
            f"otto content-block: pane {action.slot} on #{action.issue_num} "
            f"({action.kind})"
        )
        lead = (
            f"Pane {action.slot} on #{action.issue_num} is content-blocked "
            f"({action.kind})."
        )
    # Compress to last 600 chars — enough to read the prompt body, small
    # enough for a Pushbullet that renders cleanly on phones.
    summary = action.pane_tail.strip()[-600:]
    body = (
        f"{lead}\n--\n{summary}\n--\n"
        f"Reply via the worker pane or `otto send {action.slot} \"<response>\"`."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    return {"status": "ok"}


def apply_archive_and_clear(action: ArchiveAndClearAction) -> dict:
    """Issue #211 — backstop retry of a deferred archive upload.

    Reads the on-disk sidecar at ``action.metadata_path`` and replays the
    upload via ``archive_and_clear.retry_deferred_archive``. That helper owns
    all side effects (re-upload, sidecar rewrite, give-up Pushbullet) and
    never raises, so this apply handler is a thin shim.
    """
    return archive_cmd.retry_deferred_archive(Path(action.metadata_path))


# ---------------------------------------------------------------------------
# Workspace#1119 — auto-release slot whose tracking issue is already CLOSED
# ---------------------------------------------------------------------------

RELEASE_CLOSED_SLOT_RELEASE_PATH = "daemon-closed-slot-auto-release"


def apply_release_closed_slot(action: ReleaseClosedSlotAction) -> dict:
    """Workspace#1119: free a slot whose tracking issue is already CLOSED.

    Side effects:
      1. ``archive_and_clear`` (same path as ``otto release --force``) so
         the worker's transcript lands in GCS and the metadata sidecar
         records the auto-release reason. ``release_path`` is the
         distinct ``daemon-closed-slot-auto-release`` string so retro
         analysis can filter on it.
      2. Clear ``state.active_workers[slot]`` under flock with a
         re-check that the slot still points at ``closed_issue_num``
         (concurrency-safe: a fresh dispatch landing in the window
         between archive_and_clear and locked_update would have claimed
         a *different* issue, and we must not clobber that).
      3. Append a ``daemon.release-closed-slot`` entry to
         ``runtime/log.jsonl`` carrying the structured fields the AC
         requires.
    """
    backend = None
    try:
        backend = detect_backend()
    except Exception:
        backend = None

    archive_result = archive_cmd.archive_and_clear(
        slot=action.slot,
        backend=backend,
        release_path=RELEASE_CLOSED_SLOT_RELEASE_PATH,
        by_pane="daemon",
        skip_clear=backend is None,
    )

    def _clear_mutator(s_inner: dict) -> None:
        cur = (s_inner.get("active_workers") or {}).get(action.slot)
        if cur is None:
            return
        try:
            cur_issue = int(cur.get("issue_num", -1))
        except (TypeError, ValueError):
            return
        if cur_issue != action.closed_issue_num:
            # Race: the slot now holds a different issue — leave it alone.
            return
        state_mod.clear_active_worker(s_inner, action.slot)

    state_mod.locked_update(_clear_mutator)

    audit_log.append(
        cmd="daemon.release-closed-slot",
        args={
            "slot": action.slot,
            "closed_issue_num": action.closed_issue_num,
            "closed_at": action.closed_at,
            "elapsed_since_close_s": action.elapsed_since_close_s,
        },
        result={
            "status": "ok",
            "archive_status": archive_result.get("archive_status"),
            "clear_status": archive_result.get("clear_status"),
            "gcs_jsonl_uri": archive_result.get("gcs_jsonl_uri"),
        },
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "archive_status": archive_result.get("archive_status"),
        "clear_status": archive_result.get("clear_status"),
    }


# ---------------------------------------------------------------------------
# Workspace#1222 — auto-release slot whose tracking issue is OPEN but in a
# terminal worker state (awaiting-input / triage-blocked / done) and idle
# ---------------------------------------------------------------------------

RELEASE_IDLE_IN_TERMINAL_STATE_RELEASE_PATH = "daemon-terminal-state-auto-release"


def apply_release_idle_in_terminal_state(
    action: ReleaseIdleInTerminalStateAction,
) -> dict:
    """Workspace#1222: free a slot whose issue is OPEN but in a terminal
    worker state and whose JSONL has been idle past the threshold.

    Sibling to ``apply_release_closed_slot``; same shape, distinct
    ``release_path`` discriminator and distinct audit-log ``cmd`` so
    forensics can filter the two paths independently.

    Side effects:
      1. ``archive_and_clear`` with release_path
         ``daemon-terminal-state-auto-release``.
      2. Clear ``state.active_workers[slot]`` under flock with a
         re-check that the slot still points at ``action.issue_num``
         (concurrency-safe).
      3. Append ``daemon.release-idle-in-terminal-state`` to
         ``runtime/log.jsonl`` carrying slot/issue/label/idle_seconds.
    """
    backend = None
    try:
        backend = detect_backend()
    except Exception:
        backend = None

    archive_result = archive_cmd.archive_and_clear(
        slot=action.slot,
        backend=backend,
        release_path=RELEASE_IDLE_IN_TERMINAL_STATE_RELEASE_PATH,
        by_pane="daemon",
        skip_clear=backend is None,
    )

    def _clear_mutator(s_inner: dict) -> None:
        cur = (s_inner.get("active_workers") or {}).get(action.slot)
        if cur is None:
            return
        try:
            cur_issue = int(cur.get("issue_num", -1))
        except (TypeError, ValueError):
            return
        if cur_issue != action.issue_num:
            # Race: slot now holds a different issue — leave it alone.
            return
        state_mod.clear_active_worker(s_inner, action.slot)

    state_mod.locked_update(_clear_mutator)

    audit_log.append(
        cmd="daemon.release-idle-in-terminal-state",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "terminal_label": action.terminal_label,
            "idle_seconds": action.idle_seconds,
        },
        result={
            "status": "ok",
            "archive_status": archive_result.get("archive_status"),
            "clear_status": archive_result.get("clear_status"),
            "gcs_jsonl_uri": archive_result.get("gcs_jsonl_uri"),
        },
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "archive_status": archive_result.get("archive_status"),
        "clear_status": archive_result.get("clear_status"),
    }


PR_REVIEW_AUTO_RELEASE_RELEASE_PATH = "daemon-pr-review-auto-release"


def _format_minutes(seconds: int) -> int:
    return max(1, seconds // 60)


def apply_pr_review_auto_release(action: PrReviewAutoReleaseAction) -> dict:
    """Workspace#1381: daemon-enforced 1h auto-release of a paused
    review-required worker slot.

    Reproduces the workspace#1120 worker self-release recipe, but driven by
    the always-on daemon so it survives a wedged/exited worker. Order matters
    — comment + label flip BEFORE the release/archive, so a same-tick
    ``detect_stale_in_progress`` pass sees ``awaiting-input`` (not
    ``in-progress`` with no live slot) and doesn't fire a spurious
    HUMAN_INPUT_REQUIRED push.

    Side effects:
      1. ``gh.issue_comment`` — auto-release note. The ``/approve`` token is
         backtick-quoted so ``redispatch_on_approve._strip_quoted_markdown``
         ignores it (no self-trigger loop, per workspace#1251).
      2. ``gh.issue_edit`` — remove ``wfm:state:in-progress``, add
         ``wfm:state:awaiting-input``.
      3. ``archive_and_clear`` (release_path ``daemon-pr-review-auto-release``)
         + clear ``active_workers[slot]`` under flock with an issue_num
         re-check (concurrency-safe; copied from
         ``apply_release_idle_in_terminal_state``).
      4. ``daemon.pr-review-auto-release`` audit log entry.
    """
    minutes = _format_minutes(action.timeout_seconds)
    # `/approve` deliberately backtick-quoted (see docstring).
    body = (
        f"Auto-released after {minutes}min waiting on `/approve` "
        f"(workspace#1120, daemon-enforced per workspace#1381). "
        f"PR {action.pr_ref}. Slot returned to pool. Comment `/approve` on "
        f"this issue (or on the PR) to re-dispatch a fresh worker."
    )
    gh.issue_comment(action.issue_num, repo=WORKSPACE_REPO, body=body)

    # Flip label BEFORE release so detect_stale_in_progress stays quiet.
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        add_labels=[state_label("awaiting-input")],
        remove_labels=[state_label("in-progress")],
    )

    backend = None
    try:
        backend = detect_backend()
    except Exception:
        backend = None

    archive_result = archive_cmd.archive_and_clear(
        slot=action.slot,
        backend=backend,
        release_path=PR_REVIEW_AUTO_RELEASE_RELEASE_PATH,
        by_pane="daemon",
        skip_clear=backend is None,
    )

    def _clear_mutator(s_inner: dict) -> None:
        cur = (s_inner.get("active_workers") or {}).get(action.slot)
        if cur is None:
            return
        try:
            cur_issue = int(cur.get("issue_num", -1))
        except (TypeError, ValueError):
            return
        if cur_issue != action.issue_num:
            # Race: slot now holds a different issue — leave it alone.
            return
        state_mod.clear_active_worker(s_inner, action.slot)

    state_mod.locked_update(_clear_mutator)

    audit_log.append(
        cmd="daemon.pr-review-auto-release",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "autonomy": action.autonomy,
            "pr_ref": action.pr_ref,
            "timeout_seconds": action.timeout_seconds,
            "elapsed_seconds": action.elapsed_seconds,
        },
        result={
            "status": "ok",
            "archive_status": archive_result.get("archive_status"),
            "clear_status": archive_result.get("clear_status"),
            "gcs_jsonl_uri": archive_result.get("gcs_jsonl_uri"),
        },
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "archive_status": archive_result.get("archive_status"),
        "clear_status": archive_result.get("clear_status"),
    }


def apply_disable_premature_plan_automerge(
    action: DisablePlanAutoMergeAction,
) -> dict:
    """Workspace#1494: strip a pending auto-merge from a plan-review worker's
    plan PR so green CI can't land it ahead of plan review.

    Single side effect: ``gh pr merge --disable-auto`` (authed as the otto bot).
    Tolerant of an already-merged/closed PR or one whose auto-merge was already
    off — both make ``--disable-auto`` exit non-zero, which we record as
    ``skipped`` rather than letting it crash the tick. Audit-logs either way.

    No push: turning off a premature auto-merge requires zero human action, so
    under the workspace#166 human-input-only principle the rule stays quiet
    (mirrors ``apply_recover_stale_in_progress``).
    """
    status = "ok"
    detail: str | None = None
    try:
        gh.pr_disable_auto_merge(action.pr_num, repo=action.repo)
    except Exception as exc:  # noqa: BLE001 — benign already-merged/off case
        status = "skipped"
        detail = str(exc)

    audit_log.append(
        cmd="daemon.disable-premature-plan-automerge",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "repo": action.repo,
            "pr_num": action.pr_num,
        },
        result={"status": status, "detail": detail},
        by_pane="daemon",
    )
    return {"status": status, "detail": detail}


# ---------------------------------------------------------------------------
# Workspace#518 — recycle idle worker claude processes
# ---------------------------------------------------------------------------

# Tunable per-step grace windows for the kill+respawn cycle. Module-level
# so tests can monkeypatch tighter values; production defaults are
# generous enough to cover slow MCP shutdowns without holding the daemon
# tick for an unreasonable time. Total worst-case: 6s.
_SIGTERM_GRACE_S = 5.0
_SIGKILL_GRACE_S = 1.0
_POLL_INTERVAL_S = 0.2


def _resolve_pane_pid(pane_id: str) -> int:
    """Look up the bash shell PID for a given tmux pane id.

    Wraps ``tmux display -t <pane> -p '#{pane_pid}'``. Indirected here so
    tests can monkeypatch without exercising real tmux.
    """
    proc = subprocess.run(
        ["tmux", "display", "-t", pane_id, "-p", "#{pane_pid}"],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise ApplyError(
            f"tmux display failed for pane {pane_id!r}: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    out = proc.stdout.strip()
    try:
        return int(out)
    except ValueError as e:
        raise ApplyError(
            f"tmux display returned non-integer pane_pid {out!r} for {pane_id!r}"
        ) from e


def _walk_descendants(pane_pid: int) -> list[int]:
    """Return all PIDs that descend from ``pane_pid`` via /proc walk.

    Builds a parent → children map by reading every running PID's PPid
    line, then traverses transitively. Captured atomically (single
    walk) so the descendant set is consistent — by the time we're
    sending signals, children may have been reparented to PID 1, and
    that link is lost.

    Excludes ``pane_pid`` itself (it's the bash shell — we never want
    to kill that). Returns descendants in BFS order, but the recycle
    flow doesn't depend on ordering — we'll signal claude first by
    name and sweep stragglers regardless of order.
    """
    parent_to_children: dict[int, list[int]] = {}
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        status_path = entry / "status"
        try:
            text = status_path.read_text()
        except (OSError, PermissionError):
            continue
        ppid = None
        for line in text.splitlines():
            if line.startswith("PPid:"):
                try:
                    ppid = int(line.split()[1])
                except (IndexError, ValueError):
                    pass
                break
        if ppid is None:
            continue
        parent_to_children.setdefault(ppid, []).append(int(entry.name))

    descendants: list[int] = []
    queue: list[int] = list(parent_to_children.get(pane_pid, []))
    seen: set[int] = set(queue)
    while queue:
        pid = queue.pop(0)
        descendants.append(pid)
        for child in parent_to_children.get(pid, []):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return descendants


def _comm_for_pid(pid: int) -> str:
    """Return ``/proc/<pid>/comm`` (process name), or empty string on error.

    ``comm`` is truncated to TASK_COMM_LEN-1 (15) chars by the kernel —
    matches our use case ("claude" is well within the limit). Indirected
    for testability.
    """
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except (OSError, PermissionError):
        return ""


def _alive(pid: int) -> bool:
    """True iff ``/proc/<pid>`` still exists. Indirected for testability."""
    return Path(f"/proc/{pid}").exists()


def _send_signal(pid: int, sig: int) -> None:
    """``os.kill(pid, sig)`` with ProcessLookupError swallowed.

    Indirected so tests can capture signal calls without actually killing
    anything. ESRCH (process already gone) is fine — that's the goal.
    """
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _wait_for_exit(pid: int, deadline_s: float) -> bool:
    """Poll ``_alive(pid)`` until it returns False or the deadline elapses.

    Returns True if the process exited within the deadline, False if it
    survived. Sleeps in ``_POLL_INTERVAL_S`` slices to keep tick latency
    bounded.
    """
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(_POLL_INTERVAL_S)
    return not _alive(pid)


def kill_claude_in_pane(pane_id: str) -> dict:
    """Kill the claude process and its descendants inside a tmux pane.

    Workspace#559 — extracted from ``apply_recycle_idle_worker`` so the
    same SIGTERM-then-SIGKILL flow is reused by the emergency
    "stop all workers" admin action. The original recycle action
    delegates here for the kill phase, then respawns; the new admin
    action calls this and stops there (no respawn — operator may have
    flipped ``dispatch_paused`` first to lock the slot idle).

    Returns ``{claude_pid, exit_method, descendants_total,
    stragglers_killed}`` for audit-logging.

    Raises ``ApplyError`` only if the pane PID can't be resolved
    (caller should propagate as the executor's error). All signal calls
    swallow ProcessLookupError — a process that exits between the proc-
    walk and the kill is fine; that's the goal.
    """
    pane_pid = _resolve_pane_pid(pane_id)
    descendants = _walk_descendants(pane_pid)
    claude_pid: int | None = None
    for pid in descendants:
        if _comm_for_pid(pid) == "claude":
            claude_pid = pid
            break

    exit_method = "no-claude-found"
    if claude_pid is not None:
        # SIGTERM claude. Well-behaved MCP children should exit when
        # claude's stdio pipes close.
        _send_signal(claude_pid, signal.SIGTERM)
        if _wait_for_exit(claude_pid, _SIGTERM_GRACE_S):
            exit_method = "sigterm"
        else:
            # SIGTERM didn't take — claude may be stuck in a syscall or
            # ignoring the signal. Escalate to SIGKILL.
            _send_signal(claude_pid, signal.SIGKILL)
            _wait_for_exit(claude_pid, _SIGKILL_GRACE_S)
            exit_method = "sigkill"

    # Sweep stragglers — MCP children that survived their parent's death
    # (didn't notice their stdio closing, or a wrapper shell that's
    # still parked). SIGKILL each one individually; we don't need them
    # to clean up gracefully at this point.
    stragglers_killed = 0
    for pid in descendants:
        if pid == claude_pid:
            continue
        if _alive(pid):
            _send_signal(pid, signal.SIGKILL)
            stragglers_killed += 1

    return {
        "claude_pid": claude_pid,
        "exit_method": exit_method,
        "descendants_total": len(descendants),
        "stragglers_killed": stragglers_killed,
    }


# ---------------------------------------------------------------------------
# Workspace#908 — consent-dialog dismiss helpers shared with hygiene path
# ---------------------------------------------------------------------------

# How long to poll the pane post-respawn for the auto-mode consent dialog
# before giving up. The dialog fires within a few seconds of claude
# startup if it fires at all; 12s leaves headroom for a slow VM. Module-
# level so tests can monkeypatch a tighter value.
_CONSENT_POLL_SECONDS: float = 12.0

# Auto-mode consent prompt signature (workspace#797 / workspace#908). The
# prompt looks like:
#   ❯ 1. Yes, and make it my default mode
#     2. Yes, enable auto mode
#     3. No, exit
# Mirrors `otto.commands.hygiene._CONSENT_PROMPT_SIGNATURE` — kept in
# both places intentionally so the hygiene timer (manual ops surface)
# and the daemon recycle (auto-tick surface) don't share a code-load
# dependency. If the prompt text changes, update both.
_CONSENT_PROMPT_SIGNATURE = re.compile(
    r"make it my default mode|Yes, enable auto mode",
    re.IGNORECASE,
)


def _pane_capture(pane_id: str) -> str:
    """Capture the visible pane contents via tmux. Empty string on error.

    Indirected for testability — tests monkeypatch this to feed synthetic
    pane content into the consent-dialog detector without spawning tmux.
    """
    try:
        proc = subprocess.run(
            ["tmux", "capture-pane", "-t", pane_id, "-p"],
            capture_output=True, text=True, check=False,
        )
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _pane_press(pane_id: str, key: str) -> None:
    """Press a single named key (e.g. ``"1"``, ``"Escape"``) in the pane."""
    subprocess.run(
        ["tmux", "send-keys", "-t", pane_id, key],
        check=True,
    )


def _pane_submit_return(pane_id: str) -> None:
    """Press Enter in the pane."""
    subprocess.run(
        ["tmux", "send-keys", "-t", pane_id, "Enter"],
        check=True,
    )


def _maybe_dismiss_consent_prompt_after_respawn(pane_id: str) -> bool:
    """Poll the pane for the auto-mode consent dialog; dismiss with '1' if seen.

    Workspace#908 defense: ``apply_recycle_idle_worker`` calls
    ``claude_consent.ensure_skip_auto_permission_prompt()`` before
    respawning, which in steady state means the dialog should never fire.
    But the file at ``~/.claude/settings.json`` has been observed
    drifting (claude binary rewriting it without preserving the flag),
    and the consent gate also consults a separate ``localSettings`` /
    ``flagSettings`` / ``policySettings`` chain that we don't write to.
    So the dialog can still appear in edge cases. This helper is the
    backstop — same dismissal Alice has historically chosen, mirroring
    `otto.commands.hygiene._maybe_dismiss_consent_prompt`.

    Returns True iff the dialog was seen and dismissed within the poll
    window; False on timeout (also a normal/expected outcome).
    """
    deadline = time.time() + _CONSENT_POLL_SECONDS
    while time.time() < deadline:
        content = _pane_capture(pane_id)
        if _CONSENT_PROMPT_SIGNATURE.search(content):
            # "1" selects "Yes, and make it my default mode" — sets
            # skipAutoPermissionPrompt for future launches.
            _pane_press(pane_id, "1")
            time.sleep(0.3)
            _pane_submit_return(pane_id)
            return True
        time.sleep(1.0)
    return False


def apply_recycle_idle_worker(action: RecycleIdleWorkerAction) -> dict:
    """Workspace#518: kill the slot's claude process tree, then respawn.

    Steps:

    1. Resolve the pane's bash PID via tmux.
    2. Walk /proc descendants of that PID atomically.
    3. Identify the claude child by ``comm == "claude"``.
    4. SIGTERM claude. Wait up to ``_SIGTERM_GRACE_S`` for exit.
    5. If still alive, SIGKILL and wait briefly.
    6. SIGKILL any remaining descendants (orphaned MCP servers).
    7. Send the canonical ``cd ... && claude --permission-mode auto``
       respawn command via the backend (mirrors ``setup.py``).
    8. Update ``panes[slot].last_recycled_at`` and audit-log the event.

    Steps 1-6 live in ``kill_claude_in_pane`` (workspace#559) so the
    emergency-stop admin action can share the kill flow without the
    respawn.

    The pane id in state.json is unchanged — only the foreground
    process recycles. ``detect_ghost``, ``detect_stuck``, and the rest
    of the daemon continue to see the slot as registered.
    """
    backend = detect_backend()
    if backend.kind != "tmux":
        raise ApplyError(
            f"apply_recycle_idle_worker only supports tmux backend "
            f"(got {backend.kind!r}); recycle is VM-only for v1"
        )

    s = state_mod.load()

    # Workspace#908 — race-with-dispatch gate. ``recycle_idle.decide()`` and
    # ``dispatch_to_idle.decide()`` both run on the same per-tick state
    # snapshot in tick.py; both can target the same idle slot. Apply runs
    # dispatch first (claims slot via state mutation, sends /clear +
    # kickoff) and then this handler. Pre-fix we'd blindly proceed to
    # SIGTERM the just-dispatched claude — kickoff lost, slot wedges
    # post-respawn on the auto-mode dialog. Reproduced 2026-05-06 (see
    # issue #908). Fresh state load + active_workers check closes the
    # window.
    active = (s.get("active_workers") or {}).get(action.slot)
    if active is not None:
        abort_result = {
            "status": "aborted-slot-claimed",
            "issue_num": active.get("issue_num"),
            "reason": (
                "active_workers populated since decide() ran "
                "(another action this tick — typically dispatch — claimed it)"
            ),
        }
        audit_log.append(
            cmd="daemon.recycle-idle-worker",
            args={
                "slot": action.slot,
                "idle_seconds": action.idle_seconds,
            },
            result=abort_result,
            by_pane="daemon",
        )
        return abort_result

    pane = s.get("panes", {}).get(action.slot, {})
    pane_id = pane.get("iterm_session_uuid")
    if not pane_id:
        raise ApplyError(
            f"slot {action.slot} has no iterm_session_uuid registered"
        )

    kill_result = kill_claude_in_pane(pane_id)
    claude_pid = kill_result["claude_pid"]
    exit_method = kill_result["exit_method"]
    descendants_total = kill_result["descendants_total"]
    stragglers_killed = kill_result["stragglers_killed"]

    # Workspace#908 defense 1 — re-ensure the auto-mode consent flag in
    # ``~/.claude/settings.json`` BEFORE respawning claude. workspace#797
    # set the flag on ``otto setup``, but the file has been observed
    # drifting (the claude binary itself rewrites settings.json when
    # mutating ``enabledPlugins``, and a naive write that doesn't preserve
    # unknown keys would silently strip ``skipAutoPermissionPrompt``).
    # ``ensure_skip_auto_permission_prompt`` is idempotent — no-op when
    # the flag is already set.
    #
    # Catch BROADLY (Exception, not just ClaudeConsentError): the daemon
    # systemd unit's ``ProtectHome=read-only`` + ``ReadWritePaths`` may
    # not include ``~/.claude``, in which case the atomic write raises
    # ``OSError: [Errno 30] Read-only file system``. Pre-fix this OSError
    # propagated up through apply_recycle_idle_worker and the daemon
    # logged ``daemon.apply`` error every tick — last_recycled_at never
    # advanced and recycle wedged. Defense 2 (post-respawn dismiss poll)
    # is the runtime backstop and defense 3 (catalog) is the further
    # backstop for active workers.
    consent_write_status: str
    try:
        wrote = claude_consent.ensure_skip_auto_permission_prompt()
        consent_write_status = "wrote" if wrote else "already-set"
    except Exception as exc:  # noqa: BLE001 — best-effort, must not block recycle
        consent_write_status = f"error: {type(exc).__name__}: {exc}"

    # Respawn via the existing setup pathway. The bash shell prompt is
    # back now that claude exited; send the same command setup.py uses.
    workspace_root = os.environ.get("OTTO_WORKSPACE_ROOT", os.getcwd())
    cmd = f'cd "{workspace_root}" && claude --permission-mode auto'
    backend.send_text(pane_id, cmd)
    backend.submit_return(pane_id)

    # Workspace#908 defense 2 — poll the pane briefly for the auto-mode
    # consent dialog and dismiss with "1" if seen. In steady state this
    # is a no-op (defense 1 prevented the dialog from firing). Backstop
    # for the cases where defense 1's flag write doesn't reach the file
    # claude actually consults (claude reads userSettings + localSettings
    # + flagSettings + policySettings; we only write userSettings).
    consent_prompt_dismissed = _maybe_dismiss_consent_prompt_after_respawn(pane_id)

    # Persist last_recycled_at under flock. The rule reads this on the
    # next tick to skip slots within the cooldown window.
    def mutator(s_inner):
        pane_inner = s_inner.get("panes", {}).get(action.slot)
        if pane_inner is not None:
            pane_inner["last_recycled_at"] = _now_iso()
    state_mod.locked_update(mutator)

    audit_log.append(
        cmd="daemon.recycle-idle-worker",
        args={
            "slot": action.slot,
            "idle_seconds": action.idle_seconds,
            "claude_pid": claude_pid,
            "descendants_total": descendants_total,
            "stragglers_killed": stragglers_killed,
            "exit_method": exit_method,
            "consent_write_status": consent_write_status,
            "consent_prompt_dismissed": consent_prompt_dismissed,
        },
        result="ok",
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "exit_method": exit_method,
        "claude_pid": claude_pid,
        "descendants_total": descendants_total,
        "stragglers_killed": stragglers_killed,
        "consent_write_status": consent_write_status,
        "consent_prompt_dismissed": consent_prompt_dismissed,
    }


# ---------------------------------------------------------------------------
# Workspace#615 — rate-limit pause / resume handlers
# ---------------------------------------------------------------------------


_RATE_LIMIT_PAUSE_LABEL = f"{LABEL_PREFIX}rate-limit-pause"


def _format_rate_limit_pause_comment(action: RateLimitPauseAction) -> str:
    """Render the in-flight summary into the GH issue comment body.

    Schema is documented in the issue itself; the apply layer never reads
    these comments back so the format is purely human-facing.
    """
    detected_iso = datetime.datetime.fromtimestamp(
        action.detected_at_ts, datetime.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    reset_iso = datetime.datetime.fromtimestamp(
        action.reset_at_ts, datetime.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    return (
        f"## ⏸️ Rate-limit pause (workspace#615)\n\n"
        f"Slot **{action.slot}** hit a Claude rate-limit signal at "
        f"**{detected_iso}** while working on this issue. The daemon "
        f"paused dispatch for this slot until **{reset_iso}** "
        f"(reset window: {action.reset_minutes} min, configurable via "
        f"`OTTO_RATE_LIMIT_RESET_MINUTES`).\n\n"
        f"**Last meaningful action:** {action.summary}\n\n"
        f"**Detection signal source:** `{action.signal_source}`\n\n"
        f"The daemon will re-check this pane after the reset window "
        f"elapses. If the rate-limit signal is gone the "
        f"`{_RATE_LIMIT_PAUSE_LABEL}` label is removed and the worker "
        f"resumes naturally on the next tick.\n\n"
        f"_This comment was written by the otto daemon — do not delete; "
        f"it documents the in-flight state for the resume path._"
    )


def apply_rate_limit_pause(action: RateLimitPauseAction) -> dict:
    """Workspace#615: pause a worker slot at a Claude rate-limit boundary.

    Side effects (in order, all best-effort with audit-log on failure):
      1. Add ``wfm:rate-limit-pause`` label to the tracking issue (idempotent gh).
      2. Write a structured summary comment.
      3. Persist ``state.panes[slot].rate_limit_paused_at`` (ISO timestamp)
         and ``rate_limit_paused_issue`` (int).
      4. Record an audit-log entry with the journal schema.
    """
    label_err: str | None = None
    comment_err: str | None = None
    paused_at_iso = datetime.datetime.fromtimestamp(
        action.detected_at_ts, datetime.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")

    try:
        gh.issue_edit(
            action.issue_num,
            repo=WORKSPACE_REPO,
            add_labels=[_RATE_LIMIT_PAUSE_LABEL],
        )
    except Exception as e:
        label_err = str(e)

    try:
        gh.issue_comment(
            action.issue_num,
            repo=WORKSPACE_REPO,
            body=_format_rate_limit_pause_comment(action),
        )
    except Exception as e:
        comment_err = str(e)

    def _mutator(s_inner: dict) -> None:
        pane_inner = s_inner.setdefault("panes", {}).setdefault(action.slot, {})
        pane_inner["rate_limit_paused_at"] = paused_at_iso
        pane_inner["rate_limit_paused_issue"] = action.issue_num

    state_mod.locked_update(_mutator)

    audit_log.append(
        cmd="daemon.rate-limit-pause",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "detected_at_ts": action.detected_at_ts,
            "reset_at_ts": action.reset_at_ts,
            "reset_minutes": action.reset_minutes,
            "signal_source": action.signal_source,
            "summary": action.summary,
        },
        result={
            "status": "ok",
            "label_err": label_err,
            "comment_err": comment_err,
        },
        by_pane="daemon",
    )
    return {
        "status": "ok",
        "label_err": label_err,
        "comment_err": comment_err,
    }


def apply_rate_limit_resume(action: RateLimitResumeAction) -> dict:
    """Workspace#615: clear the rate-limit pause once the cooldown elapsed.

    Side effects:
      1. Remove ``wfm:rate-limit-pause`` label (idempotent — gh tolerates
         removing a label that isn't applied).
      2. Clear ``state.panes[slot].rate_limit_paused_at`` and
         ``rate_limit_paused_issue``.
      3. Record an audit-log entry.
    """
    label_err: str | None = None
    if action.issue_num:
        try:
            gh.issue_edit(
                action.issue_num,
                repo=WORKSPACE_REPO,
                remove_labels=[_RATE_LIMIT_PAUSE_LABEL],
            )
        except Exception as e:
            label_err = str(e)

    def _mutator(s_inner: dict) -> None:
        pane_inner = s_inner.get("panes", {}).get(action.slot)
        if pane_inner is None:
            return
        pane_inner.pop("rate_limit_paused_at", None)
        pane_inner.pop("rate_limit_paused_issue", None)

    state_mod.locked_update(_mutator)

    audit_log.append(
        cmd="daemon.rate-limit-resume",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "paused_for_s": action.paused_for_s,
            "signal_clear_method": action.signal_clear_method,
        },
        result={"status": "ok", "label_err": label_err},
        by_pane="daemon",
    )
    return {"status": "ok", "label_err": label_err}


# ---------------------------------------------------------------------------
# Workspace#751 — PR-conflict-block nudge / push handlers
# ---------------------------------------------------------------------------


def _format_age_minutes(age_s: int) -> str:
    """Compact "Nm" / "Nh" rendering for nudge + push bodies."""
    if age_s >= 3600:
        return f"{age_s // 3600}h"
    return f"{max(1, age_s // 60)}m"


def _pr_url(repo: str, pr_num: int) -> str:
    return f"https://github.com/{repo}/pull/{pr_num}"


def _format_pr_conflict_nudge_body(action: PrConflictNudgeAction) -> str:
    """The structured nudge body sent into the worker pane.

    Names the PR URL, the conflict status, and the suggested action
    (rebase + resolve, or escalate via otto push). The text is intended
    to be self-contained — the worker reads it as a fresh user-style
    instruction inside its conversation.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    return (
        f"[wfm-daemon] PR {pr_url} is {action.merge_state_status} — auto-merge "
        f"will never fire while this is the case. Suggested next step: in your "
        f"worktree, `git fetch origin main && git rebase origin/main`, resolve "
        f"any conflicts, then `git push --force-with-lease`. If you cannot "
        f"resolve cleanly, escalate via `otto push \"<one-line digest>\"` so I "
        f"can step in. Suppress further nudges by responding here with `OK` "
        f"once the rebase has landed."
    )


def apply_pr_conflict_nudge(action: PrConflictNudgeAction) -> dict:
    """Workspace#751: type the structured nudge into the worker pane.

    Side effects:

    1. ``backend.send_text(uuid, body)`` — writes the nudge into the
       pane's prompt buffer.
    2. ``backend.submit_return(uuid)`` — submits the prompt.
    3. ``audit_log.append(cmd="daemon.pr_conflict_block.nudge_sent",
       ...)`` — forensic record per the workspace#751 AC.

    Same path as the safe-prompts auto-resolve (workspace#436); the
    difference is purely the body text — we're not dismissing an overlay,
    we're inserting a user-style instruction so the worker reads it on
    its next assistant turn.
    """
    s = state_mod.load()
    pane = s.get("panes", {}).get(action.slot, {})
    iterm_uuid = pane.get("iterm_session_uuid")
    if not iterm_uuid:
        raise ApplyError(
            f"slot {action.slot} has no iterm_session_uuid registered"
        )
    backend = detect_backend()
    body = _format_pr_conflict_nudge_body(action)
    backend.send_text(iterm_uuid, body)
    backend.submit_return(iterm_uuid)

    audit_log.append(
        cmd="daemon.pr_conflict_block.nudge_sent",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "repo": action.repo,
            "pr_num": action.pr_num,
            "merge_state_status": action.merge_state_status,
            "fingerprint": action.fingerprint,
            # Workspace#944 AC#3 — every emitted action carries the
            # canonical activity-feed fields so the otto web UI renders
            # them uniformly across rules.
            "pr_url": _pr_url(action.repo, action.pr_num),
            "conflict_state": action.merge_state_status,
            "conflicting_files": [],  # transcript-axis rule has no file list
            "action_taken": "nudge",
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok", "method": "send_text+submit_return"}


def apply_pr_conflict_push(action: PrConflictPushAction) -> dict:
    """Workspace#751: re-escalate an unresolved PR-conflict to Alice.

    Routes through ``push_cmd.push`` with ``HUMAN_INPUT_REQUIRED`` —
    same channel as ``apply_stuck_pushbullet`` so workspace#166's audit
    trail covers it. Body includes PR URL, mergeStateStatus, age, and
    the suggested next step.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    age_str = _format_age_minutes(action.age_s)
    title = (
        f"otto PR conflict {age_str}+: pane {action.slot} on "
        f"#{action.issue_num} ({action.repo}#{action.pr_num})"
    )
    body = (
        f"Pane {action.slot} on #{action.issue_num} is STILL polling "
        f"auto-merge on {pr_url} (status: {action.merge_state_status}, "
        f"~{age_str}) — the PR needs a manual rebase before auto-merge "
        f"can fire.\n--\n"
        f"Investigate via `otto tail {action.slot}`. If the worker has "
        f"genuinely abandoned the polling loop the rule will stop "
        f"firing on the next tick; otherwise nudge them to "
        f"`git fetch origin main && git rebase origin/main`."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    audit_log.append(
        cmd="daemon.pr_conflict_block.push_sent",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "repo": action.repo,
            "pr_num": action.pr_num,
            "merge_state_status": action.merge_state_status,
            "fingerprint": action.fingerprint,
            "age_s": action.age_s,
            # Workspace#944 AC#3 — canonical activity-feed fields.
            "pr_url": _pr_url(action.repo, action.pr_num),
            "conflict_state": action.merge_state_status,
            "conflicting_files": [],
            "action_taken": "push",
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#944 — open-PR conflict detection (orthogonal axis to #751)
# ---------------------------------------------------------------------------

# HTML-comment marker embedded in every PR-conflict comment body. The rule
# reads back PR comments via ``gh.pr_comments_list`` and refuses to post
# a duplicate marker — durable cross-tick / cross-restart / multi-VM dedup
# without needing extra daemon state.
PR_CONFLICT_MARKER_PREFIX = "<!-- wfm-pr-conflict-fingerprint:"
PR_CONFLICT_MARKER_SUFFIX = " -->"


def _pr_conflict_marker(fingerprint: str) -> str:
    return f"{PR_CONFLICT_MARKER_PREFIX}{fingerprint}{PR_CONFLICT_MARKER_SUFFIX}"


def _format_pr_conflict_comment_body(
    action: PrConflictCommentAction,
) -> str:
    """Render the PR-comment body for ``PrConflictCommentAction``.

    The body opens with a short banner, lists conflicting files (truncated
    at 20 with a ``+N more`` line so a PR touching hundreds of files doesn't
    drown the comment), then provides the rebase recipe. The fingerprint
    marker (HTML comment) at the end is the cross-restart / multi-VM
    dedup beacon.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    files = list(action.conflicting_files)
    visible = files[:20]
    remainder = len(files) - len(visible)
    file_lines = "\n".join(f"- `{f}`" for f in visible) or "- _(no files reported by GH)_"
    if remainder > 0:
        file_lines += f"\n- … +{remainder} more"
    correlated_line = ""
    if action.correlated_with_pr:
        correlated_line = (
            f"\n\n_Cascade-guard note: first DIRTY observation correlated "
            f"with the recent merge of {action.correlated_with_pr} — "
            f"nudge was deferred one tick to let that worker's bundle "
            f"settle._"
        )
    return (
        f"⚠️ **wfm-daemon: this PR's `mergeStateStatus` is "
        f"`{action.conflict_state}`.**\n"
        f"Auto-merge will never fire while this holds.\n\n"
        f"Conflicting files (the PR touches these — at least one is "
        f"the merge-conflict source):\n{file_lines}\n\n"
        f"To unblock:\n"
        f"```bash\n"
        f"git fetch origin main\n"
        f"git rebase origin/main\n"
        f"# resolve conflicts in the files listed above\n"
        f"git push --force-with-lease\n"
        f"```\n"
        f"PR: {pr_url}{correlated_line}\n\n"
        f"{_pr_conflict_marker(action.fingerprint)}"
    )


def _has_pr_conflict_marker(
    *,
    repo: str,
    pr_num: int,
    fingerprint: str,
    comments_fn: Any = None,
) -> bool:
    """True iff a prior PR comment already carries this fingerprint marker.

    Looks for ``<!-- wfm-pr-conflict-fingerprint:<fp> -->`` in any prior
    comment body. ``comments_fn`` defaults to ``gh.pr_comments_list``;
    tests inject a stub. Failures (network, 404) bubble up as no-op —
    the rule treats them as "marker not present" and proceeds, accepting
    the small risk of a duplicate comment over the larger risk of
    silently dropping a real alert.
    """
    comments_fn = comments_fn or gh.pr_comments_list
    try:
        comments = comments_fn(pr_num, repo=repo)
    except Exception:
        return False
    marker = _pr_conflict_marker(fingerprint)
    for c in comments:
        body = c.get("body") or ""
        if marker in body:
            return True
    return False


def apply_pr_conflict_comment(action: PrConflictCommentAction) -> dict:
    """Workspace#944: post a one-time PR comment with conflict context.

    Two-stage dedup:

    1. Cross-tick / cross-restart / multi-VM (durable, GH-side):
       ``_has_pr_conflict_marker`` searches existing PR comments for the
       fingerprint marker. If found → write the audit-log entry with
       ``result="skipped-dedup"`` and return without posting.
    2. In-tick (in-memory, per-VM): the rule itself deduplicates by
       fingerprint before emitting this action.

    The audit-log entry carries the AC#3 fields verbatim so the WFM
    web UI's activity feed renders the comment-posted event without
    needing a separate parser.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    args = {
        "repo": action.repo,
        "pr_num": action.pr_num,
        "pr_url": pr_url,
        "conflict_state": action.conflict_state,
        "conflicting_files": list(action.conflicting_files),
        "fingerprint": action.fingerprint,
        "action_taken": "comment",
        "correlated_with_pr": action.correlated_with_pr,
    }
    if _has_pr_conflict_marker(
        repo=action.repo,
        pr_num=action.pr_num,
        fingerprint=action.fingerprint,
    ):
        audit_log.append(
            cmd="daemon.pr_conflict.comment_posted",
            args=args,
            result="skipped-dedup",
            by_pane="daemon",
        )
        return {"status": "skipped", "reason": "marker-already-present"}

    body = _format_pr_conflict_comment_body(action)
    response = gh.pr_comment(action.pr_num, repo=action.repo, body=body)
    args["comment_url"] = response.get("html_url")
    audit_log.append(
        cmd="daemon.pr_conflict.comment_posted",
        args=args,
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok", "html_url": response.get("html_url")}


def _format_pr_conflict_redispatch_body(
    action: PrConflictRedispatchAction,
) -> str:
    """Render the parent-issue comment body for the redispatch path.

    Kickoff prefix (``## wfm-daemon: PR conflict — please rebase``) is
    the load-bearing element: the next dispatching session reads the
    issue body / comments and treats this as a directive on what the
    re-dispatched worker should do FIRST.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    files = list(action.conflicting_files)
    visible = files[:20]
    remainder = len(files) - len(visible)
    file_lines = "\n".join(f"- `{f}`" for f in visible) or "- _(no files reported by GH)_"
    if remainder > 0:
        file_lines += f"\n- … +{remainder} more"
    correlated_line = ""
    if action.correlated_with_pr:
        correlated_line = (
            f"\n_Correlated with: {action.correlated_with_pr} (recently merged)._"
        )
    return (
        f"## wfm-daemon: PR conflict — please rebase\n\n"
        f"PR {pr_url} is `{action.conflict_state}` — auto-merge will "
        f"not fire without a rebase against `origin/main`. The original "
        f"worker has exited the slot, so this comment carries the "
        f"rebase task forward for the next dispatched worker.\n\n"
        f"Conflicting files:\n{file_lines}\n\n"
        f"Suggested first action:\n"
        f"```bash\n"
        f"cd <repo-worktree>\n"
        f"git fetch origin main\n"
        f"git rebase origin/main\n"
        f"# resolve conflicts in the files listed above\n"
        f"git push --force-with-lease\n"
        f"```\n"
        f"PR fingerprint: `{action.fingerprint}`{correlated_line}"
    )


def apply_pr_conflict_redispatch(action: PrConflictRedispatchAction) -> dict:
    """Workspace#944: file a kickoff-prefixed comment on the parent issue.

    Emitted when the original worker has already exited the slot. The
    apply layer posts on ``acme/workspace#<parent>`` —
    that's the canonical tracking issue regardless of which repo the
    DIRTY PR lives in. The next ``dispatch_to_idle.decide()`` tick
    sees the issue (still labeled ``wfm:state:in-progress``) and the
    new worker's kickoff prompt embeds the comment.

    Like ``apply_pr_conflict_comment``, the audit-log args carry the
    AC#3 field set.
    """
    pr_url = _pr_url(action.repo, action.pr_num)
    body = _format_pr_conflict_redispatch_body(action)
    response = gh.issue_comment(
        action.parent_issue_num, repo=WORKSPACE_REPO, body=body,
    )
    audit_log.append(
        cmd="daemon.pr_conflict.redispatch_filed",
        args={
            "parent_issue_num": action.parent_issue_num,
            "repo": action.repo,
            "pr_num": action.pr_num,
            "pr_url": pr_url,
            "conflict_state": action.conflict_state,
            "conflicting_files": list(action.conflicting_files),
            "fingerprint": action.fingerprint,
            "action_taken": "redispatch",
            "correlated_with_pr": action.correlated_with_pr,
            "comment_url": response.get("html_url"),
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok", "html_url": response.get("html_url")}


def apply_pr_conflict_log(action: PrConflictLogAction) -> dict:
    """Workspace#944: forensic-only entry for ``runtime/log.jsonl``.

    Emitted on warm-up ticks and cascade-guard delays — situations
    where the rule observed a DIRTY PR but is intentionally not taking
    a surface action this tick. The otto web UI's activity feed surfaces
    the entry so operators can see WHY a tick did nothing for a known-
    DIRTY PR.
    """
    audit_log.append(
        cmd="daemon.pr_conflict.observed",
        args={
            "repo": action.repo,
            "pr_num": action.pr_num,
            "pr_url": _pr_url(action.repo, action.pr_num),
            "conflict_state": action.conflict_state,
            "conflicting_files": [],
            "fingerprint": action.fingerprint,
            "action_taken": "observed",
            "reason": action.reason,
            "correlated_with_pr": action.correlated_with_pr,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#704 — silent-starvation alert
# ---------------------------------------------------------------------------


def apply_silent_starvation_push(action: SilentStarvationPushAction) -> dict:
    """Workspace#704: alert Alice that the daemon's in-scope view of the
    queue is empty AND idle slots exist BUT open backlog issues are
    sitting un-dispatched (filter mismatch).

    HUMAN_INPUT_REQUIRED is the right ``PushReason`` here per
    workspace#166: no automated retry will move it forward — only
    Alice investigating which label is wrong (or which scope filter
    needs widening) can. Mirrors the shape of ``apply_ghost_pushbullet``
    and ``apply_stuck_pushbullet`` — short title, structured body, one
    audit-log entry.
    """
    title = "otto silent starvation: backlog visible to GH but not the daemon"
    body = (
        f"The daemon's in-scope view of the queue is empty "
        f"({action.in_scope_count}) but {action.total_open_backlog_count} "
        f"open backlog issue(s) exist on GitHub AND idle worker slots are "
        f"available. The two views have diverged for "
        f"{action.consecutive_ticks} consecutive ticks — typically this "
        f"means a label-migration miss (workspace#703) or a scope-filter "
        f"mismatch is hiding issues from the dispatch rule.\n--\n"
        f"Diagnose via `otto queue` (full backlog) vs the daemon's recent "
        f"`seen_queue` in `runtime/log.jsonl`. Re-fire dedup is by "
        f"(in_scope, total) numbers — this push will not repeat until "
        f"those change."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    audit_log.append(
        cmd="daemon.silent_starvation_detected",
        args={
            "in_scope_count": action.in_scope_count,
            "total_open_backlog_count": action.total_open_backlog_count,
            "consecutive_ticks": action.consecutive_ticks,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#860 — stale in-progress label alert
# ---------------------------------------------------------------------------


def apply_stale_in_progress_push(action: StaleInProgressPushAction) -> dict:
    """Workspace#860: alert Alice that an issue carries
    ``wfm:state:in-progress`` but no live slot is holding it (typically
    after ``otto release --force`` or a worker process death).

    HUMAN_INPUT_REQUIRED is the right ``PushReason`` per workspace#166:
    no automated remediation is safe — the daemon can't tell whether the
    work was actually completed (label removal needed), should be
    re-dispatched (flip back to ``backlog``), or whether a still-running
    worker briefly looked stale (don't touch it). Only Alice has the
    context to decide.

    Body includes the exact ``gh issue edit`` invocation so recovery is
    one copy-paste away. Dedup is per issue number — see
    ``detect_stale_in_progress.decide`` for the persistence model.
    """
    title = f"otto stale in-progress: #{action.issue_num}"
    body = (
        f"#{action.issue_num} ({action.issue_title!r}) carries "
        f"`{LABEL_PREFIX}state:in-progress` but no live slot in `state.json` is "
        f"holding it. Typically caused by `otto release --force` (which "
        f"clears `active_workers` but not the GH label) or a worker "
        f"process dying without `otto complete`.\n--\n"
        f"To re-dispatch: `gh issue edit {action.issue_num} --repo "
        f"{WORKSPACE_REPO} --remove-label {LABEL_PREFIX}state:in-progress "
        f"--add-label {LABEL_PREFIX}state:backlog` — daemon picks it up next tick. "
        f"To finish manually: `gh issue close {action.issue_num} --repo "
        f"{WORKSPACE_REPO}`. Push dedups by issue number — "
        f"won't repeat until the label transitions away or a slot picks "
        f"up the issue."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    audit_log.append(
        cmd="daemon.stale_in_progress_detected",
        args={
            "issue_num": action.issue_num,
            "issue_title": action.issue_title,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#863 — heartbeat probe push
# ---------------------------------------------------------------------------


def apply_wfm_heartbeat_probe(action: WfmHeartbeatProbeAction) -> dict:
    """Workspace#863. Periodic Web Push probe so Alice can confirm his
    subscription is alive end-to-end. Routed through
    ``PushReason.HEARTBEAT_PROBE`` (fans out same as
    HUMAN_INPUT_REQUIRED but is a distinct enum value so receiving UI
    can render it differently if it cares to).

    Body is intentionally low-signal — the existence of the message is
    the signal. If 9+ hours pass with no heartbeat, Alice knows the
    subscription is dead even though the daemon's silence on real
    alerts looks identical to "system healthy."
    """
    title = f"otto heartbeat — {action.panes_summary}"
    body = (
        f"Daemon healthy. Panes: {action.panes_summary}. "
        f"Queue depth: {action.queue_depth}. Uptime: {action.uptime_label}.\n--\n"
        "Sent every 8h (configurable via OTTO_HEARTBEAT_INTERVAL_HOURS) so "
        "you know your Web Push subscription is alive. No action needed."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HEARTBEAT_PROBE,
    )
    audit_log.append(
        cmd="daemon.heartbeat_probe_emitted",
        args={
            "panes_summary": action.panes_summary,
            "queue_depth": action.queue_depth,
            "uptime_label": action.uptime_label,
            "fingerprint": action.fingerprint,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#797 — pane-content wedge alert
# ---------------------------------------------------------------------------


def apply_pane_content_wedge_push(action: PaneContentWedgePushAction) -> dict:
    """Workspace#797: alert Alice that a worker slot's pane content has been
    byte-identical past threshold (default 60min).

    Backstop for ``apply_content_block_pushbullet`` — that one fires when
    classification recognises the overlay; this one fires on pure stagnation
    regardless of overlay kind. The reference incident is the Claude Code
    "Enable auto mode?" opt-in dialog which the classifier didn't catch.

    HUMAN_INPUT_REQUIRED is the right ``PushReason`` per workspace#166: by
    definition the worker is not making progress and no automated retry
    will move it forward — only an operator can decide whether to
    ``otto pane recover <slot>`` or kill+redispatch.
    """
    age_str = _format_age_compact(action.age_s)
    if action.re_escalation_age_s > 0:
        title = (
            f"otto still wedged {age_str}: pane {action.slot} on "
            f"#{action.issue_num} (no pane-content change)"
        )
        lead = (
            f"Pane {action.slot} on #{action.issue_num} is STILL wedged "
            f"after {age_str} — pane-content fingerprint has not "
            f"changed since first detection."
        )
    else:
        title = (
            f"otto pane wedge: pane {action.slot} on #{action.issue_num} "
            f"({age_str} unchanged)"
        )
        lead = (
            f"Pane {action.slot} on #{action.issue_num} has been "
            f"byte-identical for {age_str}. No overlay classification "
            f"matched — likely a new TUI prompt or unknown wedge."
        )
    summary = action.pane_tail.strip()[-600:]
    body = (
        f"{lead}\n--\n{summary}\n--\n"
        f"Recovery: `otto pane recover {action.slot}` (re-applies the "
        f"kickoff for issue #{action.issue_num} without releasing the "
        f"slot), or `otto release {action.slot} --force` to free + "
        f"re-dispatch."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    audit_log.append(
        cmd="daemon.pane_content_wedge_detected",
        args={
            "slot": action.slot,
            "issue_num": action.issue_num,
            "pane_fingerprint": action.pane_fingerprint,
            "age_s": action.age_s,
            "re_escalation_age_s": action.re_escalation_age_s,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Workspace#766 — auto-update wedge alert
# ---------------------------------------------------------------------------


def apply_auto_update_wedge_push(action: AutoUpdateWedgePushAction) -> dict:
    """Workspace#766: alert Alice that wfm-auto-update.service has bailed
    on multiple consecutive firings without a successful deploy. Origin/main
    can advance arbitrarily and the VM stays on stale code.

    HUMAN_INPUT_REQUIRED is the right ``PushReason`` per workspace#166: the
    daemon can't safely auto-recover (something is dirty in the main clone,
    possibly intentionally — e.g. an engineer mid-investigation). Only
    Alice's eyeball on the working tree can decide between "clean it up"
    and "leave it, this is on purpose."

    Mirrors the shape of ``apply_silent_starvation_push`` — short title,
    structured body with the actionable next step, one audit-log entry.
    """
    title = f"otto auto-update wedge: {action.consecutive_bails} consecutive bails"
    body = (
        f"wfm-auto-update.service has bailed on {action.consecutive_bails} "
        f"consecutive firings (latest {action.last_bail_ts}, reason: "
        f"{action.reason}). Origin/main may have advanced; the VM is "
        f"holding stale code.\n--\n"
        f"Diagnose: `journalctl -u wfm-auto-update.service -n 20` on the "
        f"VM, or check the activity feed for `vm.auto_update` events. "
        f"Manual recovery: SSH to the VM, resolve the dirty tracked file "
        f"in the workspace clone, then `sudo systemctl start "
        f"wfm-auto-update.service`. Re-fire dedup is by `reason` — this "
        f"push will not repeat for the same reason."
    )
    push_cmd.push(
        message=body, title=title, by_pane="daemon",
        reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
    )
    audit_log.append(
        cmd="daemon.auto_update_wedge_detected",
        args={
            "consecutive_bails": action.consecutive_bails,
            "reason": action.reason,
            "last_bail_ts": action.last_bail_ts,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# Plan D PR-7 (workspace#722) — any-resolution saturation handoff
# ---------------------------------------------------------------------------


_STUCK_ON_SATURATION_LABEL = f"{LABEL_PREFIX}state:stuck-on-saturation"
_DISPATCH_STATE_LABELS = (state_label("backlog"), state_label("needs-triage"))


def _format_park_saturation_comment(action: ParkSaturationAction) -> str:
    if action.peers_tried:
        peers_tried_str = ", ".join(f"`{p}`" for p in action.peers_tried)
    else:
        peers_tried_str = "_(none — see daemon log for context)_"
    return (
        f"## ⏸️ Saturation: all peers tried\n\n"
        f"This `{LABEL_PREFIX}assignee:any` issue could not be handed off to a peer "
        f"VM because every registered peer has already been tried "
        f"(stamped via `{LABEL_PREFIX}any-rebalance:tried-*` labels): "
        f"**{peers_tried_str}**.\n\n"
        f"The default VM has no idle worker slots either — so the issue is "
        f"parked with `{LABEL_PREFIX}state:stuck-on-saturation` and removed from the "
        f"normal dispatch queue. Recovery options:\n\n"
        f"- **Free a worker slot on any VM** (e.g. `otto release <slot> "
        f"--force`) — the issue must be re-stated to "
        f"`{LABEL_PREFIX}state:backlog` afterwards because state was changed.\n"
        f"- **Manually reassign** via the team dashboard "
        f"(`https://wfm.example.com`) to a specific engineer.\n"
        f"- **Clear `{LABEL_PREFIX}any-rebalance:tried-*` labels** + restore "
        f"`{LABEL_PREFIX}state:backlog` to retry the round-robin.\n\n"
        f"_This comment was written by the otto daemon — do not delete; it "
        f"documents that all peers were tried at park time._"
    )


def apply_relabel_any_to_peer(action: RelabelAnyToPeerAction) -> dict:
    """Plan D PR-7: hand off a saturated any-issue to a peer's queue.

    Atomic ``gh issue edit``: removes ``wfm:assignee:any``, adds
    ``wfm:assignee:<peer>`` AND ``wfm:any-rebalance:tried-<peer>``.
    The peer's daemon scopes their own ``wfm:assignee:<self>`` queue
    (Plan A `_engineer.assignee_scope()`) so they pick the issue up on
    the next tick. The tried-* stamp guarantees we don't loop.

    Idempotency comes from gh: re-adding an existing label or removing
    an absent one is a no-op (verified empirically — `gh issue edit
    --add-label X` returns 0 when X is already on the issue).
    """
    add_labels = [
        f"{LABEL_PREFIX}assignee:{action.next_peer}",
        f"{LABEL_PREFIX}any-rebalance:tried-{action.next_peer}",
    ]
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        add_labels=add_labels,
        remove_labels=[f"{LABEL_PREFIX}assignee:any"],
    )
    audit_log.append(
        cmd="daemon.relabel-any-to-peer",
        args={"issue": action.issue_num, "next_peer": action.next_peer},
        result={"status": "ok"},
        by_pane="daemon",
    )
    return {"status": "ok", "next_peer": action.next_peer}


def apply_park_saturation(action: ParkSaturationAction) -> dict:
    """Plan D PR-7: park an any-issue when every peer has been tried.

    Two-step (label edit + comment) so each operation is independently
    observable in audit logs. The label edit is atomic at the GH API
    level. If the comment fails after the label edit succeeds, the
    daemon won't retry on the next tick (the rule's idempotency check
    is on ``wfm:state:stuck-on-saturation``, which is now present);
    the missing comment is captured in the audit log so an operator
    can rerun manually.

    State transition: removes both potential dispatch states
    (``wfm:state:backlog`` and ``wfm:state:needs-triage``) — only one
    will be present in practice but a defensive double-remove costs
    nothing and prevents a stuck issue from showing up in either query.
    Adds ``wfm:state:stuck-on-saturation``.
    """
    comment_err: str | None = None
    gh.issue_edit(
        action.issue_num,
        repo=WORKSPACE_REPO,
        add_labels=[_STUCK_ON_SATURATION_LABEL],
        remove_labels=list(_DISPATCH_STATE_LABELS),
    )
    try:
        gh.issue_comment(
            action.issue_num,
            repo=WORKSPACE_REPO,
            body=_format_park_saturation_comment(action),
        )
    except Exception as e:
        comment_err = str(e)
    audit_log.append(
        cmd="daemon.park-saturation",
        args={
            "issue": action.issue_num,
            "peers_tried": list(action.peers_tried),
        },
        result={"status": "ok", "comment_err": comment_err},
        by_pane="daemon",
    )
    return {"status": "ok", "comment_err": comment_err}


# ---------------------------------------------------------------------------
# Workspace#849 — pre-dispatch rate-limit suppression (audit-log-only)
# ---------------------------------------------------------------------------


def apply_suppressed_rate_limit_dispatch(
    action: SuppressedRateLimitDispatchAction,
) -> dict:
    """Workspace#849: write a forensic entry naming the dispatch we declined.

    Pure audit log — no GH labels, no state mutation, no push fan-out. The
    daemon's UsageFetcher TTL re-fetches every 5 min, so the next tick after
    the weekly window resets and ``utilization`` drops below ``threshold``
    runs normal dispatch with no further action needed here.
    """
    audit_log.append(
        cmd="daemon.dispatch.suppressed-rate-limit",
        args={
            "all_models_pct": action.all_models_pct,
            "threshold_pct": action.threshold_pct,
            "reset_at": (
                action.reset_at.isoformat() if action.reset_at else None
            ),
            "would_have_dispatched_issue_num": action.would_have_dispatched_issue_num,
            "would_have_used_slot": action.would_have_used_slot,
        },
        result="ok",
        by_pane="daemon",
    )
    return {"status": "ok"}


_DISPATCH_TABLE = {
    DispatchAction: apply_dispatch,
    CheckpointAction: apply_checkpoint,
    StuckPushbulletAction: apply_stuck_pushbullet,
    GhostPushbulletAction: apply_ghost_pushbullet,
    StalePromptPushbulletAction: apply_stale_prompt_pushbullet,
    TriageAction: apply_triage,
    ReTriageAction: apply_re_triage,
    RedispatchOnApproveAction: apply_redispatch_on_approve,
    AutoUngateAction: apply_auto_ungate,
    CloseOnDevMergeAction: apply_close_on_dev_merge,
    RecoverStaleInProgressAction: apply_recover_stale_in_progress,
    OrphanToTriageAction: apply_orphan_to_triage,
    VerifyAction: apply_verify,
    AutoResolveContentBlockAction: apply_auto_resolve_content_block,
    ContentBlockPushbulletAction: apply_content_block_pushbullet,
    ArchiveAndClearAction: apply_archive_and_clear,
    RecycleIdleWorkerAction: apply_recycle_idle_worker,
    ReleaseClosedSlotAction: apply_release_closed_slot,
    ReleaseIdleInTerminalStateAction: apply_release_idle_in_terminal_state,
    PrReviewAutoReleaseAction: apply_pr_review_auto_release,
    DisablePlanAutoMergeAction: apply_disable_premature_plan_automerge,
    RateLimitPauseAction: apply_rate_limit_pause,
    RateLimitResumeAction: apply_rate_limit_resume,
    PrConflictNudgeAction: apply_pr_conflict_nudge,
    PrConflictPushAction: apply_pr_conflict_push,
    PrConflictCommentAction: apply_pr_conflict_comment,
    PrConflictRedispatchAction: apply_pr_conflict_redispatch,
    PrConflictLogAction: apply_pr_conflict_log,
    SilentStarvationPushAction: apply_silent_starvation_push,
    StaleInProgressPushAction: apply_stale_in_progress_push,
    WfmHeartbeatProbeAction: apply_wfm_heartbeat_probe,
    AutoUpdateWedgePushAction: apply_auto_update_wedge_push,
    PaneContentWedgePushAction: apply_pane_content_wedge_push,
    RelabelAnyToPeerAction: apply_relabel_any_to_peer,
    ParkSaturationAction: apply_park_saturation,
    SuppressedRateLimitDispatchAction: apply_suppressed_rate_limit_dispatch,
}


def apply(action: Action) -> dict:
    fn = _DISPATCH_TABLE.get(type(action))
    if fn is None:
        raise ApplyError(f"no apply handler for {type(action).__name__}")
    return fn(action)
