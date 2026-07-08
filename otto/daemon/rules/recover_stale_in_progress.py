"""Rule: auto-recover an orphaned ``wfm:state:in-progress`` issue (workspace#1473).

The *healing* counterpart to ``detect_stale_in_progress`` (workspace#860),
which only *alerts a human*. That rule deliberately chose alert-over-remediate
out of fear of double-dispatching a worker that briefly looked idle — correct
**for the ambiguous case**. But there is an *unambiguous* sub-case where
auto-recovery is provably safe, and #1473 closes it:

An open issue carrying ``wfm:state:in-progress`` is auto-reset to ``backlog``
iff **all** of:

1. **No live slot owns it** — no ``state.active_workers[*]`` entry has
   ``issue_num == N`` (the ``_slot_holds_issue`` check ``detect_stale_in_progress``
   already uses). Guards against resetting an issue a worker is on.
2. **Continuously stale past the debounce window** ``min_stale_seconds``
   (default 600s, ``config.recover_stale_in_progress_min_seconds``). Tracked via
   a persisted ``first_seen_ts`` per issue in the daemon journal. Guards against
   a one-tick blip (state.json snapshot lag / SSH disconnect) making a live
   worker momentarily look idle and triggering a spurious reset.
3. **No OPEN PR references it** — PRs are discovered from **two** sources,
   merged + deduped: (a) the issue body's ``## Repos affected`` section +
   comments (``issue_mod.extract_pr_urls``), and (b) the GitHub
   **cross-reference timeline** (``xref_pr_fetcher``, workspace#1503) — PRs that
   reference the issue via a PR-body ``Refs #N`` / ``Closes #N`` (a
   ``CrossReferencedEvent``) but leave no comment and no ``Repos affected``
   entry (that stays a placeholder until ``otto complete``). Source (a) alone
   missed exactly this case and false-recovered the actively-worked #1494
   (open PR #1497 referenced it only via the PR body). Each discovered PR is
   queried via the injected ``pr_state_fetcher``. Any referenced PR ``OPEN``
   (a worker may still be shipping / a review is pending) → do NOT reset; leave
   it for ``detect_stale_in_progress`` to alert a human. ``MERGED`` / ``CLOSED``
   PRs do not block (work landed or was abandoned → re-dispatch is safe /
   desired). An unknown PR state (gh error → ``None`` / exception) — including a
   body-fetcher or xref-fetcher error — is treated as blocking → do not reset
   (fail-safe; next tick retries).
4. **Not being resolved by another rule this tick** — issues in
   ``exclude_issue_nums`` (``close_on_dev_merge``'s closing set) are skipped:
   closing wins over re-dispatching.
5. **Not externally claimed** — any ``wfm:claimed-by:*`` label means an external
   actor owns the issue (mirrors ``dispatch_to_idle._is_claimed`` /
   ``orphan_to_triage``); skip.
6. **In this VM's dispatch scope** — otto is multi-VM (per-engineer daemons), and
   each daemon only sees its OWN ``state.active_workers``. An issue actively held
   by another VM's worker would look "orphaned" to this VM (the label carries no
   owning-VM marker). So recovery is gated to the issue's *dispatch owner*: this
   VM only recovers an issue whose ``wfm:assignee:*`` value is in
   ``recoverable_assignees`` (= ``frozenset(_engineer.assignee_scope())``,
   computed by ``tick.py``: ``(engineer, "any")`` on the default VM,
   ``(engineer,)`` on a non-default VM). The issue's assignee is resolved
   ``get_assignee(labels) or "any"`` — exactly the convention
   ``dispatch_to_idle`` uses, so a no-assignee-label issue maps to ``any`` and is
   owned by the default VM. This is the load-bearing multi-VM guard:
   ``release_idle_in_terminal_state`` /
   ``pr_review_auto_release`` are inherently local (they iterate local slots) and
   ``close_on_dev_merge`` only acts on globally-done issues, but this rule acts on
   "no LOCAL slot", which is only safe when this VM is the issue's sole dispatcher.

Capped at ``cap`` recoveries per tick (default 1, matching ``orphan_to_triage``):
a predicate bug can't mass-reset in-flight work; the operator gets a window to
spot a misfire in ``runtime/log.jsonl`` and pause the daemon. Capped-but-eligible
orphans stay tracked + ``managed`` for the next tick.

Purity: ``issue_body_fetcher`` (for PR discovery) and ``pr_state_fetcher`` are
injected by ``tick.py`` so the rule has no ``gh`` / filesystem dependency and is
fully unit-testable. ``now`` is injected so the debounce clock is deterministic.
Every fetcher exception is caught per-issue (fail-safe) — a transient ``gh``
outage must never crash the tick nor wrongly reset an issue.

**Cost control.** The expensive PR discovery (one ``gh issue view`` + one
``gh api graphql`` timeline query + one ``gh pr view`` per referenced PR) runs
**only** for candidates that already passed gates 1, 4, 5 AND are past the
debounce window. Within-debounce candidates only have their clock recorded — no
gh calls. On a healthy system the past-debounce-orphan set is empty every tick,
so steady-state gh cost is zero.

Returns ``(actions, current_detail, managed_nums)``:

* ``actions`` — up to ``cap`` ``RecoverStaleInProgressAction``.
* ``current_detail`` — the journal list ``tick.py`` persists: one
  ``{issue_num, first_seen_at, first_seen_ts}`` dict per still-stale candidate
  whose clock should carry forward (within-debounce, capped-eligible, AND
  ambiguous-open-PR — kept so a later PR-merge recovers promptly). Issues that
  recovered this tick or left the stale set drop out automatically, re-arming
  the debounce.
* ``managed_nums`` — issue-nums the recover rule is shepherding toward auto-heal
  (recovered this tick + within-debounce + capped-eligible). ``tick.py`` feeds
  these into ``detect_stale_in_progress``'s ``exclude_issue_nums`` so the daemon
  never *both* auto-heals (or is about to) AND fires a "stale, investigate" push
  for the same issue. Confirmed-ambiguous orphans (open PR / unknown PR state,
  past debounce) are deliberately **excluded** from ``managed_nums`` so they DO
  flow to ``detect_stale_in_progress`` — those are the genuine human-attention
  cases.
"""
from __future__ import annotations

