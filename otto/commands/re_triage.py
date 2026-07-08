"""otto re-triage — wake the daemon's re_triage rule on demand (workspace#445).

The daemon polls awaiting-input issues every ``OTTO_DAEMON_TICK_SECONDS``
(default 60s) and runs ``re_triage.decide`` against them. That cadence
already meets the within-1-minute acceptance criterion, but the worst-case
60s wait is unnecessary on the path Alice uses 99% of the time — the
``/awaiting-input`` web UI page (workspace#439). After a successful reply
POST, the route spawns ``otto re-triage <num>`` as a detached subprocess so
the issue transitions out of awaiting-input within seconds rather than up to
a tick.

Behaviour:
  1. ``gh issue view <num> --json labels,body,comments``.
  2. **Idempotency guard:** if the issue is no longer in
     ``wfm:state:awaiting-input``, log + exit 0 (the daemon's tick already
     won the race, or the issue was closed).
  3. **No-comment guard:** if the issue has zero comments, log + exit 0
     (defensive — re_triage.decide() would also skip).
  4. Compute the new comment marker = max ISO ``createdAt`` across the
     comments (mirrors ``re_triage.decide``).
  5. **Marker-already-bumped guard:** if the latest comment is not newer
     than the issue body's ``last_triage_seen_comment``, log + exit 0
     (nothing to do — the daemon's last tick saw this comment already, or
     a parallel ``otto re-triage`` won).
  6. Call ``apply_re_triage(ReTriageAction(...))`` — same path the daemon
     would take, with all the same audit-logging and state-flip semantics.

Exit codes:
  0 — re-triage applied OR cleanly skipped (any guard hit)
  1 — gh failure or apply_re_triage raised
"""
from __future__ import annotations

import sys
from typing import Any

from otto import gh, issue as issue_mod, log
from otto.config import WORKSPACE_REPO
from otto.daemon.actions import ReTriageAction
from otto.daemon import apply as apply_mod


def _latest_comment_marker(comments: list[dict[str, Any]]) -> str:
    markers = [c.get("createdAt", "") for c in comments]
    markers = [m for m in markers if m]
    return max(markers) if markers else ""


def cli(*, num: int, by_pane: str) -> int:
    """Run the re-triage. Returns shell exit code (0 ok, 1 error).

    Logs every outcome to the audit log so an external observer can
    reconstruct why a particular invocation did or didn't apply.
    """
    try:
        raw = gh.issue_view(
            num,
            repo=WORKSPACE_REPO,
            fields=("labels", "body", "comments"),
        )
    except gh.GhError as e:
        log.append(
            cmd="re-triage",
            args={"num": num, "by_pane": by_pane},
            result={"error": f"gh issue view failed: {e}"},
            by_pane=by_pane,
        )
        print(f"otto re-triage: gh issue view failed: {e}", file=sys.stderr)
        return 1

    state_label = issue_mod.get_state(raw.get("labels", []))
    if state_label != "awaiting-input":
        log.append(
            cmd="re-triage",
            args={"num": num, "by_pane": by_pane},
            result={
                "outcome": "skip-not-awaiting",
                "current_state": state_label,
            },
            by_pane=by_pane,
        )
        print(
            f"otto re-triage: #{num} not in awaiting-input "
            f"(current={state_label!r}); no-op",
            file=sys.stderr,
        )
        return 0

    comments = raw.get("comments", []) or []
    latest = _latest_comment_marker(comments)
    if not latest:
        log.append(
            cmd="re-triage",
            args={"num": num, "by_pane": by_pane},
            result={"outcome": "skip-no-comments"},
            by_pane=by_pane,
        )
        print(f"otto re-triage: #{num} has no comments; no-op", file=sys.stderr)
        return 0

    parsed = issue_mod.parse_body(raw.get("body", ""))
    last_seen = issue_mod.get_last_triage_seen_comment(parsed)
    if latest <= last_seen:
        log.append(
            cmd="re-triage",
            args={"num": num, "by_pane": by_pane},
            result={
                "outcome": "skip-marker-already-bumped",
                "latest": latest,
                "last_seen": last_seen,
            },
            by_pane=by_pane,
        )
        print(
            f"otto re-triage: #{num} latest comment {latest!r} "
            f"<= last_seen {last_seen!r}; no-op",
            file=sys.stderr,
        )
        return 0

    try:
        result = apply_mod.apply_re_triage(
            ReTriageAction(issue_num=num, new_comment_marker=latest)
        )
    except Exception as e:
        log.append(
            cmd="re-triage",
            args={"num": num, "by_pane": by_pane, "marker": latest},
            result={"error": str(e)},
            by_pane=by_pane,
        )
        print(f"otto re-triage: apply_re_triage failed: {e}", file=sys.stderr)
        return 1

    log.append(
        cmd="re-triage",
        args={"num": num, "by_pane": by_pane, "marker": latest},
        result=result,
        by_pane=by_pane,
    )
    print(
        f"otto re-triage: #{num} re-triaged "
        f"(outcome={result.get('outcome')})",
    )
    return 0
