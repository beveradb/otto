import json
from unittest.mock import patch

import pytest

from otto.commands import queue


SAMPLE_ISSUES = [
    {
        "number": 712,
        "title": "Fix conv history bleed",
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:priority:p1"},
            {"name": "otto:repo:backend"},
            {"name": "otto:source:user"},
        ],
        "body": "## Brief\nXX",
        "url": "https://github.com/acme/workspace/issues/712",
    },
    {
        "number": 713,
        "title": "Map indicator polish",
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:priority:p3"},
            {"name": "otto:repo:frontend"},
            {"name": "otto:source:meeting"},
        ],
        "body": "## Brief\nYY",
        "url": "https://github.com/acme/workspace/issues/713",
    },
]


def test_queue_human(monkeypatch, capsys):
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: SAMPLE_ISSUES)
    queue.queue(state_filter="backlog", assignee="alice", json_output=False)
    out = capsys.readouterr().out
    assert "712" in out and "Fix conv history bleed" in out
    assert "p1" in out
    assert "713" in out


def test_queue_orders_by_priority(monkeypatch, capsys):
    from otto import gh
    issues = [SAMPLE_ISSUES[1], SAMPLE_ISSUES[0]]
    monkeypatch.setattr(gh, "issue_list", lambda **kw: issues)
    queue.queue(state_filter="backlog", assignee="alice", json_output=False)
    out = capsys.readouterr().out
    p1_pos = out.find("712")
    p3_pos = out.find("713")
    assert 0 <= p1_pos < p3_pos


def test_queue_json(monkeypatch, capsys):
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: SAMPLE_ISSUES)
    queue.queue(state_filter="backlog", assignee="alice", json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert len(data["issues"]) == 2
    assert data["issues"][0]["number"] == 712


def test_queue_filter_by_state(monkeypatch):
    from otto import gh
    captured = {}
    def fake_list(**kw):
        captured.update(kw)
        return []
    monkeypatch.setattr(gh, "issue_list", fake_list)
    queue.queue(state_filter="needs-triage", assignee="all", json_output=True)
    assert "otto:state:needs-triage" in captured["labels"]


# --- Issue #72 (Plan A multi-VM update): default queue must include the
# team queue (`otto:assignee:any`, formerly `:unassigned`) on the default VM.


_MIXED_ASSIGNEE_FIXTURE = [
    {
        "number": 1001,
        "title": "Mine — currently visible",
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:priority:p1"},
        ],
        "body": "",
        "url": "https://github.com/x/x/issues/1001",
    },
    {
        "number": 1002,
        "title": "Worker escalation on the team queue (post Plan A)",
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:any"},
            {"name": "otto:priority:p2"},
            {"name": "otto:source:worker-escalation"},
        ],
        "body": "",
        "url": "https://github.com/x/x/issues/1002",
    },
    {
        "number": 1003,
        "title": "Bob's — should stay hidden by default",
        "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:bob"},
            {"name": "otto:priority:p2"},
        ],
        "body": "",
        "url": "https://github.com/x/x/issues/1003",
    },
]


def test_default_queue_shows_mine_and_any_on_default_vm(monkeypatch, capsys):
    """Issue #72 (Plan A): the default VM's default scope is mine + the team
    queue (``otto:assignee:any``). Without it, worker-escalations rot unseen."""
    from otto import gh
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee=None, json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1001, 1002}


def test_default_queue_excludes_other_assignees(monkeypatch, capsys):
    """Issue #72: default scope is mine+any, NOT 'all'. Bob's items stay
    hidden until the operator opts in via --assignee all."""
    from otto import gh
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee=None, json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert 1003 not in nums


def test_default_queue_non_default_vm_excludes_any(monkeypatch, capsys):
    """Plan A: a non-default VM (Bob's) only sees its own engineer's queue —
    not the team ``any`` queue, which the default VM resolves."""
    from otto import gh
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "false")
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee=None, json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1003}, f"non-default VM scope leaked; saw {nums}"


def test_assignee_all_shows_everything(monkeypatch, capsys):
    """`--assignee all` (cli) → assignee='all' is the explicit 'show me bob's
    too' override."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee="all", json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1001, 1002, 1003}


def test_assignee_explicit_alice_only(monkeypatch, capsys):
    """`--assignee alice` keeps the old single-assignee behavior."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee="alice", json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1001}


def test_assignee_any_only(monkeypatch, capsys):
    """`--assignee any` lets the operator focus only on the team queue
    (post-Plan-A name for items previously labelled ``unassigned``)."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee="any", json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1002}


def test_assignee_comma_separated(monkeypatch, capsys):
    """`--assignee alice,bob` (comma list) shows both."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: _MIXED_ASSIGNEE_FIXTURE)
    queue.queue(state_filter="backlog", assignee="alice,bob", json_output=True)
    data = json.loads(capsys.readouterr().out)
    nums = {it["number"] for it in data["issues"]}
    assert nums == {1001, 1003}


def test_default_queue_does_not_pre_label_filter(monkeypatch):
    """Default scope must do its own client-side filter — must NOT pass an
    assignee label to gh.issue_list, which would lose unassigned items."""
    from otto import gh
    captured = {}
    def fake_list(**kw):
        captured.update(kw)
        return []
    monkeypatch.setattr(gh, "issue_list", fake_list)
    queue.queue(state_filter="backlog", assignee=None, json_output=True)
    assert not any("assignee" in label for label in captured["labels"])
    assert "otto:state:backlog" in captured["labels"]
