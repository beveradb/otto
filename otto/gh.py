"""Thin wrapper around the `gh` CLI."""
from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any

from otto import github_app


class GhError(RuntimeError):
    """Raised when `gh` fails unexpectedly."""


def _bot_env(repo: str | None) -> dict[str, str] | None:
    """Return a subprocess env that authes ``gh`` as the otto bot for ``repo``.

    Workspace#1424 — WFM-toolchain *writes* (comments, label/issue edits) are
    re-authored as ``otto-bot[bot]`` so the system's posts are
    distinguishable from Alice's own (the engagement-reset clock and the
    ``/approve`` guard key off author). We mint a per-repo installation token
    and override ``GH_TOKEN`` for just that subprocess.

    Returns ``None`` — meaning "run with the inherited env (the ambient PAT)" —
    whenever the bot is unconfigured, the App isn't installed on ``repo``
    (protocol / e2e-sites), or any mint step fails. Fully fail-soft: a token
    hiccup must never block a write, it just falls back to the PAT exactly as
    before this change. Reads are never re-authored (the PAT has broad scope and
    the App is installed on only 4 repos).
    """
    if not repo:
        return None
    try:
        token = github_app.token_for_repo(repo)
    except Exception:
        return None
    if not token:
        return None
    env = dict(os.environ)
    env["GH_TOKEN"] = token
    # gh also honours GITHUB_TOKEN; pin both to the bot so neither the
    # inherited PAT nor a hosts.yml entry shadows the override.
    env["GITHUB_TOKEN"] = token
    return env


# workspace#319 — characters that GitHub search interprets as qualifier
# syntax (``key:value``, ``key>value``, ``key=value``). When a free-form
# query (typically an issue title) contains these, the qualifier path
# kicks in and the search returns nothing useful — the audit log entry
# at 2026-04-28T13:58:45Z captured one such failure on a title containing
# ``:`` and ``=``. Stripping these characters before passing to gh search
# is safer than trying to escape them — escapes are syntax-version
# dependent and gh's own help text is silent on the matter.
_GH_SEARCH_QUALIFIER_CHARS = re.compile(r"[:<>=]")


def sanitize_search_query(query: str, *, max_words: int = 8) -> str:
    """Strip gh-search qualifier characters from a free-form text query.

    Issue titles like ``"otto VM regression: ARM_USE_CLI=true"`` would
    otherwise be parsed as ``regression:`` (an unknown qualifier) plus
    ``ARM_USE_CLI=true`` (another qualifier-shaped token). Replace those
    characters with spaces, drop tokens that start with ``-`` (gh treats
    leading-dash as exclusion), then word-tokenize and cap at
    ``max_words`` so the resulting phrase is concise.

    Empty input returns ``""`` unchanged so callers can pass a label-only
    query without being forced to construct fake text.
    """
    if not query:
        return ""
    cleaned = _GH_SEARCH_QUALIFIER_CHARS.sub(" ", query)
    tokens = [t for t in cleaned.split() if t and not t.startswith("-")]
    return " ".join(tokens[:max_words])


