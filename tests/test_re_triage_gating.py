"""Tests for the re_triage gating-marker guard (workspace#290).

When an awaiting-input issue's body carries a ``gating: #N`` marker, the
rule must defer firing as long as issue #N is still open. Once #N closes
the rule resumes normal behaviour. The guard is the cascade containment
described in the workspace#290 root cause: it runs BEFORE the LLM is
invoked, so LLM-blindness to gating intent becomes irrelevant.
"""
from __future__ import annotations

import pytest

from otto.daemon import actions
from otto.daemon.rules import re_triage


def _comment(created_at: str, gid: str = "IC_test_gid") -> dict:
    return {"id": gid, "createdAt": created_at}


def _issue(num: int, last_seen: str, latest_created_at: str, gating: str | None = None) -> dict:
    """Build a fake issue dict mirroring gh's `--json comments,body` shape."""
    md_lines = [f"last_triage_seen_comment: {last_seen}"]
    if gating is not None:
        md_lines.append(f"gating: {gating}")
    body = (
        "## Brief\n(b)\n\n## Acceptance criteria\n- (a)\n\n"
        "<!-- wfm-tracking\n" + "\n".join(md_lines) + "\n-->\n"
    )
    return {
        "number": num,
        "body": body,
        "comments": [_comment(latest_created_at)],
    }


@pytest.fixture
def stub_gh(monkeypatch):
    """Monkeypatch ``gh.issue_view`` to return a configurable per-issue state.

    Returns a dict the test populates with ``{issue_num: "OPEN"|"CLOSED"}``
    plus a recorder for which issue numbers were looked up.
    """
    from otto import gh

    states: dict[int, str] = {}
    looked_up: list[int] = []

    def fake_view(num, *, repo, fields):
        looked_up.append(num)
        if num not in states:
            from otto.gh import GhError
            raise GhError(f"test stub: no state set for #{num}")
        return {"state": states[num]}

    monkeypatch.setattr(gh, "issue_view", fake_view)
    return states, looked_up


class TestGatingGuard:
    def test_skips_when_gating_issue_open(self, stub_gh):
        states, looked_up = stub_gh
        states[196] = "OPEN"
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating="#196")]
        assert re_triage.decide(awaiting_input=issues) == []
        # The guard fired the gh lookup — proves the gating-issue state was
        # actually checked, not just inferred from a stale label.
        assert 196 in looked_up

    def test_proceeds_when_gating_issue_closed(self, stub_gh):
        states, _ = stub_gh
        states[196] = "CLOSED"
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating="#196")]
        assert re_triage.decide(awaiting_input=issues) == [
            actions.ReTriageAction(
                issue_num=201, new_comment_marker="2026-04-28T05:00:00Z",
            ),
        ]

    def test_acts_normally_when_no_gating_marker(self, stub_gh):
        """Existing behaviour preserved — an ungated issue with new comments
        still emits a ReTriageAction. Belt-and-braces regression for the
        other test file's coverage."""
        _, looked_up = stub_gh
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating=None)]
        assert re_triage.decide(awaiting_input=issues) == [
            actions.ReTriageAction(
                issue_num=201, new_comment_marker="2026-04-28T05:00:00Z",
            ),
        ]
        # No gh lookup happened — the guard short-circuits when no marker.
        assert looked_up == []

    def test_defers_when_gh_lookup_fails(self, stub_gh):
        """Conservative-default: a transient gh error must NOT permit a fire.

        Cost of a false-defer = manager has to investigate / re-poke; cost of
        a false-fire = the cascade we're fixing (auto-commit + dispatch).
        """
        states, _ = stub_gh
        # Don't populate states[196] — the stub raises GhError.
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating="#196")]
        assert re_triage.decide(awaiting_input=issues) == []

    def test_picks_next_candidate_when_first_is_gated(self, stub_gh):
        """When issue A is gated and issue B is not, the rule should still
        fire on B in the same tick. Otherwise a single open gating dep would
        permanently block the rule for everyone behind it in the iteration."""
        states, _ = stub_gh
        states[196] = "OPEN"
        issues = [
            _issue(201, last_seen="2026-04-28T04:00:00Z",
                   latest_created_at="2026-04-28T05:00:00Z",
                   gating="#196"),
            _issue(213, last_seen="2026-04-28T04:00:00Z",
                   latest_created_at="2026-04-28T05:00:00Z",
                   gating=None),
        ]
        assert re_triage.decide(awaiting_input=issues) == [
            actions.ReTriageAction(
                issue_num=213, new_comment_marker="2026-04-28T05:00:00Z",
            ),
        ]

    def test_bare_number_marker_also_recognised(self, stub_gh):
        """Manager may type ``gating: 196`` without ``#``. The guard must
        still recognise it as a valid marker — regression that get_gating's
        tolerance reaches all the way through to the rule."""
        states, looked_up = stub_gh
        states[196] = "OPEN"
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating="196")]  # no `#`
        assert re_triage.decide(awaiting_input=issues) == []
        assert 196 in looked_up

    def test_malformed_gating_marker_falls_through(self, stub_gh):
        """A gating value that doesn't parse to an int must not crash the
        tick or silently defer everything — fall through to normal behaviour
        (fire if there's a new comment)."""
        _, looked_up = stub_gh
        issues = [_issue(201, last_seen="2026-04-28T04:00:00Z",
                         latest_created_at="2026-04-28T05:00:00Z",
                         gating="not-an-issue")]
        assert re_triage.decide(awaiting_input=issues) == [
            actions.ReTriageAction(
                issue_num=201, new_comment_marker="2026-04-28T05:00:00Z",
            ),
        ]
        # No gh lookup — get_gating returned None, guard never engaged.
        assert looked_up == []
