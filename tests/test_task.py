import json

import pytest

from otto.commands import task


def test_task_add_creates_needs_triage_issue(monkeypatch):
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["repo"] = repo
        captured["title"] = title
        captured["body"] = body
        captured["labels"] = labels
        return "https://github.com/x/y/issues/720"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    url = task.add(raw_text="chat messages flickering when typing fast", source="user")

    assert url == "https://github.com/x/y/issues/720"
    assert "otto:state:needs-triage" in captured["labels"]
    assert "otto:assignee:alice" in captured["labels"]
    assert "otto:source:user" in captured["labels"]
    assert "chat messages flickering" in captured["title"].lower()


def test_task_add_default_assignee_follows_engineer_env(monkeypatch):
    """Plan A: default assignee is the calling VM's engineer (engineer_name()),
    not hardcoded ``alice``. Without this fix Bob's CLI/web calls land
    every issue with otto:assignee:alice."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["labels"] = labels
        return "https://github.com/x/y/issues/720"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    task.add(raw_text="something", source="user")

    assert "otto:assignee:bob" in captured["labels"]
    assert "otto:assignee:alice" not in captured["labels"]


def test_task_add_explicit_any_assignee(monkeypatch):
    """Explicit ``assignee="any"`` lands a otto:assignee:any label
    (the team queue picked up by the default VM)."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["labels"] = labels
        return "https://github.com/x/y/issues/720"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    task.add(raw_text="picky-up-by-anyone", source="user", assignee="any")

    assert "otto:assignee:any" in captured["labels"]
    assert "otto:assignee:bob" not in captured["labels"]


def test_task_add_explicit_peer_engineer_assignee(monkeypatch):
    """Explicit ``assignee="alice"`` from Bob's VM passes through —
    cross-engineer assignment is allowed (e.g. Bob files an issue meant
    for Alice's queue)."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["labels"] = labels
        return "u"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    task.add(raw_text="x", source="user", assignee="alice")

    assert "otto:assignee:alice" in captured["labels"]


def test_task_add_invalid_assignee_raises(monkeypatch):
    """Validation against ASSIGNEES so typos surface immediately."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    from otto import gh
    monkeypatch.setattr(gh, "issue_create", lambda **kw: "u")

    with pytest.raises(task.TaskError, match="invalid assignee"):
        task.add(raw_text="x", source="user", assignee="nobody")


def test_task_add_long_text_truncates_title(monkeypatch):
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["title"] = title
        return "u"
    monkeypatch.setattr(gh, "issue_create", fake_create)
    long_text = "x" * 200
    task.add(raw_text=long_text, source="user")
    assert len(captured["title"]) <= 80


def test_task_add_body_includes_raw_in_brief(monkeypatch):
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["body"] = body
        return "u"
    monkeypatch.setattr(gh, "issue_create", fake_create)
    task.add(raw_text="weird bug", source="user")
    assert "weird bug" in captured["body"]
    assert "## Brief" in captured["body"]
    assert "_pending triage_" in captured["body"] or "## Repos affected" in captured["body"]


# workspace#370 — claimed-by label stamped at create time.


def test_task_add_with_claimed_by_includes_label(monkeypatch):
    """The label is included in the initial issue_create call so it lands
    atomically with creation — no create-then-edit window where the daemon
    could see the issue unclaimed.
    """
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["labels"] = labels
        return "https://github.com/x/y/issues/720"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    task.add(
        raw_text="laptop will ship this",
        source="user",
        claimed_by="laptop-orchestrator",
    )

    assert "otto:claimed-by:laptop-orchestrator" in captured["labels"]
    # And the standard labels still land.
    assert "otto:state:needs-triage" in captured["labels"]
    assert "otto:assignee:alice" in captured["labels"]


def test_task_add_without_claimed_by_omits_label(monkeypatch):
    """Default behaviour preserved — no claimed-by label when the flag is unset."""
    from otto import gh
    captured = {}
    def fake_create(*, repo, title, body, labels):
        captured["labels"] = labels
        return "u"
    monkeypatch.setattr(gh, "issue_create", fake_create)

    task.add(raw_text="normal task", source="user")

    assert not any(
        lbl.startswith("otto:claimed-by:") for lbl in captured["labels"]
    ), f"unexpected claim label in labels list: {captured['labels']}"


