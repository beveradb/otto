"""otto task — backlog item lifecycle: add / triage / commit / needs-input / dedup-of / show."""
from __future__ import annotations

import json
import sys

from otto import gh, issue, log
from otto._engineer import engineer_name
from otto.config import (
    ASSIGNEES,
    AUTONOMY_LEVELS,
    CLAIMERS,
    DEFAULT_AUTONOMY,
    LABEL_PREFIX,
    PRIORITIES,
    REPOS,
    WORKSPACE_REPO,
    assignee_label,
    autonomy_label,
    claimed_by_label,
    priority_label,
    repo_label,
    source_label,
    state_label,
)


class TaskError(RuntimeError):
    pass


def _derive_title(raw: str, max_len: int = 80) -> str:
    title = raw.strip().splitlines()[0] if raw.strip() else "(empty task)"
    if len(title) > max_len:
        title = title[: max_len - 1].rstrip() + "…"
    return title


def add(
    *,
    raw_text: str,
    source: str = "user",
    assignee: str | None = None,
    claimed_by: str | None = None,
    by_pane: str = "manager",
) -> str:
    """Create a needs-triage placeholder issue.

    ``assignee`` (Plan A multi-VM) defaults to the calling VM's engineer
    (``_engineer.engineer_name()``). Explicit overrides accept any value in
    ``ASSIGNEES`` — including ``"any"`` for "team picks the VM".

    ``claimed_by`` (workspace#370) stamps a ``wfm:claimed-by:<value>`` label
    at create time so the daemon's ``dispatch_to_idle`` rule never picks
    the issue up. Use it when the caller (typically a laptop-side actor)
    intends to ship the work itself and just wants a stable issue number
    for their PR's ``Closes #N``. Bypass the gate by removing the label
    later (``gh issue edit N --remove-label wfm:claimed-by:<value>``);
    the next daemon tick re-eligibilises the issue.
    """
    if assignee is None:
        assignee = engineer_name()
    if assignee not in ASSIGNEES:
        raise TaskError(
            f"invalid assignee {assignee!r}; expected one of {ASSIGNEES}."
        )
    if claimed_by is not None and claimed_by not in CLAIMERS:
        raise TaskError(
            f"invalid claimed_by {claimed_by!r}; expected one of {CLAIMERS}. "
            f"To use a new claimer name, add it to CLAIMERS and provision "
            f"the matching label via `otto setup --rebuild` (or one-shot "
            f"`gh label create {LABEL_PREFIX}claimed-by:{claimed_by} ...`)."
        )
    title = _derive_title(raw_text)
    body = f"""## Repos affected
_pending triage_

## Brief
{raw_text.strip()}

## Acceptance criteria
_pending triage_

## Notes / context
_pending triage_

<!-- wfm-tracking
priority: pending
source: {source}
created_by: otto task add
-->
"""
    labels = [
        state_label("needs-triage"),
        assignee_label(assignee),
        source_label(source),
    ]
    if claimed_by is not None:
        labels.append(claimed_by_label(claimed_by))
    url = gh.issue_create(repo=WORKSPACE_REPO, title=title, body=body, labels=labels)
    log.append(
        cmd="task add",
        args={"title": title, "source": source, "claimed_by": claimed_by},
        result={"url": url},
        by_pane=by_pane,
    )
    print(url, file=sys.stderr)
    return url


def show(*, num: int) -> None:
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    parsed = issue.parse_body(data.get("body", ""))
    labels = data.get("labels", [])
    print(f"#{num} — {data.get('title', '')}")
    print(f"  state:    {issue.get_state(labels)}")
    print(f"  assignee: {issue.get_assignee(labels)}")
    print(f"  priority: {issue.get_priority(labels)}")
    print(f"  repos:    {','.join(issue.get_repos(labels))}")
    print(f"  source:   {issue.get_source(labels)}")
    print(f"  autonomy: {issue.get_autonomy(labels) or DEFAULT_AUTONOMY}")
    print()
    print("--- Brief ---")
    print(parsed["brief"])
    print()
    print("--- Acceptance criteria ---")
    for a in parsed["acceptance_criteria"]:
        print(f"- {a}")
    print()
    print("--- Notes ---")
    print(parsed["notes"])


