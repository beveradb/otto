"""Rule: mechanically disable auto-merge on a ``plan-review-required`` worker's
plan PR before CI can merge it ahead of plan review (workspace#1494).

This is the **mechanical (non-prompt) half** of the plan-review gate hardening.
The dispatch-time half lives in ``otto.autonomy._PLAN_REVIEW_PLAN_PR_MERGE``: a
``plan-review-required`` worker is told not to merge its plan PR (the open PR is
its pause artifact). That covers the *compliant* worker. This rule is the
backstop for a worker that enables ``--auto`` on its plan PR anyway — the daemon
strips the pending auto-merge so green CI can't land the plan before Alice
reviews it.

Eligibility (all required):

* The slot has an active worker (not ``manual``).
* The bound issue is OPEN and carries ``wfm:state:in-progress``.
* Its autonomy is **``plan-review-required``** (only — a ``pr-review-required``
  worker's *plan doc* is not gated; only its final implementation PR is, and
  that PR is governed by ``pr_review_auto_release``, not auto-merge).
* **No approval signal yet.** Approval = a non-bot ``/approve`` comment (issue
  or any discovered PR) OR the ``wfm:plan-approved`` label. If approved, the
  worker is legitimately about to merge — we must NOT strip its auto-merge.
* A plan PR is discoverable in the worker's JSONL transcript (reusing
  ``pr_conflict_block._extract_pr_refs``, the same proven discovery
  ``pr_review_auto_release`` uses) and is OPEN with ``autoMergeRequest`` set.

One action per eligible (open, auto-merge-enabled) plan PR.

**Honest framing.** This races CI (60 s tick vs a ~2–3 min docs-PR CI) and is
therefore *best-effort defense-in-depth*, not a hard guarantee. It is a
structural no-op on repos where auto-merge is disallowed (e.g. ``workspace`` —
``autoMergeRequest`` is always null there); its real reach is the auto-merge
vector on product-repo plan PRs. The *direct*-``gh pr merge`` vector (the actual
workspace#1475 incident, under the shared ``alice`` PAT) cannot be caught by
any daemon rule — change-1 prose is the defense there, and a PreToolUse hook is
escalated as the race-free follow-up.

Idempotency is structural: the apply layer turns auto-merge OFF, so the next
tick sees ``autoMergeRequest == null`` and re-emits nothing — no journal state.

Purity: ``issue_fetcher`` / ``pr_info_fetcher`` / ``pr_refs_extractor`` are
injected by ``tick.py`` so the rule has no ``gh`` / filesystem dependency and is
fully unit-testable. Any fetcher exception is caught and the affected slot/PR is
skipped — a transient ``gh`` outage must never crash the tick; the next tick
retries.
"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from otto import issue as issue_mod
from otto.config import state_label
from otto.daemon.actions import DisablePlanAutoMergeAction
# Reuse the proven transcript-based PR discovery (gated on an actively-polling
# `gh pr (view|checks|merge)` worker) and the /approve comment matcher so the
# approval semantics are byte-for-byte the same as redispatch_on_approve.
from otto.daemon.rules.pr_conflict_block import _extract_pr_refs
# workspace#1502 — the canonical `/approve` predicate + plan-approved label name
# now live in :mod:`otto.approval` (one source of truth, shared with the
# guard-plan-pr-merge hook). Import from there directly rather than re-deriving
# the literal / re-exporting through redispatch_on_approve.
from otto.approval import (
    PLAN_APPROVED_LABEL as _PLAN_APPROVED_LABEL,
    is_approve_comment as _is_approve,
)

WORKER_SLOTS = ("A", "B", "C")

_PLAN_REVIEW_AUTONOMY = "plan-review-required"
_IN_PROGRESS_LABEL = state_label("in-progress")


def _label_names(labels: list[dict]) -> set[str]:
    return {
        lab.get("name") for lab in (labels or [])
        if isinstance(lab, dict) and lab.get("name")
    }


def decide(
    *,
    state: dict,
    claude_dir: Path,
    approve_authors: tuple[str, ...],
    issue_fetcher: Callable[[int], dict],
    pr_info_fetcher: Callable[[str, int], dict | None],
    pr_refs_extractor: Callable[[Path], list[tuple[str, int]]] | None = None,
) -> list[DisablePlanAutoMergeAction]:
    """Pure-function rule. One action per eligible auto-merge-enabled plan PR.

    Args:
        state: ``otto.state.load()`` snapshot — reads ``active_workers``.
        claude_dir: dir holding ``<claude_session_uuid>.jsonl`` transcripts
            (``config.CLAUDE_PROJECT_DIR`` in production).
        approve_authors: human GitHub logins (``config.approve_authors()``);
            the allowlist whose ``/approve`` counts as approval.
        issue_fetcher: ``(issue_num) -> {"state", "labels", "comments"}``.
            ``comments`` items carry ``author.login`` + ``body`` (the
            ``gh issue view --json comments`` shape). Exceptions caught per-slot.
        pr_info_fetcher: ``(full_repo, pr_num) -> {"state", "autoMergeEnabled",
            "comments"} | None`` where ``full_repo`` is ``owner/repo``.
            ``autoMergeEnabled`` is a bool (``autoMergeRequest`` is not null).
            ``None`` (or an exception) means "PR info unavailable" → that PR is
            skipped.
        pr_refs_extractor: ``(jsonl_path) -> [(full_repo, pr_num), ...]``.
            Defaults to ``pr_conflict_block._extract_pr_refs``. Injected for
            tests.
    """
    if pr_refs_extractor is None:
        pr_refs_extractor = _extract_pr_refs

    authors = frozenset(approve_authors)
    active = state.get("active_workers") or {}
    actions: list[DisablePlanAutoMergeAction] = []

    for slot in WORKER_SLOTS:
        worker = active.get(slot)
        if not worker or worker.get("manual"):
            continue
        try:
            issue_num = int(worker.get("issue_num"))
        except (TypeError, ValueError):
            continue

        try:
            raw = issue_fetcher(issue_num)
        except Exception:
            continue  # fail-safe — next tick retries

        if (raw.get("state") or "").upper() == "CLOSED":
            continue

        labels = raw.get("labels") or []
        label_set = _label_names(labels)
        if _IN_PROGRESS_LABEL not in label_set:
            continue

        if issue_mod.get_autonomy(labels) != _PLAN_REVIEW_AUTONOMY:
            continue

        # Discover the worker's plan PR(s) from its transcript.
        uuid = worker.get("claude_session_uuid")
        pr_refs: list[tuple[str, int]] = []
        if uuid:
            try:
                pr_refs = list(pr_refs_extractor(claude_dir / f"{uuid}.jsonl"))
            except Exception:
                pr_refs = []
        if not pr_refs:
            continue

        # Gather PR info once per discovered ref: open + auto-merge state, and
        # comments (for the PR-thread /approve check).
        candidates: list[tuple[str, int]] = []
        pr_comments_all: list[dict] = []
        for (repo, pr_num) in pr_refs:
            try:
                info = pr_info_fetcher(repo, pr_num)
            except Exception:
                continue
            if not info:
                continue
            pr_comments_all.extend(info.get("comments") or [])
            if (info.get("state") or "").upper() != "OPEN":
                continue
            if info.get("autoMergeEnabled"):
                candidates.append((repo, pr_num))

        if not candidates:
            continue

        # Approval check LAST (after gathering PR comments) — if approved, the
        # worker is legitimately merging; leave auto-merge alone.
        if _PLAN_APPROVED_LABEL in label_set:
            continue
        issue_comments = raw.get("comments") or []
        if any(
            _is_approve(c, authors)
            for c in (issue_comments + pr_comments_all)
        ):
            continue

        for (repo, pr_num) in candidates:
            actions.append(DisablePlanAutoMergeAction(
                slot=slot,
                issue_num=issue_num,
                repo=repo,
                pr_num=pr_num,
            ))

    return actions