def test_task_add_with_unknown_claimer_raises(monkeypatch):
    """Validation against CLAIMERS happens at the call-site so typos surface
    immediately rather than silently provisioning an un-provisioned label.
    """
    from otto import gh
    monkeypatch.setattr(gh, "issue_create", lambda **kw: "u")

    with pytest.raises(task.TaskError, match="invalid claimed_by"):
        task.add(raw_text="x", claimed_by="not-a-real-claimer")


def test_task_show_renders_issue(monkeypatch, capsys):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "Fix X",
        "body": "## Brief\nDo it.\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nNone\n",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
            {"name": "otto:priority:p1"},
            {"name": "otto:repo:backend"},
            {"name": "otto:source:user"},
        ],
        "state": "OPEN",
    })
    task.show(num=712)
    out = capsys.readouterr().out
    assert "Fix X" in out
    assert "p1" in out
    assert "backend" in out
    assert "Do it." in out


def test_task_triage_returns_payload(monkeypatch, capsys):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "weird bug",
        "body": "## Brief\nweird bug\n",
        "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:source:user"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_search", lambda **kw: [
        {"number": 715, "title": "weird flickery thing", "state": "OPEN"},
    ])
    task.triage(num=720, json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["raw_title"] == "weird bug"
    assert data["raw_body"] == "## Brief\nweird bug\n"
    assert data["dedup_candidates"][0]["number"] == 715


def test_task_triage_next_picks_oldest_needs_triage(monkeypatch, capsys):
    from otto import gh
    monkeypatch.setattr(gh, "issue_list", lambda **kw: [
        {"number": 720, "title": "T1", "labels": [{"name": "otto:state:needs-triage"}], "body": "B1", "createdAt": "2026-04-25T10:00Z"},
        {"number": 721, "title": "T2", "labels": [{"name": "otto:state:needs-triage"}], "body": "B2", "createdAt": "2026-04-25T11:00Z"},
    ])
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T1",
        "body": "B1",
        "labels": [{"name": "otto:state:needs-triage"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_search", lambda **kw: [])
    task.triage(num=None, next_one=True, json_output=True)
    data = json.loads(capsys.readouterr().out)
    assert data["issue_num"] == 720


def test_task_commit_rewrites_body_and_labels(monkeypatch):
    from otto import gh
    captured = {}
    def fake_view(num, **kw):
        return {
            "title": "old",
            "body": "old body",
            "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:assignee:alice"}, {"name": "otto:source:user"}],
            "state": "OPEN",
        }
    def fake_edit(num, **kw):
        captured["edit"] = kw
    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.commit(
        num=720,
        title="Fix the chat thing",
        brief="The chat does X when Y, expected Z.",
        acceptance_criteria=["No more X", "Test added"],
        repos=["backend", "frontend"],
        priority="p2",
        notes="Some notes here.",
    )
    assert "otto:state:backlog" in captured["edit"]["add_labels"]
    assert "otto:state:needs-triage" in captured["edit"]["remove_labels"]
    assert "otto:priority:p2" in captured["edit"]["add_labels"]
    assert "otto:repo:backend" in captured["edit"]["add_labels"]
    body = captured["edit"]["body"]
    assert "## Repos affected" in body
    assert "- [ ] backend" in body
    assert "- [ ] frontend" in body
    assert "## Brief" in body
    assert "Fix the chat thing" in captured["edit"].get("title", "Fix the chat thing")
    assert "No more X" in body


def test_task_commit_rejects_invalid_priority(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "x", "labels": [{"name": "otto:state:needs-triage"}], "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.commit(
            num=720, title="t", brief="b", acceptance_criteria=["a"],
            repos=["backend"], priority="urgent", notes="",
        )


def test_task_commit_rejects_unknown_repo(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "x", "labels": [{"name": "otto:state:needs-triage"}], "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.commit(
            num=720, title="t", brief="b", acceptance_criteria=["a"],
            repos=["nonexistent-repo"], priority="p2", notes="",
        )


def test_task_commit_accepts_triaging_state_and_removes_correct_label(monkeypatch):
    """Issue #206 dispatch brief: a triage worker may already have flipped the
    state to ``triaging`` before deciding to commit. The earlier strict
    ``needs-triage`` check rejected that path. Mirrors the posture taken by
    ``triage_blocked`` and ``close_out_of_scope`` (.workflow-manager/wfm/commands/task.py:303)."""
    from otto import gh
    captured: dict = {}

    def fake_view(num, **kw):
        return {
            "title": "old",
            "body": "old body",
            "labels": [
                {"name": "otto:state:triaging"},
                {"name": "otto:source:worker-escalation"},
            ],
            "state": "OPEN",
        }

    def fake_edit(num, **kw):
        captured["edit"] = kw

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.commit(
        num=206, title="t", brief="b", acceptance_criteria=["a"],
        repos=["workspace"], priority="p2", notes="",
    )
    # Removes the *current* state label (triaging), not a hard-coded needs-triage.
    assert "otto:state:triaging" in captured["edit"]["remove_labels"]
    assert "otto:state:needs-triage" not in captured["edit"]["remove_labels"]
    assert "otto:state:backlog" in captured["edit"]["add_labels"]


def test_task_commit_rejects_other_states(monkeypatch):
    """Sanity check: still refuses states outside (needs-triage, triaging)."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "x",
        "labels": [{"name": "otto:state:in-progress"}], "state": "OPEN",
    })
    with pytest.raises(task.TaskError) as ei:
        task.commit(
            num=720, title="t", brief="b", acceptance_criteria=["a"],
            repos=["workspace"], priority="p2", notes="",
        )
    assert "in-progress" in str(ei.value)


def test_task_needs_input_flips_label_and_pushes(monkeypatch):
    from otto import gh
    from otto.commands import push
    captured = {"comment": None, "edit": None, "push": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:assignee:alice"}],
        "state": "OPEN",
    })

    def fake_comment(num, **kw):
        captured["comment"] = kw
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": "2026-04-28T14:07:43Z",
        }
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))
    monkeypatch.setattr(push, "push", lambda message, **kw: captured.update(push=message))

    task.needs_input(num=720, questions="Should this be backend or frontend?")

    assert "Should this be" in captured["comment"]["body"]
    assert "otto:state:awaiting-input" in captured["edit"]["add_labels"]
    assert "otto:state:needs-triage" in captured["edit"]["remove_labels"]
    assert "720" in captured["push"]


def test_task_needs_input_bumps_last_triage_seen_marker(monkeypatch):
    """Regression for workspace#308: the just-posted "Triage requires input"
    comment must not trigger the daemon's re_triage flap on the next tick.
    Achieved by writing the comment's createdAt into the issue body's
    ``last_triage_seen_comment`` marker in the same edit as the label flip."""
    from otto import gh, issue as issue_mod
    from otto.commands import push

    captured = {"edit": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nthing\n",
        "labels": [{"name": "otto:state:needs-triage"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: {
        "html_url": "https://github.com/x/y/issues/720#issuecomment-1",
        "created_at": "2026-04-28T14:07:43Z",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))
    monkeypatch.setattr(push, "push", lambda *a, **kw: None)

    task.needs_input(num=720, questions="?")

    parsed = issue_mod.parse_body(captured["edit"]["body"])
    assert issue_mod.get_last_triage_seen_comment(parsed) == "2026-04-28T14:07:43Z"


def test_task_dedup_of_comments_and_closes(monkeypatch):
    from otto import gh
    captured = {"comment_715": None, "close_720": False, "edit_720": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:assignee:alice"}],
        "state": "OPEN",
    })
    def fake_comment(num, **kw):
        if num == 715:
            captured["comment_715"] = kw["body"]
    def fake_close(num, **kw):
        if num == 720:
            captured["close_720"] = True
    def fake_edit(num, **kw):
        if num == 720:
            captured["edit_720"] = kw
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_close", fake_close)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.dedup_of(num=720, of=715, note="same root cause")

    assert captured["comment_715"] is not None
    assert "same root cause" in captured["comment_715"]
    assert captured["close_720"] is True
    # Issue #149: dedup-of now applies the closed-as-dup label so closed-issue
    # queries can filter to triage's dedup decisions specifically.
    assert "otto:state:closed-as-dup" in captured["edit_720"]["add_labels"]
    assert "otto:state:needs-triage" in captured["edit_720"]["remove_labels"]


# Issue #149 — triage-as-worker outcome subcommands.


def test_task_triage_blocked_flips_label_and_does_not_pushbullet(monkeypatch):
    """The whole point of triage-blocked vs needs-input: communication is on
    the GitHub issue, not Pushbullet. Confirm push.push is NEVER called.
    """
    from otto import gh
    from otto.commands import push
    captured = {"comment": None, "edit": None, "push_called": False}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:triaging"}, {"name": "otto:assignee:alice"}],
        "state": "OPEN",
    })

    def fake_comment(num, **kw):
        captured["comment"] = kw
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": "2026-04-28T14:07:43Z",
        }
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))
    def fake_push(*a, **kw):
        captured["push_called"] = True
    monkeypatch.setattr(push, "push", fake_push)

    task.triage_blocked(num=720, questions="Backend or frontend? And which user flow?")

    assert "Backend or frontend" in captured["comment"]["body"]
    assert "otto:state:triage-blocked" in captured["edit"]["add_labels"]
    assert "otto:state:triaging" in captured["edit"]["remove_labels"]
    # Crucially: NO Pushbullet. Alice sees the question on the issue thread.
    assert captured["push_called"] is False


def test_task_triage_blocked_bumps_last_triage_seen_marker(monkeypatch):
    """Regression for workspace#308: triage-blocked also bumps the marker
    (preemptive — triage-blocked isn't in re_triage's scan today, but the
    body marker stays consistent for any future state shuffle)."""
    from otto import gh, issue as issue_mod
    captured = {"edit": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "## Brief\nthing\n",
        "labels": [{"name": "otto:state:triaging"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: {
        "html_url": "https://github.com/x/y/issues/720#issuecomment-1",
        "created_at": "2026-04-28T14:07:43Z",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.triage_blocked(num=720, questions="?")

    parsed = issue_mod.parse_body(captured["edit"]["body"])
    assert issue_mod.get_last_triage_seen_comment(parsed) == "2026-04-28T14:07:43Z"


def test_task_triage_blocked_accepts_needs_triage_source_state(monkeypatch):
    """Worker may decide blocked before the dispatcher flipped to triaging."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:needs-triage"}],
        "state": "OPEN",
    })
    edits: list = []
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: {
        "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
        "created_at": "2026-04-28T14:07:43Z",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: edits.append(kw))

    task.triage_blocked(num=720, questions="?")

    assert "otto:state:needs-triage" in edits[0]["remove_labels"]
    assert "otto:state:triage-blocked" in edits[0]["add_labels"]


