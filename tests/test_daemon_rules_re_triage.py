"""Tests for the re_triage rule.

Marker is the comment's ISO-8601 ``createdAt`` (workspace#217), not the
GraphQL node id which can't be int-coerced.
"""
from otto.daemon import actions
from otto.daemon.rules import re_triage


def _comment(created_at: str, gid: str = "IC_kwDOQ7N3488AAAABAjpL0Q") -> dict:
    """Mirror gh's `--json comments` shape: GraphQL global node id + ISO createdAt."""
    return {"id": gid, "createdAt": created_at}


def _issue(num: int, last_seen: str, latest_created_at: str) -> dict:
    body = (
        "## Brief\n(b)\n\n## Acceptance criteria\n- (a)\n\n"
        f"<!-- wfm-tracking\nlast_triage_seen_comment: {last_seen}\n-->\n"
    )
    return {
        "number": num,
        "body": body,
        "comments": [_comment(latest_created_at)],
    }


def test_no_new_comments_no_action():
    issues = [_issue(100, last_seen="2026-04-28T05:00:00Z", latest_created_at="2026-04-28T05:00:00Z")]
    assert re_triage.decide(awaiting_input=issues) == []


def test_new_comment_emits_re_triage():
    issues = [_issue(100, last_seen="2026-04-28T04:00:00Z", latest_created_at="2026-04-28T05:00:00Z")]
    assert re_triage.decide(awaiting_input=issues) == [
        actions.ReTriageAction(issue_num=100, new_comment_marker="2026-04-28T05:00:00Z"),
    ]


def test_marker_missing_treats_as_epoch():
    body = "## Brief\nb\n\n<!-- wfm-tracking\npriority: p2\n-->\n"
    issue_data = {
        "number": 200,
        "body": body,
        "comments": [_comment("2026-04-28T01:00:00Z"), _comment("2026-04-28T02:00:00Z")],
    }
    assert re_triage.decide(awaiting_input=[issue_data]) == [
        actions.ReTriageAction(issue_num=200, new_comment_marker="2026-04-28T02:00:00Z"),
    ]


def test_one_per_tick_cap():
    issues = [
        _issue(100, last_seen="2026-04-28T01:00:00Z", latest_created_at="2026-04-28T02:00:00Z"),
        _issue(101, last_seen="2026-04-28T01:00:00Z", latest_created_at="2026-04-28T02:00:00Z"),
        _issue(102, last_seen="2026-04-28T01:00:00Z", latest_created_at="2026-04-28T02:00:00Z"),
    ]
    assert len(re_triage.decide(awaiting_input=issues)) == 1


def test_no_comments_at_all_no_action():
    issue_data = {"number": 200, "body": "## Brief\nb\n", "comments": []}
    assert re_triage.decide(awaiting_input=[issue_data]) == []


def test_graphql_node_ids_do_not_crash():
    """workspace#217 regression: gh returns node ids like ``IC_...``; the rule
    must never attempt to int-coerce them."""
    body = (
        "## Brief\nb\n\n"
        "<!-- wfm-tracking\nlast_triage_seen_comment: 2026-04-28T01:00:00Z\n-->\n"
    )
    issue_data = {
        "number": 199,
        "body": body,
        "comments": [
            {"id": "IC_kwDOQ7N3488AAAABAjpL0Q", "createdAt": "2026-04-28T04:25:23Z"},
            {"id": "IC_kwDOQ7N3488AAAABAjpL2X", "createdAt": "2026-04-28T05:30:00Z"},
        ],
    }
    assert re_triage.decide(awaiting_input=[issue_data]) == [
        actions.ReTriageAction(issue_num=199, new_comment_marker="2026-04-28T05:30:00Z"),
    ]


def test_legacy_int_marker_treated_as_epoch():
    """workspace#217 migration: an issue carrying a pre-fix integer marker
    must not silently block re-triage. ``"4332342225"`` would lex-sort
    *higher* than any ISO ``"2026-..."`` (``'4' > '2'`` byte-wise); the
    issue.py guard treats it as epoch (``""``) so any new comment
    correctly retriggers."""
    body = (
        "## Brief\nb\n\n"
        "<!-- wfm-tracking\nlast_triage_seen_comment: 4332342225\n-->\n"
    )
    issue_data = {
        "number": 199,
        "body": body,
        "comments": [{"id": "IC_xyz", "createdAt": "2026-04-28T05:30:00Z"}],
    }
    assert re_triage.decide(awaiting_input=[issue_data]) == [
        actions.ReTriageAction(issue_num=199, new_comment_marker="2026-04-28T05:30:00Z"),
    ]


def test_comment_missing_createdAt_skipped():
    """Defensive: comments lacking createdAt are ignored rather than crashing
    on ``max("")``. A real gh response always carries createdAt; this guards
    against future shape changes or test fixtures."""
    issue_data = {
        "number": 200,
        "body": "## Brief\nb\n",
        "comments": [{"id": "IC_xyz"}],
    }
    assert re_triage.decide(awaiting_input=[issue_data]) == []
