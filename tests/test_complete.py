import pytest

from otto import state
from otto.commands import complete


SAMPLE_BODY = """## Repos affected
- [ ] backend — _PR will go here once opened_
- [ ] frontend — _PR will go here once opened_

## Brief
Fix it.

## Acceptance criteria
- A

## Notes / context
N
"""


SINGLE_REPO_BODY = """## Repos affected
- [ ] workspace — _PR will go here once opened_

## Brief
Fix it.

## Acceptance criteria
- A

## Notes / context
N
"""


def _stub_gh_simple(monkeypatch, body):
    """Minimal gh stub that does NOT mutate the body between view calls.

    Use this when the test only cares about edit/close call observation, not
    about the post-edit re-read needed for `all_repos_checked`. For the
    multi-repo single-call path, the original body already-edited check works
    because `complete()` parses the body once at the start and ticks all PRs
    in-memory before re-checking.
    """
    from otto import gh
    captured = {"edits": [], "close": False, "close_kwargs": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": body, "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}, {"name": "otto:assignee:alice"}],
    })

    def _capture_edit(num, **kw):
        captured["edits"].append(kw)
    monkeypatch.setattr(gh, "issue_edit", _capture_edit)

    def _capture_close(num, **kw):
        captured["close"] = True
        captured["close_kwargs"] = kw
    monkeypatch.setattr(gh, "issue_close", _capture_close)
    return captured


def test_complete_ticks_one_box_keeps_open(monkeypatch):
    captured = _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={"backend": "acme/backend#649"})

    assert captured["close"] is False
    body = captured["edits"][0]["body"]
    assert "- [x] backend — acme/backend#649" in body
    assert "- [ ] frontend" in body


def test_complete_all_boxes_closes_issue(monkeypatch):
    captured = _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={
        "backend": "acme/backend#649",
        "frontend": "acme/frontend#683",
    })

    assert captured["close"] is True


def test_complete_unknown_repo_errors(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": SAMPLE_BODY, "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}],
    })
    with pytest.raises(complete.CompleteError):
        complete.complete(num=712, prs={"nope": "x"})


def test_complete_rejects_wrong_state(monkeypatch):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": SAMPLE_BODY, "state": "OPEN",
        "labels": [{"name": "otto:state:backlog"}],
    })
    with pytest.raises(complete.CompleteError):
        complete.complete(num=712, prs={"backend": "x"})


# --- regression coverage for #30 (active_workers slot release) -----------------


def _seed_state_with_active_worker(slot: str, issue_num: int) -> None:
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid="UUID-FOR-TEST", name="wfm-worker-X")
    state.set_active_worker(
        s, slot,
        issue_num=issue_num,
        issue_title="X",
        claude_session_uuid="claude-uuid",
        kickoff_prompt_path="/tmp/kickoff.md",
    )
    state.save(s)


def test_complete_transitions_slot_to_cooling_on_full_close(monkeypatch):
    """Issue #91: when the issue closes, the slot transitions to 'cooling' (not idle).

    The daemon (or `otto advance-cooling`) advances cooling → idle after
    /clear confirms. This was the soft-fail mode in #69 we are fixing.
    """
    _seed_state_with_active_worker("A", issue_num=712)
    _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={
        "backend": "acme/backend#649",
        "frontend": "acme/frontend#683",
    }, by_pane="A")

    s = state.load()
    assert s["active_workers"]["A"] is not None, "slot stays populated through cooling"
    assert s["active_workers"]["A"]["cooling"] is True
    assert s["active_workers"]["A"]["cooling_started_at"]
    assert s["active_workers"]["A"]["issue_num"] == 712  # history retained
    # Pane registry must be untouched.
    assert s["panes"]["A"]["iterm_session_uuid"] == "UUID-FOR-TEST"


def test_complete_partial_keeps_slot_busy(monkeypatch):
    """Multi-repo: ticking only one of two PRs leaves the slot busy."""
    _seed_state_with_active_worker("B", issue_num=712)
    _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={"backend": "acme/backend#649"}, by_pane="B")

    s = state.load()
    assert s["active_workers"]["B"] is not None, "slot B stays busy until all PRs ship"
    assert s["active_workers"]["B"]["issue_num"] == 712