def test_task_triage_blocked_rejects_wrong_source_state(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:backlog"}],
        "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.triage_blocked(num=720, questions="?")


def test_task_close_out_of_scope_closes_with_label(monkeypatch):
    from otto import gh
    captured = {"comment": None, "edit": None, "closed": False}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:triaging"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: captured.update(comment=kw))
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))
    monkeypatch.setattr(gh, "issue_close", lambda num, **kw: captured.update(closed=True))

    task.close_out_of_scope(num=720, reason="Vague feature wishlist; no concrete user pain.")

    assert "Vague feature wishlist" in captured["comment"]["body"]
    assert "otto:state:closed-out-of-scope" in captured["edit"]["add_labels"]
    assert "otto:state:triaging" in captured["edit"]["remove_labels"]
    assert captured["closed"] is True


def test_task_close_out_of_scope_rejects_already_closed(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:triaging"}],
        "state": "CLOSED",
    })
    with pytest.raises(task.TaskError):
        task.close_out_of_scope(num=720, reason="r")


def test_task_close_out_of_scope_rejects_wrong_source_state(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": "B",
        "labels": [{"name": "otto:state:in-progress"}],
        "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.close_out_of_scope(num=720, reason="r")


# workspace#207 — per-task autonomy levels.


def test_task_commit_default_autonomy_is_full(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:source:user"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=720, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2",
    )
    assert "otto:autonomy:full" in captured["edit"]["add_labels"]
    assert "autonomy: full" in captured["edit"]["body"]


def test_task_commit_explicit_autonomy_pr_review_required(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old",
        "labels": [{"name": "otto:state:needs-triage"}, {"name": "otto:source:user"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=720, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2", autonomy="pr-review-required",
    )
    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    assert "otto:autonomy:full" not in captured["edit"]["add_labels"]


def test_task_commit_rejects_unknown_autonomy(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "x",
        "labels": [{"name": "otto:state:needs-triage"}], "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.commit(
            num=720, title="t", brief="b", acceptance_criteria=["a"],
            repos=["backend"], priority="p2", autonomy="completely-yolo",
        )


# workspace#1044 — preserve-existing semantics + competing-label hygiene.
#
# Motivating incident: Bob's daemon's re-triage path (apply_re_triage →
# _apply_triage_outcome → task.commit) calls task.commit() with no explicit
# autonomy argument because the triage LLM contract doesn't emit one. Before
# this fix, the default ``autonomy="full"`` silently overrode an owner's
# explicit ``pr-review-required`` choice — and because commit didn't remove
# pre-existing autonomy labels, the issue ended up with BOTH labels on GH
# (the actual state of #955 and #959 right now).
#
# Fix:
#   1. ``autonomy=None`` (new default) → preserve existing label, otherwise
#      fall back to ``DEFAULT_AUTONOMY``.
#   2. Always strip any pre-existing ``otto:autonomy:*`` label that doesn't
#      match the resolved level, mirroring set_autonomy()'s hygiene.


def test_task_commit_preserves_existing_pr_review_required_when_autonomy_omitted(monkeypatch):
    """The bug-fix test: omitted autonomy must NOT override an existing
    pr-review-required label. This is the exact re-triage path that
    caused workspace#955 and #959 to end up with both labels."""
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": "otto:source:user"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=955, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2",
    )
    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    assert "otto:autonomy:full" not in captured["edit"]["add_labels"]
    # Body metadata reflects the preserved level, not the default.
    assert "autonomy: pr-review-required" in captured["edit"]["body"]


def test_task_commit_preserves_existing_plan_review_required_when_autonomy_omitted(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": "otto:autonomy:plan-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=720, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2",
    )
    assert "otto:autonomy:plan-review-required" in captured["edit"]["add_labels"]
    assert "otto:autonomy:full" not in captured["edit"]["add_labels"]
    assert "autonomy: plan-review-required" in captured["edit"]["body"]


def test_task_commit_explicit_full_overrides_existing_pr_review_required(monkeypatch):
    """Explicit caller intent always wins — preservation is a default, not
    a lock. A human running `otto task commit --autonomy full` on an issue
    already labelled pr-review-required is intentionally downgrading it."""
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=720, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2", autonomy="full",
    )
    assert "otto:autonomy:full" in captured["edit"]["add_labels"]
    # AND removes the competing label so the issue ends with exactly one
    # autonomy label, not both.
    assert "otto:autonomy:pr-review-required" in captured["edit"]["remove_labels"]


def test_task_commit_strips_all_competing_autonomy_labels_on_thrash_recovery(monkeypatch):
    """Recovery from the #955/#959 multi-label state. The issue already has
    BOTH labels on GH. A subsequent commit (with default preserve semantics)
    should:
      - Resolve to the most-restrictive existing (pr-review-required, per
        get_autonomy's precedence rule).
      - Remove the ``full`` label so the issue ends clean."""
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": "otto:autonomy:full"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=955, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2",
    )
    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    assert "otto:autonomy:full" in captured["edit"]["remove_labels"]
    assert "otto:autonomy:pr-review-required" not in captured["edit"]["remove_labels"]


