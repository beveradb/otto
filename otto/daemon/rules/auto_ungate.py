"""Rule: open wfm:state:gated issue with closed gating ref → AutoUngateAction.

Workspace#848: closes the reverse direction of the workspace#290 / #317
gating loop. The forward path (mark issue gated when blocked) shipped
manually via ``otto task gate``; the reverse path (release when unblocked)
was manual until now.

The rule is deterministic — no LLM call. For each open ``wfm:state:gated``
issue, parse the body for a ``gating: #N`` marker, look up #N's state via
``gh issue view``, and emit an ``AutoUngateAction`` only when #N is
CLOSED. Conservative on gh failure: any ``GhError`` is treated as 'still
gated' so a transient outage can never incorrectly flip an issue out of
gated. The apply layer's mutation (body strip + label flip + audit
comment) is what actually releases the gate.

Why every tick (not hourly):

- Cost is bounded: one ``gh issue list`` (cheap) plus one ``gh issue view``
  per gated issue (typical pool size: 0–3).
- Mutation rate is naturally low: each AutoUngateAction fires once per
  issue per lifecycle; after firing, the issue leaves the gated pool.
- No tick-modulo state to maintain — keeps the rule pure and testable.

If the gated pool ever grows pathologically large (>50 issues), a
tick-modulo gate can be added. Today's manual queue audits show 0–3.
"""
from __future__ import annotations

from otto import gh, issue as issue_mod
from otto.config import LABEL_PREFIX, WORKSPACE_REPO
from otto.daemon.actions import AutoUngateAction


def decide(*, gated_open: list[dict]) -> list[AutoUngateAction]:
    """Sweep open ``wfm:state:gated`` issues; emit one action per issue
    whose gating ref has closed.

    Inputs are the raw dicts from ``gh.issue_list(labels=[wfm:state:gated])``
    — each carries at least ``number``, ``body``, ``labels``.
    """
    out: list[AutoUngateAction] = []
    for raw in gated_open:
        parsed = issue_mod.parse_body(raw.get("body", ""))
        gating_num = issue_mod.get_gating(parsed)
        if gating_num is None:
            # Anomalous: gated label without a body marker. Could only
            # happen via hand-edit corruption. Don't guess a target
            # state — manager investigates.
            continue
        try:
            view = gh.issue_view(
                gating_num, repo=WORKSPACE_REPO, fields=("state",),
            )
        except gh.GhError:
            # Transient gh outage — skip; the next tick retries.
            continue
        if view.get("state") != "CLOSED":
            continue
        out.append(AutoUngateAction(
            issue_num=raw["number"],
            gating_num=gating_num,
            target_state=_choose_target_state(raw),
        ))
    return out


def _choose_target_state(raw: dict) -> str:
    """Pick the state label to restore: ``backlog`` if triaged, else
    ``needs-triage``.

    Heuristic: presence of BOTH ``wfm:priority:*`` and ``wfm:repo:*``
    labels indicates the issue went through ``otto task commit`` and is
    past triage → ``backlog``. Without both → ``needs-triage``.

    The originating state is not preserved in the body when ``gate()``
    fires (it just adds ``wfm:state:gated`` and removes the prior
    state label), so this is a recovery heuristic — not a precise
    reconstruction. Designed conservative-default: any signal missing
    routes through ``needs-triage`` so the worst case is one extra
    triage LLM call rather than a worker pulling an unstructured task.
    """
    labels = [l.get("name", "") for l in raw.get("labels", []) or []]
    has_priority = any(l.startswith(f"{LABEL_PREFIX}priority:") for l in labels)
    has_repo = any(l.startswith(f"{LABEL_PREFIX}repo:") for l in labels)
    return "backlog" if (has_priority and has_repo) else "needs-triage"
