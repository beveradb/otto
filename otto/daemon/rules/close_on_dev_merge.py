"""Rule: auto-close a tracking issue whose fix shipped to ``dev`` but whose
worker never reached ``otto complete`` (workspace#1423).

Part of the workspace#1417 autonomy-posture redesign (§3C). The
belt-and-suspenders backstop for the remaining zombie-issue edge: a fix that
merged to ``dev`` AND was validated there (``otto validate`` posted the
``<!-- wfm:dev-validated -->`` marker) but whose issue sits ``in-progress`` /
``awaiting-input`` forever because the worker crashed, the PR was merged
manually, or the error-monitor merged it — i.e. ``otto complete`` (the normal
close path) never ran.

Why this is needed: ``Closes #N`` only auto-closes on merge to the **default
branch** (``main``). Product PRs merge to ``dev`` first, and the eventual
``dev → main`` release is a batch merge that drops the per-PR close-keyword. So
the GitHub-native auto-close never fires for a dev-shipped fix. The #1417
keystone (workers reach ``otto complete``) + the error-monitor→``full`` change
already close most issues; this rule covers the residual edge.

The rule is deterministic — no LLM. For each open ``in-progress`` /
``awaiting-input`` candidate it confirms, via injected fetchers:

1. the issue is still OPEN and still in one of those two states (authoritative
   re-check off the full view, not just the list summary);
2. it has NOT already been auto-closed by this rule (the ``CLOSE_AUDIT_MARKER``
   dedup comment is absent) — belt-and-suspenders across a close/reopen, on top
   of the CLOSED-state skip above;
3. the ``<!-- wfm:dev-validated -->`` marker is present (in the body or any
   comment) — **absent → leave open** (``/wfm-review`` then flags it as
   merged-but-not-validated, a terminal-state violation);
4. at least one linked PR is referenced — discovered from the
   ``## Repos affected`` section + a scan of the **dev-validation evidence
   comment(s) only** (not arbitrary comment prose, which could mention an
   unrelated already-merged PR and drive a premature close) — **zero PRs →
   leave open** (never close a fix-less issue);
5. **every** referenced PR is ``MERGED`` — any non-``MERGED`` (open, or a
   transient ``gh`` error surfacing as ``None``) → leave open; the next tick
   retries.

Only when all five hold does it emit a ``CloseOnDevMergeAction``; the apply
layer runs the ``otto complete`` close path (tick boxes, flip state → ``done``,
``gh issue close`` with the audit comment) with its own final re-check.

Purity: ``issue_fetcher`` / ``pr_state_fetcher`` are injected by ``tick.py`` so
the rule has no ``gh`` / filesystem dependency and is fully unit-testable. Any
fetcher exception is caught per-issue and that candidate is skipped — a
transient ``gh`` outage must never crash the tick nor wrongly close an issue;
the next tick retries.

Known limitation (documented, conservative-safe): PRs are discovered from the
issue body + comment text. A PR whose URL never appears there — e.g. a
``Closes #N`` reference that is only a GitHub *timeline* cross-ref, never an
IssueComment (cf. the paused-worker-PR-only-in-transcript footgun) — is not
discovered, so the rule leaves the issue open. That is the safe default; the
keystone + error-monitor→``full`` cover the common path and ``/wfm-review``
surfaces whatever this backstop can't close.
"""
from __future__ import annotations

from typing import Callable

from otto import issue as issue_mod
from otto.commands.validate import DEV_VALIDATED_MARKER
from otto.config import LABEL_PREFIX, WORKSPACE_REPO
from otto.daemon.actions import CloseOnDevMergeAction

# Hidden, stable token the apply layer stamps into its close audit comment so
# this rule (and any other VM's daemon) can detect a prior auto-close and skip.
# The CLOSED-state check is the primary dedup; this is the across-reopen
# backstop.
CLOSE_AUDIT_MARKER = f"<!-- {LABEL_PREFIX}close-on-dev-merge -->"

# The two open states a backstop-eligible issue can be in. ``done`` is already
# terminal; ``backlog`` / ``needs-triage`` / ``gated`` have their own handling.
_IN_SCOPE_STATES = frozenset({"in-progress", "awaiting-input"})

# Owner prefix for turning a discovered ``(repo_short, num)`` into the
# ``owner/repo`` slug ``gh pr view`` needs. Derived from WORKSPACE_REPO so a
# fork / rename only has to change one constant.
_OWNER = WORKSPACE_REPO.split("/", 1)[0]


def _label_names(labels: list[dict]) -> set[str]:
    return {
        lab.get("name") for lab in (labels or [])
        if isinstance(lab, dict) and lab.get("name")
    }


def _has_marker(text: str) -> bool:
    return DEV_VALIDATED_MARKER in (text or "")


