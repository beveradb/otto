"""otto escalate — worker → manager surfacing of new tasks with forced dedup gate."""
from __future__ import annotations

import sys

from otto import gh, log, state
from otto.config import (
    PRIORITIES,
    REPOS,
    WORKSPACE_REPO,
    assignee_label,
    priority_label,
    repo_label,
    source_label,
    state_label,
)


class EscalationError(RuntimeError):
    pass


def _resolve_caller_pane() -> str:
    """Determine which slot is invoking us via $ITERM_SESSION_ID lookup."""
    import os
    sid = os.environ.get("ITERM_SESSION_ID")
    if not sid:
        return "unknown"
    s = state.load()
    slot = state.find_slot_by_session_uuid(s, sid)
    return slot or "unknown"


def escalate(
    *,
    duplicate_of: int | None,
    confirm_new: bool,
    title: str | None,
    body: str | None,
    repos: list[str] | None,
    priority: str | None,
    dedup_checked: str | None,
    dedup_rationale: str | None,
    note: str | None,
    by_pane: str | None = None,
) -> str | None:
    if duplicate_of is None and not confirm_new:
        raise EscalationError(
            "otto escalate requires either --duplicate-of <N> (after finding a match) "
            "or --confirm-new (with --dedup-checked listing what you considered, or '' if no matches found). "
            "This forced dedup gate prevents duplicate work — choose one."
        )

    caller = by_pane or _resolve_caller_pane()

    if duplicate_of is not None:
        comment_body = (
            f"_Surfaced again from pane {caller}_\n\n"
            f"{note or '(no note provided)'}"
        )
        gh.issue_comment(duplicate_of, repo=WORKSPACE_REPO, body=comment_body)
        log.append(
            cmd="escalate",
            args={"duplicate_of": duplicate_of},
            result="comment-added",
            by_pane=caller,
        )
        print(f"Commented on #{duplicate_of} (no new issue created)", file=sys.stderr)
        return None

    if not title or not body or not repos or not priority:
        raise EscalationError("--confirm-new requires --title, --body, --repos, --priority")
    if priority not in PRIORITIES:
        raise EscalationError(f"invalid priority {priority!r}; expected one of {PRIORITIES}")
    for r in repos:
        if r not in REPOS:
            raise EscalationError(f"invalid repo {r!r}; expected one of {REPOS}")

    if dedup_checked and dedup_checked.strip():
        nums = [n.strip() for n in dedup_checked.split(",") if n.strip()]
        bullets = "\n".join(f"- #{n} — {dedup_rationale or 'considered and dismissed'}" for n in nums)
        dedup_section = (
            "## Dedup check\n"
            "Considered and dismissed as duplicates:\n"
            f"{bullets}\n"
        )
    else:
        dedup_section = "## Dedup check\nNo matches found in workspace search.\n"

    repos_section = "\n".join(f"- [ ] {r} — _PR will go here once opened_" for r in repos)
    full_body = (
        f"## Repos affected\n{repos_section}\n\n"
        f"## Brief\n{body.strip()}\n\n"
        f"## Acceptance criteria\n_pending refinement_\n\n"
        f"## Notes / context\n_(escalated from pane {caller})_\n\n"
        f"{dedup_section}\n"
        f"<!-- wfm-tracking\n"
        f"priority: {priority}\n"
        f"source: worker-escalation\n"
        f"escalated_from_pane: {caller}\n"
        f"created_by: otto escalate\n"
        f"-->\n"
    )

    labels = [
        state_label("backlog"),
        # workspace#703 — Plan A multi-VM. The default VM's dispatch scope is
        # ``{engineer_name(), "any"}``; the deprecated ``:unassigned`` is
        # explicitly NOT in scope, so stamping it here would orphan every
        # worker escalation from the dispatcher (the bug this issue fixes).
        assignee_label("any"),
        source_label("worker-escalation"),
        priority_label(priority),
    ] + [repo_label(r) for r in repos]

    url = gh.issue_create(repo=WORKSPACE_REPO, title=title, body=full_body, labels=labels)
    log.append(
        cmd="escalate",
        args={"title": title, "repos": repos, "priority": priority},
        result={"url": url},
        by_pane=caller,
    )
    print(url, file=sys.stderr)
    return url
