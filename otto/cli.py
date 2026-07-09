"""Top-level argparse dispatch for wfm."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from otto.config import ASSIGNEES, CLAIMERS, LABEL_PREFIX, REPOS

VERSION = "0.1.0"


def _add_send_subcommands(sub):
    p = sub.add_parser("send", help="Send text + Enter to a pane")
    p.add_argument("slot", help="Slot label (A, B, C, or manager)")
    p.add_argument("text", nargs="?", help="Text to send (or use --file)")
    p.add_argument("--file", type=Path, help="Read text from file")
    p.set_defaults(func=_cmd_send)

    p = sub.add_parser("clear", help="Send /clear to a pane")
    p.add_argument("slot")
    p.set_defaults(func=_cmd_clear)

    p = sub.add_parser("cleanup", help="Send /cleanup to a pane")
    p.add_argument("slot")
    p.set_defaults(func=_cmd_cleanup)


def _cmd_send(args):
    from otto.commands import send
    from otto.backends.base import detect_backend
    backend = detect_backend()
    send.send(slot=args.slot, text=args.text, file=args.file, backend=backend)
    return 0


def _cmd_clear(args):
    from otto.commands import send
    from otto.backends.base import detect_backend
    backend = detect_backend()
    send.clear(slot=args.slot, backend=backend)
    return 0


def _cmd_cleanup(args):
    from otto.commands import send
    from otto.backends.base import detect_backend
    backend = detect_backend()
    send.cleanup(slot=args.slot, backend=backend)
    return 0


def _add_pane_subcommands(sub):
    p = sub.add_parser("pane", help="Pane registry operations")
    p_sub = p.add_subparsers(dest="pane_cmd")
    p_list = p_sub.add_parser("list", help="List registered panes")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=_cmd_pane_list)

    p_reg = p_sub.add_parser("register", help="Register the current pane to a slot")
    p_reg.add_argument("slot", help="manager, A, B, or C")
    p_reg.add_argument("--interactive", action="store_true")
    p_reg.set_defaults(func=_cmd_pane_register)

    p_forget = p_sub.add_parser(
        "forget",
        help="Remove a slot from the registry + clear its active worker",
    )
    p_forget.add_argument("slot", help="A, B, or C")
    p_forget.set_defaults(func=_cmd_pane_forget)

    # workspace#797 — recover a wedged worker pane without releasing the
    # slot's claim on its current issue. Re-applies the existing kickoff
    # to the slot's currently-claimed issue.
    p_recover = p_sub.add_parser(
        "recover",
        help="Re-apply kickoff to a wedged worker pane (workspace#797)",
    )
    p_recover.add_argument("slot", help="A, B, or C")
    p_recover.set_defaults(func=_cmd_pane_recover)

    # workspace#977 — live pane capture + classification. Distinct from
    # `otto tail` (which reads the Claude session JSONL transcript): this
    # reads what's actually on the multiplexer pane right now, so TUI
    # overlays (permission classifier, survey, auto-update modal) that
    # never appear in the JSONL are visible.
    p_capture = p_sub.add_parser(
        "capture",
        help="Capture live multiplexer pane content + classify it (workspace#977)",
    )
    p_capture.add_argument("slot", help="A, B, or C")
    p_capture.add_argument(
        "--lines",
        type=int,
        default=None,
        help="Trailing lines of the captured pane to print (default 80).",
    )
    p_capture.add_argument("--json", action="store_true")
    p_capture.set_defaults(func=_cmd_pane_capture)


def _cmd_pane_list(args):
    from otto.commands import pane
    pane.list_panes(json_output=args.json)
    return 0


def _cmd_pane_register(args):
    from otto.commands import pane
    from otto.backends.base import detect_backend
    backend = detect_backend()
    pane.register(slot=args.slot, backend=backend, interactive=args.interactive)
    return 0


def _cmd_pane_forget(args):
    from otto.commands import pane
    pane.forget(slot=args.slot)
    return 0


def _cmd_pane_recover(args):
    from otto.commands import pane
    from otto.backends.base import detect_backend
    backend = detect_backend()
    pane.recover(slot=args.slot, backend=backend)
    return 0


def _cmd_pane_capture(args):
    from otto.commands import pane
    from otto.backends.base import detect_backend
    backend = detect_backend()
    lines = args.lines if args.lines is not None else pane.DEFAULT_CAPTURE_LINES
    pane.capture(
        slot=args.slot,
        backend=backend,
        lines=lines,
        json_output=args.json,
    )
    return 0


def _add_tail_subcommand(sub):
    p = sub.add_parser("tail", help="Read a worker's Claude transcript")
    p.add_argument("slot")
    p.add_argument("--lines", type=int, default=None)
    p.add_argument("--follow", "-f", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_tail)


def _cmd_tail(args):
    from otto.commands import tail
    tail.tail(slot=args.slot, lines=args.lines, follow=args.follow, json_output=args.json)
    return 0


def _add_status_subcommand(sub):
    p = sub.add_parser("status", help="Show worker status")
    p.add_argument("slot", nargs="?", default="all")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_status)


def _cmd_status(args):
    from otto.commands import status
    status.status(slot=args.slot, json_output=args.json)
    return 0


def _add_queue_subcommand(sub):
    p = sub.add_parser("queue", help="List wfm:* issues")
    p.add_argument(
        "--state",
        default="backlog",
        help="State filter (default: backlog; use 'all' for any)",
    )
    p.add_argument(
        "--assignee",
        default=None,
        help=(
            "Assignee filter. Default = mine + unassigned (covers worker "
            "escalations, #72). Accepts a single value (alice/unassigned/"
            "bob), a comma-separated list (alice,bob), or 'all' for "
            "every assignee."
        ),
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_queue)


def _cmd_queue(args):
    from otto.commands import queue
    state_filter = None if args.state == "all" else args.state
    queue.queue(state_filter=state_filter, assignee=args.assignee, json_output=args.json)
    return 0


def _add_summary_subcommand(sub):
    p = sub.add_parser(
        "summary",
        help="One-line digest for routine manager checks (issue #71)",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_summary)


def _cmd_summary(args):
    from otto.commands import summary
    summary.summary(json_output=args.json)
    return 0


def _add_task_subcommands(sub):
    p = sub.add_parser("task", help="Backlog task lifecycle (add/triage/commit/...)")
    t_sub = p.add_subparsers(dest="task_cmd")

    a = t_sub.add_parser("add", help="Create a needs-triage placeholder issue")
    a.add_argument("text", help="Raw task text")
    a.add_argument("--source", default="user", choices=["user", "meeting", "auditor", "worker-escalation"])
    a.add_argument(
        "--assignee",
        default=None,
        choices=list(ASSIGNEES),
        help=(
            "Engineer assignee (default: this VM's engineer; 'any' = team "
            "queue resolved by the default VM). Plan A multi-VM."
        ),
    )
    a.add_argument(
        "--claimed-by",
        default=None,
        dest="claimed_by",
        choices=list(CLAIMERS),
        help=(
            "Stamp a wfm:claimed-by:<value> label at create time so the "
            "VM daemon never auto-dispatches this issue (workspace#370). "
            "Use when the caller intends to ship the work itself — gives "
            "the eventual PR a stable Closes #N reference without racing "
            "the manager. Remove the label later (gh issue edit N "
            "--remove-label wfm:claimed-by:<value>) to re-eligibilise."
        ),
    )
    a.set_defaults(func=_cmd_task_add)

    sh = t_sub.add_parser("show", help="Show an otto issue in structured form")
    sh.add_argument("num", type=int)
    sh.set_defaults(func=_cmd_task_show)

    tr = t_sub.add_parser("triage", help="Get triage payload for an issue")
    tr.add_argument("--issue", type=int, default=None)
    tr.add_argument("--next", action="store_true", dest="next_one")
    tr.add_argument("--json", action="store_true")
    tr.set_defaults(func=_cmd_task_triage)

    cm = t_sub.add_parser("commit", help="Commit triaged structured fields")
    cm.add_argument("num", type=int)
    cm.add_argument("--title", required=True)
    cm.add_argument("--brief", required=True)
    cm.add_argument("--ac", action="append", required=True, help="Acceptance criterion (repeatable)")
    cm.add_argument("--repos", required=True, help="Comma-separated repo list")
    cm.add_argument("--priority", required=True, choices=["p0", "p1", "p2", "p3"])
    cm.add_argument("--notes", default="")
    cm.add_argument(
        "--autonomy",
        default=None,
        choices=["full", "pr-review-required", "plan-review-required"],
        help=(
            "Per-task autonomy level (workspace#207). If omitted: preserve "
            "the issue's existing wfm:autonomy:* label, otherwise default "
            "to 'full' (the re-triage-safe behaviour landed in "
            "workspace#1044). Explicit values: 'full' = worker runs "
            "end-to-end without pause; 'pr-review-required' pauses after "
            "PR open until a human reviewer approves; 'plan-review-required' pauses "
            "after plan PR until a human reviewer approves."
        ),
    )
    cm.add_argument(
        "--wfm-self",
        action="store_true",
        help=(
            "Apply wfm:scope:wfm-self label (workspace#331). Use when the "
            "issue modifies the otto runtime itself (daemon code, otto-vm "
            "Pulumi, /etc/wfm/, wfm-* secrets, etc.). The label is "
            "informational metadata — workspace#359 removed the daemon's "
            "host-class dispatch gate, so VM and laptop workers both "
            "pick up these issues normally. Workers should still avoid "
            "running `pulumi up` against the otto-vm stack from inside "
            "the VM (would destroy/recreate the worker's own runtime)."
        ),
    )
    cm.set_defaults(func=_cmd_task_commit)

    ar = t_sub.add_parser(
        "add-repo",
        help=(
            "Append a repo to an issue's `## Repos affected` checklist + apply "
            "the wfm:repo:<repo> label (workspace#447). Use mid-flight when you "
            "discover the work spans a repo that wasn't anticipated at triage."
        ),
    )
    ar.add_argument("num", type=int)
    ar.add_argument(
        "repo",
        choices=list(REPOS),
    )
    ar.set_defaults(func=_cmd_task_add_repo)

    sa = t_sub.add_parser(
        "set-autonomy",
        help="Apply or change the per-task autonomy level (workspace#207)",
    )
    sa.add_argument("num", type=int)
    sa.add_argument(
        "level",
        choices=["full", "pr-review-required", "plan-review-required"],
    )
    sa.set_defaults(func=_cmd_task_set_autonomy)

    ni = t_sub.add_parser("needs-input", help="Defer triage to a human operator")
    ni.add_argument("num", type=int)
    ni.add_argument("--questions", required=True)
    ni.set_defaults(func=_cmd_task_needs_input)

    dd = t_sub.add_parser("dedup-of", help="Close an issue as duplicate of another")
    dd.add_argument("num", type=int)
    dd.add_argument("--of", type=int, required=True, dest="dup_of")
    dd.add_argument("--note", default="")
    dd.set_defaults(func=_cmd_task_dedup)

    # Issue #149 — triage-as-worker outcomes.
    tb = t_sub.add_parser(
        "triage-blocked",
        help="Park an issue in triage-blocked waiting on a human operator's answer (no Pushbullet)",
    )
    tb.add_argument("num", type=int)
    tb.add_argument("--questions", required=True,
                    help="Questions for a human operator, posted as a GitHub comment")
    tb.set_defaults(func=_cmd_task_triage_blocked)

    oos = t_sub.add_parser(
        "close-out-of-scope",
        help="Close an issue as not-a-real-task (triage decision)",
    )
    oos.add_argument("num", type=int)
    oos.add_argument("--reason", required=True,
                     help="Why this isn't a real task, posted as a GitHub comment")
    oos.set_defaults(func=_cmd_task_close_oos)

    # Workspace#290 — gating namespace. Manager runs these to defer/release
    # awaiting-input issues whose work depends on another issue closing.
    g = t_sub.add_parser(
        "gate",
        help=(
            "Gate an issue on a dependency (workspace#290). Stamps "
            "`gating: #N` in the body so the daemon's re_triage rule "
            "defers as long as #N is open."
        ),
    )
    g.add_argument("num", type=int)
    g.add_argument(
        "--on", type=int, required=True, dest="on",
        help="Issue number this task is gated on. Must be open.",
    )
    g.set_defaults(func=_cmd_task_gate)

    ug = t_sub.add_parser(
        "ungate",
        help=(
            "Clear the gating marker (workspace#290). Body-only — does "
            "not change the state label."
        ),
    )
    ug.add_argument("num", type=int)
    ug.set_defaults(func=_cmd_task_ungate)

    ib = t_sub.add_parser(
        "icebox",
        help=(
            "Move an issue to wfm:state:icebox — filed for tracking but "
            "not dispatched until a fuzzy human-judgment thaw condition "
            "is met. Distinct from `gate` (concrete blocking issue) and "
            "`awaiting-input` (short-loop human answer)."
        ),
    )
    ib.add_argument("num", type=int)
    ib.add_argument(
        "--thaw-condition", required=True, dest="thaw_condition",
        help=(
            "Human-readable note describing what should trigger thaw "
            "(e.g. 'paid-abuse signal materializes after Phase 1.5 has "
            "been live for several weeks'). Posted as a structured "
            "comment on the issue for future reviewers."
        ),
    )
    ib.set_defaults(func=_cmd_task_icebox)


def _cmd_task_add(args):
    from otto.commands import task
    task.add(
        raw_text=args.text,
        source=args.source,
        assignee=args.assignee,
        claimed_by=args.claimed_by,
    )
    return 0


def _cmd_task_show(args):
    from otto.commands import task
    task.show(num=args.num)
    return 0


def _cmd_task_triage(args):
    from otto.commands import task
    task.triage(num=args.issue, next_one=args.next_one, json_output=args.json)
    return 0


def _cmd_task_commit(args):
    from otto.commands import task
    task.commit(
        num=args.num,
        title=args.title,
        brief=args.brief,
        acceptance_criteria=args.ac,
        repos=[r.strip() for r in args.repos.split(",")],
        priority=args.priority,
        notes=args.notes,
        autonomy=args.autonomy,
        wfm_self=args.wfm_self,
    )
    return 0


def _cmd_task_set_autonomy(args):
    from otto.commands import task
    task.set_autonomy(num=args.num, level=args.level)
    return 0


def _cmd_task_add_repo(args):
    from otto.commands import task
    task.add_repo(num=args.num, repo=args.repo)
    return 0


def _cmd_task_needs_input(args):
    from otto.commands import task
    task.needs_input(num=args.num, questions=args.questions)
    return 0


def _cmd_task_dedup(args):
    from otto.commands import task
    task.dedup_of(num=args.num, of=args.dup_of, note=args.note)
    return 0


def _cmd_task_triage_blocked(args):
    from otto.commands import task
    task.triage_blocked(num=args.num, questions=args.questions)
    return 0


def _cmd_task_close_oos(args):
    from otto.commands import task
    task.close_out_of_scope(num=args.num, reason=args.reason)
    return 0


def _cmd_task_gate(args):
    from otto.commands import task
    task.gate(num=args.num, on=args.on)
    return 0


def _cmd_task_ungate(args):
    from otto.commands import task
    task.ungate(num=args.num)
    return 0


def _cmd_task_icebox(args):
    from otto.commands import task
    task.icebox(num=args.num, thaw_condition=args.thaw_condition)
    return 0


def _add_dispatch_subcommand(sub):
    p = sub.add_parser("dispatch", help="Send a backlog or needs-triage issue to a worker pane")
    p.add_argument("num", type=int)
    p.add_argument("--pane", choices=["A", "B", "C"], default=None)
    p.add_argument(
        "--manual",
        action="store_true",
        help="Mark the slot as human-driven; the daemon will leave it alone",
    )
    p.add_argument(
        "--kind",
        choices=["impl", "triage"],
        default="impl",
        help=(
            "Dispatch flavour (issue #149). 'impl' (default) = backlog → "
            "in-progress with the worker-kickoff template. 'triage' = "
            "needs-triage → triaging with the triage-kickoff template; "
            "worker decides commit/dedup/needs-input/out-of-scope and exits."
        ),
    )
    p.set_defaults(func=_cmd_dispatch)


def _cmd_dispatch(args):
    from otto.commands import dispatch
    from otto.backends.base import detect_backend
    backend = detect_backend()
    dispatch.dispatch(
        num=args.num, slot=args.pane, backend=backend,
        manual=args.manual, kind=args.kind,
    )
    return 0


def _add_escalate_subcommand(sub):
    p = sub.add_parser("escalate", help="Worker → manager: surface a new task or comment on an existing one")
    p.add_argument("--duplicate-of", type=int, default=None, dest="duplicate_of")
    p.add_argument("--confirm-new", action="store_true", dest="confirm_new")
    p.add_argument("--title", default=None)
    p.add_argument("--body", default=None)
    p.add_argument("--repos", default=None, help="Comma-separated")
    p.add_argument("--priority", default=None, choices=["p0", "p1", "p2", "p3"])
    p.add_argument("--dedup-checked", default=None, dest="dedup_checked")
    p.add_argument("--dedup-rationale", default=None, dest="dedup_rationale")
    p.add_argument("--note", default=None)
    p.set_defaults(func=_cmd_escalate)


def _cmd_escalate(args):
    from otto.commands import escalate
    repos = [r.strip() for r in args.repos.split(",")] if args.repos else None
    escalate.escalate(
        duplicate_of=args.duplicate_of,
        confirm_new=args.confirm_new,
        title=args.title,
        body=args.body,
        repos=repos,
        priority=args.priority,
        dedup_checked=args.dedup_checked,
        dedup_rationale=args.dedup_rationale,
        note=args.note,
    )
    return 0


def _add_push_subcommand(sub):
    p = sub.add_parser("push", help="Send Pushbullet notification to the operator")
    p.add_argument("message")
    p.add_argument("--title", default="Otto Input Needed")
    p.set_defaults(func=_cmd_push)


def _cmd_push(args):
    from otto.commands import push
    # Worker explicitly invoked `otto push` — by definition this is the
    # worker deciding it needs Alice's attention (workspace#166).
    push.push(
        message=args.message, title=args.title,
        reason=push.PushReason.HUMAN_INPUT_REQUIRED,
    )
    return 0


def _add_pause_mark_subcommand(sub):
    p = sub.add_parser(
        "pause-mark",
        help=(
            "Stamp the authoritative review-pause start time on a worker slot "
            "(workspace#1417). A {pr,plan}-review-required worker calls this at "
            "its pause block so the daemon's auto-release hard cap fires even "
            "if transcript PR-discovery fails."
        ),
    )
    p.add_argument("issue_num", type=int)
    p.add_argument(
        "--slot", choices=["A", "B", "C"], default=None,
        help=(
            "Worker slot. If omitted, resolved from the active worker bound to "
            "issue_num."
        ),
    )
    p.set_defaults(func=_cmd_pause_mark)


def _cmd_pause_mark(args):
    """Stamp ``review_paused_at`` (workspace#1417). Lenient & idempotent:
    exit 0 whether newly stamped, already stamped, or no slot found — never
    break a worker's pause loop. First-write-wins is enforced in
    ``state.mark_review_paused`` so a worker re-running this on every poll
    can't restart the hard-cap clock.
    """
    from otto import state as state_mod

    s = state_mod.load()
    slot = args.slot or state_mod.find_slot_by_issue_num(s, args.issue_num)
    if slot is None:
        print(
            f"otto pause-mark: no active worker slot for issue "
            f"#{args.issue_num}; nothing stamped.",
            file=sys.stderr,
        )
        return 0

    newly = {"stamped": False}

    def _mut(st):
        newly["stamped"] = state_mod.mark_review_paused(st, slot)

    state_mod.locked_update(_mut)
    if newly["stamped"]:
        print(
            f"slot {slot}: review_paused_at stamped (issue #{args.issue_num})",
            file=sys.stderr,
        )
    else:
        print(
            f"slot {slot}: already review-paused (issue #{args.issue_num}) — "
            f"clock unchanged",
            file=sys.stderr,
        )
    return 0


def _add_validate_subcommand(sub):
    p = sub.add_parser(
        "validate",
        help=(
            "Post a dev-validation marker on a tracking issue (workspace#1417). "
            "Run after verifying the change in dev, before the issue is "
            "terminal — distinguishes 'merged to dev' from 'validated in dev'."
        ),
    )
    p.add_argument("issue_num", type=int)
    p.add_argument(
        "--evidence", required=True,
        help=(
            "One-line summary of the dev verification (health checks, "
            "smoke/E2E, llm_calls, browser)."
        ),
    )
    p.set_defaults(func=_cmd_validate)


def _cmd_validate(args):
    from otto.commands import validate as validate_mod
    try:
        resp = validate_mod.validate(num=args.issue_num, evidence=args.evidence)
    except validate_mod.ValidateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if resp.get("status") == "skipped-trunk":
        print(resp.get("message", "otto validate: no-op under trunk"), file=sys.stderr)
    else:
        print(
            f"issue #{args.issue_num}: dev-validated marker posted",
            file=sys.stderr,
        )
    return 0


def _add_escalate_prompt_subcommand(sub):
    p = sub.add_parser(
        "escalate-prompt",
        help=(
            "Claude Code Notification hook → manager bridge (issue #82). "
            "Captures pane text, dedups, matches the safe-prompt catalog, "
            "and either auto-handles in-pane or Pushbullets the operator."
        ),
    )
    p.add_argument(
        "slot", nargs="?", default=None,
        help="Worker slot (A/B/C). If omitted, resolved from stdin payload's session_id.",
    )
    p.add_argument("--text", default=None, help="Override pane text (testing / manual replay).")
    p.add_argument(
        "--notification-type",
        default=None,
        dest="notification_type",
        help="Optional notification_type tag for observability.",
    )
    p.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Match + log but do not send pane response or Pushbullet.",
    )
    p.set_defaults(func=_cmd_escalate_prompt)


def _cmd_escalate_prompt(args):
    from otto.commands import escalate_prompt
    return escalate_prompt.cli(
        slot=args.slot,
        text=args.text,
        notification_type=args.notification_type,
        dry_run=args.dry_run,
    )


def _add_worker_idle_subcommand(sub):
    p = sub.add_parser(
        "worker-idle",
        help=(
            "Claude Code Stop hook → cooling resolver (#91) → pending-verify "
            "transition (#99). Slot resolved from stdin payload's session_id; "
            "explicit slot positional overrides for tests / manual replay."
        ),
    )
    p.add_argument("slot", nargs="?", default=None, help="Worker slot (A/B/C). Optional.")
    p.set_defaults(func=_cmd_worker_idle)


def _cmd_worker_idle(args):
    from otto.commands import worker_idle
    return worker_idle.cli(slot=args.slot)


def _add_verify_completion_subcommand(sub):
    p = sub.add_parser(
        "verify-completion",
        help=(
            "Run the LLM judge on a pending-verify slot (#99). Spawned by the "
            "Stop hook in the background; also the daemon's backstop and the "
            "manual trigger for debugging."
        ),
    )
    p.add_argument("slot", choices=["A", "B", "C"])
    p.add_argument(
        "--dry-run", action="store_true",
        help="Run the judge and print the verdict without applying it.",
    )
    p.set_defaults(func=_cmd_verify_completion)


def _cmd_verify_completion(args):
    from otto.commands import verify_completion
    return verify_completion.cli(slot=args.slot, dry_run=args.dry_run)


def _add_re_triage_subcommand(sub):
    p = sub.add_parser(
        "re-triage",
        help=(
            "Wake the daemon's re_triage rule on demand for one "
            "awaiting-input issue (#445). Spawned by the wfm-web "
            "/awaiting-input reply route after a successful comment "
            "post; also runnable manually for debugging."
        ),
    )
    p.add_argument("num", type=int, help="Issue number to re-triage")
    p.add_argument(
        "--by-pane",
        default="manual",
        help=(
            "Audit-log attribution. Default 'manual'. "
            "wfm-web passes 'wfm-web'."
        ),
    )
    p.set_defaults(func=_cmd_re_triage)


def _cmd_re_triage(args):
    from otto.commands import re_triage
    return re_triage.cli(num=args.num, by_pane=args.by_pane)


def _add_advance_cooling_subcommand(sub):
    p = sub.add_parser(
        "advance-cooling",
        help=(
            "Force a cooling or pending-verify slot to idle without waiting "
            "for the Stop hook (#91) or the LLM judge (#99). Manual escape "
            "hatch when the hook is misconfigured or the judge has flagged a "
            "session that you've inspected and decided to release anyway."
        ),
    )
    p.add_argument("slot", choices=["A", "B", "C"])
    p.add_argument(
        "--force", action="store_true",
        help=(
            "Required. Without --force the command refuses, since the Stop "
            "hook + LLM judge are the canonical resolvers."
        ),
    )
    p.set_defaults(func=_cmd_advance_cooling)


def _cmd_advance_cooling(args):
    from otto import state as state_mod
    from otto.backends.base import NoSupportedBackend, detect_backend
    from otto.commands import archive_and_clear as archive_mod
    if not args.force:
        print(
            "otto advance-cooling: refusing without --force. "
            "The Stop hook + LLM judge are the canonical resolvers — use "
            "this command only as a manual escape hatch when the hook is "
            "broken / missing, or when you've reviewed a needs-attention "
            "verdict and decided to release the slot anyway (#99).",
            file=sys.stderr,
        )
        return 1
    s = state_mod.load()
    is_cooling = state_mod.is_cooling(s, args.slot)
    is_pending_verify = state_mod.is_pending_verify(s, args.slot)
    if not (is_cooling or is_pending_verify):
        print(
            f"otto advance-cooling: slot {args.slot} is not cooling or pending-verify.",
            file=sys.stderr,
        )
        return 1
    prior_state = "cooling" if is_cooling else "pending-verify"

    # Issue #127: archive + /clear BEFORE freeing the slot. Same shape as
    # release --force. archive_and_clear never raises.
    backend = None
    try:
        backend = detect_backend()
    except NoSupportedBackend:
        backend = None
    # Workspace#210: tag the sidecar with verify-needs-attention-resolved
    # / verify-ambiguous-resolved when the LLM judge's last verdict on
    # this slot was failed-verify, so the retro pattern-miner (#209) can
    # filter forensic archives by verdict.
    active = (s.get("active_workers") or {}).get(args.slot)
    release_path = archive_mod.infer_force_release_path(
        active=active, default="advance-cooling-force",
    )
    archive_result = archive_mod.archive_and_clear(
        slot=args.slot,
        backend=backend,
        release_path=release_path,
        by_pane="manager",
        skip_clear=backend is None,
    )

    def mutator(s):
        if state_mod.is_cooling(s, args.slot):
            state_mod.clear_cooling(s, args.slot)
        elif state_mod.is_pending_verify(s, args.slot):
            state_mod.clear_pending_verify(s, args.slot)
    state_mod.locked_update(mutator)
    suffix = ""
    if archive_result.get("archive_status") == "deferred":
        suffix = " — archive deferred, see GCS error in logs"
    print(
        f"slot {args.slot}: {prior_state} -> idle (forced){suffix}",
        file=sys.stderr,
    )
    return 0


def _add_archive_and_clear_subcommand(sub):
    p = sub.add_parser(
        "archive-and-clear",
        help=(
            "Archive a worker session to GCS + /clear the pane (#127). "
            "Manual / debug invocation; the canonical callers are "
            "verify-completion clean-done, release --force, and "
            "advance-cooling --force."
        ),
    )
    p.add_argument("slot", choices=["A", "B", "C"])
    p.add_argument(
        "--release-path", default="manual-cli",
        help="Sidecar release_path discriminator (default: manual-cli).",
    )
    p.add_argument(
        "--skip-gcs", action="store_true",
        help="Skip GCS upload (useful for testing /clear in isolation).",
    )
    p.set_defaults(func=_cmd_archive_and_clear)


def _cmd_archive_and_clear(args):
    from otto.commands import archive_and_clear as archive_mod
    return archive_mod.cli(
        slot=args.slot,
        release_path=args.release_path,
        skip_gcs=args.skip_gcs,
    )


def _add_history_subcommands(sub):
    """`otto history list` and `otto history view` for archived sessions (#206)."""
    p = sub.add_parser(
        "history",
        help="Browse archived worker sessions in gs://otto-archive (#206)",
    )
    h_sub = p.add_subparsers(dest="history_cmd")

    li = h_sub.add_parser(
        "list",
        help=(
            "List archived sessions. Default window: last 7 days. "
            "Per-day GCS prefix walk — does not full-bucket-download."
        ),
    )
    li.add_argument("--since", default=None, help="YYYY-MM-DD (default: 7 days ago, UTC)")
    li.add_argument("--until", default=None, help="YYYY-MM-DD (default: today, UTC)")
    li.add_argument("--slot", choices=["A", "B", "C"], default=None)
    li.add_argument("--issue", type=int, default=None, help="Filter by issue number")
    li.add_argument("--limit", type=int, default=50, help="Max rows to print (default: 50)")
    li.add_argument("--json", action="store_true", dest="json_output")
    li.set_defaults(func=_cmd_history_list)

    vi = h_sub.add_parser(
        "view",
        help=(
            "Render a session's JSONL transcript. Pass either an issue "
            "number (search last 30 days) or --uri gs://... explicitly."
        ),
    )
    vi.add_argument(
        "issue", nargs="?", type=int, default=None,
        help="Issue number to look up (last 30 days)",
    )
    vi.add_argument(
        "--uri", default=None,
        help="Explicit gs:// URI of a JSONL transcript",
    )
    vi.add_argument(
        "--full", action="store_true",
        help="Expand tool calls + tool results + thinking (default: collapsed)",
    )
    vi.add_argument(
        "--show-reminders", action="store_true", dest="show_reminders",
        help="Include <system-reminder> blocks (default: elided)",
    )
    vi.add_argument(
        "--max-lines", type=int, default=None, dest="max_lines",
        help="Stop after N rendered messages (default: unlimited)",
    )
    vi.set_defaults(func=_cmd_history_view)


def _cmd_history_list(args):
    from otto.commands import history
    return history.cli_list(args)


def _cmd_history_view(args):
    from otto.commands import history
    return history.cli_view(args)


def _add_retro_subcommand(sub):
    """`otto retro run` — weekly LLM pattern-mining of the archive (#209)."""
    p = sub.add_parser(
        "retro",
        help=(
            "Weekly LLM retro: pattern-mine gs://otto-archive for "
            "recurring worker failure modes and post a workspace issue (#209)."
        ),
    )
    r_sub = p.add_subparsers(dest="retro_cmd")

    rn = r_sub.add_parser(
        "run",
        help=(
            "Walk last 7 days of archives, run Haiku per session + a "
            "synthesis call, post a single retro issue tagged "
            f"{LABEL_PREFIX}source:auditor + {LABEL_PREFIX}state:done."
        ),
    )
    rn.add_argument(
        "--since", default=None,
        help="YYYY-MM-DD (default: 7 days before --until, UTC)",
    )
    rn.add_argument(
        "--until", default=None,
        help="YYYY-MM-DD (default: today, UTC)",
    )
    rn.add_argument(
        "--dry-run", action="store_true",
        help="Print the proposed issue body to stderr; do NOT create the issue.",
    )
    rn.add_argument(
        "--json", action="store_true", dest="json_output",
        help="Print the full RetroResult as JSON on stdout.",
    )
    rn.set_defaults(func=_cmd_retro_run)


def _cmd_retro_run(args):
    from otto.commands import retro
    return retro.cli_run(args)


def _add_complete_subcommand(sub):
    p = sub.add_parser(
        "complete",
        help=(
            "Worker reports PR(s) landed (impl) or triage decision applied (#149). "
            "Pass either --pr (repeatable) for impl, or --triage-outcome for triage."
        ),
    )
    p.add_argument("num", type=int)
    p.add_argument(
        "--pr",
        action="append",
        help=(
            "REPO=URL, e.g. backend=acme/backend#649. Repeatable. "
            "Required for impl completion. Use REPO=skip to mark the repo as "
            "not applicable (workspace#906)."
        ),
    )
    p.add_argument(
        "--triage-outcome",
        choices=["commit", "dedup", "needs-input", "out-of-scope"],
        help=(
            "For triage workers (#149): the decision the worker applied. "
            "Mutually exclusive with --pr. The issue's GH state must "
            "already reflect the outcome (the worker should have run the "
            "corresponding `otto task` subcommand first)."
        ),
    )
    p.set_defaults(func=_cmd_complete)


def _cmd_complete(args):
    from otto.commands import complete
    if args.triage_outcome is not None:
        if args.pr:
            print(
                "--pr and --triage-outcome are mutually exclusive (#149). "
                "A triage worker has no PR to record; an impl worker has "
                "no triage outcome to claim.",
                file=sys.stderr,
            )
            return 1
        complete.complete(num=args.num, triage_outcome=args.triage_outcome)
        return 0
    if not args.pr:
        print(
            "otto complete requires either --pr REPO=URL (impl) or "
            "--triage-outcome <outcome> (#149).",
            file=sys.stderr,
        )
        return 1
    prs: dict[str, str | None] = {}
    for spec in args.pr:
        if "=" not in spec:
            print(f"--pr expects REPO=URL, got {spec!r}", file=sys.stderr)
            return 1
        repo, _, url = spec.partition("=")
        repo = repo.strip()
        url = url.strip()
        # workspace#906: REPO=skip (case-insensitive) means "no PR is coming
        # for this repo" — pass None through so the body renderer ticks the
        # box with the 'not applicable' placeholder.
        prs[repo] = None if url.lower() == "skip" else url
    complete.complete(num=args.num, prs=prs)
    return 0


def _add_release_subcommand(sub):
    p = sub.add_parser(
        "release",
        help="Manually release a worker slot (escape hatch — otto complete auto-releases normally)",
    )
    p.add_argument("slot", choices=["A", "B", "C"], help="Slot to release")
    p.add_argument(
        "--force",
        action="store_true",
        help="Release the slot even if it currently has an active worker. Use only if you "
             "know the worker is no longer running (e.g. you killed the pane).",
    )
    p.set_defaults(func=_cmd_release)


def _cmd_release(args):
    from otto.commands import release
    release.release(slot=args.slot, force=args.force)
    return 0


def _add_checkpoint_subcommand(sub):
    p = sub.add_parser(
        "checkpoint",
        help=(
            "Rotate a worker pane: send a checkpoint prompt, wait for the file, "
            "/clear, re-dispatch with a resume kickoff. (#70)"
        ),
    )
    p.add_argument("slot", choices=["A", "B", "C"], help="Slot to rotate")
    p.add_argument(
        "--force",
        action="store_true",
        help=(
            "Rotate even if context is below the threshold. Useful for "
            "proactive rotation at known stable points (post-PR, etc.)."
        ),
    )
    p.set_defaults(func=_cmd_checkpoint)


def _cmd_checkpoint(args):
    from otto.commands import checkpoint
    from otto.backends.base import detect_backend
    backend = detect_backend()
    checkpoint.checkpoint(slot=args.slot, backend=backend, force=args.force)
    return 0


def _add_setup_subcommand(sub):
    p = sub.add_parser("setup", help="Bootstrap iTerm2 layout + GH labels")
    p.add_argument("--rebuild", action="store_true", help="Force re-create even if state.json looks valid")
    p.set_defaults(func=_cmd_setup)


def _cmd_setup(args):
    from otto.commands import setup
    from otto.backends.base import detect_backend
    backend = detect_backend()
    if args.rebuild:
        from otto import state
        state.save(state.empty_state())
    setup.setup(backend=backend)
    return 0


def _add_bootstrap_subcommand(sub):
    """`otto bootstrap` — auto-recover manager + workers after VM reboot (workspace#356)."""
    p = sub.add_parser(
        "bootstrap",
        help=(
            "Auto-recover manager + workers after a VM reboot (workspace#356). "
            "Idempotent — safe to re-run; short-circuits when state.json + "
            "tmux + the /loop /wfm-check-in cadence are already healthy. "
            "Driven by wfm-bootstrap.service at boot."
        ),
    )
    p.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Print the planned step sequence without touching tmux.",
    )
    p.set_defaults(func=_cmd_bootstrap)


def _cmd_bootstrap(args):
    from otto.commands import bootstrap
    return bootstrap.cli(dry_run=args.dry_run)


def _add_daemon_subcommands(sub):
    p = sub.add_parser("daemon", help="Background autonomous daemon")
    d_sub = p.add_subparsers(dest="daemon_cmd")

    s = d_sub.add_parser("start", help="Start the daemon (detached unless --foreground)")
    s.add_argument("--foreground", action="store_true")
    s.set_defaults(func=_cmd_daemon_start)

    st = d_sub.add_parser("stop", help="Send SIGTERM to the running daemon")
    st.set_defaults(func=_cmd_daemon_stop)

    ss = d_sub.add_parser("status", help="Show daemon state + recent ticks")
    ss.add_argument("--json", action="store_true", dest="json_output")
    ss.set_defaults(func=_cmd_daemon_status)

    t = d_sub.add_parser("tick", help="Run one synchronous tick")
    t.set_defaults(func=_cmd_daemon_tick)

    pa = d_sub.add_parser("pause", help="Pause auto-actions; process keeps running")
    pa.set_defaults(func=_cmd_daemon_pause)

    rs = d_sub.add_parser("resume", help="Resume auto-actions")
    rs.set_defaults(func=_cmd_daemon_resume)

    # workspace#208 — wake-pipe gating mode for the unattended agent.
    am = d_sub.add_parser(
        "agent-mode",
        help=(
            "Show or set the daemon's wake-pipe gate (attended | unattended | both). "
            "Default 'attended' = today's behaviour (no wake events to wfm-agent)."
        ),
    )
    am.add_argument(
        "mode", nargs="?", choices=("attended", "unattended", "both"),
        help="New mode. Omit to show the current value.",
    )
    am.set_defaults(func=_cmd_daemon_agent_mode)


def _add_agent_subcommands(sub):
    """workspace#208 — otto agent: read-side of the wake pipe."""
    p = sub.add_parser(
        "agent",
        help="Unattended Layer 2: long-lived `claude --print` against the wake pipe",
    )
    a_sub = p.add_subparsers(dest="agent_cmd")

    r = a_sub.add_parser(
        "run",
        help="Block on the wake pipe; run one tick per coalesced batch.",
    )
    r.add_argument(
        "--once", action="store_true",
        help="Consume one event (or batch) and exit.",
    )
    r.add_argument(
        "--once-fake-event", action="store_true",
        help=(
            "Skip the FIFO read; synthesize a heartbeat event and run one "
            "tick. Useful for systemd smoke-tests + local dev."
        ),
    )
    r.add_argument(
        "--dry", action="store_true",
        help="Skip the claude --print invocation; journal-only.",
    )
    r.set_defaults(func=_cmd_agent_run)

    w = a_sub.add_parser(
        "wake",
        help="Drop one wake envelope onto the FIFO (operator poke; bypasses agent-mode gate).",
    )
    w.add_argument("--reason", required=True, help="Wake reason (free-form short string).")
    w.add_argument(
        "--source", default="manual",
        help="Producer label for the envelope (default: 'manual').",
    )
    w.set_defaults(func=_cmd_agent_wake)


def _cmd_daemon_agent_mode(args):
    from otto.commands import daemon
    return daemon.cmd_agent_mode(mode=args.mode)


def _cmd_agent_run(args):
    from otto.commands import agent
    return agent.cmd_run(
        once=args.once,
        once_fake_event=args.once_fake_event,
        dry=args.dry,
    )


def _cmd_agent_wake(args):
    from otto.commands import agent
    return agent.cmd_wake(reason=args.reason, source=args.source)


def _cmd_daemon_start(args):
    from otto.commands import daemon
    return daemon.cmd_start(foreground=args.foreground)


def _cmd_daemon_stop(args):
    from otto.commands import daemon
    return daemon.cmd_stop()


def _cmd_daemon_status(args):
    from otto.commands import daemon
    return daemon.cmd_status(json_output=args.json_output)


def _cmd_daemon_tick(args):
    from otto.commands import daemon
    return daemon.cmd_tick()


def _cmd_daemon_pause(args):
    from otto.commands import daemon
    return daemon.cmd_pause()


def _cmd_daemon_resume(args):
    from otto.commands import daemon
    return daemon.cmd_resume()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="otto",
        description="Otto — Coding Agent Orchestrator",
    )
    parser.add_argument("--version", action="version", version=f"otto {VERSION}")
    sub = parser.add_subparsers(dest="cmd", metavar="COMMAND")
    _add_send_subcommands(sub)
    _add_pane_subcommands(sub)
    _add_tail_subcommand(sub)
    _add_status_subcommand(sub)
    _add_queue_subcommand(sub)
    _add_summary_subcommand(sub)
    _add_task_subcommands(sub)
    _add_dispatch_subcommand(sub)
    _add_escalate_subcommand(sub)
    _add_push_subcommand(sub)
    _add_pause_mark_subcommand(sub)
    _add_validate_subcommand(sub)
    _add_escalate_prompt_subcommand(sub)
    _add_worker_idle_subcommand(sub)
    _add_verify_completion_subcommand(sub)
    _add_re_triage_subcommand(sub)
    _add_advance_cooling_subcommand(sub)
    _add_archive_and_clear_subcommand(sub)
    _add_history_subcommands(sub)
    _add_retro_subcommand(sub)
    _add_complete_subcommand(sub)
    _add_release_subcommand(sub)
    _add_checkpoint_subcommand(sub)
    _add_setup_subcommand(sub)
    _add_bootstrap_subcommand(sub)
    _add_daemon_subcommands(sub)
    _add_agent_subcommands(sub)
    _add_hygiene_subcommand(sub)
    return parser


