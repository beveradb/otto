"""Rule: idle non-ghost non-manual pane + highest-priority queued issue → DispatchAction.

Issue #149 — the queue is now a *composite* of two queues:

- ``backlog`` (``wfm:state:backlog``) — implementation work ready to dispatch.
- ``needs_triage_q`` (``wfm:state:needs-triage``) — items that need the worker
  triage flow before they become implementation work.

Both feed the same dispatch path. The kickoff template + post-dispatch label
flip is chosen at apply time by inspecting the issue's current state label
(see ``apply.apply_dispatch``).

**Tiebreak: backlog beats needs-triage at equal priority.** We add 0.5 to the
priority rank of triage items, which shifts a same-priority triage item below
its backlog peer but still keeps a p0 triage item ahead of a p2 backlog item
(0 + 0.5 = 0.5 < 2). Created-at breaks ties within the same effective rank.

Cap: at most one dispatch per tick. Multiple idle panes get filled across
successive ticks rather than in one burst — keeps GH API pressure predictable
and prevents a stale state.json snapshot from claiming multiple slots wrongly.

**workspace#331 / workspace#359 — WFM-self routing (historical).** Issues
labelled ``wfm:scope:wfm-self`` modify the otto runtime itself (daemon code,
``otto-vm`` Pulumi, ``/etc/wfm/``, secret rotation, etc.). workspace#331
introduced a dispatch refusal on tmux (VM) backends out of fear that a
worker doing ``pulumi up`` against the otto-vm stack would take its own
runtime down mid-execution. workspace#359 removed that refusal: VM workers
now pick up wfm-self issues just like any other type. The label remains as
informational metadata, but no longer gates dispatch. The infra changes
that made this safe: SSH+tmux access via Cloudflare Tunnel for sub-minute
recovery, web UI live monitoring, ``otto vm update`` CLI for one-command
redeploy, and (workspace#358) auto-update closes the loop fully. Workers
picking up a wfm-self issue should still avoid running ``pulumi up``
against the otto-vm stack from within the VM (would destroy/recreate the
worker's own runtime); ``pulumi preview`` for read-only validation is
fine, and auto-update / a laptop-side ``otto vm update`` deploys merged
changes.

**workspace#370 — claimed-by skip.** An issue carrying any
``wfm:claimed-by:*`` label is hidden from this rule regardless of state.
The label tells the daemon "an external actor (laptop orchestrator,
Alice's phone, a CI bot, another engineer's session) is about to ship
this — don't dispatch a VM worker to race it." Removing the label
re-eligibilises the issue on the next tick. Closed issues are already
filtered out at the GH-list layer in tick.py, so a claimer that ships
its PR + closes the issue needs no follow-up cleanup.

**workspace#615 — rate-limit-pause skip.** An issue carrying
``wfm:rate-limit-pause`` is held back from dispatch the same way as
claimed-by: a slot is currently riding out a Claude rate-limit cooldown
on this issue. The auto-resume rule clears the label after the reset
window elapses AND the rate-limit signal has cleared from the pane.

**Plan D PR-7 (workspace#722) — saturation handoff.** When the default
VM has no idle slots AND the queue contains ``wfm:assignee:any`` issues,
the rule emits ``RelabelAnyToPeerAction`` to hand the issue off to the
next untried peer (alphabetical order, stamp ``wfm:any-rebalance:tried-
<peer>`` so we don't loop). When every peer has been tried, the rule
emits ``ParkSaturationAction`` once per issue (idempotent — won't
re-park an issue already carrying ``wfm:state:stuck-on-saturation``).
Non-default VMs never enter this branch — only the default VM resolves
the team's ``any`` queue.

**workspace#849 — pre-dispatch rate-limit admission gate.** When the
caller passes ``seven_day_utilization`` and the value is at/above
``rate_limit_threshold`` (default 85%), the rule emits a
``SuppressedRateLimitDispatchAction`` instead of claiming the idle slot.
Distinct from workspace#615's ``RateLimitPauseAction`` which fires AFTER
a running worker hits a 429; this fires BEFORE the slot is claimed, as
proactive admission control to protect the residual budget the in-flight
worker(s) need to land gracefully.

Fail-soft: when ``seven_day_utilization`` is ``None`` (cold-boot, missing
secrets, or claude.ai endpoint never returned a usable seven_day row),
the gate is disabled and dispatch proceeds normally. The 5-min TTL on
the daemon's UsageFetcher means the cold-boot window is short.

Auto-resume is automatic — the gate is a stateless function of the
input value. Once weekly usage drops below the threshold (e.g. after
the weekly window resets), the next tick dispatches normally with no
label flip / state cleanup needed.
"""
from __future__ import annotations

