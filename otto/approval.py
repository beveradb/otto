"""Canonical `/approve` + `wfm:plan-approved` detection (workspace#1502).

The regex + markdown-stripping + bot-author guard that decide whether a GitHub
comment is an authorized ``/approve`` invocation used to live as private helpers
in :mod:`otto.daemon.rules.redispatch_on_approve`. workspace#1502 added a second
consumer — the ``guard-plan-pr-merge`` PreToolUse hook, which must answer "is
this issue approved?" with *exactly* the same semantics the daemon uses, or the
two would drift (a comment the daemon treats as approval that the hook does not,
or vice versa, is a latent gate inconsistency).

So the canonical predicate lives here, in a leaf module depending only on
:mod:`otto.github_app` + stdlib ``re``. ``redispatch_on_approve`` imports these
names; the hook imports :func:`is_plan_approved`. One source of truth.

History baked into the regex (do not regress):

- workspace#1278 — ``/approve`` must be the FIRST non-whitespace token of the
  body. Worker report comments mention ``/approve`` as prose ("blocked after
  /approve") which must NOT count, or an N-worker redispatch loop results
  (workspace#1265).
- workspace#1251 — strip fenced code / inline code / HTML comments first. A
  backtick-quoted ``/approve`` is a *reference*, not an invocation; the daemon's
  own auto-release comment quotes it that way and would otherwise self-trigger.
- workspace#1424 — a ``…[bot]`` author can never approve (the otto system must
  not approve its own gate).
"""
from __future__ import annotations

import re

from otto import github_app
from otto.config import LABEL_PREFIX

# The label applied to signal plan approval (the third approval surface
# alongside an `/approve` comment on the issue or the plan PR).
PLAN_APPROVED_LABEL = f"{LABEL_PREFIX}plan-approved"

# `\A\s*` anchors to start-of-string + optional leading whitespace; `\b` keeps
# protection against /approver / disapprove. Case-insensitive per the kickoff
# template convention. See module docstring for the workspace#1278 rationale.
_APPROVE_RE = re.compile(r"\A\s*/approve\b", re.IGNORECASE)

# workspace#1251 — stripped (in this order) before scanning for /approve.
_CODE_FENCE_RE = re.compile(r"```.*?```", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`+[^`\n]+`+")


def strip_quoted_markdown(body: str) -> str:
    """Remove fenced code blocks, HTML comments, and inline code spans.

    Order matters: fenced blocks first (they may contain backticks and HTML
    comments), then HTML comments, then inline code spans.
    """
    body = _CODE_FENCE_RE.sub("", body)
    body = _HTML_COMMENT_RE.sub("", body)
    body = _INLINE_CODE_RE.sub("", body)
    return body


def is_approve_comment(comment: dict, authors: frozenset[str]) -> bool:
    """True iff ``comment`` is an authorized, non-bot ``/approve`` invocation.

    ``authors`` is the human allowlist (``config.approve_authors()``). A
    ``…[bot]`` author is rejected outright (workspace#1424) even though the
    allowlist already wouldn't contain a bot login — belt-and-suspenders that
    documents the self-approve guard.
    """
    login = (comment.get("author") or {}).get("login", "")
    if github_app.is_bot_author(login):
        return False
    if login not in authors:
        return False
    body = comment.get("body", "") or ""
    body = strip_quoted_markdown(body)
    return bool(_APPROVE_RE.search(body))


def _has_plan_approved_label(labels: list[dict]) -> bool:
    return any(lbl.get("name") == PLAN_APPROVED_LABEL for lbl in labels or [])


def is_plan_approved(
    *,
    labels: list[dict],
    issue_comments: list[dict],
    pr_comments: list[dict] | None,
    authors: frozenset[str],
) -> bool:
    """Has this plan-review-required issue been approved?

    Approved iff ANY of:

    - the ``wfm:plan-approved`` label is present on the issue, OR
    - an authorized non-bot ``/approve`` comment exists on the issue, OR
    - an authorized non-bot ``/approve`` comment exists on the (best-effort)
      target PR.

    Mirrors the approval surface the worker kickoff (`_PLAN_REVIEW_BLOCK`) tells
    the worker to poll. ``pr_comments`` may be ``None`` / empty when the PR
    couldn't be resolved — the issue-level signals then stand alone.
    """
    if _has_plan_approved_label(labels):
        return True
    for comment in issue_comments or []:
        if is_approve_comment(comment, authors):
            return True
    for comment in pr_comments or []:
        if is_approve_comment(comment, authors):
            return True
    return False