def test_complete_releases_correct_slot_when_caller_is_different(monkeypatch):
    """Slot lookup is by issue_num, not caller pane — manager can complete on a worker's behalf."""
    _seed_state_with_active_worker("C", issue_num=712)
    _stub_gh_simple(monkeypatch, SINGLE_REPO_BODY)

    complete.complete(
        num=712,
        prs={"workspace": "acme/workspace#999"},
        by_pane="manager",
    )

    s = state.load()
    # Issue #91: slot is cooling (not None) after a full-close complete.
    assert s["active_workers"]["C"] is not None
    assert state.is_cooling(s, "C")
    assert s["active_workers"]["C"]["issue_num"] == 712
    # Other slots remain untouched.
    assert s["active_workers"]["A"] is None
    assert s["active_workers"]["B"] is None


def test_complete_no_release_when_no_slot_owns_issue(monkeypatch):
    """If state has no slot for this issue (already cleared, or never dispatched), close is still ok."""
    s = state.empty_state()
    state.set_active_worker(s, "A", issue_num=999, issue_title="other", claude_session_uuid=None)
    state.save(s)
    _stub_gh_simple(monkeypatch, SINGLE_REPO_BODY)

    # Should not raise even though no slot owns issue 712.
    complete.complete(
        num=712,
        prs={"workspace": "acme/workspace#999"},
        by_pane="manager",
    )

    s = state.load()
    # Slot A still owns its own (unrelated) issue.
    assert s["active_workers"]["A"]["issue_num"] == 999


# --- Issue #69: preserve last_claude_session_uuid for the next /clear probe ---


def test_complete_does_not_overwrite_last_uuid_on_cooling(monkeypatch):
    """Issue #91 changed the contract: complete now transitions to cooling.
    The claude_session_uuid is preserved on the active_workers entry until
    cooling resolves (clear_cooling → idle), at which point clear_active_worker
    moves it to panes[slot].last_claude_session_uuid (#69 behavior)."""
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.set_active_worker(
        s, "A",
        issue_num=712,
        issue_title="X",
        claude_session_uuid="SESSION-FROM-PRIOR-TASK",
        kickoff_prompt_path="/tmp/k.md",
    )
    state.save(s)
    _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={
        "backend": "acme/backend#649",
        "frontend": "acme/frontend#683",
    }, by_pane="A")

    s = state.load()
    assert state.is_cooling(s, "A")
    assert s["active_workers"]["A"]["claude_session_uuid"] == "SESSION-FROM-PRIOR-TASK"
    # last_claude_session_uuid stamping happens later, on cooling → idle transition.
    assert "last_claude_session_uuid" not in s["panes"]["A"]


def test_complete_partial_does_not_overwrite_last_uuid(monkeypatch):
    """Partial completion (slot stays busy) must not pollute last_claude_session_uuid."""
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.set_active_worker(
        s, "A",
        issue_num=712, issue_title="X",
        claude_session_uuid="STILL-RUNNING-UUID",
    )
    state.save(s)
    _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(num=712, prs={"backend": "acme/backend#649"}, by_pane="A")

    s = state.load()
    # Slot still busy, last_claude_session_uuid should NOT have been written
    # (the session is still in active_workers, not yet "previous").
    assert s["active_workers"]["A"]["claude_session_uuid"] == "STILL-RUNNING-UUID"
    assert "last_claude_session_uuid" not in s["panes"]["A"]


# --- Issue #149: triage-worker completion via --triage-outcome ---------------


def _seed_triage_slot(slot: str, issue_num: int) -> None:
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid="UUID-T", name="wfm-worker-T")
    state.set_active_worker(
        s, slot,
        issue_num=issue_num,
        issue_title="ambiguous task",
        claude_session_uuid="claude-uuid-triage",
        session_kind="triage",
    )
    state.save(s)