def test_task_commit_does_not_remove_autonomy_label_that_does_not_exist(monkeypatch):
    """Hygiene: don't ask GH to remove labels that aren't on the issue.
    Mirrors set_autonomy()'s minimal-edit posture."""
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "old", "body": "old body",
        "labels": [
            {"name": "otto:state:needs-triage"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.commit(
        num=720, title="t", brief="b", acceptance_criteria=["a"],
        repos=["backend"], priority="p2",
    )
    # Only ``full`` and ``plan-review-required`` would be "other" levels;
    # neither is on the issue, so neither should be in remove_labels.
    assert "otto:autonomy:full" not in captured["edit"]["remove_labels"]
    assert "otto:autonomy:plan-review-required" not in captured["edit"]["remove_labels"]


def test_task_set_autonomy_replaces_existing_label(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "b",
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:autonomy:full"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.set_autonomy(num=720, level="pr-review-required")

    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    assert "otto:autonomy:full" in captured["edit"]["remove_labels"]


def test_task_set_autonomy_no_existing_label_just_adds(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "b",
        "labels": [{"name": "otto:state:in-progress"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.set_autonomy(num=720, level="pr-review-required")

    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    assert captured["edit"]["remove_labels"] == []


def test_task_set_autonomy_same_level_is_idempotent(monkeypatch):
    from otto import gh
    captured = {}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "b",
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:autonomy:pr-review-required"},
        ],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: captured.update(edit=kw))

    task.set_autonomy(num=720, level="pr-review-required")

    assert "otto:autonomy:pr-review-required" in captured["edit"]["add_labels"]
    # No removal needed when level is unchanged — same label is just re-applied,
    # which is a no-op on GH's side.
    assert captured["edit"]["remove_labels"] == []


def test_task_set_autonomy_rejects_unknown_level(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": "b",
        "labels": [{"name": "otto:state:in-progress"}],
        "state": "OPEN",
    })
    with pytest.raises(task.TaskError):
        task.set_autonomy(num=720, level="bogus")


# workspace#447 — `otto task add-repo`: in-flight expansion of a tracking
# issue when a worker discovers a missed repo. The four shapes that have
# to work: canonical body + new repo, canonical body + already-listed repo
# (idempotent), free-form body (workspace#178 path) + new repo, and
# unknown-repo rejection.

CANONICAL_BODY = """## Repos affected
- [ ] workspace — _PR will go here once opened_

## Brief
Some brief.

## Acceptance criteria
- thing one

## Notes / context
n/a
"""


def test_task_add_repo_canonical_body_appends_line_and_label(monkeypatch):
    from otto import gh
    captured: dict = {}

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x",
        "body": CANONICAL_BODY,
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:repo:workspace"},
        ],
        "state": "OPEN",
    })

    def fake_edit(num, **kw):
        captured["edit"] = kw

    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.add_repo(num=363, repo="backend")

    assert captured["edit"]["add_labels"] == ["otto:repo:backend"]
    body = captured["edit"]["body"]
    assert "- [ ] workspace —" in body
    assert "- [ ] backend —" in body
    # Existing sections preserved.
    assert "## Brief" in body
    assert "Some brief." in body


