"""Tests for the close_on_dev_merge rule (workspace#1423).

Belt-and-suspenders backstop from the workspace#1417 autonomy-posture
redesign (§3C). Closes a tracking issue whose fix shipped to ``dev`` —
ALL referenced PRs ``MERGED`` AND the ``<!-- otto:dev-validated -->`` marker
present — for the edge where the worker never reached ``otto complete``
(crash, manual merge, monitor-merged PR).

Key guards under test:
- fires only when ALL referenced PRs are MERGED + the marker is present;
- no-op when any PR is still OPEN;
- no-op when the marker is absent (→ leave open; /wfm-review flags it);
- no-op when zero PRs are referenced (never close a fix-less issue);
- dedup via the close audit comment + the CLOSED-state skip (multi-VM safe);
- fail-safe skip on a transient fetcher exception (next tick retries).
"""
from __future__ import annotations

import pytest

from otto.commands.validate import DEV_VALIDATED_MARKER
from otto.daemon import actions
from otto.daemon.rules import close_on_dev_merge
from otto.daemon.rules.close_on_dev_merge import CLOSE_AUDIT_MARKER


def _summary(num: int, *, state: str = "in-progress") -> dict:
    """A gh issue_list summary dict (number + labels), the candidate shape."""
    return {
        "number": num,
        "labels": [{"name": f"otto:state:{state}"}],
    }


def _body_with_repos(repos: list[str]) -> str:
    """Canonical body with a ``## Repos affected`` section, PR placeholders
    (the backstop case — a worker that never reached ``otto complete`` leaves
    the PR URLs unstamped in the body)."""
    lines = ["## Brief\n(b)\n\n## Repos affected"]
    for r in repos:
        lines.append(f"- [ ] {r} — _PR will go here once opened_")
    lines.append("\n## Notes / context\n(n)\n")
    return "\n".join(lines)


def _pr_url(repo: str, num: int) -> str:
    return f"https://github.com/acme/{repo}/pull/{num}"


def _validated_comment(*, evidence: str) -> dict:
    """A ``otto validate`` marker comment (carries the hidden token)."""
    return {
        "author": {"login": "alice"},
        "createdAt": "2026-06-01T10:00:00Z",
        "body": f"✅ dev-validated: {evidence}\n\n{DEV_VALIDATED_MARKER}",
        "url": "https://github.com/acme/workspace/issues/1/#issuecomment-1",
    }


@pytest.fixture
def fetchers():
    """Configurable issue_fetcher + pr_state_fetcher with call tracking.

    Returns ``(issues, pr_states, calls)``:
    - ``issues[num]`` → the full ``gh issue view`` dict (state/labels/body/comments).
    - ``pr_states[(full_repo, num)]`` → "MERGED"|"OPEN"|... (missing → fetcher raises).
    - ``calls`` records ("issue", num) / ("pr", repo, num) for short-circuit asserts.
    """
    issues: dict[int, dict] = {}
    pr_states: dict[tuple[str, int], str] = {}
    calls: list[tuple] = []

    def issue_fetcher(num: int) -> dict:
        calls.append(("issue", num))
        if num not in issues:
            raise RuntimeError(f"test stub: no issue set for #{num}")
        return issues[num]

    def pr_state_fetcher(full_repo: str, pr_num: int):
        calls.append(("pr", full_repo, pr_num))
        return pr_states.get((full_repo, pr_num))  # None when unset (treated as not-merged)

    return issues, pr_states, calls, issue_fetcher, pr_state_fetcher


def _run(candidates, fetchers):
    issues, pr_states, calls, issue_fetcher, pr_state_fetcher = fetchers
    return close_on_dev_merge.decide(
        candidate_issues=candidates,
        issue_fetcher=issue_fetcher,
        pr_state_fetcher=pr_state_fetcher,
    )