def _seed_impl_slot(slot: str, issue_num: int) -> None:
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid="UUID-I", name="wfm-worker-I")
    state.set_active_worker(
        s, slot,
        issue_num=issue_num,
        issue_title="real task",
        claude_session_uuid="claude-uuid-impl",
        # session_kind defaults to "impl"
    )
    state.save(s)


def _stub_gh_for_state(monkeypatch, *, state_label: str, gh_state: str = "OPEN"):
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "T", "body": "B", "state": gh_state,
        "labels": [{"name": f"otto:state:{state_label}"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)


def test_complete_triage_commit_outcome_releases_slot(monkeypatch):
    """Happy path: worker ran `otto task commit` (state→backlog) then
    `otto complete N --triage-outcome=commit`. Slot transitions to cooling."""
    _seed_triage_slot("A", issue_num=720)
    _stub_gh_for_state(monkeypatch, state_label="backlog")

    complete.complete(num=720, triage_outcome="commit", by_pane="A")

    s = state.load()
    assert state.is_cooling(s, "A")
    assert s["active_workers"]["A"]["issue_num"] == 720


def test_complete_triage_dedup_outcome_releases_slot(monkeypatch):
    """Worker ran `otto task dedup-of` (issue closed, label closed-as-dup),
    then completed."""
    _seed_triage_slot("B", issue_num=720)
    _stub_gh_for_state(monkeypatch, state_label="closed-as-dup", gh_state="CLOSED")

    complete.complete(num=720, triage_outcome="dedup", by_pane="B")

    s = state.load()
    assert state.is_cooling(s, "B")


def test_complete_triage_needs_input_outcome_releases_slot(monkeypatch):
    _seed_triage_slot("A", issue_num=720)
    _stub_gh_for_state(monkeypatch, state_label="triage-blocked")

    complete.complete(num=720, triage_outcome="needs-input", by_pane="A")

    s = state.load()
    assert state.is_cooling(s, "A")


def test_complete_triage_out_of_scope_outcome_releases_slot(monkeypatch):
    _seed_triage_slot("C", issue_num=720)
    _stub_gh_for_state(
        monkeypatch, state_label="closed-out-of-scope", gh_state="CLOSED",
    )

    complete.complete(num=720, triage_outcome="out-of-scope", by_pane="C")

    s = state.load()
    assert state.is_cooling(s, "C")


def test_complete_triage_outcome_rejects_state_mismatch(monkeypatch):
    """If the worker claims `commit` but state isn't `backlog`, refuse.
    Prevents "I said done" without actually applying the decision."""
    _seed_triage_slot("A", issue_num=720)
    # Issue is still in `triaging` — worker forgot to call `otto task commit`.
    _stub_gh_for_state(monkeypatch, state_label="triaging")

    with pytest.raises(complete.CompleteError, match="requires 'backlog'"):
        complete.complete(num=720, triage_outcome="commit", by_pane="A")


def test_complete_triage_outcome_rejects_impl_slot(monkeypatch):
    """A normal impl slot must not accept --triage-outcome. The session_kind
    field on the active worker is the gate."""
    _seed_impl_slot("A", issue_num=720)
    _stub_gh_for_state(monkeypatch, state_label="backlog")

    with pytest.raises(complete.CompleteError, match="implementation worker"):
        complete.complete(num=720, triage_outcome="commit", by_pane="A")


def test_complete_triage_outcome_rejects_unknown_outcome(monkeypatch):
    _seed_triage_slot("A", issue_num=720)
    with pytest.raises(complete.CompleteError, match="unknown triage outcome"):
        complete.complete(num=720, triage_outcome="bogus", by_pane="A")


def test_complete_triage_outcome_rejects_open_when_should_be_closed(monkeypatch):
    """Worker claims `dedup` but the issue is still OPEN — the label flip
    happened but `gh issue close` didn't. Refuse."""
    _seed_triage_slot("A", issue_num=720)
    _stub_gh_for_state(monkeypatch, state_label="closed-as-dup", gh_state="OPEN")

    with pytest.raises(complete.CompleteError, match="should be CLOSED"):
        complete.complete(num=720, triage_outcome="dedup", by_pane="A")


def test_complete_rejects_both_pr_and_triage_outcome():
    """The two completion paths are mutually exclusive."""
    with pytest.raises(complete.CompleteError, match="exactly one"):
        complete.complete(
            num=720, prs={"backend": "x"}, triage_outcome="commit",
        )


def test_complete_rejects_neither_pr_nor_triage_outcome():
    with pytest.raises(complete.CompleteError, match="exactly one"):
        complete.complete(num=720)


def test_complete_triage_outcome_rejects_no_owning_slot(monkeypatch):
    """If no slot owns the issue, we can't validate session_kind — refuse."""
    _stub_gh_for_state(monkeypatch, state_label="backlog")
    # Empty state: no slot owns issue 720
    state.save(state.empty_state())

    with pytest.raises(complete.CompleteError, match="not held by any worker slot"):
        complete.complete(num=720, triage_outcome="commit")


# --- workspace#178: unstructured-body completion path ------------------------


# Real-world shape from workspace#166 / #178: free-form sections, no checkbox
# block. The `otto:repo:*` labels are the canonical repo list.
UNSTRUCTURED_BODY = """## Problem

`otto complete` refuses if the body lacks a `## Repos affected` section.

## Why this matters

Slot stays running even though work is done.

## Refs
- workspace#166
"""


def _stub_gh_unstructured(monkeypatch, *, body, repo_labels):
    """Stub mirroring `_stub_gh_simple` but with caller-provided otto:repo:* labels."""
    from otto import gh
    labels = [
        {"name": "otto:state:in-progress"},
        {"name": "otto:assignee:alice"},
    ] + [{"name": f"otto:repo:{r}"} for r in repo_labels]
    captured = {"edits": [], "close": False, "close_kwargs": None}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": body, "state": "OPEN", "labels": labels,
    })
    monkeypatch.setattr(
        gh, "issue_edit", lambda num, **kw: captured["edits"].append(kw),
    )

    def _capture_close(num, **kw):
        captured["close"] = True
        captured["close_kwargs"] = kw
    monkeypatch.setattr(gh, "issue_close", _capture_close)
    return captured


