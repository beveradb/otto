"""Rule: open issues labelled ``wfm:state:in-progress`` with no live slot owning them.

Workspace#860 (decomposed from workspace#744 root cause #4). The
``in-progress`` label is supposed to mean "slot X is actively working
on this." It's set when ``dispatch_to_idle`` claims a slot for an
issue, and cleared when ``otto complete`` closes the issue (which also
removes the label automatically since the issue itself closes).

There's a class of paths where the label can get stuck WITHOUT a
matching ``state.active_workers[slot] == {issue_num: N, ...}`` entry:

* ``otto release --force`` clears ``active_workers[slot]`` but does
  NOT touch the issue's GH labels — by design, since the operator
  may want to re-dispatch the same issue manually. If they don't,
  the label dangles.
* A worker process dies (OOM, kernel kill, segfault) before
  ``otto complete`` runs. The state.json clear-on-complete path is
  skipped; only the GH label remains.
* A panic mid-archive_and_clear leaves state.json updated but the
  GH label flip didn't land.

In all three cases the issue sits with ``wfm:state:in-progress`` and
no live slot. ``dispatch_to_idle.decide()`` doesn't see it (it only
queries ``wfm:state:backlog``) so the daemon never re-picks-up the
work. From Alice's GH issue list it looks like work in flight; from
state.json it looks like nothing's happening. Reference incident:
workspace#744 — pane C was force-released off #722 and the daemon
silently re-dispatched the same #722 to pane B on the next tick (the
manager LLM had relabeled the issue back to backlog meanwhile, but
the same class of stuck label is the underlying cause).

The fix is to surface the inconsistency as a structural error rather
than auto-remediating. Auto-flipping ``in-progress`` → ``backlog``
risks duplicating work if the original worker is in fact still
running (e.g. an SSH disconnect made it look idle for one tick).
A push tells Alice exactly what to do without the daemon making
the judgment call.

Dedup: per issue number. ``previously_pushed_issue_nums`` carries
the set of issue numbers we've already pushed about. Each tick
recomputes the set of currently-stale issue numbers; we push only
for the *new* ones. When an issue exits the stale set (label
removed by Alice, or a slot picks it up) it leaves
``previously_pushed_issue_nums`` automatically, so a future re-stale
of the same issue re-fires.

Pure-function decide() — no side effects. Caller fetches the
``in_progress_issues`` list (typically via ``gh.issue_list(labels=
['wfm:state:in-progress'])``) and persists the returned dedup set
across ticks.
"""
from __future__ import annotations

from otto.daemon.actions import StaleInProgressPushAction


def _slot_holds_issue(active_workers: dict, issue_num: int) -> bool:
    for w in (active_workers or {}).values():
        if w is None:
            continue
        if w.get("issue_num") == issue_num:
            return True
    return False


def decide(
    *,
    state: dict,
    in_progress_issues: list[dict],
    previously_pushed_issue_nums: set[int] | None = None,
    exclude_issue_nums: set[int] | None = None,
) -> tuple[list[StaleInProgressPushAction], set[int]]:
    """Returns ``(actions, current_pushed_issue_nums)``.

    ``actions`` contains one ``StaleInProgressPushAction`` per
    newly-detected stale issue (i.e. not already in
    ``previously_pushed_issue_nums``).

    ``exclude_issue_nums`` (workspace#1423) are issue numbers another rule is
    *resolving* this same tick — currently ``close_on_dev_merge``, which closes
    a dev-shipped+validated issue. Such an issue is in exactly the stale state
    this rule detects (``in-progress`` label, no live slot), so without the
    exclusion the daemon would push Alice a "stale, investigate" alert for an
    issue it is simultaneously auto-closing. Excluded issues are treated as not
    stale (skipped entirely, and not added to the persisted dedup set).

    ``current_pushed_issue_nums`` is the set the caller persists for
    the next tick's dedup. It's the intersection of the
    currently-stale set and (previously_pushed ∪ newly_pushed) — i.e.
    issues that are still stale AND we've alerted on. Issues that
    transitioned out of stale (label removed, or a slot now holds
    them) drop out of the set automatically, which re-arms the dedup
    for a future re-stale of the same issue.
    """
    previously_pushed_issue_nums = previously_pushed_issue_nums or set()
    exclude_issue_nums = exclude_issue_nums or set()
    active_workers = state.get("active_workers", {}) or {}

    currently_stale_nums: set[int] = set()
    stale_issues_by_num: dict[int, dict] = {}
    for issue in in_progress_issues:
        try:
            num = int(issue["number"])
        except (KeyError, ValueError, TypeError):
            continue
        if _slot_holds_issue(active_workers, num):
            continue  # slot owns it — not stale
        if num in exclude_issue_nums:
            continue  # another rule is resolving it this tick (workspace#1423)
        currently_stale_nums.add(num)
        stale_issues_by_num[num] = issue

    new_stale_nums = currently_stale_nums - previously_pushed_issue_nums
    actions = [
        StaleInProgressPushAction(
            issue_num=num,
            issue_title=str(stale_issues_by_num[num].get("title") or ""),
        )
        for num in sorted(new_stale_nums)
    ]
    # The persisted set is the intersection of currently-stale with
    # (already-pushed ∪ newly-pushed). Issues that exited the stale
    # set drop out automatically.
    current_pushed = currently_stale_nums & (
        previously_pushed_issue_nums | new_stale_nums
    )
    return actions, current_pushed
