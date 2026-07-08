"""otto complete — worker reports a PR landed, update issue body checkboxes.

Issue #149: also handles triage-worker completion via ``--triage-outcome``.
A triage worker has no PR to record; instead, it claims one of four outcomes
(``commit | dedup | needs-input | out-of-scope``) and we validate that the
issue's current state actually reflects that claim before releasing the
slot. This prevents "I said done" claims without the issue having been
transitioned.
"""
from __future__ import annotations

import sys

from otto import discord_lifecycle, gh, issue, log, state
from otto.config import LABEL_PREFIX, WORKSPACE_REPO, state_label


class CompleteError(RuntimeError):
    pass


# Issue #149: each triage-outcome name maps to the GH state we expect after
# the worker has applied its decision via the appropriate `otto task` command.
# `commit` was already implemented by `task.commit` — issue ends in `backlog`.
# `dedup`, `out-of-scope` end with the issue closed AND labelled.
# `needs-input` parks the issue at `triage-blocked` for Alice.
_TRIAGE_OUTCOME_TO_EXPECTED_STATE: dict[str, str] = {
    "commit": "backlog",
    "dedup": "closed-as-dup",
    "needs-input": "triage-blocked",
    "out-of-scope": "closed-out-of-scope",
}
TRIAGE_OUTCOMES: tuple[str, ...] = tuple(_TRIAGE_OUTCOME_TO_EXPECTED_STATE.keys())


def _resolve_caller_pane() -> str:
    import os
    sid = os.environ.get("ITERM_SESSION_ID")
    if not sid:
        return "unknown"
    s = state.load()
    return state.find_slot_by_session_uuid(s, sid) or "unknown"


def _cool_slot_owning_issue(num: int) -> str | None:
    """Transition the slot currently owning ``num`` to cooling, returning the
    slot name (or None if no slot owns the issue — e.g. someone already
    released it manually). Issue #91's cooling transition runs the same way
    for impl PRs and triage outcomes; centralised here.
    """
    released_box: list[str | None] = [None]

    def mutate(s):
        owning = state.find_slot_by_issue_num(s, num)
        if owning is not None:
            state.set_cooling(s, owning)
            released_box[0] = owning

    state.locked_update(mutate)
    return released_box[0]