def test_task_add_repo_idempotent_when_already_listed(monkeypatch):
    """Re-running for a repo that's already on the list AND in labels is a
    pure no-op: no body rewrite, no label edit, no GH mutation calls."""
    from otto import gh
    edit_called = {"count": 0}
    body_with_backend = CANONICAL_BODY.replace(
        "- [ ] workspace — _PR will go here once opened_",
        "- [ ] workspace — _PR will go here once opened_\n"
        "- [ ] backend — _PR will go here once opened_",
    )
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x",
        "body": body_with_backend,
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:repo:workspace"},
            {"name": "otto:repo:backend"},
        ],
        "state": "OPEN",
    })

    def fake_edit(num, **kw):
        edit_called["count"] += 1

    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.add_repo(num=363, repo="backend")

    assert edit_called["count"] == 0, "expected no GH mutation when already present"


def test_task_add_repo_free_form_body_injects_section(monkeypatch):
    """Workspace#178 path: an issue filed outside the canonical flow has
    free-form prose, no `## Repos affected` heading. add-repo should
    surgically prepend a section using `otto:repo:*` labels + the new repo
    as the canonical list, leaving the original prose verbatim."""
    from otto import gh
    captured: dict = {}

    free_form = "## Problem\n\nSomething broken.\n\n## Refs\n- foo\n"
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x",
        "body": free_form,
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:repo:workspace"},
        ],
        "state": "OPEN",
    })

    def fake_edit(num, **kw):
        captured["edit"] = kw

    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.add_repo(num=178, repo="backend")

    body = captured["edit"]["body"]
    assert body.startswith("## Repos affected")
    assert "- [ ] workspace —" in body
    assert "- [ ] backend —" in body
    # Original free-form sections preserved verbatim below the injected section.
    assert "## Problem" in body
    assert "Something broken." in body
    assert "## Refs" in body
    assert captured["edit"]["add_labels"] == ["otto:repo:backend"]