def _ensure_in_state(num: int, expected_state: str) -> dict:
    return _ensure_in_states(num, (expected_state,))


def _ensure_in_states(num: int, expected_states: tuple[str, ...]) -> dict:
    """Like ``_ensure_in_state`` but accepts any of several states.

    Used by ``commit`` so the worker-triage path (#149) can land — when the
    daemon dispatches a triage worker it flips ``needs-triage`` →
    ``triaging``, but the LLM may then call `otto task commit` from inside
    that triaging session. The earlier strict ``needs-triage`` check
    rejected that with `state 'triaging'; expected 'needs-triage'`,
    forcing a manual label-flip workaround. Mirrors the posture
    already taken by ``triage_blocked`` and ``close_out_of_scope``.
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current = issue.get_state(data.get("labels", []))
    if current not in expected_states:
        joined = " or ".join(repr(s) for s in expected_states)
        raise TaskError(
            f"issue #{num} is in state {current!r}; expected {joined}. "
            f"Refusing to proceed to avoid corrupting the workflow."
        )
    return data


def triage(*, num: int | None = None, next_one: bool = False, json_output: bool = False) -> None:
    """Return triage payload to the calling LLM. The LLM uses this to draft the structured
    fields and then calls `otto task commit ...`, `otto task needs-input ...`, or `otto task dedup-of ...`.
    """
    if next_one:
        candidates = gh.issue_list(
            repo=WORKSPACE_REPO,
            labels=[state_label("needs-triage")],
            state="open",
            limit=50,
        )
        if not candidates:
            print("No needs-triage issues found.", file=sys.stderr)
            return
        candidates.sort(key=lambda it: it.get("createdAt", ""))
        num = candidates[0]["number"]
    if num is None:
        raise TaskError("provide --issue NUM or --next")

    data = _ensure_in_state(num, "needs-triage")

    title = data.get("title", "")
    # workspace#319: pass the raw title — gh.issue_search calls
    # sanitize_search_query() which strips qualifier-shaped tokens AND
    # caps at 8 words. Pre-truncating here would be a redundant second cap
    # at a different boundary and obscures where the limiting happens.
    open_matches = gh.issue_search(
        repo=WORKSPACE_REPO,
        query=title,
        labels=[LABEL_PREFIX],
        state="open",
        limit=10,
    )
    closed_matches = gh.issue_search(
        repo=WORKSPACE_REPO,
        query=title,
        labels=[LABEL_PREFIX],
        state="closed",
        limit=5,
    )
    open_matches = [m for m in open_matches if m["number"] != num]

    payload = {
        "issue_num": num,
        "raw_title": title,
        "raw_body": data.get("body", ""),
        "dedup_candidates": open_matches + closed_matches,
    }
    if json_output:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
    else:
        print(f"# Triage payload for #{num}: {title}")
        print()
        print("## Raw body")
        print(data.get("body", ""))
        print()
        print("## Dedup candidates")
        for m in open_matches + closed_matches:
            print(f"- #{m['number']} ({m.get('state', '?')}): {m['title']}")


def commit(
    *,
    num: int,
    title: str,
    brief: str,
    acceptance_criteria: list[str],
    repos: list[str],
    priority: str,
    notes: str = "",
    autonomy: str | None = None,
    wfm_self: bool = False,
    by_pane: str = "manager",
) -> None:
    """LLM commits triage results: rewrite body, apply labels, flip to backlog.

    ``autonomy`` (workspace#207) — per-task review checkpoint level.

    - ``None`` (default): preserve the issue's existing ``wfm:autonomy:*``
      label if present, otherwise fall back to ``DEFAULT_AUTONOMY``
      (``"full"``). This is the re-triage-safe default — daemon-driven
      re-triage paths (``apply_re_triage`` → ``_apply_triage_outcome`` →
      ``task.commit``) don't have an autonomy decision in the triage LLM
      contract, so they must not silently override an owner's explicit
      ``pr-review-required`` / ``plan-review-required`` choice
      (workspace#1044).
    - Explicit string: caller's intent wins (supports
      ``otto task commit --autonomy pr-review-required`` and any future
      explicit-downgrade flows).

    In both cases, any pre-existing ``wfm:autonomy:*`` label that
    disagrees with the resolved level is removed in the same
    ``gh.issue_edit`` call. Mirrors ``set_autonomy()``'s hygiene and
    prevents the multi-label state that workspace#1044 was filed for.

    ``wfm_self`` (workspace#331) marks an issue as modifying the otto runtime
    itself (daemon code, otto-vm Pulumi, /etc/wfm/, secret rotation, etc.).
    Adds the ``wfm:scope:wfm-self`` label as informational metadata.
    workspace#359 removed the daemon's host-class dispatch gate, so the label
    no longer filters dispatch — VM and laptop workers both pick up these
    issues normally. Workers should still avoid running ``pulumi up`` against
    the otto-vm stack from inside the VM.
    """
    if priority not in PRIORITIES:
        raise TaskError(f"invalid priority {priority!r}; expected one of {PRIORITIES}")
    if autonomy is not None and autonomy not in AUTONOMY_LEVELS:
        raise TaskError(
            f"invalid autonomy {autonomy!r}; expected one of {AUTONOMY_LEVELS}"
        )
    for r in repos:
        if r not in REPOS:
            raise TaskError(f"invalid repo {r!r}; expected one of {REPOS}")

    data = _ensure_in_states(num, ("needs-triage", "triaging"))
    current_state = issue.get_state(data.get("labels", [])) or "needs-triage"
    existing_source = issue.get_source(data.get("labels", [])) or "user"

    # workspace#1044 — resolve effective autonomy. Caller's explicit value
    # wins; otherwise preserve the existing label, otherwise default.
    existing_labels = data.get("labels", [])
    existing_autonomy = issue.get_autonomy(existing_labels)
    if autonomy is None:
        resolved_autonomy = existing_autonomy or DEFAULT_AUTONOMY
    else:
        resolved_autonomy = autonomy

    new_body = issue.render_body({
        "repos": [{"name": r, "checked": False, "pr_url": None} for r in repos],
        "brief": brief,
        "acceptance_criteria": acceptance_criteria,
        "notes": notes,
        "metadata": {
            "priority": priority,
            "source": existing_source,
            "autonomy": resolved_autonomy,
            "created_by": "otto task commit",
        },
    })

    add_labels = [
        state_label("backlog"),
        priority_label(priority),
        autonomy_label(resolved_autonomy),
    ]
    add_labels += [repo_label(r) for r in repos]
    if wfm_self:
        add_labels.append(f"{LABEL_PREFIX}scope:wfm-self")
    # Remove whichever state label is currently set; both ``needs-triage``
    # and ``triaging`` are accepted starting points.
    remove_labels = [state_label(current_state)]
    # workspace#1044 — strip any pre-existing autonomy labels that don't
    # match the resolved level. Without this, a re-triage on an issue
    # previously labelled ``pr-review-required`` would leave BOTH labels
    # on the issue (the new ``full`` and the old ``pr-review-required``),
    # and dispatch behaviour would depend on GitHub's iteration order.
    for prior in AUTONOMY_LEVELS:
        if prior == resolved_autonomy:
            continue
        if any(
            lbl.get("name") == autonomy_label(prior) for lbl in existing_labels
        ):
            remove_labels.append(autonomy_label(prior))

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        body=new_body,
        title=title,
        add_labels=add_labels,
        remove_labels=remove_labels,
    )
    log.append(
        cmd="task commit",
        args={
            "num": num,
            "priority": priority,
            "repos": repos,
            "autonomy": resolved_autonomy,
            "autonomy_arg": autonomy,
            "autonomy_existing": existing_autonomy,
            "wfm_self": wfm_self,
        },
        result="ok",
        by_pane=by_pane,
    )
    suffix = ", wfm-self" if wfm_self else ""
    print(
        f"#{num} → state:backlog, priority:{priority}, autonomy:{resolved_autonomy}, "
        f"repos:{','.join(repos)}{suffix}",
        file=sys.stderr,
    )


def add_repo(*, num: int, repo: str, by_pane: str = "worker") -> None:
    """Append a repo to the issue's ``## Repos affected`` list mid-flight (workspace#447).

    The canonical pattern for a worker who discovers a missed repo while
    implementing an issue: rather than orphaning the second-repo PR from
    the tracking issue (the workspace#363 failure mode) or filing a
    follow-up that's really part of the same outcome, expand the current
    issue. This CLI handles both halves of expansion atomically:

    1. Adds ``repo`` to the body's ``## Repos affected`` checklist as
       ``- [ ] <repo> — _PR will go here once opened_``. Idempotent — a
       no-op when the repo is already present.
    2. Applies the ``wfm:repo:<repo>`` label so ``otto complete`` validation
       (which cross-checks ``--pr R=N`` against the labels) accepts a
       subsequent ``otto complete <num> --pr <repo>=<pr>``.

    Handles two body shapes:
    - **Canonical body** (issue filed via ``otto task commit``): parsed +
      re-rendered via ``issue.parse_body`` / ``issue.render_body``.
    - **Free-form body** (issue filed outside the canonical flow,
      workspace#178): uses ``issue.inject_repos_section`` to surgically
      prepend a populated section without touching arbitrary user content.
      The injection is built from the union of existing ``wfm:repo:*``
      labels and the new repo, so any repos that were label-only before
      become visible in the body too.

    Refuses unknown repos (anything not in ``REPOS``) with a clear error.
    """
    if repo not in REPOS:
        raise TaskError(
            f"invalid repo {repo!r}; expected one of {REPOS}"
        )

    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    body = data.get("body", "") or ""
    labels = data.get("labels", [])
    existing_repos = issue.get_repos(labels)

    if issue.has_repos_section(body):
        parsed = issue.parse_body(body)
        already_listed = {r["name"] for r in parsed.get("repos", [])}
        if repo in already_listed and repo in existing_repos:
            print(
                f"#{num}: repo {repo!r} already in body and labels; nothing to do.",
                file=sys.stderr,
            )
            return
        if repo not in already_listed:
            parsed.setdefault("repos", []).append(
                {"name": repo, "checked": False, "pr_url": None}
            )
        new_body = issue.render_body(parsed)
    else:
        # Free-form body — inject a repos section built from labels + new repo.
        union = list(dict.fromkeys([*existing_repos, repo]))
        new_body = issue.inject_repos_section(body, repos=union, prs={})

    add_labels: list[str] = []
    if repo not in existing_repos:
        add_labels.append(repo_label(repo))

    edit_kwargs: dict = {"body": new_body}
    if add_labels:
        edit_kwargs["add_labels"] = add_labels
    gh.issue_edit(num, repo=WORKSPACE_REPO, **edit_kwargs)

    log.append(
        cmd="task add-repo",
        args={"num": num, "repo": repo},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → repos:+{repo}", file=sys.stderr)


def set_autonomy(*, num: int, level: str, by_pane: str = "manager") -> None:
    """Apply or change the per-task autonomy level (workspace#207).

    Replaces any existing ``wfm:autonomy:*`` label with the new one. Safe to
    call mid-flight — the label is read by `dispatch.py` at the next dispatch
    or by the worker's poll loop. (Note: changing to ``plan-review-required``
    after the worker has already moved past its plan PR is a no-op for that
    in-flight session — the checkpoint has been passed.)
    """
    if level not in AUTONOMY_LEVELS:
        raise TaskError(
            f"invalid autonomy {level!r}; expected one of {AUTONOMY_LEVELS}"
        )
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    existing = issue.get_autonomy(data.get("labels", []))
    add_labels = [autonomy_label(level)]
    remove_labels: list[str] = []
    if existing is not None and existing != level:
        remove_labels.append(autonomy_label(existing))
    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        add_labels=add_labels,
        remove_labels=remove_labels,
    )
    log.append(
        cmd="task set-autonomy",
        args={"num": num, "from": existing, "to": level},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → autonomy:{level} (was {existing or 'unset'})", file=sys.stderr)


def needs_input(*, num: int, questions: str, by_pane: str = "manager") -> None:
    """Defer triage to Alice: comment + label flip + Pushbullet.

    Bumps ``last_triage_seen_comment`` in the issue body to the just-posted
    comment's ``created_at`` so the daemon's re_triage rule doesn't see the
    bot's own self-comment as new on the next tick (workspace#308).
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    if current_state not in ("needs-triage", "in-progress"):
        raise TaskError(f"#{num} is in state {current_state!r}; can't flip to awaiting-input from there")

    body = f"## Triage requires input\n\n{questions}\n\nAnswer in this thread or in the manager pane to resume."
    posted = gh.issue_comment(num, repo=WORKSPACE_REPO, body=body)

    parsed = issue.parse_body(data.get("body", ""))
    issue.set_last_triage_seen_comment(parsed, posted["created_at"])
    new_body = issue.render_body(parsed)

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label("awaiting-input")],
        remove_labels=[state_label(current_state)],
    )

    from otto.commands import push
    # Triage decided this issue requires Alice's input — definition of
    # HUMAN_INPUT_REQUIRED (workspace#166).
    #
    # workspace#318: push backend can be unreachable (Pushbullet Pro lapsed,
    # web push not yet deployed, network glitch). The label flip + comment
    # are already done above, so the issue IS correctly parked. Surfacing
    # the push failure as a CLI error would (a) make `otto task needs-input`
    # exit non-zero and confuse worker/manager call sites into thinking the
    # parking failed, and (b) prevent the audit-log "ok" entry from being
    # written. Catch + log instead — operator sees the warning, audit trail
    # records the failure reason, but parking still succeeds.
    push_status = "ok"
    try:
        push.push(
            message=f"[#{num}] needs your input: {questions[:100]}",
            reason=push.PushReason.HUMAN_INPUT_REQUIRED,
        )
    except push.PushError as e:
        push_status = f"failed: {e}"
        print(f"warning: push delivery failed: {e}", file=sys.stderr)

    log.append(
        cmd="task needs-input",
        args={"num": num, "push_status": push_status},
        result="ok",
        by_pane=by_pane,
    )
    print(
        f"#{num} → state:awaiting-input. "
        f"Push: {'sent' if push_status == 'ok' else push_status}.",
        file=sys.stderr,
    )


def dedup_of(*, num: int, of: int, note: str = "", by_pane: str = "manager") -> None:
    """Close `num` as duplicate of `of`. Comments on the canonical issue with cross-link.

    Issue #149: replaces the prior state label with ``closed-as-dup`` (rather
    than removing it outright) so closed-issue queries can filter to triage's
    dedup decisions specifically — e.g.
    ``gh issue list --state closed --label wfm:state:closed-as-dup``.
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    if data.get("state") != "OPEN":
        raise TaskError(f"#{num} is already closed")

    summary = f"This is a duplicate of #{of}. Closing.\n\nNote: {note}" if note else f"This is a duplicate of #{of}. Closing."
    gh.issue_comment(num, repo=WORKSPACE_REPO, body=summary)

    cross = f"Surfaced again via #{num} (closed as dup)."
    if note:
        cross += f"\n\nNote from triage: {note}"
    gh.issue_comment(of, repo=WORKSPACE_REPO, body=cross)

    edit_kwargs: dict = {"add_labels": [state_label("closed-as-dup")]}
    if current_state:
        edit_kwargs["remove_labels"] = [state_label(current_state)]
    gh.issue_edit(num, repo=WORKSPACE_REPO, **edit_kwargs)
    gh.issue_close(num, repo=WORKSPACE_REPO)

    log.append(
        cmd="task dedup-of",
        args={"num": num, "of": of},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} closed as duplicate of #{of}", file=sys.stderr)


def triage_blocked(*, num: int, questions: str, by_pane: str = "manager") -> None:
    """Worker-triage outcome: park the issue waiting on Alice's answer.

    Issue #149. Mirrors ``needs_input`` but is the *triage*-stage equivalent:

    - ``needs_input`` lives in the implementation lifecycle (issue is on
      backlog, work has started, in-flight worker needs Alice's call).
      Pushbullets Alice because the worker is blocked and a slot is held.
    - ``triage_blocked`` lives in the triage lifecycle (issue is being
      decided about). Does NOT Pushbullet — communication is on the
      GitHub issue thread, and the triage worker is one-shot so no slot
      is held while waiting for Alice.

    Acceptable starting states: ``needs-triage`` (the daemon dispatched a
    triage worker but hasn't flipped the state yet — covers a quick
    early-exit) or ``triaging`` (the dispatcher already flipped it).
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    if current_state not in ("needs-triage", "triaging"):
        raise TaskError(
            f"#{num} is in state {current_state!r}; can't flip to "
            f"triage-blocked from there (expected 'needs-triage' or 'triaging')"
        )

    body = (
        f"## Triage paused — needs your answer\n\n"
        f"{questions}\n\n"
        f"_Remove the `{LABEL_PREFIX}state:triage-blocked` label once you've answered "
        f"and the daemon will re-dispatch a fresh triage worker that reads "
        f"your reply._"
    )
    posted = gh.issue_comment(num, repo=WORKSPACE_REPO, body=body)

    # Bump last_triage_seen_comment for symmetry with task.needs_input
    # (workspace#308). triage-blocked isn't in the daemon's awaiting-input
    # scan today, so this is preemptive: if a future label-mishap lands a
    # triage-blocked issue back in awaiting-input, the bot's own comment
    # won't trigger the re_triage flap.
    parsed = issue.parse_body(data.get("body", ""))
    issue.set_last_triage_seen_comment(parsed, posted["created_at"])
    new_body = issue.render_body(parsed)

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=[state_label("triage-blocked")],
        remove_labels=[state_label(current_state)],
    )

    log.append(
        cmd="task triage-blocked",
        args={"num": num},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → state:triage-blocked", file=sys.stderr)


_GATE_ACCEPTABLE_STATES = (
    "needs-triage",
    "triaging",
    "backlog",
    "awaiting-input",
    "gated",  # workspace#317 — re-gate idempotency
)


def gate(*, num: int, on: int, by_pane: str = "manager") -> None:
    """Gate ``num`` on issue ``on`` (workspace#290 + workspace#317).

    Stamps ``gating: #<on>`` into the issue body's wfm-tracking namespace
    so the daemon's re_triage rule defers as long as ``#<on>`` is open.
    Also posts a structured comment and transitions the issue to
    ``wfm:state:gated`` from any acceptable starting state (the cascade
    scenario: a wrongly-committed backlog issue gets gated + restored in
    one call).

    Workspace#317: previously this used ``wfm:state:awaiting-input``.
    Splitting out ``gated`` as its own state keeps Alice's queue
    (``awaiting-input``) for true human-blocked issues only — gating-on-
    a-dependency is a different operating mode and shouldn't pollute the
    decision queue.

    Idempotent: re-gating an already-gated issue rewrites the marker in
    canonical form, posts a fresh comment, but does not touch labels.
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    if current_state not in _GATE_ACCEPTABLE_STATES:
        raise TaskError(
            f"#{num} is in state {current_state!r}; expected one of "
            f"{_GATE_ACCEPTABLE_STATES}. Refusing to gate to avoid "
            f"corrupting the workflow."
        )

    # Post the gating comment first, capture its created_at, then write
    # both the body (with gating + last_triage_seen_comment markers) and
    # the label flip in a single edit. Mirrors the ordering used by
    # ``needs_input`` and ``triage_blocked``: a tiny window where the
    # comment exists on the pre-flip state label, but the daemon's
    # re_triage rule never sees the bot's own comment as new because the
    # marker bump is preemptive (defense-in-depth against any future path
    # that might move a gated issue back into awaiting-input).
    comment_body = (
        f"## Manager: gating on #{on}\n\n"
        f"This issue is held in `{LABEL_PREFIX}state:gated` until #{on} closes. "
        f"The daemon's re_triage rule reads the `gating: #{on}` marker in this "
        f"issue's body and will not auto-triage or auto-dispatch while #{on} "
        f"remains open (workspace#290 + workspace#317).\n\n"
        f"To release manually, run `otto task ungate {num}` in the manager pane."
    )
    posted = gh.issue_comment(num, repo=WORKSPACE_REPO, body=comment_body)

    parsed = issue.parse_body(data.get("body", ""))
    issue.set_gating(parsed, on)
    issue.set_last_triage_seen_comment(parsed, posted["created_at"])
    new_body = issue.render_body(parsed)

    add_labels: list[str] = []
    remove_labels: list[str] = []
    if current_state != "gated":
        add_labels.append(state_label("gated"))
        remove_labels.append(state_label(current_state))

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        body=new_body,
        add_labels=add_labels or None,
        remove_labels=remove_labels or None,
    )
    log.append(
        cmd="task gate",
        args={"num": num, "on": on, "from_state": current_state},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → gated on #{on}", file=sys.stderr)


def ungate(*, num: int, by_pane: str = "manager") -> None:
    """Clear the gating marker on ``num`` (workspace#290).

    Removes ``gating: #N`` from the wfm-tracking block and posts a
    confirmation comment. Does NOT change the state label — the manager
    decides separately whether to flip back to ``needs-triage`` (which
    will re-engage the auto-triage path on the next new comment).

    No-op when the issue carries no gating marker: prints a message and
    exits without editing or commenting.
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    parsed = issue.parse_body(data.get("body", ""))
    existing = issue.get_gating(parsed)
    if existing is None:
        print(f"#{num}: no gating marker present; nothing to do.", file=sys.stderr)
        return

    issue.clear_gating(parsed)
    new_body = issue.render_body(parsed)
    gh.issue_edit(num, repo=WORKSPACE_REPO, body=new_body)
    comment_body = (
        f"## Manager: ungated\n\n"
        f"The `gating: #{existing}` marker has been cleared. The daemon's "
        f"re_triage rule will resume normal handling of new comments on this "
        f"issue (workspace#290)."
    )
    gh.issue_comment(num, repo=WORKSPACE_REPO, body=comment_body)
    log.append(
        cmd="task ungate",
        args={"num": num, "was_gated_on": existing},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → ungated (was gated on #{existing})", file=sys.stderr)


_ICEBOX_ACCEPTABLE_STATES = (
    "needs-triage",
    "triaging",
    "triage-blocked",
    "backlog",
    "awaiting-input",
    "icebox",  # re-icebox idempotency: lets you rewrite the thaw condition
)


def icebox(*, num: int, thaw_condition: str, by_pane: str = "manager") -> None:
    """Move ``num`` into ``wfm:state:icebox``.

    For issues filed for tracking that should not dispatch until a fuzzy
    human-judgment thaw condition is met. Distinct from ``gate`` (which
    blocks on a specific issue closing) and ``awaiting-input`` (which
    expects a short-loop human answer).

    The dispatch queue in ``daemon/tick.py`` is built by positive label
    match on ``backlog``/``needs-triage`` — an issue carrying only
    ``icebox`` is auto-skipped without any rule change. Re-engagement is
    a manual ``gh issue edit --add-label wfm:state:backlog --remove-label
    wfm:state:icebox`` (no partner ``unicebox`` subcommand: rare enough
    to not justify one).

    Re-iceboxing an already-iceboxed issue is idempotent: rewrites the
    structured comment with a fresh thaw-condition note. Useful when the
    thaw signal changes over time.
    """
    if not thaw_condition.strip():
        raise TaskError("--thaw-condition must be a non-empty string")

    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    if data.get("state") != "OPEN":
        raise TaskError(f"#{num} is already closed; nothing to icebox")
    current_state = issue.get_state(data.get("labels", []))
    if current_state not in _ICEBOX_ACCEPTABLE_STATES:
        raise TaskError(
            f"#{num} is in state {current_state!r}; expected one of "
            f"{_ICEBOX_ACCEPTABLE_STATES}. Refusing to icebox to avoid "
            f"corrupting the workflow."
        )

    comment_body = (
        f"## Manager: iceboxed\n\n"
        f"**Thaw condition:** {thaw_condition}\n\n"
        f"This issue is held in `{LABEL_PREFIX}state:icebox` and is invisible to the "
        f"daemon's dispatch queue until the thaw condition is met. To "
        f"re-engage, run "
        f"`gh issue edit {num} --add-label {LABEL_PREFIX}state:backlog "
        f"--remove-label {LABEL_PREFIX}state:icebox` from the manager pane."
    )
    gh.issue_comment(num, repo=WORKSPACE_REPO, body=comment_body)

    add_labels: list[str] = []
    remove_labels: list[str] = []
    if current_state != "icebox":
        add_labels.append(state_label("icebox"))
        remove_labels.append(state_label(current_state))

    if add_labels or remove_labels:
        gh.issue_edit(
            num,
            repo=WORKSPACE_REPO,
            add_labels=add_labels or None,
            remove_labels=remove_labels or None,
        )

    log.append(
        cmd="task icebox",
        args={
            "num": num,
            "thaw_condition": thaw_condition[:200],
            "from_state": current_state,
        },
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → iceboxed (thaw: {thaw_condition[:60]})", file=sys.stderr)


def close_out_of_scope(*, num: int, reason: str, by_pane: str = "manager") -> None:
    """Worker-triage outcome: close the issue as not-a-real-task.

    Issue #149. For genuinely-rejected cases (vague feature wishlist, dupe
    of a discussion, request for behaviour that already works as designed,
    etc.). Mirrors ``dedup_of`` structurally — comment + close + apply
    ``closed-out-of-scope`` label — but without a canonical-target.

    Acceptable starting states: ``needs-triage`` or ``triaging``.
    """
    data = gh.issue_view(num, repo=WORKSPACE_REPO)
    current_state = issue.get_state(data.get("labels", []))
    if data.get("state") != "OPEN":
        raise TaskError(f"#{num} is already closed")
    if current_state not in ("needs-triage", "triaging"):
        raise TaskError(
            f"#{num} is in state {current_state!r}; can't close as "
            f"out-of-scope from there (expected 'needs-triage' or 'triaging')"
        )

    body = f"## Closed by triage as out of scope\n\n{reason}"
    gh.issue_comment(num, repo=WORKSPACE_REPO, body=body)

    gh.issue_edit(
        num,
        repo=WORKSPACE_REPO,
        add_labels=[state_label("closed-out-of-scope")],
        remove_labels=[state_label(current_state)],
    )
    gh.issue_close(num, repo=WORKSPACE_REPO)

    log.append(
        cmd="task close-out-of-scope",
        args={"num": num, "reason": reason[:200]},
        result="ok",
        by_pane=by_pane,
    )
    print(f"#{num} → closed (out-of-scope)", file=sys.stderr)