def complete(
    *,
    num: int,
    prs: dict[str, str | None] | None = None,
    triage_outcome: str | None = None,
    by_pane: str | None = None,
) -> None:
    """Mark a worker's session as complete and release the slot to cooling.

    Two modes:

    - **Implementation** (``prs`` set): record one or more PR URLs against
      the issue body's "Repos affected" checkboxes; close the issue when
      all are checked. A ``None`` value in ``prs`` means ``--pr R=skip`` —
      the box is ticked with a 'not applicable' placeholder (workspace#906).
    - **Triage** (``triage_outcome`` set, issue #149): no PR to record;
      validate that the issue's GH state matches the worker's claimed
      outcome and that the slot was dispatched as a triage session.

    The two modes are mutually exclusive and exactly one must be set.

    workspace#906 — released-after-gh-close branch: when ``gh.issue_view``
    reports the issue as already CLOSED (e.g. a merged PR's close-keyword
    auto-closed it before the worker ran ``otto complete``), the slot is
    released regardless of per-repo checkbox state, an audit comment is
    posted listing any unticked repos, and the wfm:state label is flipped
    to ``done``. Without this safety net the slot wedges (workspace#899).
    """
    if (prs is None) == (triage_outcome is None):
        raise CompleteError(
            "exactly one of --pr / --triage-outcome must be specified"
        )
    caller = by_pane or _resolve_caller_pane()

    if triage_outcome is not None:
        return _complete_triage(
            num=num, triage_outcome=triage_outcome, caller=caller,
        )

    assert prs is not None  # narrow for type-checkers / readers
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    labels = data.get("labels", [])
    current_state = issue.get_state(labels)
    gh_closed = data.get("state") == "CLOSED"

    # OPEN issues must still be in-progress / awaiting-input; CLOSED issues
    # are accepted regardless of label state because the workspace#906 path
    # specifically targets the case where a prior call already advanced the
    # label to ``done`` (idempotent re-run) AND the case where GH auto-close
    # raced ahead of any ``otto complete`` call.
    if not gh_closed and current_state not in ("in-progress", "awaiting-input"):
        raise CompleteError(
            f"#{num} is in state {current_state!r}; can only complete from 'in-progress' or 'awaiting-input'"
        )

    # workspace#625: defence-in-depth gate against the caterer-sites footgun.
    # If the worker's session ran `pulumi config set` and the matching
    # `Pulumi.<stack>.yaml` is uncommitted, refuse before any GH mutation.
    # Imported lazily to avoid a circular import (the gate module imports
    # CompleteError from this module).
    from otto.commands import _pulumi_yaml_gate
    _pulumi_yaml_gate.check_pulumi_yaml_committed(num=num)

    body = data.get("body", "") or ""

    if issue.has_repos_section(body):
        new_body, all_done, unticked = _resolve_structured_body(
            body, num=num, prs=prs,
        )
    else:
        # workspace#178: issue was filed outside the `otto task commit` flow
        # (manual `gh issue create`, web UI, etc.) so the body has no
        # `## Repos affected` section. Surgically prepend one using the
        # `wfm:repo:*` labels as the canonical repo list — preserves the
        # user's freeform body content verbatim.
        new_body, all_done, unticked = _resolve_unstructured_body(
            body, num=num, prs=prs, labels=labels,
        )

    gh.issue_edit(num, repo=WORKSPACE_REPO, body=new_body)

    released_slot: str | None = None
    if all_done or gh_closed:
        # workspace#906: take the release branch if EITHER (a) the worker
        # finished the bundle and we should close the issue ourselves, OR
        # (b) GH already closed the issue via close-keyword (regardless of
        # checkbox state). Idempotency: if the wfm:state label is already
        # ``done``, do nothing more — no double label flip, no double audit
        # comment, no second `gh issue close`.
        if current_state != "done":
            if current_state is not None:
                gh.issue_edit(
                    num,
                    repo=WORKSPACE_REPO,
                    add_labels=[state_label("done")],
                    remove_labels=[state_label(current_state)],
                )
            else:
                gh.issue_edit(
                    num,
                    repo=WORKSPACE_REPO,
                    add_labels=[state_label("done")],
                )

            if not gh_closed:
                gh.issue_close(
                    num,
                    repo=WORKSPACE_REPO,
                    comment=(
                        f"All repos shipped. Closed by `otto complete` (pane {caller})."
                    ),
                )
                result = "closed"
            elif unticked:
                gh.issue_comment(
                    num,
                    repo=WORKSPACE_REPO,
                    body=_render_audit_comment(unticked=unticked, caller=caller),
                )
                result = "released-after-gh-close"
            else:
                result = "released-after-gh-close"

            released_slot = _cool_slot_owning_issue(num)
        else:
            result = "already-done"
    else:
        if current_state != "in-progress":
            gh.issue_edit(
                num,
                repo=WORKSPACE_REPO,
                add_labels=[state_label("in-progress")],
                remove_labels=[state_label(current_state)],
            )
        result = "still-open"

    log.append(
        cmd="complete",
        args={"num": num, "prs": prs},
        result={"status": result, "released_slot": released_slot},
        by_pane=caller,
    )

    # workspace#1221 — PATCH the error-monitor Discord alert (if any) to its
    # 🟢 Fixed in dev state when the issue lands in a terminal state. Silent
    # no-op for issues without an error-monitor marker. Best-effort: any
    # failure is swallowed so it doesn't break the worker's complete flow.
    if result in ("closed", "released-after-gh-close"):
        try:
            pr_lines = _format_pr_lines(prs)
            discord_lifecycle.edit_alert_for_issue(
                num, "fixed_in_dev", pr_lines=pr_lines,
            )
        except Exception as exc:  # noqa: BLE001 — boundary, must not bubble.
            log.append(
                cmd="discord_lifecycle.fixed_in_dev",
                args={"num": num},
                result={"status": "error", "error": str(exc)},
                by_pane=caller,
            )

    suffix = f" (slot {released_slot} cooling)" if released_slot else ""
    print(f"#{num}: {result} ({len(prs)} PR(s) recorded){suffix}", file=sys.stderr)