def test_complete_unstructured_single_repo_closes_and_cools(monkeypatch):
    """workspace#166 shape: free-form body, single `otto:repo:workspace` label,
    single `--pr` for that repo. Should inject a `## Repos affected` section
    with the box ticked, close the issue, and cool the slot."""
    _seed_state_with_active_worker("A", issue_num=178)
    captured = _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY, repo_labels=["workspace"],
    )

    complete.complete(
        num=178,
        prs={"workspace": "acme/workspace#999"},
        by_pane="A",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert new_body.startswith("## Repos affected\n")
    assert "- [x] workspace — acme/workspace#999" in new_body
    # Original content preserved verbatim below the new section.
    assert "## Problem" in new_body
    assert "## Why this matters" in new_body
    assert "workspace#166" in new_body

    assert captured["close"] is True

    s = state.load()
    assert state.is_cooling(s, "A")
    assert s["active_workers"]["A"]["issue_num"] == 178


def test_complete_unstructured_partial_keeps_open(monkeypatch):
    """Multi-repo unstructured issue with only one of two `--pr` flags:
    inject section with the passed repo ticked and the other unchecked,
    leave issue open, slot stays busy."""
    _seed_state_with_active_worker("B", issue_num=900)
    captured = _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY,
        repo_labels=["backend", "frontend"],
    )

    complete.complete(
        num=900,
        prs={"backend": "acme/backend#1"},
        by_pane="B",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert "- [x] backend — acme/backend#1" in new_body
    assert "- [ ] frontend — _PR will go here once opened_" in new_body
    assert captured["close"] is False

    s = state.load()
    assert s["active_workers"]["B"] is not None
    assert not state.is_cooling(s, "B")
    assert s["active_workers"]["B"]["issue_num"] == 900


def test_complete_unstructured_multi_repo_full_closes(monkeypatch):
    """Worker passes both `--pr` flags in one call against an unstructured
    multi-repo issue: section injected with both ticked, issue closes."""
    _seed_state_with_active_worker("C", issue_num=901)
    captured = _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY,
        repo_labels=["backend", "frontend"],
    )

    complete.complete(
        num=901,
        prs={
            "backend": "acme/backend#10",
            "frontend": "acme/frontend#20",
        },
        by_pane="C",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert "- [x] backend — acme/backend#10" in new_body
    assert "- [x] frontend — acme/frontend#20" in new_body
    assert captured["close"] is True

    s = state.load()
    assert state.is_cooling(s, "C")


def test_complete_unstructured_no_repo_labels_errors(monkeypatch):
    """Without any `otto:repo:*` label we cannot derive the canonical repo
    list — refuse with a clear message instead of guessing."""
    _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY, repo_labels=[],
    )

    with pytest.raises(complete.CompleteError, match="no `otto:repo:\\*` labels"):
        complete.complete(
            num=178, prs={"workspace": "x"}, by_pane="A",
        )


