"""Shared helpers for the two pr_conflict rules (workspace#751 / workspace#944).

Two daemon rules detect worker PRs blocked on merge conflicts:

* ``pr_conflict_block`` (workspace#751) — transcript axis. Active worker
  polling ``gh pr merge --auto`` on a PR whose ``mergeStateStatus`` flipped
  to ``DIRTY`` / ``BEHIND`` (or ``mergeable`` to ``CONFLICTING``).
* ``pr_conflict_open_prs`` (workspace#944) — GH-state axis. Open worker
  PR is DIRTY regardless of whether a worker is actively polling it.

They share the GH state predicate, the ISO-8601 parser, and the freshness
threshold. Centralising those here keeps the rules' diff small and makes
future invariants (e.g. adding ``UNSTABLE`` to the conflict set) one-line
changes rather than two-file edits.
"""
from __future__ import annotations

import datetime

# Statuses that mean "auto-merge will never fire without a manual rebase".
# DIRTY = merge conflict; BEHIND = out of sync with base. ``mergeable ==
# CONFLICTING`` is checked separately at the call site.
_CONFLICT_STATUSES = frozenset({"DIRTY", "BEHIND"})

# PR freshness guard. GitHub returns ``mergeable=UNKNOWN`` for a brief
# window after PR creation while it computes the merge state; we skip any
# PR younger than this to avoid emitting actions for transient UNKNOWN.
_PR_FRESHNESS_THRESHOLD_S = 120


def _parse_iso_z(value: str) -> float | None:
    """Parse a GitHub ISO-8601 (``...Z``) timestamp to epoch seconds.

    Returns ``None`` for empty / non-string / unparseable input so callers
    can use ``is None`` as the sentinel. fromisoformat below 3.11 doesn't
    grok the trailing ``Z`` so we substitute ``+00:00`` first.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        normalised = value.replace("Z", "+00:00")
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (TypeError, ValueError):
        return None


def _now_iso(ts: float) -> str:
    """Format epoch seconds as a GitHub-shape ISO-8601 string (``...Z``)."""
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat(
        timespec="seconds",
    ).replace("+00:00", "Z")


def is_conflict(*, merge_state_status: str | None, mergeable: str | None) -> bool:
    """True iff the PR is in a state where auto-merge can't fire without a rebase.

    The predicate matches the shipped rule's logic exactly:

    * ``mergeStateStatus in {DIRTY, BEHIND}`` — explicit conflict / out-of-sync.
    * ``mergeable == CONFLICTING`` — explicit conflicting state from the
      mergeable enum (GraphQL surfaces this independently of mergeStateStatus
      so we check both).

    ``BLOCKED`` is intentionally NOT a conflict — it usually means "waiting on
    required checks" which is the worker correctly waiting.
    """
    mss = (merge_state_status or "").upper()
    m = (mergeable or "").upper()
    return mss in _CONFLICT_STATUSES or m == "CONFLICTING"
