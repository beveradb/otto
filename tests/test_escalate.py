from unittest.mock import MagicMock

import pytest

from otto.commands import escalate


def test_escalate_bare_invocation_rejected():
    """Bare `otto escalate` (no --duplicate-of, no --confirm-new) must be rejected
    so worker LLMs are forced to make an explicit dedup decision."""
    with pytest.raises(escalate.EscalationError) as exc:
        escalate.escalate(
            duplicate_of=None,
            confirm_new=False,
            title=None, body=None, repos=None, priority=None,
            dedup_checked=None, dedup_rationale=None, note=None,
        )
    assert "--duplicate-of" in str(exc.value) or "--confirm-new" in str(exc.value)


def test_escalate_duplicate_of_comments_on_existing(monkeypatch):
    from otto import gh
    captured = {}
    def fake_comment(num, **kw):
        captured["num"] = num
        captured["body"] = kw["body"]
    monkeypatch.setattr(gh, "issue_comment", fake_comment)

    escalate.escalate(
        duplicate_of=715,
        confirm_new=False,
        title=None, body=None, repos=None, priority=None,
        dedup_checked=None, dedup_rationale=None,
        note="Hit this from a different angle",
        by_pane="A",
    )
    assert captured["num"] == 715
    assert "Hit this from a different angle" in captured["body"]
    assert "pane A" in captured["body"] or "by_pane: A" in captured["body"]


def test_escalate_confirm_new_creates_issue(monkeypatch):
    from otto import gh
    captured = {}
    def fake_create(**kw):
        captured.update(kw)
        return "https://github.com/x/y/issues/801"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    url = escalate.escalate(
        duplicate_of=None,
        confirm_new=True,
        title="conv-history index missing for thread_id queries",
        body="While fixing #647 I noticed...",
        repos=["backend"],
        priority="p2",
        dedup_checked="715,689",
        dedup_rationale="Different root cause (timezone vs serialization)",
        note=None,
        by_pane="A",
    )
    assert url == "https://github.com/x/y/issues/801"
    assert "otto:state:backlog" in captured["labels"]
    assert "otto:source:worker-escalation" in captured["labels"]
    # workspace#703 — Plan A multi-VM. Escalations must be stamped :any so the
    # default VM's dispatch scope (engineer + "any") picks them up. Pre-fix
    # they were stamped :unassigned, which is excluded from dispatch scope and
    # silently orphaned every worker escalation.
    assert "otto:assignee:any" in captured["labels"]
    assert "otto:assignee:unassigned" not in captured["labels"], (
        "regression of workspace#703 — escalations must NOT be stamped "
        ":unassigned (the daemon's dispatch scope on default VMs excludes it)"
    )
    assert "otto:priority:p2" in captured["labels"]
    assert "otto:repo:backend" in captured["labels"]
    assert "Considered and dismissed" in captured["body"] or "Dedup check" in captured["body"]
    assert "#715" in captured["body"]
    assert "Different root cause" in captured["body"]


def test_escalate_confirm_new_with_no_matches(monkeypatch):
    """When --dedup-checked is empty/'none', body should say no matches found."""
    from otto import gh
    captured = {}
    def fake_create(**kw):
        captured.update(kw)
        return "u"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    escalate.escalate(
        duplicate_of=None,
        confirm_new=True,
        title="t",
        body="b",
        repos=["backend"],
        priority="p2",
        dedup_checked="",
        dedup_rationale="",
        note=None,
        by_pane="A",
    )
    assert "No matches" in captured["body"] or "no matches" in captured["body"].lower()


def test_escalate_rejects_invalid_priority():
    with pytest.raises(escalate.EscalationError):
        escalate.escalate(
            duplicate_of=None, confirm_new=True,
            title="t", body="b", repos=["backend"], priority="urgent",
            dedup_checked="", dedup_rationale="", note=None,
        )


def test_escalate_rejects_unknown_repo():
    with pytest.raises(escalate.EscalationError):
        escalate.escalate(
            duplicate_of=None, confirm_new=True,
            title="t", body="b", repos=["mysterystone"], priority="p2",
            dedup_checked="", dedup_rationale="", note=None,
        )