def _add_hygiene_subcommand(sub):
    """`otto hygiene` — periodic all-idle session hygiene (workspace#788).

    Recycles worker panes (claude update + respawn), sweeps stale worktrees
    + stray files. Only does work when ALL workers are quiescent. Driven
    by ``wfm-session-hygiene.timer`` on the VM; can also be invoked
    on-demand for debugging.
    """
    p = sub.add_parser(
        "hygiene",
        help=(
            "Periodic all-idle session hygiene: claude update + worktree "
            "tidy + stray-file sweep (workspace#788)."
        ),
    )
    p.add_argument(
        "--trigger", default="manual", choices=("manual", "timer"),
        help="Where the run came from — recorded in the audit log.",
    )
    p.add_argument(
        "--force", action="store_true",
        help="Bypass quiescence predicates (admin / post-deploy verification).",
    )
    p.add_argument(
        "--dry-run", action="store_true", dest="dry_run",
        help="Evaluate predicates and scan worktrees, don't actually change anything.",
    )
    p.add_argument(
        "--skip-recycle", action="store_true", dest="skip_recycle",
        help="Skip the worker-pane recycle phase.",
    )
    p.add_argument(
        "--skip-worktrees", action="store_true", dest="skip_worktrees",
        help="Skip the worktree sweep phase.",
    )
    p.add_argument(
        "--skip-strays", action="store_true", dest="skip_strays",
        help="Skip the stray-file sweep phase.",
    )
    p.set_defaults(func=_cmd_hygiene)


def _cmd_hygiene(args):
    from otto.commands import hygiene
    return hygiene.cli(args)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        parser.print_help()
        return 0
    if hasattr(args, "func"):
        try:
            return args.func(args) or 0
        except Exception as e:
            print(f"otto {args.cmd}: {e}", file=sys.stderr)
            return 1
    print(f"otto: subcommand '{args.cmd}' not yet implemented", file=sys.stderr)
    return 2