def _run(
    cmd: list[str],
    *,
    allow_fail: bool = False,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env)
    if proc.returncode != 0 and not allow_fail:
        raise GhError(f"`{' '.join(cmd)}` failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc


def issue_view(num: int, *, repo: str, fields: tuple[str, ...] = ("body", "title", "labels", "state", "comments")) -> dict[str, Any]:
    cmd = [
        "gh", "issue", "view", str(num),
        "--repo", repo,
        "--json", ",".join(fields),
    ]
    proc = _run(cmd)
    return json.loads(proc.stdout)


def issue_create(*, repo: str, title: str, body: str, labels: list[str]) -> str:
    cmd = ["gh", "issue", "create", "--repo", repo, "--title", title, "--body", body]
    for label in labels:
        cmd.extend(["--label", label])
    proc = _run(cmd, env=_bot_env(repo))
    return proc.stdout.strip()


def issue_edit(
    num: int,
    *,
    repo: str,
    body: str | None = None,
    title: str | None = None,
    add_labels: list[str] | None = None,
    remove_labels: list[str] | None = None,
) -> None:
    if body is None and title is None and not add_labels and not remove_labels:
        return  # nothing to do
    cmd = ["gh", "issue", "edit", str(num), "--repo", repo]
    if body is not None:
        cmd.extend(["--body", body])
    if title is not None:
        cmd.extend(["--title", title])
    for label in add_labels or []:
        cmd.extend(["--add-label", label])
    for label in remove_labels or []:
        cmd.extend(["--remove-label", label])
    _run(cmd, env=_bot_env(repo))


def issue_close(num: int, *, repo: str, comment: str | None = None) -> None:
    cmd = ["gh", "issue", "close", str(num), "--repo", repo]
    if comment:
        cmd.extend(["--comment", comment])
    _run(cmd, env=_bot_env(repo))


def issue_comment(num: int, *, repo: str, body: str) -> dict[str, str]:
    """Post a comment and return ``{"html_url": ..., "created_at": ...}``.

    Uses ``gh api`` over stdin instead of ``gh issue comment`` so we capture
    the response payload — specifically ``created_at``, which callers
    (``task.needs_input``, ``task.triage_blocked``) write into the issue
    body's ``last_triage_seen_comment`` marker to prevent the daemon's
    re_triage rule from flapping on the bot's own comment (workspace#308).

    Stdin (``--input -``) handles multi-line bodies cleanly without the
    form-encoding gotchas of ``-f body=...``.
    """
    payload = json.dumps({"body": body})
    cmd = [
        "gh", "api", f"repos/{repo}/issues/{num}/comments",
        "-X", "POST", "--input", "-",
    ]
    proc = subprocess.run(
        cmd, input=payload, capture_output=True, text=True, env=_bot_env(repo),
    )
    if proc.returncode != 0:
        raise GhError(f"`{' '.join(cmd)}` failed: {proc.stderr.strip() or proc.stdout.strip()}")
    response = json.loads(proc.stdout)
    return {"html_url": response["html_url"], "created_at": response["created_at"]}


def issue_search(
    *,
    repo: str,
    query: str = "",
    labels: list[str] | None = None,
    state: str = "open",
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Search issues. Returns list of {number, title, state, labels, body}."""
    cmd = [
        "gh", "search", "issues",
        f"repo:{repo}",
        f"is:{state}" if state != "all" else "is:issue",
        "--json", "number,title,state,labels,body,url",
        "--limit", str(limit),
    ]
    if labels:
        for label in labels:
            cmd.append(f"label:{label}")
    # workspace#319 — sanitize free-form query so qualifier-shaped tokens
    # (``regression:``, ``ARM_USE_CLI=true``) don't get parsed as gh search
    # qualifiers. Both call sites (``daemon.apply.apply_triage`` and
    # ``commands.task.triage``) pass issue-title text that may contain
    # ``:`` / ``=`` — sanitize once here so all callers benefit.
    sanitized = sanitize_search_query(query)
    if sanitized:
        cmd.append(sanitized)
    proc = _run(cmd)
    return json.loads(proc.stdout)


def issue_list(
    *,
    repo: str,
    labels: list[str] | None = None,
    state: str = "open",
    limit: int = 50,
) -> list[dict[str, Any]]:
    cmd = [
        "gh", "issue", "list", "--repo", repo,
        "--state", state,
        "--limit", str(limit),
        # workspace#1152: ``author`` is forensic context for the
        # orphan-to-triage rule's audit-log entries. Cheap to fetch
        # (one extra JSON field per issue); additive change — every
        # existing caller already ignores unknown keys.
        "--json", "number,title,labels,state,body,url,createdAt,author",
    ]
    for label in labels or []:
        cmd.extend(["--label", label])
    proc = _run(cmd)
    return json.loads(proc.stdout)


def pr_view(
    num: int,
    *,
    repo: str,
    fields: tuple[str, ...] = (
        "state", "mergeStateStatus", "mergeable", "createdAt",
    ),
) -> dict[str, Any]:
    """Workspace#751: thin wrapper around ``gh pr view --json ...``.

    Mirrors ``issue_view``. The default ``fields`` set is what
    ``pr_conflict_block`` needs:

    - ``state`` — ``OPEN`` / ``CLOSED`` / ``MERGED``.
    - ``mergeStateStatus`` — ``CLEAN`` / ``DIRTY`` / ``BEHIND`` / ``BLOCKED``
      / ``UNKNOWN`` / ``HAS_HOOKS`` / ``UNSTABLE``.
    - ``mergeable`` — ``MERGEABLE`` / ``CONFLICTING`` / ``UNKNOWN``.
    - ``createdAt`` — ISO-8601 timestamp; used to skip racy fresh PRs
      whose ``mergeStateStatus`` may transiently be ``UNKNOWN``.
    """
    cmd = [
        "gh", "pr", "view", str(num),
        "--repo", repo,
        "--json", ",".join(fields),
    ]
    proc = _run(cmd)
    return json.loads(proc.stdout)


_XREF_PR_QUERY = """
query($owner: String!, $name: String!, $num: Int!, $first: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $num) {
      timelineItems(first: $first, itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          ... on CrossReferencedEvent {
            source {
              ... on PullRequest {
                number
                repository { nameWithOwner }
              }
            }
          }
        }
      }
    }
  }
}
"""


def issue_cross_referenced_prs(
    num: int, *, repo: str, limit: int = 100,
) -> list[tuple[str, int]]:
    """Workspace#1503: return ``[(repo_short, pr_num), ...]`` for PRs that
    reference issue ``num`` via the GitHub **cross-reference timeline**.

    A PR whose body contains ``Refs #N`` / ``Closes #N`` (same-repo) or
    ``Closes <org>/<repo>#N`` (cross-repo) creates a ``CrossReferencedEvent`` on
    the target issue's timeline — but **no comment** and **no ``Repos affected``
    entry**. ``extract_pr_urls`` (body + comment scan) misses these, which
    false-recovered the actively-worked #1494 (its only open PR, #1497,
    referenced it solely via the PR body). This GraphQL query is the discovery
    path that closes that gap; ``gh issue view --json`` does not expose
    ``timelineItems``.

    Only same-org (``acme/*``) PR sources are returned, matching the
    tight scope of ``extract_pr_urls``; cross-org refs are dropped. Non-PR
    timeline sources (issue→issue cross-references) arrive as empty ``{}`` nodes
    and are filtered out. PR **state** is intentionally NOT returned — the caller
    classifies via ``pr_view`` so OPEN/MERGED/CLOSED handling stays in one place.

    Capped at ``limit`` (default 100) timeline items, no pagination — otto issues
    never approach that many cross-references. Raises ``GhError`` on a gh/GraphQL
    failure (the daemon's recover rule catches it and fails safe → no recovery).
    """
    owner, _, name = repo.partition("/")
    cmd = [
        "gh", "api", "graphql",
        "-F", f"owner={owner}",
        "-F", f"name={name}",
        "-F", f"num={num}",
        "-F", f"first={limit}",
        "-f", f"query={_XREF_PR_QUERY}",
    ]
    proc = _run(cmd)
    data = json.loads(proc.stdout)
    nodes = (
        ((data.get("data") or {}).get("repository") or {}).get("issue") or {}
    ).get("timelineItems", {}).get("nodes") or []

    out: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for node in nodes:
        source = (node or {}).get("source") or {}
        pr_num = source.get("number")
        name_with_owner = (source.get("repository") or {}).get("nameWithOwner")
        if pr_num is None or not name_with_owner:
            continue  # non-PR source (issue cross-ref) → empty {} node
        src_owner, _, src_repo = name_with_owner.partition("/")
        if src_owner != owner or not src_repo:
            continue  # cross-org → ignore, mirroring extract_pr_urls scope
        key = (src_repo, int(pr_num))
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def pr_disable_auto_merge(num: int, *, repo: str) -> None:
    """Workspace#1494: disable auto-merge on a PR (``gh pr merge --disable-auto``).

    Used by the ``disable_premature_plan_automerge`` daemon backstop to strip
    auto-merge from a ``plan-review-required`` worker's plan PR before CI can
    merge it ahead of plan review. Authed as the otto bot (``_bot_env``) so the
    action is attributable to the system, not Alice's PAT.

    Raises ``GhError`` if the call fails — the caller (apply layer) catches it
    and records a ``skipped`` result. Common benign failures: the PR already
    merged/closed, or auto-merge was never enabled — in both cases
    ``--disable-auto`` exits non-zero, which is fine: the desired end state
    (auto-merge not pending) already holds.
    """
    cmd = ["gh", "pr", "merge", str(num), "--repo", repo, "--disable-auto"]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, env=_bot_env(repo),
    )
    if proc.returncode != 0:
        raise GhError(
            f"`{' '.join(cmd)}` failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )


def pr_comment(num: int, *, repo: str, body: str) -> dict[str, str]:
    """Workspace#944: post a comment to a PR. Mirror of ``issue_comment``.

    PRs are issues at the GH API layer, so this routes through the same
    ``/repos/{repo}/issues/{num}/comments`` endpoint as ``issue_comment``.
    Returns ``{"html_url", "created_at"}`` for the new comment so callers
    can record the URL in the audit log / log.jsonl.

    Uses stdin (``--input -``) to avoid form-encoding gotchas with
    multi-line bodies (the comment body contains a ``\\`\\`\\`bash`` block).
    """
    payload = json.dumps({"body": body})
    cmd = [
        "gh", "api", f"repos/{repo}/issues/{num}/comments",
        "-X", "POST", "--input", "-",
    ]
    proc = subprocess.run(
        cmd, input=payload, capture_output=True, text=True, env=_bot_env(repo),
    )
    if proc.returncode != 0:
        raise GhError(
            f"`{' '.join(cmd)}` failed: "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    response = json.loads(proc.stdout)
    return {
        "html_url": response["html_url"],
        "created_at": response["created_at"],
    }


def pr_comments_list(num: int, *, repo: str) -> list[dict[str, Any]]:
    """Workspace#944: list comments on a PR (issue-API alias).

    Returns the raw GH API response — each entry has ``id``, ``body``,
    ``user.login``, ``created_at``. Used by ``pr_conflict_open_prs``
    to dedup re-posting the same fingerprint marker across daemon
    restarts / multi-VM races.

    Lightweight: no pagination — workers' PRs rarely accumulate more
    than the default 30-comment page, and the dedup only needs to
    find OUR markers, not survey the full discussion. If pagination
    ever becomes relevant, switch to ``--paginate``.
    """
    cmd = [
        "gh", "api", f"repos/{repo}/issues/{num}/comments",
    ]
    proc = _run(cmd)
    return json.loads(proc.stdout)


def label_create(*, repo: str, name: str, color: str = "ededed", description: str = "") -> None:
    """Idempotent — silently no-ops if label exists."""
    cmd = ["gh", "label", "create", name, "--repo", repo, "--color", color]
    if description:
        cmd.extend(["--description", description])
    _run(cmd, allow_fail=True, env=_bot_env(repo))
