"""Tests for the orphan_to_triage rule (workspace#1152).

An "orphan" is an open workspace issue with no ``otto:state:*`` label —
invisible to ``dispatch_to_idle``. The rule attaches
``otto:state:needs-triage`` so the existing dispatch path picks it up
on the next tick.

The rule is pure (no gh calls — ``tick.py`` supplies the open-issue
list) so these tests just exercise the predicate + cap logic against
fixture issues.
"""
from __future__ import annotations

from otto.config import STATES
from otto.daemon import actions
from otto.daemon.rules import orphan_to_triage


def _issue(
    num: int,
    *,
    title: str = "an issue",
    labels: list[str] | None = None,
    author: str | None = "alice",
    created_at: str | None = "2026-05-19T22:30:00Z",
) -> dict:
    """Build a fake gh issue dict mirroring ``gh issue list``'s response shape."""
    raw: dict = {
        "number": num,
        "title": title,
        "labels": [{"name": n} for n in (labels or [])],
        "createdAt": created_at,
    }
    if author is not None:
        raw["author"] = {"login": author}
    else:
        raw["author"] = None
    return raw


class TestOrphanToTriageRule:
    def test_emits_action_for_orphan(self):
        result = orphan_to_triage.decide(open_issues=[_issue(101)])
        assert result == [
            actions.OrphanToTriageAction(
                issue_num=101,
                issue_title="an issue",
                author_login="alice",
                created_at="2026-05-19T22:30:00Z",
            ),
        ]

    def test_skips_issue_with_state_label(self):
        """Any otto:state:* label disqualifies the issue from orphan detection.

        Spot-check every state in ``otto.config.STATES`` so a future state
        added to the registry can't accidentally re-introduce orphan-fire
        on a labelled issue.
        """
        for state in STATES:
            issue = _issue(101, labels=[f"otto:state:{state}"])
            assert orphan_to_triage.decide(open_issues=[issue]) == [], (
                f"orphan rule fired on issue carrying otto:state:{state}"
            )

    def test_skips_issue_with_needs_triage_already(self):
        """Belt-and-braces: an already-labelled needs-triage issue does NOT
        re-fire. Covered by the parametric state loop above, but called
        out separately because it's the most common false-positive case."""
        issue = _issue(101, labels=["otto:state:needs-triage"])
        assert orphan_to_triage.decide(open_issues=[issue]) == []

    def test_skips_claimed_issue(self):
        """Workspace#370: claimed issues are externally owned. The orphan
        rule skips them to mirror ``dispatch_to_idle._is_claimed``."""
        issue = _issue(101, labels=["otto:claimed-by:laptop-orchestrator"])
        assert orphan_to_triage.decide(open_issues=[issue]) == []

    def test_skips_claimed_issue_even_with_other_labels(self):
        """A claimed issue carrying non-state labels (priority, source,
        repo, etc.) still gets skipped — the claim-namespace match
        takes precedence over the lack-of-state-label trigger."""
        issue = _issue(
            101,
            labels=[
                "otto:claimed-by:laptop-orchestrator",
                "otto:priority:p2",
                "otto:repo:workspace",
            ],
        )
        assert orphan_to_triage.decide(open_issues=[issue]) == []

    def test_empty_pool_no_action(self):
        assert orphan_to_triage.decide(open_issues=[]) == []

    def test_cap_one_per_tick_default(self):
        """Default cap=1 means only the first orphan fires; the rest
        drain on subsequent ticks. Conservative-default per the plan
        doc to bound the blast radius of a future mass-mis-fire."""
        issues = [_issue(num) for num in (101, 102, 103)]
        result = orphan_to_triage.decide(open_issues=issues)
        assert len(result) == 1
        assert result[0].issue_num == 101

    def test_custom_cap_allows_more(self):
        """Cap is parametric, not hard-coded. Tests pass cap=2 to
        verify the knob and incidentally documents that callers can
        widen the cap if/when the conservative default proves overly
        restrictive."""
        issues = [_issue(num) for num in (101, 102, 103)]
        result = orphan_to_triage.decide(open_issues=issues, cap=2)
        assert [a.issue_num for a in result] == [101, 102]

    def test_preserves_input_order(self):
        """Rule iterates the supplied list in order; ``tick.py`` passes
        ``gh issue list`` output which is newest-first by default."""
        issues = [_issue(num) for num in (10, 5, 20)]
        [action] = orphan_to_triage.decide(open_issues=issues)
        assert action.issue_num == 10

    def test_mixed_pool_only_fires_for_orphans(self):
        """Pool with some orphans + some labelled issues: only orphans
        contribute toward the cap; labelled issues are silently
        skipped (no action emitted, no cap consumed)."""
        issues = [
            _issue(101, labels=["otto:state:backlog"]),       # skip
            _issue(102, labels=["otto:state:in-progress"]),   # skip
            _issue(103),                                      # orphan — fires
            _issue(104),                                      # orphan — capped
        ]
        result = orphan_to_triage.decide(open_issues=issues)
        assert [a.issue_num for a in result] == [103]

    def test_missing_author_falls_back_to_empty_string(self):
        """Bot-filed or legacy issues may have ``author: null``. The
        rule emits the action with ``author_login=""`` rather than
        raising — the field is forensic context only."""
        issue = _issue(101, author=None)
        [action] = orphan_to_triage.decide(open_issues=[issue])
        assert action.author_login == ""

    def test_missing_author_login_falls_back_to_empty_string(self):
        """Edge case: ``author`` dict present but ``login`` key missing."""
        issue = _issue(101)
        issue["author"] = {"name": "Some User"}  # no "login" key
        [action] = orphan_to_triage.decide(open_issues=[issue])
        assert action.author_login == ""

    def test_missing_created_at_falls_back_to_empty_string(self):
        """``createdAt`` is forensic context; missing value should not
        cause a crash."""
        issue = _issue(101, created_at=None)
        [action] = orphan_to_triage.decide(open_issues=[issue])
        assert action.created_at == ""

    def test_missing_title_falls_back_to_empty_string(self):
        issue = _issue(101)
        issue["title"] = None
        [action] = orphan_to_triage.decide(open_issues=[issue])
        assert action.issue_title == ""

    def test_issue_with_only_non_state_labels_is_orphan(self):
        """An issue carrying priority/repo/source labels but no state
        label is still an orphan. Real example: workspace#1048 currently
        carries only ``otto:priority:p1``."""
        issue = _issue(101, labels=["otto:priority:p1"])
        result = orphan_to_triage.decide(open_issues=[issue])
        assert len(result) == 1
        assert result[0].issue_num == 101