from datetime import datetime

from otto import _engineer
from otto.config import LABEL_PREFIX
from otto.daemon.actions import (
    Action,
    DispatchAction,
    ParkSaturationAction,
    RelabelAnyToPeerAction,
    SuppressedRateLimitDispatchAction,
)


# Workspace#849: default admission threshold when caller doesn't pass one.
# 85% leaves ~15% headroom for in-flight workers to land their tasks gracefully.
# Production callers pass the env-var-resolved value via
# ``config.daemon_dispatch_rate_limit_threshold()``; the default lives here in
# the rule module so unit tests don't need to monkeypatch the config layer.
DEFAULT_RATE_LIMIT_THRESHOLD: float = 85.0

_ANY_REBALANCE_TRIED_PREFIX = f"{LABEL_PREFIX}any-rebalance:tried-"
_STUCK_ON_SATURATION_LABEL = f"{LABEL_PREFIX}state:stuck-on-saturation"
_ASSIGNEE_ANY_LABEL = f"{LABEL_PREFIX}assignee:any"

PRIORITY_RANK = {"p0": 0, "p1": 1, "p2": 2, "p3": 3}
WORKER_SLOTS = ("A", "B", "C")

# Issue #149: half-rank shift applied to needs-triage items so backlog wins
# ties at equal priority. Deliberately < 1.0 so a higher-priority triage
# item still beats a lower-priority backlog item (e.g. triage p0 still wins
# over backlog p2: 0 + 0.5 = 0.5 < 2 + 0).
_TRIAGE_RANK_SHIFT: float = 0.5


def _label_value(labels: list[dict], namespace: str) -> str | None:
    prefix = f"{LABEL_PREFIX}{namespace}:"
    for lbl in labels:
        name = lbl.get("name", "")
        if name.startswith(prefix):
            return name[len(prefix):]
    return None


def _is_needs_triage(issue: dict) -> bool:
    return _label_value(issue.get("labels", []), "state") == "needs-triage"


def _is_claimed(issue: dict) -> bool:
    """workspace#370: any ``wfm:claimed-by:*`` label hides from dispatch.

    We don't care which claimer claimed it — the gate is "is anyone
    claiming this", not "who". This keeps the namespace open: new
    claimers (Alice's phone, a future CI bot, a parallel laptop
    session) work without code changes — they just need a label
    provisioned in the GH repo.
    """
    prefix = f"{LABEL_PREFIX}claimed-by:"
    for lbl in issue.get("labels", []):
        if lbl.get("name", "").startswith(prefix):
            return True
    return False


def _is_rate_limit_paused(issue: dict) -> bool:
    """Workspace#615: hide issues carrying ``wfm:rate-limit-pause``.

    The auto-resume rule removes the label once the cooldown elapses and
    the pane signal has cleared, at which point dispatch picks it up
    naturally on the next tick. Stateless filter: same shape as
    ``_is_claimed`` — present-or-absent on this snapshot, no per-tick
    bookkeeping.
    """
    for lbl in issue.get("labels", []):
        if lbl.get("name", "") == f"{LABEL_PREFIX}rate-limit-pause":
            return True
    return False


def _composite_sort_key(issue: dict) -> tuple:
    """Issue #149: (effective_rank, createdAt). Lower wins.

    Backlog items get ``priority_rank`` exactly; triage items get
    ``priority_rank + 0.5``. Items missing a priority label default to p3.
    Items missing ``createdAt`` (shouldn't happen with `gh issue list` but
    we tolerate it) sort last within their rank.
    """
    priority = _label_value(issue.get("labels", []), "priority") or "p3"
    rank = PRIORITY_RANK.get(priority, 99)
    if _is_needs_triage(issue):
        rank = rank + _TRIAGE_RANK_SHIFT
    return (rank, issue.get("createdAt", ""))