def decide(
    *,
    candidate_issues: list[dict],
    issue_fetcher: Callable[[int], dict],
    pr_state_fetcher: Callable[[str, int], str | None],
    now: float | None = None,  # accepted for signature parity; unused
) -> list[CloseOnDevMergeAction]:
    """Pure-function rule. One action per eligible issue.

    Args:
        candidate_issues: ``gh issue_list`` summaries for the open
            ``in-progress`` ∪ ``awaiting-input`` pools. Each carries at least
            ``number`` + ``labels``. tick.py already fetches both pools every
            tick, so no extra ``issue_list`` call is needed.
        issue_fetcher: ``(issue_num) -> {"state", "labels", "body",
            "comments"}`` (the ``gh issue view --json`` shape). ``comments``
            items carry ``author.login`` + ``createdAt`` + ``body`` + ``url``.
            Exceptions are caught per-issue (fail-safe).
        pr_state_fetcher: ``(full_repo, pr_num) -> "MERGED"|"OPEN"|... | None``
            where ``full_repo`` is ``owner/repo``. ``None`` (or an exception)
            means the PR state is unavailable → treated as not-merged so the
            issue stays open and the next tick retries.
        now: unused; accepted for parity with the other timed rules.
    """
    actions: list[CloseOnDevMergeAction] = []

    for summary in candidate_issues:
        try:
            num = int(summary.get("number"))
        except (TypeError, ValueError):
            continue

        # Cheap pre-filter on the summary labels — short-circuit before any
        # network call for anything tick.py over-supplied or that raced out of
        # scope. tick.py only feeds the two in-scope pools, but re-check so the
        # rule is correct in isolation too.
        if issue_mod.get_state(summary.get("labels", [])) not in _IN_SCOPE_STATES:
            continue

        try:
            raw = issue_fetcher(num)
        except Exception:
            continue  # fail-safe — next tick retries

        # (1) Still OPEN? A CLOSED issue is the primary multi-VM-safe dedup
        # (the apply layer closes it, so a second pass sees CLOSED and skips).
        if (raw.get("state") or "").upper() == "CLOSED":
            continue

        # (1, cont.) Authoritative state re-check — the list summary may be
        # stale (label flipped between list + view).
        labels = raw.get("labels") or []
        if issue_mod.get_state(labels) not in _IN_SCOPE_STATES:
            continue

        body = raw.get("body", "") or ""
        comments = raw.get("comments") or []

        # (2) Already auto-closed by this rule? The audit-comment marker is the
        # across-reopen dedup on top of the CLOSED-state skip.
        if any(CLOSE_AUDIT_MARKER in (c.get("body", "") or "") for c in comments):
            continue

        # (3) dev-validated marker present (body or any comment)? Absent →
        # leave open (the whole point of the marker — "validated" not just
        # "merged"). Capture the marker comment's URL for the audit record.
        marker_url = ""
        marker_present = _has_marker(body)
        for c in comments:
            if _has_marker(c.get("body", "") or ""):
                marker_present = True
                marker_url = c.get("url", "") or marker_url
                break
        if not marker_present:
            continue

        # (4) Discover referenced PRs. The PRs we TRUST are those in the
        # structured ``## Repos affected`` section + the worker's own
        # dev-validation evidence comment(s) — deliberately NOT every comment.
        # Arbitrary comment prose can mention an unrelated already-merged PR
        # ("see also backend#800"), which ``extract_pr_urls`` would treat
        # identically to a fix PR and could drive a premature close (the stray
        # ref is merged, so it never blocks and can be the only PR found when
        # the real fix PR isn't discoverable). Restricting the comment scan to
        # marker-bearing comments keeps the backstop working — the validate
        # evidence carries the PR link per the per-type validation bar — while
        # excluding stray references. Zero PRs → never close a fix-less issue.
        parsed = issue_mod.parse_body(body)
        validated_comments = [
            c for c in comments if _has_marker(c.get("body", "") or "")
        ]
        pr_refs = issue_mod.extract_pr_urls(parsed, comments=validated_comments)
        if not pr_refs:
            continue

        # (5) Every referenced PR MERGED? Any non-MERGED (open, or a transient
        # error surfaced as None) → leave open; next tick retries.
        all_merged = True
        merged_refs: list[str] = []
        for repo_short, pr_num in pr_refs:
            full_repo = f"{_OWNER}/{repo_short}"
            try:
                pr_state = pr_state_fetcher(full_repo, pr_num)
            except Exception:
                pr_state = None
            if (pr_state or "").upper() != "MERGED":
                all_merged = False
                break
            merged_refs.append(f"{repo_short}#{pr_num}")
        if not all_merged:
            continue

        actions.append(CloseOnDevMergeAction(
            issue_num=num,
            merged_pr_refs=tuple(merged_refs),
            validated_marker_url=marker_url,
        ))

    return actions