class TestCloseOnDevMergeRule:
    def test_fires_when_all_merged_and_marker_in_comment(self, fetchers):
        issues, pr_states, calls, *_ = fetchers
        issues[200] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),
            "comments": [
                _validated_comment(
                    evidence=f"deployed, smoke green {_pr_url('backend', 1330)}",
                ),
            ],
        }
        pr_states[("acme/backend", 1330)] = "MERGED"

        result = _run([_summary(200)], fetchers)
        assert result == [
            actions.CloseOnDevMergeAction(
                issue_num=200,
                merged_pr_refs=("backend#1330",),
                validated_marker_url=(
                    "https://github.com/acme/workspace/issues/1/#issuecomment-1"
                ),
            ),
        ]

    def test_fires_when_marker_in_body_pr_in_body(self, fetchers):
        issues, pr_states, *_ = fetchers
        # Marker in the body AND the PR URL stamped into the Repos-affected
        # row (the only body-discoverable source). PR discovery deliberately
        # does NOT scan plain comments, so the body is the trustworthy source
        # here.
        body = (
            "## Brief\n(b)\n\n## Repos affected\n"
            f"- [ ] backend — {_pr_url('backend', 1331)}\n"
            f"\n## Notes / context\n(n)\n{DEV_VALIDATED_MARKER}\n"
        )
        issues[201] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:awaiting-input"}],
            "body": body,
            "comments": [],
        }
        pr_states[("acme/backend", 1331)] = "MERGED"

        [action] = _run([_summary(201, state="awaiting-input")], fetchers)
        assert action.issue_num == 201
        assert action.merged_pr_refs == ("backend#1331",)
        # Marker in body → no comment URL to attribute.
        assert action.validated_marker_url == ""

    def test_unrelated_merged_pr_in_plain_comment_does_not_close(self, fetchers):
        """Premature-close guard: a stray "see also <merged PR>" reference in
        an ordinary comment must NOT be treated as a fix PR. With the real fix
        PR undiscoverable and only the stray (merged) ref in a non-marker
        comment, the old all-comment scan would have closed prematurely; the
        marker-comment-only scan finds zero trusted PRs → leaves it open."""
        issues, pr_states, calls, *_ = fetchers
        issues[212] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),  # placeholder, no URL
            "comments": [
                # dev-validated marker, but evidence carries NO PR link
                _validated_comment(evidence="smoke green in dev"),
                # stray reference to an unrelated, already-merged PR
                {"author": {"login": "alice"},
                 "createdAt": "2026-06-01T08:00:00Z",
                 "body": f"this is similar to {_pr_url('backend', 800)} from last week"},
            ],
        }
        pr_states[("acme/backend", 800)] = "MERGED"

        assert _run([_summary(212)], fetchers) == []
        # The stray PR was never even looked up — it isn't a trusted ref.
        assert ("pr", "acme/backend", 800) not in calls

    def test_fires_multi_repo_all_merged(self, fetchers):
        issues, pr_states, *_ = fetchers
        issues[202] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend", "frontend"]),
            "comments": [
                _validated_comment(
                    evidence=(
                        f"both deployed {_pr_url('backend', 10)} "
                        f"{_pr_url('frontend', 20)}"
                    ),
                ),
            ],
        }
        pr_states[("acme/backend", 10)] = "MERGED"
        pr_states[("acme/frontend", 20)] = "MERGED"

        [action] = _run([_summary(202)], fetchers)
        assert action.merged_pr_refs == ("backend#10", "frontend#20")

    def test_no_op_when_a_pr_is_open(self, fetchers):
        issues, pr_states, *_ = fetchers
        issues[203] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend", "frontend"]),
            "comments": [
                _validated_comment(
                    evidence=(
                        f"{_pr_url('backend', 10)} {_pr_url('frontend', 20)}"
                    ),
                ),
            ],
        }
        pr_states[("acme/backend", 10)] = "MERGED"
        pr_states[("acme/frontend", 20)] = "OPEN"  # not yet merged

        assert _run([_summary(203)], fetchers) == []

    def test_no_op_when_marker_absent(self, fetchers):
        issues, pr_states, calls, *_ = fetchers
        # All PRs merged, but NO dev-validated marker anywhere → leave open.
        issues[204] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),
            "comments": [
                {"author": {"login": "alice"},
                 "createdAt": "2026-06-01T09:00:00Z",
                 "body": f"merged {_pr_url('backend', 1330)}"},
            ],
        }
        pr_states[("acme/backend", 1330)] = "MERGED"

        assert _run([_summary(204)], fetchers) == []
        # No PR lookup needed — marker check short-circuits before it.
        assert ("pr", "acme/backend", 1330) not in calls

    def test_no_op_when_no_prs_referenced(self, fetchers):
        issues, *_ = fetchers
        # Marker present but no PR URL anywhere → never close a fix-less issue.
        issues[205] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),
            "comments": [_validated_comment(evidence="validated, no link given")],
        }
        assert _run([_summary(205)], fetchers) == []

    def test_no_op_when_already_closed(self, fetchers):
        issues, pr_states, calls, *_ = fetchers
        issues[206] = {
            "state": "CLOSED",
            "labels": [{"name": "otto:state:done"}],
            "body": _body_with_repos(["backend"]),
            "comments": [
                _validated_comment(evidence=_pr_url("backend", 1330)),
            ],
        }
        pr_states[("acme/backend", 1330)] = "MERGED"
        assert _run([_summary(206)], fetchers) == []

    def test_no_op_and_dedup_when_audit_marker_present(self, fetchers):
        issues, pr_states, *_ = fetchers
        # A prior tick / another VM already closed-and-reopened? The audit
        # marker comment is the belt-and-suspenders dedup.
        issues[207] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),
            "comments": [
                _validated_comment(evidence=_pr_url("backend", 1330)),
                {"author": {"login": "alice"},
                 "createdAt": "2026-06-01T11:00:00Z",
                 "body": f"otto auto-close backstop\n\n{CLOSE_AUDIT_MARKER}"},
            ],
        }
        pr_states[("acme/backend", 1330)] = "MERGED"
        assert _run([_summary(207)], fetchers) == []

    def test_skips_on_fetcher_exception(self, fetchers):
        # issue_fetcher raises (no issue set) → fail-safe skip, no crash.
        assert _run([_summary(999)], fetchers) == []

    def test_skips_candidate_not_in_scope_state(self, fetchers):
        issues, pr_states, calls, *_ = fetchers
        # A summary that isn't in-progress/awaiting-input must short-circuit
        # before any gh fetch.
        assert _run([_summary(208, state="backlog")], fetchers) == []
        assert calls == []

    def test_rechecks_authoritative_labels(self, fetchers):
        issues, pr_states, *_ = fetchers
        # Summary says in-progress, but the authoritative fetch says backlog
        # (label changed between list + view) → skip.
        issues[209] = {
            "state": "OPEN",
            "labels": [{"name": "otto:state:backlog"}],
            "body": _body_with_repos(["backend"]),
            "comments": [_validated_comment(evidence=_pr_url("backend", 1330))],
        }
        pr_states[("acme/backend", 1330)] = "MERGED"
        assert _run([_summary(209)], fetchers) == []

    def test_mixed_pool_only_emits_for_eligible(self, fetchers):
        issues, pr_states, *_ = fetchers
        issues[210] = {  # eligible
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["backend"]),
            "comments": [_validated_comment(evidence=_pr_url("backend", 1))],
        }
        issues[211] = {  # PR still open
            "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}],
            "body": _body_with_repos(["frontend"]),
            "comments": [_validated_comment(evidence=_pr_url("frontend", 2))],
        }
        pr_states[("acme/backend", 1)] = "MERGED"
        pr_states[("acme/frontend", 2)] = "OPEN"
        result = _run([_summary(210), _summary(211)], fetchers)
        assert [a.issue_num for a in result] == [210]

    def test_empty_pool_no_action(self, fetchers):
        *_, calls, _, _ = fetchers
        assert _run([], fetchers) == []
        assert calls == []
