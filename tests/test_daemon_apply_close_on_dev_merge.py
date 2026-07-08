"""Tests for ``apply_close_on_dev_merge`` (workspace#1423).

The rule emits ``CloseOnDevMergeAction``; the apply layer runs the
``otto complete`` close path as a daemon safety net. Verify it:

  - re-checks (TOCTOU / multi-VM) and bails when the issue raced out of
    scope (now CLOSED, marker gone, audit-marker already present);
  - ticks the ``## Repos affected`` checkboxes for the merged PRs;
  - flips the state label in-progress/awaiting-input → done;
  - closes the issue with an audit comment carrying the dedup marker;
  - writes one ``daemon.close-on-dev-merge`` audit-log entry;
  - is routed by the dispatch table.

Mirrors the ``stubbed_apply`` capture pattern from
``test_daemon_apply_auto_ungate.py`` — no real GH I/O.
"""
from __future__ import annotations

import pytest

from otto.commands.validate import DEV_VALIDATED_MARKER
from otto.daemon.actions import CloseOnDevMergeAction
from otto.daemon.rules.close_on_dev_merge import CLOSE_AUDIT_MARKER

_VALIDATED_COMMENT = {
    "author": {"login": "alice"},
    "createdAt": "2026-06-01T10:00:00Z",
    "body": f"✅ dev-validated: deployed, smoke green\n\n{DEV_VALIDATED_MARKER}",
    "url": "https://github.com/acme/workspace/issues/200#issuecomment-1",
}


def _body(repos: list[str]) -> str:
    lines = ["## Brief\n(b)\n\n## Repos affected"]
    for r in repos:
        lines.append(f"- [ ] {r} — _PR will go here once opened_")
    lines.append("\n## Notes / context\n(n)\n")
    return "\n".join(lines)


