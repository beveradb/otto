"""Rule: awaiting-input issue + new comment since last_triage_seen_comment → ReTriageAction.

Picks the first such issue. Cap of 1 per tick keeps LLM cost predictable.

Comment identity is the ISO-8601 `createdAt` string returned by gh's
`--json comments` shortcut (workspace#217). gh returns GraphQL global
node ids (`IC_...`) for `id`, which can't be int-coerced; `createdAt`
is in the same default response shape, lex-sortable, and immutable per
comment.

Gating guard (workspace#290): when the issue body carries a ``gating: #N``
marker in the wfm-tracking namespace, the rule looks up issue #N's state
and DEFERS the re-triage as long as #N is open. The check sits BEFORE
the LLM is invoked, so the cascade-commit failure mode (LLM doesn't see
comments and doesn't know the manager's gating convention) becomes
structurally unreachable for gated issues.
"""
from __future__ import annotations

from otto import gh, issue as issue_mod
from otto.config import WORKSPACE_REPO
from otto.daemon.actions import ReTriageAction


def _gating_blocks(parsed: dict) -> bool:
    """Return True when the issue carries a gating marker for an open issue.

    Conservative on gh failure: any ``GhError`` from the state lookup is
    treated as "still gated" so a transient gh outage cannot trigger the
    cascade we're guarding against. The cost of a false-defer is that the
    manager investigates and re-pokes; the cost of a false-fire is the
    auto-commit + dispatch failure mode this guard exists to prevent.
    """
    gating_num = issue_mod.get_gating(parsed)
    if gating_num is None:
        return False
    try:
        view = gh.issue_view(
            gating_num, repo=WORKSPACE_REPO, fields=("state",),
        )
    except gh.GhError:
        return True
    return view.get("state") == "OPEN"


def decide(*, awaiting_input: list[dict]) -> list[ReTriageAction]:
    for raw in awaiting_input:
        comments = raw.get("comments", []) or []
        markers = [c.get("createdAt", "") for c in comments]
        markers = [m for m in markers if m]
        if not markers:
            continue
        latest = max(markers)
        parsed = issue_mod.parse_body(raw.get("body", ""))
        last_seen = issue_mod.get_last_triage_seen_comment(parsed)
        if latest <= last_seen:
            continue
        if _gating_blocks(parsed):
            continue
        return [ReTriageAction(issue_num=raw["number"], new_comment_marker=latest)]
    return []
