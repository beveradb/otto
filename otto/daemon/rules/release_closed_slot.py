"""Rule: free a worker slot whose tracking issue is already CLOSED on GitHub.

Workspace#1119. Two well-understood paths leave a slot pointing at a
closed issue:

* A worker shipped its PR(s) and the issue closed via the
  ``Closes #N`` keyword, but the worker's ``otto complete`` call was
  blocked by the auto-mode classifier or the worker process exited
  before reaching it (workspace#1060 was the canonical case — 5.5
  days of slot wastage).
* Alice uses a worker pane manually (``wfm:claimed-by:alice-manual``
  on the issue), closes the issue elsewhere, and never runs
  ``otto release`` (workspace#1040).

Both cases leave ``active_workers[slot]`` populated, which makes
``dispatch_to_idle`` treat the slot as busy and ``recycle_idle`` skip
it. The daemon ticks forever with ``action_count=0`` while the backlog
grows. This rule is the structural fix: every tick, for each slot
whose ``active_workers`` entry points at a known-CLOSED issue, emit
a ``ReleaseClosedSlotAction``.

Inverse of ``detect_stale_in_progress``: that rule fires when the GH
``wfm:state:in-progress`` label is set but no slot owns the issue (and
deliberately *pushes* rather than auto-remediating, because the slot
might still be running and we don't want to duplicate work). The
CLOSED-issue case has the opposite risk profile — the issue is already
closed, so the worker has nothing to do; auto-release is strictly
safer than spamming Alice.

Caller-fetched closed_issue_info. Keeping the rule pure means the
caller (``tick.py``) is responsible for the GH lookups. The caller
iterates ``state.active_workers`` for non-null entries, calls
``gh.issue_view(num, repo=WORKSPACE_REPO, fields=("state", "closedAt"))``
for each unique issue_num, and populates ``closed_issue_info:
dict[int, str]`` with ``{issue_num: closedAt}`` only for entries the
API confirmed as CLOSED. Open issues and lookup failures are simply
absent from the map — the rule treats both as "do nothing", which
gives us the fail-safe retry-on-next-tick behaviour AC#1(d) requires
with no special-casing in the rule.
"""
from __future__ import annotations

import datetime
import time as _time

from otto.daemon.actions import ReleaseClosedSlotAction

WORKER_SLOTS = ("A", "B", "C")


def _parse_iso_to_epoch(ts: str) -> float | None:
    if not ts:
        return None
    try:
        normalised = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (ValueError, TypeError):
        return None


def decide(
    *,
    state: dict,
    closed_issue_info: dict[int, str],
    now: float | None = None,
) -> list[ReleaseClosedSlotAction]:
    """Pure-function rule. Returns one action per slot whose
    ``active_workers[slot]["issue_num"]`` is present in
    ``closed_issue_info``.

    Args:
        state: ``otto.state.load()`` snapshot. Reads ``active_workers``.
        closed_issue_info: ``{issue_num: closedAt ISO-8601 ("...Z")}``.
            Only contains issues the caller has confirmed CLOSED. Open
            issues and failed lookups MUST be absent.
        now: POSIX epoch seconds, defaults to ``time.time()``. Tests
            pin this for deterministic elapsed values.

    Returns: ``list[ReleaseClosedSlotAction]`` sorted by slot.
    """
    if now is None:
        now = _time.time()

    active = state.get("active_workers") or {}
    actions: list[ReleaseClosedSlotAction] = []

    for slot in WORKER_SLOTS:
        worker = active.get(slot)
        if worker is None:
            continue
        try:
            issue_num = int(worker.get("issue_num"))
        except (TypeError, ValueError):
            continue  # malformed entry — skip defensively
        closed_at = closed_issue_info.get(issue_num)
        if closed_at is None:
            continue  # open OR lookup-failed; either way: no action

        closed_at_epoch = _parse_iso_to_epoch(closed_at)
        if closed_at_epoch is None:
            elapsed_s = 0  # malformed timestamp — still release, just no metric
        else:
            elapsed_s = max(0, int(now - closed_at_epoch))

        actions.append(ReleaseClosedSlotAction(
            slot=slot,
            closed_issue_num=issue_num,
            closed_at=closed_at,
            elapsed_since_close_s=elapsed_s,
        ))

    return actions
