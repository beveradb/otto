"""otto queue — list workflow-manager issues from GitHub.

Issue #72: the default scope is "mine + the team queue" — i.e. anything this
VM's engineer personally owns plus anything labelled ``wfm:assignee:any``
(the post-Plan-A name for the worker-escalation/team queue, formerly
``unassigned``). Without this default, escalations rot unseen in the backlog.

Plan A of multi-VM otto design: the default scope is now derived per-VM via
``_engineer.assignee_scope()`` so non-default VMs (e.g. Bob's) only see
their own engineer's queue.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from otto import gh, issue
from otto._engineer import assignee_scope as _engineer_assignee_scope
from otto.config import (
    PRIORITIES,
    WORKSPACE_REPO,
    state_label,
)


_PRIORITY_ORDER = {p: i for i, p in enumerate(PRIORITIES)}


def _resolve_assignee_scope(assignee: str | None) -> set[str] | None:
    """Translate the user-facing ``--assignee`` value into a filter set.

    Returns:
        - ``None`` for "show every assignee" (i.e. ``assignee="all"``).
        - A set of allowed assignee tokens otherwise.

    Treats ``None`` as "use this VM's default scope" (engineer + ``any`` on
    the default VM, engineer-only on non-default VMs). Accepts a
    comma-separated string for explicit multi-assignee filtering.
    """
    if assignee is None:
        return set(_engineer_assignee_scope())
    if assignee == "all":
        return None
    return {tok.strip() for tok in assignee.split(",") if tok.strip()}


def _matches_assignee_scope(labels: list[dict], scope: set[str] | None) -> bool:
    """Client-side filter: does this issue's assignee fall within ``scope``?

    Issues with no assignee label are treated as ``"any"`` (the post-Plan-A
    fallback — formerly ``"unassigned"``), so the default VM still picks
    them up via the team queue.
    """
    if scope is None:
        return True
    asg = issue.get_assignee(labels) or "any"
    return asg in scope


def queue(*, state_filter: str | None, assignee: str | None, json_output: bool) -> None:
    labels: list[str] = []
    if state_filter:
        labels.append(state_label(state_filter))

    issues = gh.issue_list(repo=WORKSPACE_REPO, labels=labels, state="open", limit=100)

    scope = _resolve_assignee_scope(assignee)
    issues = [it for it in issues if _matches_assignee_scope(it.get("labels", []), scope)]

    def sort_key(it: dict[str, Any]):
        prio = issue.get_priority(it.get("labels", [])) or "p3"
        return (_PRIORITY_ORDER.get(prio, 99), it.get("number", 0))

    issues.sort(key=sort_key)

    if json_output:
        out = []
        for it in issues:
            labels_list = it.get("labels", [])
            out.append({
                "number": it["number"],
                "title": it["title"],
                "url": it.get("url"),
                "state": issue.get_state(labels_list),
                "assignee": issue.get_assignee(labels_list),
                "priority": issue.get_priority(labels_list),
                "repos": issue.get_repos(labels_list),
                "source": issue.get_source(labels_list),
            })
        json.dump({"issues": out}, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return

    print(f"{'#':<6} {'PRI':<4} {'STATE':<14} {'ASSIGNEE':<10} {'REPOS':<25} TITLE")
    for it in issues:
        labels_list = it.get("labels", [])
        repos = ",".join(issue.get_repos(labels_list))
        prio = issue.get_priority(labels_list) or "—"
        st = issue.get_state(labels_list) or "—"
        asg = issue.get_assignee(labels_list) or "—"
        title = it["title"][:60]
        print(f"#{it['number']:<5} {prio:<4} {st:<14} {asg:<10} {repos[:25]:<25} {title}")
