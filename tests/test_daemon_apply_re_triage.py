"""Tests for ``apply_re_triage`` (workspace#217 follow-up).

The state-flip from ``awaiting-input`` → ``needs-triage`` is required
because ``apply_triage`` calls into ``task.commit/needs_input/dedup_of``
which all assert the issue is in ``needs-triage`` or ``triaging``. Without
the flip every re-triage action errors out at apply and only the marker
advances — discovered when the workspace#217 int-crash fix unmasked the
downstream apply for the first time in production.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def stubbed_apply(monkeypatch):
    """Stub gh + the LLM triage runner with stateful label tracking.

    ``gh.issue_edit`` updates an in-memory label set so subsequent
    ``gh.issue_view`` calls (e.g. inside ``task.needs_input``'s state guard)
    see the post-flip state. Returns ``(captured_edits, runner_calls)``.
    """
    from otto import gh
    from otto.daemon import apply as apply_mod
    from otto.daemon import triage_runner

    state = {
        "labels": [{"name": "otto:state:awaiting-input"}, {"name": "otto:source:user"}],
        "body": (
            "## Brief\nWaiting on Alice\n\n"
            "<!-- wfm-tracking\nlast_triage_seen_comment: \n-->\n"
        ),
    }
    captured_edits: list[dict] = []
    runner_calls: list[dict] = []

    def fake_view(num, **kw):
        return {
            "number": num,
            "title": "Plumbing review",
            "body": state["body"],
            "labels": list(state["labels"]),
            "comments": [{"id": "IC_xyz", "createdAt": "2026-04-28T05:30:00Z"}],
        }

    def fake_edit(num, **kw):
        captured_edits.append({"num": num, **kw})
        if "body" in kw and kw["body"] is not None:
            state["body"] = kw["body"]
        existing = {l["name"] for l in state["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        state["labels"] = [{"name": n} for n in existing]

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_search", lambda **kw: [])
    monkeypatch.setattr(
        gh, "issue_comment",
        lambda num, **kw: {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": "2026-04-28T05:31:00Z",
        },
    )

    def fake_runner(*, context, prompt_template):
        runner_calls.append({"context": context})
        return {
            "outcome": "needs-input",
            "questions": "more info please",
            "confidence": "high",
            "rationale": "stub",
        }

    monkeypatch.setattr(triage_runner, "run", fake_runner)
    monkeypatch.setattr(apply_mod, "_record_triage_decision", lambda *a, **kw: None)

    # Block the Pushbullet send that needs_input does at the end.
    from otto.commands import push
    monkeypatch.setattr(push, "push", lambda *a, **kw: None)

    return captured_edits, runner_calls, state


def test_apply_re_triage_flips_state_label_before_running_triage(stubbed_apply):
    """Regression: ``apply_re_triage`` must add `otto:state:needs-triage` and
    remove `otto:state:awaiting-input` *before* delegating to apply_triage,
    or every re-triage on an awaiting-input issue dies on the state guard."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import ReTriageAction

    captured_edits, runner_calls, _state = stubbed_apply

    apply_mod.apply_re_triage(
        ReTriageAction(issue_num=199, new_comment_marker="2026-04-28T05:30:00Z"),
    )

    # First edit is the marker bump + label flip.
    flip = captured_edits[0]
    assert flip["num"] == 199
    assert flip["add_labels"] == ["otto:state:needs-triage"]
    assert flip["remove_labels"] == ["otto:state:awaiting-input"]
    assert "last_triage_seen_comment: 2026-04-28T05:30:00Z" in flip["body"]

    # Triage runner ran — apply_triage was reached and didn't TaskError on
    # the state guard.
    assert len(runner_calls) == 1


def test_apply_re_triage_skips_when_marker_already_advanced(stubbed_apply):
    """Workspace#1229: when ``redispatch_on_approve`` ran first in the apply
    order, it advanced ``last_triage_seen_comment`` past this action's
    marker. ``apply_re_triage`` must detect this and SKIP — otherwise it
    would re-edit labels to add ``needs-triage`` on top of the fresh
    ``backlog`` state the redispatch rule just set, AND fire the LLM
    triage runner redundantly.
    """
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import ReTriageAction

    captured_edits, runner_calls, state = stubbed_apply

    # Simulate redispatch_on_approve having already advanced the marker.
    state["body"] = (
        "## Brief\nb\n\n"
        "<!-- wfm-tracking\n"
        "last_triage_seen_comment: 2026-04-28T05:30:00Z\n"
        "-->\n"
    )

    result = apply_mod.apply_re_triage(
        ReTriageAction(issue_num=199, new_comment_marker="2026-04-28T05:30:00Z"),
    )

    assert result == {"status": "skipped", "reason": "already-advanced"}
    assert captured_edits == []  # no label flip / body edit
    assert runner_calls == []  # LLM not invoked