def test_task_add_repo_rejects_unknown_repo(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x", "body": CANONICAL_BODY,
        "labels": [{"name": "otto:repo:workspace"}],
        "state": "OPEN",
    })
    with pytest.raises(task.TaskError, match="invalid repo"):
        task.add_repo(num=363, repo="not-a-real-repo")


def test_task_add_repo_repo_in_labels_but_not_body_re_renders_body(monkeypatch):
    """Edge case: label was applied via `gh issue edit --add-label` but the
    body wasn't expanded. add-repo should add the body line without
    re-applying the (already-present) label."""
    from otto import gh
    captured: dict = {}

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "x",
        "body": CANONICAL_BODY,  # only workspace listed in body
        "labels": [
            {"name": "otto:state:in-progress"},
            {"name": "otto:repo:workspace"},
            {"name": "otto:repo:backend"},  # but backend label already there
        ],
        "state": "OPEN",
    })

    def fake_edit(num, **kw):
        captured["edit"] = kw

    monkeypatch.setattr(gh, "issue_edit", fake_edit)

    task.add_repo(num=363, repo="backend")

    body = captured["edit"]["body"]
    assert "- [ ] backend —" in body
    # Label already present, so no add_labels passed (avoids redundant API churn).
    assert "add_labels" not in captured["edit"]