def test_complete_unstructured_unknown_repo_errors(monkeypatch):
    """`--pr <repo>` for a repo not in the issue's `otto:repo:*` labels is
    rejected (parallel to the structured-body check)."""
    _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY, repo_labels=["workspace"],
    )

    with pytest.raises(complete.CompleteError, match="not in #178 `otto:repo:\\*` labels"):
        complete.complete(
            num=178,
            prs={"backend": "acme/backend#1"},
            by_pane="A",
        )


def test_complete_unstructured_preserves_original_body_verbatim(monkeypatch):
    """The user's original body must appear unchanged below the injected
    section — no parse/render cycle that would drop unknown sections."""
    _seed_state_with_active_worker("A", issue_num=178)
    captured = _stub_gh_unstructured(
        monkeypatch, body=UNSTRUCTURED_BODY, repo_labels=["workspace"],
    )

    complete.complete(
        num=178,
        prs={"workspace": "acme/workspace#999"},
        by_pane="A",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    # The original body should appear as a contiguous suffix of the new body.
    assert UNSTRUCTURED_BODY.strip() in new_body
    # And the new section must come BEFORE the user's content.
    assert new_body.index("## Repos affected") < new_body.index("## Problem")


# --- workspace#906: GH-closed (close-keyword) safety net + --pr R=skip --------


def _stub_gh_closed(monkeypatch, body, *, state_label_value: str = "in-progress"):
    """Stub mirroring `_stub_gh_simple` but with `gh_state="CLOSED"` and a
    captured `issue_comment` for forensic audit-comment assertions."""
    from otto import gh
    captured = {
        "edits": [],
        "close_calls": [],
        "comments": [],
    }
    labels = [
        {"name": f"otto:state:{state_label_value}"},
        {"name": "otto:assignee:alice"},
    ]
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": body, "state": "CLOSED", "labels": labels,
    })
    monkeypatch.setattr(
        gh, "issue_edit", lambda num, **kw: captured["edits"].append(kw),
    )
    monkeypatch.setattr(
        gh, "issue_close",
        lambda num, **kw: captured["close_calls"].append({"num": num, **kw}),
    )
    monkeypatch.setattr(
        gh, "issue_comment",
        lambda num, **kw: captured["comments"].append({"num": num, **kw})
        or {"html_url": "x", "created_at": "now"},
    )
    return captured