def _format_pr_lines(prs: dict[str, str | None]) -> list[str]:
    """Render the PR set as compact `repo#NNN` strings for the 🟢 message.

    ``skip`` PRs (workspace#906 `--pr R=skip` shortcut) are filtered out —
    they tick the checkbox but don't represent a shipped change. The
    Discord state line should reflect what actually got merged.
    """
    out: list[str] = []
    for repo, url in (prs or {}).items():
        if not url or url == "skip":
            continue
        # gh PR URL → "<repo>#<num>"
        try:
            num_part = url.rstrip("/").rsplit("/", 1)[-1]
            out.append(f"{repo}#{num_part}")
        except Exception:  # noqa: BLE001 — defensive boundary.
            out.append(f"{repo}#?")
    return out


def _render_audit_comment(*, unticked: list[str], caller: str) -> str:
    """workspace#906 forensic-record body for the released-after-gh-close path."""
    lines = [
        "🔖 Slot released by `otto complete` after GitHub-native auto-close.",
        "",
        "GitHub closed this issue via a PR's close-keyword before all "
        "`## Repos affected` checkboxes were ticked. Forensic record of "
        "the missing repo PRs:",
        "",
    ]
    for repo in unticked:
        lines.append(
            f"- {repo} — _not recorded by `otto complete`; no PR URL captured_"
        )
    lines.append("")
    lines.append(
        "If those repos do have PRs, run `otto complete <issue> --pr "
        "<repo>=<url>` again to backfill, or `--pr <repo>=skip` to mark "
        "not-applicable."
    )
    lines.append("")
    lines.append(f"— posted by `otto complete` (pane {caller})")
    return "\n".join(lines)


def _resolve_structured_body(
    body: str, *, num: int, prs: dict[str, str | None],
) -> tuple[str, bool, list[str]]:
    """Existing path: parse the structured body, tick checkboxes, re-render.

    Returns ``(new_body, all_repos_now_checked, unticked_repo_names)``.
    A ``None`` value in ``prs`` means ``--pr R=skip`` and ticks the box with
    a 'not applicable' placeholder (workspace#906). Raises ``CompleteError``
    if any ``--pr`` repo isn't listed under ``## Repos affected``.
    """
    parsed = issue.parse_body(body)
    body_repos = {r["name"] for r in parsed.get("repos", [])}
    for repo in prs:
        if repo not in body_repos:
            raise CompleteError(
                f"repo {repo!r} not listed in #{num} body's 'Repos affected'. "
                f"Body has: {sorted(body_repos)}"
            )
    for repo, url in prs.items():
        if url is None:
            issue.set_pr_skip(parsed, repo=repo)
        else:
            issue.set_pr_for_repo(parsed, repo=repo, pr_url=url)
    unticked = [r["name"] for r in parsed.get("repos", []) if not r["checked"]]
    return issue.render_body(parsed), issue.all_repos_checked(parsed), unticked


def _resolve_unstructured_body(
    body: str, *, num: int, prs: dict[str, str | None], labels: list[dict],
) -> tuple[str, bool, list[str]]:
    """workspace#178 path: body has no `## Repos affected` section.

    Derive the canonical repo list from the issue's ``wfm:repo:*`` labels
    and surgically prepend a fresh section. The user's original body
    content is preserved verbatim below — no parse/render cycle.

    Returns ``(new_body, all_repos_now_checked, unticked_repo_names)``.
    A ``None`` value in ``prs`` means ``--pr R=skip`` (workspace#906).
    Raises ``CompleteError`` if no ``wfm:repo:*`` labels are present
    (canonical repo list is unrecoverable) or if any ``--pr`` repo isn't
    in that label set.
    """
    labelled_repos = sorted(issue.get_repos(labels))
    if not labelled_repos:
        raise CompleteError(
            f"#{num} body has no '## Repos affected' section AND no "
            f"`{LABEL_PREFIX}repo:*` labels. Cannot determine canonical repo list. "
            f"Add a `{LABEL_PREFIX}repo:<name>` label and retry."
        )
    for repo in prs:
        if repo not in labelled_repos:
            raise CompleteError(
                f"repo {repo!r} not in #{num} `{LABEL_PREFIX}repo:*` labels: "
                f"{labelled_repos}. Add a `{LABEL_PREFIX}repo:{repo}` label and retry."
            )
    new_body = issue.inject_repos_section(body, repos=labelled_repos, prs=prs)
    all_done = set(prs.keys()) == set(labelled_repos)
    unticked = [r for r in labelled_repos if r not in prs]
    return new_body, all_done, unticked