@pytest.fixture
def stubbed_apply(monkeypatch):
    """Stub gh.* + audit_log + discord_lifecycle and capture every call.

    ``state`` is mutable so the apply layer's read (issue_view) reflects the
    test's setup; tests tweak ``state`` to simulate TOCTOU races.
    """
    from otto import gh
    from otto import log as audit_log
    from otto import discord_lifecycle
    from otto.daemon import apply as apply_mod

    state = {
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}],
        "body": _body(["backend"]),
        "comments": [_VALIDATED_COMMENT],
    }
    captured = {"edits": [], "comments": [], "closes": [], "audit": [], "discord": []}

    def fake_view(num, *, repo, fields=None):
        return {
            "number": num,
            "title": "Test issue",
            "state": state["state"],
            "labels": list(state["labels"]),
            "body": state["body"],
            "comments": list(state["comments"]),
        }

    def fake_edit(num, **kw):
        captured["edits"].append({"num": num, **kw})
        if kw.get("body") is not None:
            state["body"] = kw["body"]
        existing = {l["name"] for l in state["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        state["labels"] = [{"name": n} for n in existing]

    def fake_comment(num, *, repo, body):
        captured["comments"].append({"num": num, "repo": repo, "body": body})
        return {"html_url": f"https://github.com/x/y/issues/{num}#c", "created_at": "t"}

    def fake_close(num, *, repo, comment=None):
        captured["closes"].append({"num": num, "repo": repo, "comment": comment})
        state["state"] = "CLOSED"

    def fake_audit(*, cmd, args, result, by_pane):
        captured["audit"].append({"cmd": cmd, "args": args, "result": result, "by_pane": by_pane})

    def fake_discord(num, new_state, **kw):
        captured["discord"].append({"num": num, "new_state": new_state, **kw})
        return True

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_close", fake_close)
    monkeypatch.setattr(audit_log, "append", fake_audit)
    monkeypatch.setattr(discord_lifecycle, "edit_alert_for_issue", fake_discord)

    return {"apply": apply_mod, "state": state, **captured}


def _action(issue_num=200, refs=("backend#1330",), url=_VALIDATED_COMMENT["url"]):
    return CloseOnDevMergeAction(
        issue_num=issue_num, merged_pr_refs=refs, validated_marker_url=url,
    )


def test_happy_path_ticks_flips_and_closes(stubbed_apply):
    result = stubbed_apply["apply"].apply_close_on_dev_merge(_action())

    assert result["status"] == "closed"

    # Body edited: backend box ticked with its PR URL.
    body_edits = [e for e in stubbed_apply["edits"] if "body" in e and e["body"]]
    assert body_edits, "expected a body edit ticking the repos"
    new_body = body_edits[-1]["body"]
    assert "- [x] backend" in new_body
    assert "/pull/1330" in new_body

    # State label flipped in-progress → done.
    label_edits = [e for e in stubbed_apply["edits"] if e.get("add_labels")]
    flip = label_edits[-1]
    assert "otto:state:done" in flip["add_labels"]
    assert "otto:state:in-progress" in (flip["remove_labels"] or [])

    # Issue closed with an audit comment carrying the dedup marker.
    assert len(stubbed_apply["closes"]) == 1
    close = stubbed_apply["closes"][0]
    assert close["num"] == 200
    assert CLOSE_AUDIT_MARKER in close["comment"]
    assert "backend#1330" in close["comment"]

    # Audit-log entry.
    entry = [a for a in stubbed_apply["audit"] if a["cmd"] == "daemon.close-on-dev-merge"]
    assert len(entry) == 1
    assert entry[0]["args"]["issue"] == 200
    assert entry[0]["by_pane"] == "daemon"

    # Discord alert patched to fixed_in_dev (best-effort).
    assert stubbed_apply["discord"] == [
        {"num": 200, "new_state": "fixed_in_dev", "pr_lines": ["backend#1330"]},
    ]


def test_toctou_already_closed_is_noop(stubbed_apply):
    stubbed_apply["state"]["state"] = "CLOSED"
    result = stubbed_apply["apply"].apply_close_on_dev_merge(_action())
    assert result["status"] == "skipped"
    assert stubbed_apply["closes"] == []
    assert stubbed_apply["edits"] == []


def test_toctou_marker_gone_is_noop(stubbed_apply):
    # Re-fetch shows the dev-validated marker no longer present.
    stubbed_apply["state"]["comments"] = []
    stubbed_apply["state"]["body"] = _body(["backend"])
    result = stubbed_apply["apply"].apply_close_on_dev_merge(_action())
    assert result["status"] == "skipped"
    assert stubbed_apply["closes"] == []


def test_idempotent_when_audit_marker_present(stubbed_apply):
    # A prior auto-close left its dedup marker → re-run is a no-op.
    stubbed_apply["state"]["comments"] = [
        _VALIDATED_COMMENT,
        {"author": {"login": "alice"}, "createdAt": "t",
         "body": f"backstop close\n\n{CLOSE_AUDIT_MARKER}"},
    ]
    result = stubbed_apply["apply"].apply_close_on_dev_merge(_action())
    assert result["status"] == "skipped"
    assert stubbed_apply["closes"] == []


def test_no_longer_in_scope_state_is_noop(stubbed_apply):
    stubbed_apply["state"]["labels"] = [{"name": "otto:state:backlog"}]
    result = stubbed_apply["apply"].apply_close_on_dev_merge(_action())
    assert result["status"] == "skipped"
    assert stubbed_apply["closes"] == []


def test_unlisted_repo_pr_does_not_crash(stubbed_apply):
    # A merged PR for a repo NOT in the body's Repos affected: ticking it
    # would raise ValueError; the apply layer must skip it gracefully and
    # still close (the close decision was the rule's, already made).
    result = stubbed_apply["apply"].apply_close_on_dev_merge(
        _action(refs=("backend#1330", "bot#9")),
    )
    assert result["status"] == "closed"
    assert len(stubbed_apply["closes"]) == 1


def test_dispatch_table_routes(stubbed_apply):
    result = stubbed_apply["apply"].apply(_action())
    assert result["status"] == "closed"