def test_complete_releases_slot_on_gh_closed_partial_boxes(monkeypatch):
    """workspace#906: GH-closed via close-keyword, only one of two `--pr`s
    passed. Slot should still be released; no `gh issue close` (already
    closed); audit comment posted listing the unticked repo."""
    _seed_state_with_active_worker("A", issue_num=899)
    captured = _stub_gh_closed(monkeypatch, SAMPLE_BODY)

    complete.complete(
        num=899,
        prs={"backend": "acme/backend#875"},
        by_pane="A",
    )

    s = state.load()
    assert state.is_cooling(s, "A"), "slot must transition to cooling on GH-closed release"
    assert s["active_workers"]["A"]["issue_num"] == 899

    # Don't call `gh issue close` — the issue is already closed.
    assert captured["close_calls"] == []

    # Audit comment posted, mentioning the still-unticked repo.
    assert len(captured["comments"]) == 1, f"expected 1 audit comment, got {captured['comments']}"
    audit_body = captured["comments"][0]["body"]
    assert "frontend" in audit_body, audit_body
    assert "backend" not in audit_body or "Slot released" in audit_body, (
        "audit comment should not flag the repo we DID record"
    )

    # Body still updated: backend ticked, frontend left unchecked.
    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert "- [x] backend — acme/backend#875" in new_body
    assert "- [ ] frontend" in new_body


def test_complete_releases_slot_on_gh_closed_all_boxes_no_audit(monkeypatch):
    """GH-closed AND all repos passed in this call: slot released, no
    `gh issue close` (already closed), no audit comment (nothing forensic)."""
    _seed_state_with_active_worker("B", issue_num=899)
    captured = _stub_gh_closed(monkeypatch, SAMPLE_BODY)

    complete.complete(
        num=899,
        prs={
            "backend": "acme/backend#875",
            "frontend": "acme/frontend#876",
        },
        by_pane="B",
    )

    s = state.load()
    assert state.is_cooling(s, "B")
    assert captured["close_calls"] == [], "already closed; do not re-close"
    assert captured["comments"] == [], "all repos ticked; no forensic record needed"


