"""Rule: open issue with no ``wfm:state:*`` label → OrphanToTriageAction.

Workspace#1152: closes the daemon-side of the orphan-issue loop that
workspace#1059 opened on the web side. An "orphan" is an open
workspace issue that carries no ``wfm:state:*`` label — invisible to
``dispatch_to_idle`` (which only consumes ``backlog`` and
``needs-triage``) and only surfaced by the web UI when a human visits
the page and clicks "Apply needs-triage".

The rule is deterministic — no LLM call. For each open issue in the
input list, check whether it lacks a state label; if so, emit one
``OrphanToTriageAction``. The apply layer attaches
``wfm:state:needs-triage`` so the existing dispatch path picks the
issue up on the next tick.

Capped at 1 fire per tick by default. Rationale lives in the plan
doc (docs/archive/2026-05-19-orphan-to-triage-daemon-rule.plan.md):
the predicate is catch-all rather than per-issue and a future refactor
of the state-label prefix could cause a mass mis-fire; 1-per-tick
gives the operator a window to spot the misfire in ``runtime/log.jsonl``
and disable the daemon.

Cost is bounded: ``tick.py`` is responsible for fetching the open-issue
list once per tick (one ``gh issue list`` call without label filter,
default ``limit=200``). This rule operates entirely on the supplied
list — no extra gh calls. Apply-layer fan-out is one ``gh issue edit``
per emitted action.

Workspace#370 — claimed-by skip. An issue carrying any
``wfm:claimed-by:*`` label is owned by an external actor (laptop
orchestrator, Alice's phone, a CI bot). They explicitly opted out of
otto dispatch by not adding a state label. Skip them here to mirror
``dispatch_to_idle._is_claimed``.
"""
from __future__ import annotations

from otto.config import LABEL_PREFIX
from otto.daemon.actions import OrphanToTriageAction

_STATE_LABEL_PREFIX = f"{LABEL_PREFIX}state:"
_CLAIMED_BY_PREFIX = f"{LABEL_PREFIX}claimed-by:"


def decide(
    *,
    open_issues: list[dict],
    cap: int = 1,
) -> list[OrphanToTriageAction]:
    """Sweep ``open_issues`` for orphans; emit up to ``cap`` actions.

    ``open_issues`` is the raw response shape from
    ``gh.issue_list(repo, state="open", labels=None, ...)`` — each
    dict carries at least ``number``, ``title``, ``labels``,
    ``createdAt``, and (optionally) ``author``.

    Input order is preserved: the first ``cap`` orphans encountered
    fire. ``gh issue list`` returns newest-first by default, so older
    orphans drain on subsequent ticks — fine, since the goal is
    catch-up rather than instant clearing.
    """
    out: list[OrphanToTriageAction] = []
    for raw in open_issues:
        if len(out) >= cap:
            break
        labels = raw.get("labels", []) or []
        if _has_state_label(labels):
            continue
        if _is_claimed(labels):
            continue
        out.append(OrphanToTriageAction(
            issue_num=raw["number"],
            issue_title=raw.get("title", "") or "",
            author_login=_author_login(raw),
            created_at=raw.get("createdAt", "") or "",
        ))
    return out


def _has_state_label(labels: list[dict]) -> bool:
    for lbl in labels:
        if (lbl.get("name") or "").startswith(_STATE_LABEL_PREFIX):
            return True
    return False


def _is_claimed(labels: list[dict]) -> bool:
    for lbl in labels:
        if (lbl.get("name") or "").startswith(_CLAIMED_BY_PREFIX):
            return True
    return False


def _author_login(raw: dict) -> str:
    """Return the issue author's GH login, or ``""`` if absent.

    Bot-filed issues and some legacy fixtures can have ``author`` set
    to ``None``. Treat missing author as empty string rather than
    raising — the field is forensic context only, not part of any
    decision.
    """
    author = raw.get("author")
    if not author:
        return ""
    return author.get("login", "") or ""
