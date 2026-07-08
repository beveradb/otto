"""Rule: awaiting-input issue + ``wfm:autonomy:(pr|plan)-review-required``
+ fresh ``/approve`` from an authorized author → ``RedispatchOnApproveAction``.

Cap of 1 per tick to match the existing ``re_triage`` discipline.

This rule is the deterministic short-circuit for the workspace#1229
incident class: when ``/approve`` lands on an awaiting-input issue
AFTER the original worker's polling Monitor missed it (or after the
worker auto-released per workspace#1120 / workspace#1222), the kickoff
template promises that ``re_triage`` will route the issue back to
``backlog``. In practice the LLM auto-triage agent has no awareness of
``/approve`` as a workflow signal and frequently re-emits
``needs-input``, locking the issue in a stale state with the approval
sitting unprocessed. This rule fires FIRST (before ``re_triage``) for
the autonomy levels where the convention applies and makes the
deterministic call.

Linked-PR discovery uses ``issue.extract_pr_urls`` (issue body's
``Repos affected`` section + comment URL regex). The
``pr_comments_fetcher`` callable is injected by the caller so the rule
stays pure and testable. Per-PR exceptions in the fetcher are caught
and the rule continues — a transient gh failure on one linked PR must
not block the whole tick.
"""
from __future__ import annotations

from typing import Callable

from otto import issue as issue_mod
from otto.config import LABEL_PREFIX
from otto.daemon.actions import RedispatchOnApproveAction

# workspace#1502 — the canonical `/approve` detection (regex + markdown
# stripping + bot-author guard) now lives in :mod:`otto.approval` so the
# ``guard-plan-pr-merge`` PreToolUse hook and this rule share one source of
# truth (a divergence would be a latent gate inconsistency). The private names
# below are re-bound from there so existing tests that reference
# ``redispatch_on_approve._is_approve`` / ``._APPROVE_RE`` /
# ``._strip_quoted_markdown`` keep resolving, and behavior stays byte-identical.
# The workspace#1278/#1251/#1424 rationale is documented on the source defs.
from otto.approval import (  # noqa: F401  (re-exported for back-compat with existing tests)
    _APPROVE_RE,
    is_approve_comment as _is_approve,
    strip_quoted_markdown as _strip_quoted_markdown,
)

_TARGET_AUTONOMY_LEVELS = frozenset({"pr-review-required", "plan-review-required"})

# Workspace#1500: the label form of the plan-approval signal — approval
# surface #3 in the kickoff's ``plan-review-required`` block
# (``otto.autonomy._PLAN_REVIEW_BLOCK``). Mirrors
# ``disable_premature_plan_automerge._PLAN_APPROVED_LABEL`` so the two rules
# read the same label. Unlike a ``/approve`` comment, a label carries no
# ``createdAt``; idempotency is delegated to the apply layer, which CONSUMES
# (removes) the label on redispatch (see ``apply_redispatch_on_approve``).
_PLAN_APPROVED_LABEL = f"{LABEL_PREFIX}plan-approved"


def _autonomy_of(labels: list[dict]) -> str | None:
    prefix = f"{LABEL_PREFIX}autonomy:"
    for lbl in labels:
        name = lbl.get("name", "")
        if name.startswith(prefix):
            return name[len(prefix):]
    return None


def _latest_approve(
    comments: list[dict],
    authors: frozenset[str],
    after_marker: str,
) -> tuple[str, str] | None:
    """Return ``(createdAt, login)`` of the latest /approve newer than
    ``after_marker``, or ``None`` if none qualifies. Lex-sort on the ISO
    createdAt — same comparison shape ``re_triage`` settled on per
    workspace#217.
    """
    best: tuple[str, str] | None = None
    for c in comments:
        if not _is_approve(c, authors):
            continue
        created = c.get("createdAt", "") or ""
        if not created or created <= after_marker:
            continue
        login = (c.get("author") or {}).get("login", "")
        if best is None or created > best[0]:
            best = (created, login)
    return best


def decide(
    *,
    awaiting_input: list[dict],
    approve_authors: tuple[str, ...],
    pr_comments_fetcher: Callable[[str, int], list[dict]],
) -> list[RedispatchOnApproveAction]:
    """Pure-function rule. Returns at most one action per tick.

    Args:
        awaiting_input: list of ``gh issue list`` results enriched with
            ``body`` and ``comments`` (same shape ``re_triage`` consumes;
            ``tick.py`` already builds this list as ``awaiting_input_full``).
        approve_authors: authorized GitHub logins. Sourced from
            ``config.approve_authors()`` at the call site.
        pr_comments_fetcher: callable ``(repo, pr_num) -> list[dict]``
            returning PR comments. Each dict needs ``author.login``,
            ``createdAt``, ``body``. Exceptions are caught per-PR and the
            rule continues (fail-safe for transient gh outages).
    """
    authors = frozenset(approve_authors)

    for raw in awaiting_input:
        autonomy = _autonomy_of(raw.get("labels", []))
        if autonomy not in _TARGET_AUTONOMY_LEVELS:
            continue

        parsed = issue_mod.parse_body(raw.get("body", ""))
        last_seen = issue_mod.get_last_approve_seen_comment(parsed)

        issue_comments = raw.get("comments") or []

        # Source 1: /approve on the issue itself.
        hit = _latest_approve(issue_comments, authors, last_seen)
        best_hit: tuple[str, str] | None = hit
        best_source: str | None = "issue" if hit else None

        # Source 2: /approve on each linked PR.
        pr_urls = issue_mod.extract_pr_urls(parsed, comments=issue_comments)
        for (repo, pr_num) in pr_urls:
            try:
                pr_comments = pr_comments_fetcher(repo, pr_num) or []
            except Exception:
                continue  # fail-safe per-PR
            pr_hit = _latest_approve(pr_comments, authors, last_seen)
            if pr_hit and (best_hit is None or pr_hit[0] > best_hit[0]):
                best_hit = pr_hit
                best_source = f"pr:{repo}#{pr_num}"

        if best_hit is not None:
            created, login = best_hit
            return [
                RedispatchOnApproveAction(
                    issue_num=raw["number"],
                    new_comment_marker=created,
                    source=best_source or "issue",
                    approver=login,
                )
            ]

        # Source 3 (workspace#1500): the wfm:plan-approved label. Only a
        # fallback — a fresh /approve comment (Sources 1/2) wins because it
        # carries a real timestamp marker. The label has no createdAt, so we
        # emit an empty marker and rely on the apply layer consuming the label
        # for idempotency. The label is consumed even on the comment path (the
        # apply layer always strips it when present), so the "comment + label
        # both present" case can't re-fire as a label redispatch next tick.
        label_names = {
            lbl.get("name", "") for lbl in raw.get("labels", [])
        }
        if _PLAN_APPROVED_LABEL in label_names:
            return [
                RedispatchOnApproveAction(
                    issue_num=raw["number"],
                    new_comment_marker="",
                    source="label",
                    approver=f"(label:{_PLAN_APPROVED_LABEL})",
                )
            ]
    return []