import datetime
from typing import Callable

from otto import issue as issue_mod
from otto.config import LABEL_PREFIX, WORKSPACE_REPO
from otto.daemon.actions import RecoverStaleInProgressAction

_OWNER = WORKSPACE_REPO.split("/", 1)[0]
_CLAIMED_BY_PREFIX = f"{LABEL_PREFIX}claimed-by:"


def _slot_holds_issue(active_workers: dict, issue_num: int) -> bool:
    for w in (active_workers or {}).values():
        if w is None:
            continue
        if w.get("issue_num") == issue_num:
            return True
    return False


def _is_claimed(labels: list[dict]) -> bool:
    for lbl in labels or []:
        if (lbl.get("name") or "").startswith(_CLAIMED_BY_PREFIX):
            return True
    return False


def _iso_z(now: float) -> str:
    return (
        datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def decide(
    *,
    state: dict,
    in_progress_issues: list[dict],
    issue_body_fetcher: Callable[[int], dict],
    pr_state_fetcher: Callable[[str, int], str | None],
    xref_pr_fetcher: Callable[[int], list[tuple[str, int]]],
    recoverable_assignees: frozenset[str],
    previously_detail: list[dict] | None = None,
    exclude_issue_nums: set[int] | None = None,
    min_stale_seconds: int = 600,
    cap: int = 1,
    now: float | None = None,
) -> tuple[list[RecoverStaleInProgressAction], list[dict], set[int]]:
    """Pure-function rule. See the module docstring for the full contract.

    ``recoverable_assignees`` is the set of ``wfm:assignee:*`` values this VM is
    the dispatch owner for (= ``frozenset(_engineer.assignee_scope())``) — gate 6,
    the multi-VM guard. An issue's assignee is resolved ``get_assignee(labels) or
    "any"``, mirroring ``dispatch_to_idle``.
    """
    if now is None:
        import time as _time
        now = _time.time()

    previously_detail = previously_detail or []
    exclude_issue_nums = exclude_issue_nums or set()
    active_workers = state.get("active_workers", {}) or {}

    # Rehydrate the per-issue debounce clock from the journal.
    prev_first_seen: dict[int, float] = {}
    prev_first_seen_at: dict[int, str] = {}
    for d in previously_detail:
        try:
            n = int(d["issue_num"])
        except (KeyError, ValueError, TypeError):
            continue
        ts = d.get("first_seen_ts")
        if isinstance(ts, (int, float)):
            prev_first_seen[n] = float(ts)
            prev_first_seen_at[n] = str(d.get("first_seen_at") or "")

    # Pass 1 — classify every in-progress issue into stale candidates and
    # establish/carry the clock. No gh calls here.
    candidates: list[dict] = []  # {num, title, first_seen_ts, first_seen_at, age}
    for issue in in_progress_issues:
        try:
            num = int(issue["number"])
        except (KeyError, ValueError, TypeError):
            continue
        labels = issue.get("labels", []) or []
        if _slot_holds_issue(active_workers, num):
            continue  # gate 1 — a live slot owns it → not stale, drop clock
        if num in exclude_issue_nums:
            continue  # gate 4 — another rule is resolving it this tick
        if _is_claimed(labels):
            continue  # gate 5 — external actor owns it
        if (issue_mod.get_assignee(labels) or "any") not in recoverable_assignees:
            continue  # gate 6 — another VM is this issue's dispatch owner

        first_seen_ts = prev_first_seen.get(num, now)
        first_seen_at = prev_first_seen_at.get(num) or _iso_z(now)
        candidates.append({
            "num": num,
            "title": str(issue.get("title") or ""),
            "first_seen_ts": first_seen_ts,
            "first_seen_at": first_seen_at,
            "age": int(now - first_seen_ts),
        })

    # Pass 2 — for past-debounce candidates, run the PR-state gate (gate 3) and
    # emit recoveries up to the cap. Longest-stale-first for a stable, sensible
    # priority (ties broken by issue number).
    actions: list[RecoverStaleInProgressAction] = []
    current_detail: list[dict] = []
    managed_nums: set[int] = set()

    candidates.sort(key=lambda c: (c["first_seen_ts"], c["num"]))

    for c in candidates:
        num = c["num"]

        # Within debounce → just keep the clock; optimistically managed.
        if c["age"] < min_stale_seconds:
            current_detail.append(_detail_dict(c))
            managed_nums.add(num)
            continue

        # Past debounce → discover PRs and classify. Fail-safe on any fetcher
        # error: keep the clock, do NOT manage (so detect_stale can push), retry.
        pr_state = _classify_prs(
            num, issue_body_fetcher, pr_state_fetcher, xref_pr_fetcher
        )
        if pr_state is None:
            # Blocked: an OPEN PR, or an unknown PR state. Ambiguous → leave for
            # detect_stale_in_progress to alert a human. Keep the clock so a
            # later PR-merge recovers promptly without re-waiting the debounce.
            current_detail.append(_detail_dict(c))
            continue

        # Safe to recover. ``pr_state`` is the tuple of dropped (merged/closed)
        # PR refs. Subject to the per-tick cap.
        if len(actions) >= cap:
            # Eligible but capped → stay tracked + managed (self-healing → the
            # daemon will recover it next tick; no human push in the meantime).
            current_detail.append(_detail_dict(c))
            managed_nums.add(num)
            continue

        actions.append(RecoverStaleInProgressAction(
            issue_num=num,
            issue_title=c["title"],
            stale_seconds=c["age"],
            dropped_pr_refs=pr_state,
        ))
        managed_nums.add(num)
        # Recovered → drops from current_detail (relabel moves it out of
        # in-progress; structural dedup re-arms the debounce for a future
        # re-stale).

    return actions, current_detail, managed_nums


def _detail_dict(c: dict) -> dict:
    return {
        "issue_num": c["num"],
        "first_seen_at": c["first_seen_at"],
        "first_seen_ts": c["first_seen_ts"],
    }


def _classify_prs(
    num: int,
    issue_body_fetcher: Callable[[int], dict],
    pr_state_fetcher: Callable[[str, int], str | None],
    xref_pr_fetcher: Callable[[int], list[tuple[str, int]]],
) -> tuple[str, ...] | None:
    """Return the tuple of dropped (MERGED/CLOSED) PR refs if the issue is safe
    to recover, or ``None`` if it is blocked (any OPEN PR, or any unknown PR
    state — including a body / xref / PR fetcher error, the fail-safe).

    An issue with no referenced PRs returns ``()`` (safe — nothing in flight).

    PRs are discovered from **two** sources, merged + deduped:

    1. The issue body's ``## Repos affected`` section + comment URLs
       (``issue_mod.extract_pr_urls``).
    2. The GitHub **cross-reference timeline** (``xref_pr_fetcher``,
       workspace#1503) — PRs that reference the issue via a PR-body
       ``Refs #N`` / ``Closes #N`` (a ``CrossReferencedEvent``) but leave **no
       comment** and **no ``Repos affected`` entry** (that stays a placeholder
       until ``otto complete``). Source 1 alone misses these, which
       false-recovered the actively-worked #1494 (open PR #1497 referenced it
       only via the PR body). This also catches cross-repo PRs (e.g. a backend
       PR closing ``acme/workspace#N``).

    All discovered refs are classified uniformly via ``pr_state_fetcher`` so the
    OPEN→block / MERGED|CLOSED→drop / unknown→fail-safe decision lives in one
    place. Both fetchers' exceptions fail safe → ``None`` (do not recover).
    """
    try:
        raw = issue_body_fetcher(num)
    except Exception:
        return None  # can't even discover PRs → fail-safe, do not recover
    parsed = issue_mod.parse_body(raw.get("body", "") or "")
    comments = raw.get("comments") or []
    pr_refs = issue_mod.extract_pr_urls(parsed, comments=comments)

    # workspace#1503 — also discover PRs that reference the issue ONLY via the
    # cross-reference timeline. Fail-safe: if we can't fetch the timeline we
    # can't prove no open PR exists, so do not recover.
    try:
        xref_refs = xref_pr_fetcher(num)
    except Exception:
        return None

    seen = set(pr_refs)
    merged_refs = list(pr_refs)
    for ref in xref_refs or []:
        if ref not in seen:
            seen.add(ref)
            merged_refs.append(ref)

    dropped: list[str] = []
    for repo_short, pr_num in merged_refs:
        full_repo = f"{_OWNER}/{repo_short}"
        try:
            pr_state = pr_state_fetcher(full_repo, pr_num)
        except Exception:
            return None  # unknown → fail-safe
        st = (pr_state or "").upper()
        if st == "OPEN":
            return None  # a worker may still be shipping → blocked
        if st not in ("MERGED", "CLOSED"):
            return None  # unknown / transient → fail-safe; next tick retries
        dropped.append(f"{repo_short}#{pr_num}")

    return tuple(dropped)