def test_complete_skip_value_ticks_box_with_placeholder(monkeypatch):
    """`--pr frontend=skip` (parsed by CLI as None) ticks the frontend box
    with a 'not applicable' placeholder. Combined with backend=URL the
    bundle is now all-done → close + cool."""
    _seed_state_with_active_worker("C", issue_num=712)
    captured = _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(
        num=712,
        prs={
            "backend": "acme/backend#649",
            "frontend": None,  # CLI normalised "skip" to None
        },
        by_pane="C",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert "- [x] backend — acme/backend#649" in new_body
    assert "- [x] frontend — _not applicable" in new_body, new_body

    s = state.load()
    assert state.is_cooling(s, "C")
    assert captured["close"] is True


def test_complete_skip_value_alone_keeps_open_until_other_repo_done(monkeypatch):
    """`--pr <one-repo>=skip` alone leaves the other repos unticked: issue
    stays open, slot stays busy. Skip is per-repo opt-out, not a global
    'release everything'."""
    _seed_state_with_active_worker("A", issue_num=712)
    captured = _stub_gh_simple(monkeypatch, SAMPLE_BODY)

    complete.complete(
        num=712,
        prs={"frontend": None},
        by_pane="A",
    )

    body_edit = next(e for e in captured["edits"] if "body" in e)
    new_body = body_edit["body"]
    assert "- [x] frontend — _not applicable" in new_body
    assert "- [ ] backend" in new_body
    assert captured["close"] is False

    s = state.load()
    assert s["active_workers"]["A"] is not None
    assert not state.is_cooling(s, "A")


def test_complete_idempotent_on_already_done(monkeypatch):
    """Re-running `otto complete` on a `otto:state:done` issue is a no-op:
    no audit comment (already posted on the first call), no exception,
    no GH mutations beyond the body re-write (which is itself idempotent)."""
    captured = _stub_gh_closed(monkeypatch, SAMPLE_BODY, state_label_value="done")

    # Should not raise. State is already cooling/cleared, so no slot action.
    complete.complete(
        num=899,
        prs={"backend": "acme/backend#875"},
        by_pane="manager",
    )

    # Re-run should not post a second audit comment.
    assert captured["comments"] == [], (
        f"already-done issue must not trigger a fresh audit comment; got {captured['comments']}"
    )
    # No fresh issue_close on an already-closed issue.
    assert captured["close_calls"] == []


def test_complete_audit_comment_body_format(monkeypatch):
    """The audit comment body lists exactly the repos that remained
    unchecked — not the ones the worker ticked. This is the forensic
    contract: someone reading the closed issue can see which repo PRs
    were never wired up by `otto complete`."""
    _seed_state_with_active_worker("B", issue_num=899)
    captured = _stub_gh_closed(monkeypatch, SAMPLE_BODY)

    complete.complete(
        num=899,
        prs={"backend": "acme/backend#875"},
        by_pane="B",
    )

    audit_body = captured["comments"][0]["body"]
    # The unticked repo (frontend) is mentioned in a list-like bullet.
    assert "- frontend" in audit_body, audit_body
    # The ticked repo (backend) is NOT enumerated in the unticked list.
    # We allow it in flavour text (e.g. "ticked backend, frontend remains")
    # but not as a bullet line.
    assert "- backend" not in audit_body, (
        f"backend was recorded; should not appear in unticked list: {audit_body}"
    )


def test_complete_unstructured_gh_closed_partial_releases(monkeypatch):
    """Unstructured-body path (workspace#178) + GH-closed: same as the
    structured path but exercises `_resolve_unstructured_body`'s view of
    'unticked' (anything in `otto:repo:*` labels not passed in `--pr`)."""
    _seed_state_with_active_worker("C", issue_num=900)
    from otto import gh
    labels = [
        {"name": "otto:state:in-progress"},
        {"name": "otto:assignee:alice"},
        {"name": "otto:repo:backend"},
        {"name": "otto:repo:frontend"},
    ]
    captured = {"edits": [], "close_calls": [], "comments": []}
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X", "body": UNSTRUCTURED_BODY, "state": "CLOSED", "labels": labels,
    })
    monkeypatch.setattr(
        gh, "issue_edit", lambda num, **kw: captured["edits"].append(kw),
    )
    monkeypatch.setattr(
        gh, "issue_close",
        lambda num, **kw: captured["close_calls"].append(kw),
    )
    monkeypatch.setattr(
        gh, "issue_comment",
        lambda num, **kw: captured["comments"].append(kw)
        or {"html_url": "x", "created_at": "now"},
    )

    complete.complete(
        num=900,
        prs={"backend": "acme/backend#1"},
        by_pane="C",
    )

    s = state.load()
    assert state.is_cooling(s, "C")
    assert captured["close_calls"] == []
    assert len(captured["comments"]) == 1
    assert "frontend" in captured["comments"][0]["body"]


def test_complete_cli_skip_value_normalises_to_none(monkeypatch):
    """CLI seam: `--pr backend=skip` should normalise to `prs[backend] = None`
    in the dict passed to `complete.complete`. Tests `_cmd_complete` parsing."""
    captured = {}

    def fake_complete(*, num, prs, **kw):
        captured["num"] = num
        captured["prs"] = prs

    monkeypatch.setattr(complete, "complete", fake_complete)

    # Build an argparse-Namespace-shaped object with the bits _cmd_complete reads.
    class _Args:
        num = 906
        pr = ["backend=acme/backend#875", "frontend=skip"]
        triage_outcome = None

    from otto import cli
    rc = cli._cmd_complete(_Args())
    assert rc == 0
    assert captured["num"] == 906
    assert captured["prs"] == {
        "backend": "acme/backend#875",
        "frontend": None,
    }, captured["prs"]


def test_complete_cli_skip_value_case_insensitive(monkeypatch):
    """`Skip`, `SKIP`, `skip` should all normalise to None — workers shouldn't
    be tripped up by capitalisation."""
    captured = {}

    def fake_complete(*, num, prs, **kw):
        captured["prs"] = prs

    monkeypatch.setattr(complete, "complete", fake_complete)

    class _Args:
        num = 906
        pr = ["backend=Skip", "frontend=SKIP", "workspace=skip"]
        triage_outcome = None

    from otto import cli
    cli._cmd_complete(_Args())
    assert captured["prs"] == {"backend": None, "frontend": None, "workspace": None}