def _saturation_handoff_actions(
    *, any_queue: list[dict], peers: list[str], self_engineer: str,
) -> list[Action]:
    """Plan D PR-7: emit one action per any-issue when the default VM is
    saturated.

    Ordering rule for handoff targets: alphabetical via ``sorted()``,
    skipping self and any peer whose ``wfm:any-rebalance:tried-<peer>``
    is already on the issue. When ``untried`` is empty, the issue is
    parked with ``wfm:state:stuck-on-saturation`` UNLESS already parked
    (idempotency — re-emitting would post a duplicate comment).
    """
    candidate_peers = sorted(p for p in peers if p and p != self_engineer)
    out: list[Action] = []
    for issue in any_queue:
        labels = issue.get("labels", [])
        tried = {
            lbl["name"][len(_ANY_REBALANCE_TRIED_PREFIX):]
            for lbl in labels
            if lbl.get("name", "").startswith(_ANY_REBALANCE_TRIED_PREFIX)
        }
        untried = [p for p in candidate_peers if p not in tried]
        if untried:
            out.append(RelabelAnyToPeerAction(
                issue_num=issue["number"],
                next_peer=untried[0],
            ))
            continue
        # No untried peer. If the candidate_peers list is empty the issue
        # was never eligible for handoff in the first place (solo engineer
        # or control-plane returned no peers). Parking would be a lie —
        # nothing was tried. Just leave it queued locally.
        if not candidate_peers:
            continue
        if any(lbl.get("name") == _STUCK_ON_SATURATION_LABEL for lbl in labels):
            continue  # already parked, don't re-comment
        out.append(ParkSaturationAction(
            issue_num=issue["number"],
            peers_tried=tuple(sorted(tried)),
        ))
    return out


def decide(
    *,
    state: dict,
    backlog: list[dict],
    live_uuids: set[str],
    dispatch_enabled: bool,
    needs_triage_q: list[dict] | None = None,
    peers: list[str] | None = None,
    backend_kind: str | None = None,
    seven_day_utilization: float | None = None,
    seven_day_resets_at: datetime | None = None,
    rate_limit_threshold: float = DEFAULT_RATE_LIMIT_THRESHOLD,
) -> list[Action]:
    # ``backend_kind`` is retained as a kwarg for backwards compatibility with
    # the workspace#331 era (when it gated wfm-self routing). workspace#359
    # removed that gate; the parameter is now accepted but unused. New callers
    # should not pass it.
    del backend_kind  # explicit: signal we intentionally ignore it
    if not dispatch_enabled:
        return []
    needs_triage_q = needs_triage_q or []
    queue = [
        item for item in (list(backlog) + list(needs_triage_q))
        if not _is_claimed(item) and not _is_rate_limit_paused(item)
    ]
    if not queue:
        return []
    panes = state.get("panes", {})
    active = state.get("active_workers", {})
    idle_slots: list[str] = []
    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue  # ghost
        if active.get(slot) is not None:
            continue  # busy (manual or normal)
        idle_slots.append(slot)
    if not idle_slots:
        # Plan D PR-7 (workspace#722) — default-VM saturation handoff.
        # When this VM is the team's default (it scopes wfm:assignee:any)
        # and the queue contains any-issues, hand them off to peers with
        # capacity instead of hoarding them locally.
        if _engineer.is_default_vm() and peers:
            any_queue = [
                i for i in queue
                if any(
                    lbl.get("name") == _ASSIGNEE_ANY_LABEL
                    for lbl in i.get("labels", [])
                )
            ]
            if any_queue:
                return _saturation_handoff_actions(
                    any_queue=any_queue,
                    peers=peers,
                    self_engineer=_engineer.engineer_name(),
                )
        return []
    sorted_queue = sorted(queue, key=_composite_sort_key)
    # Workspace#849 — admission control. When weekly usage is at/above the
    # threshold AND we'd otherwise dispatch (idle slot + dispatchable issue),
    # emit a suppression action instead. The action's apply handler writes a
    # forensic entry to runtime/log.jsonl. Fail-soft on missing data
    # (utilization is None) — gate disabled, dispatch proceeds.
    if (
        seven_day_utilization is not None
        and seven_day_utilization >= rate_limit_threshold
    ):
        return [SuppressedRateLimitDispatchAction(
            all_models_pct=seven_day_utilization,
            threshold_pct=rate_limit_threshold,
            reset_at=seven_day_resets_at,
            would_have_dispatched_issue_num=sorted_queue[0]["number"],
            would_have_used_slot=idle_slots[0],
        )]
    return [DispatchAction(slot=idle_slots[0], issue_num=sorted_queue[0]["number"])]
