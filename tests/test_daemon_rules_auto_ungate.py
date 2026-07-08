"""Tests for the auto_ungate rule (workspace#848).

Closes the reverse direction of the workspace#290/#317 gating loop. When
an open ``otto:state:gated`` issue's ``gating: #N`` marker references an
issue in state CLOSED, the rule emits an ``AutoUngateAction`` that the
apply layer turns into: body-marker strip + state-label flip + audit
comment. When ``#N`` is still OPEN, no action.

Conservative on gh failure: a transient ``GhError`` is treated as 'still
gated' so an outage cannot incorrectly flip an issue out of gated.
"""
from __future__ import annotations

import pytest

from otto.daemon import actions
from otto.daemon.rules import auto_ungate


def _issue(
    num: int,
    *,
    gating: str | None = "#99",
    labels: list[str] | None = None,
) -> dict:
    """Build a fake gh issue dict mirroring the issue_list response shape."""
    md_lines: list[str] = []
    if gating is not None:
        md_lines.append(f"gating: {gating}")
    body = (
        "## Brief\n(b)\n\n## Acceptance criteria\n- (a)\n\n"
        "## Notes / context\n(n)\n\n"
    )
    if md_lines:
        body += "<!-- wfm-tracking\n" + "\n".join(md_lines) + "\n-->\n"
    label_names = labels if labels is not None else [
        # default: a fully-triaged issue (priority + repo present)
        "otto:state:gated", "otto:priority:p2", "otto:repo:workspace",
    ]
    return {
        "number": num,
        "body": body,
        "labels": [{"name": n} for n in label_names],
    }


@pytest.fixture
def stub_gh(monkeypatch):
    """Stub gh.issue_view with a configurable per-issue state map.

    Returns ``(states, looked_up)`` where ``states`` is a dict the test
    populates as ``{issue_num: "OPEN"|"CLOSED"}`` and ``looked_up`` is a
    list of every issue number the rule queried (so tests can assert the
    short-circuit paths really did short-circuit).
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


class TestAutoUngateRule:
    def test_emits_action_when_gating_closed(self, stub_gh):
        states, looked_up = stub_gh
        states[99] = "CLOSED"
        result = auto_ungate.decide(gated_open=[_issue(201)])
        assert result == [
            actions.AutoUngateAction(
                issue_num=201, gating_num=99, target_state="backlog",
            ),
        ]
        assert 99 in looked_up

    def test_no_action_when_gating_open(self, stub_gh):
        states, _ = stub_gh
        states[99] = "OPEN"
        assert auto_ungate.decide(gated_open=[_issue(201)]) == []

    def test_skips_when_gh_lookup_fails(self, stub_gh):
        """Conservative-default: a transient gh error must NOT permit a flip.

        Cost of a false-skip = the next tick retries (cheap). Cost of a
        false-fire = an issue is wrongly ungated mid-gating, which the
        manager has to manually re-gate. The skip is the correct default.
        """
        states, _ = stub_gh
        # don't populate states[99] — fake_view raises GhError
        assert auto_ungate.decide(gated_open=[_issue(201)]) == []

    def test_skips_when_no_marker(self, stub_gh):
        """Anomalous: gated label without body marker.

        Could only happen via hand-edit corruption. The rule MUST NOT
        guess a target state — manager investigates.
        """
        _, looked_up = stub_gh
        assert auto_ungate.decide(gated_open=[_issue(201, gating=None)]) == []
        # No gh lookup happened — short-circuit before the network.
        assert looked_up == []

    def test_target_state_backlog_when_triaged(self, stub_gh):
        states, _ = stub_gh
        states[99] = "CLOSED"
        # Issue with priority + repo labels → fully triaged → backlog
        issue = _issue(
            201,
            labels=[
                "otto:state:gated", "otto:priority:p2", "otto:repo:workspace",
                "otto:assignee:alice", "otto:autonomy:full",
            ],
        )
        [action] = auto_ungate.decide(gated_open=[issue])
        assert action.target_state == "backlog"

    def test_target_state_needs_triage_when_untriaged(self, stub_gh):
        states, _ = stub_gh
        states[99] = "CLOSED"
        # Only state + assignee labels — never went through otto task commit
        issue = _issue(
            201,
            labels=["otto:state:gated", "otto:assignee:alice"],
        )
        [action] = auto_ungate.decide(gated_open=[issue])
        assert action.target_state == "needs-triage"

    def test_target_state_needs_triage_when_only_priority(self, stub_gh):
        """Heuristic conservative-default: any signal missing → needs-triage.

        A priority-without-repo issue could only exist via hand-edit (or a
        future code path that adds one without the other). Treat it as
        untriaged so the worst case is one extra triage LLM call rather
        than a worker pulling an unstructured issue.
        """
        states, _ = stub_gh
        states[99] = "CLOSED"
        issue = _issue(
            201,
            labels=["otto:state:gated", "otto:priority:p2"],
        )
        [action] = auto_ungate.decide(gated_open=[issue])
        assert action.target_state == "needs-triage"

    def test_bare_number_marker_recognised(self, stub_gh):
        """Manager may type ``gating: 99`` without ``#``. issue.get_gating
        accepts both forms — make sure that tolerance reaches the rule.
        """
        states, looked_up = stub_gh
        states[99] = "CLOSED"
        result = auto_ungate.decide(gated_open=[_issue(201, gating="99")])
        assert len(result) == 1
        assert 99 in looked_up

    def test_processes_multiple_in_one_tick(self, stub_gh):
        """No per-tick cap — gated-pool mutations are rare and the apply
        layer is idempotent. Don't artificially stagger the drain."""
        states, _ = stub_gh
        states[99] = "CLOSED"
        states[100] = "CLOSED"
        result = auto_ungate.decide(gated_open=[
            _issue(201, gating="#99"),
            _issue(202, gating="#100"),
        ])
        assert len(result) == 2
        assert {a.issue_num for a in result} == {201, 202}

    def test_mixed_pool_only_emits_for_closed(self, stub_gh):
        """Pool with one closed-target and one open-target: only the
        closed-target fires. Open-target is left for a future tick."""
        states, _ = stub_gh
        states[99] = "CLOSED"
        states[100] = "OPEN"
        result = auto_ungate.decide(gated_open=[
            _issue(201, gating="#99"),
            _issue(202, gating="#100"),
        ])
        assert [a.issue_num for a in result] == [201]

    def test_empty_pool_no_action(self, stub_gh):
        _, looked_up = stub_gh
        assert auto_ungate.decide(gated_open=[]) == []
        assert looked_up == []

    def test_malformed_marker_falls_through(self, stub_gh):
        """A ``gating:`` value that doesn't parse to an int (e.g.
        ``gating: not-an-issue``) must not crash the tick. The rule
        skips it and the manager investigates."""
        _, looked_up = stub_gh
        result = auto_ungate.decide(
            gated_open=[_issue(201, gating="not-an-issue")],
        )
        assert result == []
        # No gh lookup — get_gating returned None.
        assert looked_up == []
