"""Tests for ``apply_orphan_to_triage`` (workspace#1152).

The rule emits ``OrphanToTriageAction(issue_num, issue_title,
author_login, created_at)``; the apply layer is the only place that
mutates GH state. Verify it:

  - Attaches ``otto:state:needs-triage`` via a single ``gh issue edit``
  - Writes one ``daemon.orphan-to-triage`` audit-log entry carrying
    issue / title / author / created_at / age_s
  - Posts NO issue comment (audit log is the durable record)
  - Routes correctly through ``apply._DISPATCH_TABLE``
"""
from __future__ import annotations

import datetime

import pytest


@pytest.fixture
def stubbed_apply(monkeypatch):
    """Stub ``gh.issue_edit`` + ``audit_log.append`` and capture every call.

    No issue_view / issue_comment stubs needed — the apply layer only
    does the one edit and the audit-log write.
    """
    from otto import gh
    from otto import log as audit_log

    captured_edits: list[dict] = []
    captured_audit: list[dict] = []

    def fake_edit(num, **kw):
        captured_edits.append({"num": num, **kw})

    def fake_audit(*, cmd, args, result, by_pane):
        captured_audit.append({
            "cmd": cmd, "args": args, "result": result, "by_pane": by_pane,
        })

    def fake_comment(*a, **kw):  # pragma: no cover — must not be called
        raise AssertionError(
            "apply_orphan_to_triage must not post an issue comment "
            "(audit log is the durable record)"
        )

    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(audit_log, "append", fake_audit)

    return {"edits": captured_edits, "audit": captured_audit}


def test_attaches_needs_triage_label(stubbed_apply):
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import OrphanToTriageAction

    result = apply_mod.apply_orphan_to_triage(OrphanToTriageAction(
        issue_num=101,
        issue_title="example orphan",
        author_login="alice",
        created_at="2026-05-19T22:30:00Z",
    ))

    assert result == {
        "status": "ok",
        "label_applied": "otto:state:needs-triage",
    }

    # Single additive edit; no remove_labels (we don't displace any
    # non-state labels the orphan might be carrying — priority, source, etc.).
    assert len(stubbed_apply["edits"]) == 1
    edit = stubbed_apply["edits"][0]
    assert edit["num"] == 101
    assert edit["add_labels"] == ["otto:state:needs-triage"]
    # We deliberately don't pass remove_labels — preserve any other labels.
    assert edit.get("remove_labels") is None
    # No body mutation: orphan-detection doesn't write any tracking marker.
    assert edit.get("body") is None


def test_audit_log_entry_emitted(stubbed_apply):
    """Forensic record: every orphan-to-triage writes one structured
    entry to ``runtime/log.jsonl`` carrying enough context for retro
    analysis (which issue, who filed it, how long it sat as an
    orphan)."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import OrphanToTriageAction

    apply_mod.apply_orphan_to_triage(OrphanToTriageAction(
        issue_num=101,
        issue_title="example orphan",
        author_login="alice",
        created_at="2026-05-19T22:30:00Z",
    ))

    assert len(stubbed_apply["audit"]) == 1
    entry = stubbed_apply["audit"][0]
    assert entry["cmd"] == "daemon.orphan-to-triage"
    assert entry["result"] == "ok"
    assert entry["by_pane"] == "daemon"
    # Args includes issue + forensic context + computed age.
    assert entry["args"]["issue"] == 101
    assert entry["args"]["title"] == "example orphan"
    assert entry["args"]["author"] == "alice"
    assert entry["args"]["created_at"] == "2026-05-19T22:30:00Z"
    # age_s is a non-negative int (issue created in the past) OR None
    # if the test is run at exactly the same wall-clock — both are
    # tolerated by the apply layer.
    age = entry["args"]["age_s"]
    assert age is None or (isinstance(age, int) and age >= 0)


def test_age_seconds_handles_recent_iso8601():
    """The ``_age_seconds`` helper must accept ``Z``-suffixed ISO-8601
    (the format ``gh`` returns) and compute a positive elapsed integer
    for a timestamp in the past."""
    from otto.daemon import apply as apply_mod

    past = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(hours=1)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    age = apply_mod._age_seconds(past)
    assert age is not None
    # 1 hour ago → ~3600 seconds; allow a generous tolerance for slow CI.
    assert 3500 < age < 3700


def test_age_seconds_empty_string_returns_none():
    from otto.daemon import apply as apply_mod
    assert apply_mod._age_seconds("") is None


def test_age_seconds_malformed_returns_none():
    """A malformed timestamp must not raise — audit-log degrades to
    age_s=None rather than crashing the apply tick."""
    from otto.daemon import apply as apply_mod
    assert apply_mod._age_seconds("not-a-date") is None
    assert apply_mod._age_seconds("2026-13-45T99:99:99Z") is None


def test_age_seconds_clamps_negative_to_zero():
    """A timestamp in the future (e.g. clock skew across the GH API)
    should clamp to 0 rather than emit a negative integer."""
    from otto.daemon import apply as apply_mod

    future = (
        datetime.datetime.now(datetime.timezone.utc)
        + datetime.timedelta(hours=1)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    assert apply_mod._age_seconds(future) == 0


def test_age_seconds_accepts_naive_iso8601_as_utc():
    """``gh`` always returns UTC + ``Z``, but if the helper ever sees a
    naive (no-tz) ISO string it should assume UTC rather than crash."""
    from otto.daemon import apply as apply_mod

    past_naive = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(minutes=30)
    ).replace(tzinfo=None).isoformat(timespec="seconds")
    age = apply_mod._age_seconds(past_naive)
    assert age is not None
    assert 1700 < age < 1900


def test_action_dispatch_table_routes_to_apply(stubbed_apply):
    """Sanity: the ``_DISPATCH_TABLE`` in ``apply.py`` routes
    ``OrphanToTriageAction`` to ``apply_orphan_to_triage``. Without
    this wiring the tick would log ``no apply handler for
    OrphanToTriageAction`` on every emission and the rule would be
    silently dead."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import OrphanToTriageAction

    result = apply_mod.apply(OrphanToTriageAction(
        issue_num=101,
        issue_title="example orphan",
        author_login="alice",
        created_at="2026-05-19T22:30:00Z",
    ))
    assert result["status"] == "ok"
    assert result["label_applied"] == "otto:state:needs-triage"


def test_handles_empty_forensic_metadata(stubbed_apply):
    """Defensive: an action with empty author / title / created_at
    (e.g. an issue with stripped author) still applies cleanly."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import OrphanToTriageAction

    apply_mod.apply_orphan_to_triage(OrphanToTriageAction(
        issue_num=101,
        issue_title="",
        author_login="",
        created_at="",
    ))

    edit = stubbed_apply["edits"][0]
    assert edit["add_labels"] == ["otto:state:needs-triage"]
    audit_args = stubbed_apply["audit"][0]["args"]
    assert audit_args["author"] == ""
    assert audit_args["title"] == ""
    assert audit_args["created_at"] == ""
    assert audit_args["age_s"] is None