def _complete_triage(*, num: int, triage_outcome: str, caller: str) -> None:
    """Issue #149: triage-worker completion path.

    Validates four invariants before releasing the slot:

    1. ``triage_outcome`` is one of the four documented values.
    2. The slot owning ``num`` was dispatched as ``session_kind="triage"``
       (prevents accidental misuse of ``--triage-outcome`` on impl issues).
    3. The issue's current GH state matches the outcome the worker claims
       (e.g. ``commit`` requires the issue to be at ``backlog`` because
       ``otto task commit`` already flipped it). This prevents a worker from
       reporting "done" without actually applying any decision.
    4. For ``commit``/``needs-input`` the issue is open; for ``dedup``/
       ``out-of-scope`` it is closed.
    """
    if triage_outcome not in TRIAGE_OUTCOMES:
        raise CompleteError(
            f"unknown triage outcome {triage_outcome!r}; "
            f"expected one of {TRIAGE_OUTCOMES}"
        )

    s = state.load()
    owning_slot = state.find_slot_by_issue_num(s, num)
    if owning_slot is None:
        raise CompleteError(
            f"#{num} is not held by any worker slot; nothing to release"
        )
    active = s["active_workers"][owning_slot]
    if active.get("session_kind", "impl") != "triage":
        raise CompleteError(
            f"slot {owning_slot} is dispatched as an implementation worker "
            f"(session_kind != 'triage') — refusing --triage-outcome on #{num}. "
            f"Use `otto complete --pr ...` for impl PRs."
        )

    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    expected_state = _TRIAGE_OUTCOME_TO_EXPECTED_STATE[triage_outcome]
    if current_state != expected_state:
        raise CompleteError(
            f"#{num} is in state {current_state!r}; --triage-outcome="
            f"{triage_outcome} requires {expected_state!r}. "
            f"Did you run the corresponding `otto task` subcommand first?"
        )

    # Sanity: closed-outcome issues must actually be closed; open-outcome
    # issues must actually be open. Catches a worker that hand-applied the
    # label but skipped `gh issue close`.
    gh_state = data.get("state", "")
    closed_outcomes = {"dedup", "out-of-scope"}
    if triage_outcome in closed_outcomes and gh_state != "CLOSED":
        raise CompleteError(
            f"#{num} should be CLOSED for triage-outcome={triage_outcome} "
            f"but GH state is {gh_state!r}"
        )
    if triage_outcome not in closed_outcomes and gh_state != "OPEN":
        raise CompleteError(
            f"#{num} should be OPEN for triage-outcome={triage_outcome} "
            f"but GH state is {gh_state!r}"
        )

    released_slot = _cool_slot_owning_issue(num)

    log.append(
        cmd="complete",
        args={"num": num, "triage_outcome": triage_outcome},
        result={"status": "triage-done", "released_slot": released_slot},
        by_pane=caller,
    )

    # workspace#1221 — closed-out outcomes flip the error-monitor Discord
    # alert (if any) to ⚪ Closed (no fix). ``commit`` and ``needs-input``
    # don't reach a terminal state, so no PATCH there.
    if triage_outcome in closed_outcomes:
        try:
            discord_lifecycle.edit_alert_for_issue(
                num, "closed_no_fix",
                reason=f"triaged as {triage_outcome}",
            )
        except Exception as exc:  # noqa: BLE001 — boundary.
            log.append(
                cmd="discord_lifecycle.closed_no_fix",
                args={"num": num, "triage_outcome": triage_outcome},
                result={"status": "error", "error": str(exc)},
                by_pane=caller,
            )

    suffix = f" (slot {released_slot} cooling)" if released_slot else ""
    print(
        f"#{num}: triage-done ({triage_outcome}){suffix}", file=sys.stderr,
    )
