"""Tests for the recover_stale_in_progress rule (workspace#1473).

The healing counterpart to ``detect_stale_in_progress`` (workspace#860,
alert-only). An issue carrying ``otto:state:in-progress`` with no live slot,
continuously stale past the debounce window, AND no OPEN referenced PR is a
*provably-safe* orphan: nothing is in flight and no human decision is needed,
so the daemon resets it to ``backlog`` for re-dispatch.

These are pure-function tests — fixtures + injected fetchers, no gh/network.
``now`` is injected so the debounce clock is deterministic.
"""
from otto.daemon.actions import RecoverStaleInProgressAction
from otto.daemon.rules import recover_stale_in_progress as rule


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _state(active=None):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


def _issue(num, title="issue title", labels=None):
    return {
        "number": num,
        "title": title,
        "labels": labels or [{"name": "otto:state:in-progress"}],
    }


def _body_fetcher(prs_by_issue=None):
    """Build an issue_body_fetcher returning {body, comments} for PR discovery.

    ``prs_by_issue``: {issue_num: [pr_url, ...]}. The URLs are placed in a
    comment, the realistic discovery path — ``issue_mod.extract_pr_urls``
    scans the parsed ``Repos affected`` body section + comment bodies, NOT
    free body prose.
    """
    prs_by_issue = prs_by_issue or {}

    def fetch(num):
        urls = prs_by_issue.get(num, [])
        comments = [{"body": " ".join(urls)}] if urls else []
        return {"body": "", "comments": comments}

    return fetch


def _pr_state_fetcher(states):
    """(owner/repo, pr_num) -> state. ``states``: {(repo_short, num): "OPEN"|...}.

    A missing key returns None (unknown) to exercise the fail-safe.
    """
    def fetch(full_repo, pr_num):
        repo_short = full_repo.split("/", 1)[-1]
        return states.get((repo_short, pr_num))

    return fetch


def _xref_fetcher(prs_by_issue=None):
    """Build an xref_pr_fetcher: {issue_num: [(repo_short, pr_num), ...]}.

    Models the GitHub cross-reference timeline (workspace#1503): PRs that
    reference the issue via a PR-body `Refs #N` / `Closes #N` (a
    ``CrossReferencedEvent``), with NO comment and NO `Repos affected` entry —
    exactly the discovery gap that false-recovered #1494.
    """
    prs_by_issue = prs_by_issue or {}

    def fetch(num):
        return list(prs_by_issue.get(num, []))

    return fetch


def _url(repo, num):
    return f"https://github.com/acme/{repo}/pull/{num}"


NOW = 1_000_000.0


# Broad scope for the non-scoping tests. The default `_issue` fixture sets no
# assignee label, which the rule resolves to "any" (mirroring dispatch_to_idle),
# so "any" must be present here.
_BROAD_SCOPE = frozenset({"any", "bob", "alice"})


def _decide(**kw):
    """Call rule.decide with sensible defaults; override via kwargs."""
    defaults = dict(
        state=_state(),
        in_progress_issues=[],
        issue_body_fetcher=_body_fetcher(),
        pr_state_fetcher=_pr_state_fetcher({}),
        xref_pr_fetcher=_xref_fetcher(),
        recoverable_assignees=_BROAD_SCOPE,
        previously_detail=None,
        exclude_issue_nums=None,
        min_stale_seconds=600,
        cap=1,
        now=NOW,
    )
    defaults.update(kw)
    return rule.decide(**defaults)


def _detail(num, first_seen_ts):
    return {
        "issue_num": num,
        "first_seen_at": "2026-06-12T00:00:00Z",
        "first_seen_ts": first_seen_ts,
    }


# ---------------------------------------------------------------------------
# Debounce — first sighting just records the clock, no action
# ---------------------------------------------------------------------------


def test_first_sighting_records_clock_no_action():
    actions, detail, managed = _decide(in_progress_issues=[_issue(1471)])
    assert actions == []
    # The stale candidate is now tracked with first_seen_ts == now.
    assert len(detail) == 1
    assert detail[0]["issue_num"] == 1471
    assert detail[0]["first_seen_ts"] == NOW
    # Managed (excluded from the human-alert push) — within debounce, optimistic.
    assert managed == {1471}


def test_within_debounce_no_action():
    """Seen 5 min ago, debounce is 10 min → still no action, clock preserved."""
    prev = [_detail(1471, NOW - 300)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        min_stale_seconds=600,
    )
    assert actions == []
    assert detail[0]["first_seen_ts"] == NOW - 300  # clock NOT reset
    assert managed == {1471}


# ---------------------------------------------------------------------------
# Happy path — past debounce, no PRs → reset
# ---------------------------------------------------------------------------


def test_past_debounce_no_prs_emits_recovery():
    """The core AC #5 regression: orphaned in-progress + idle panes, stale past
    the window, no PR → one RecoverStaleInProgressAction."""
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471, title="orphaned task")],
        previously_detail=prev,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, RecoverStaleInProgressAction)
    assert a.issue_num == 1471
    assert a.issue_title == "orphaned task"
    assert a.stale_seconds == 700
    assert a.dropped_pr_refs == ()
    # Recovered issue drops from the persisted detail (relabel moves it out of
    # in-progress; structural dedup).
    assert all(d["issue_num"] != 1471 for d in detail)
    # Recovered → managed (so detect_stale_in_progress doesn't also push).
    assert 1471 in managed


def test_exactly_at_threshold_emits():
    """stale_seconds == min_stale_seconds is past the boundary (>=)."""
    prev = [_detail(1471, NOW - 600)]
    actions, _, _ = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        min_stale_seconds=600,
    )
    assert len(actions) == 1


# ---------------------------------------------------------------------------
# Guard 1 — live worker owns it → never reset
# ---------------------------------------------------------------------------


def test_live_worker_guard_no_action():
    """Even past the debounce window, a slot holding the issue blocks reset."""
    s = _state(active={"A": {"issue_num": 1471, "claude_session_uuid": "uA"},
                       "B": None, "C": None})
    prev = [_detail(1471, NOW - 9999)]
    actions, detail, managed = _decide(
        state=s,
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
    )
    assert actions == []
    # Not stale → drops from detail (clock re-arms) and is not managed.
    assert detail == []
    assert managed == set()


# ---------------------------------------------------------------------------
# Guard 3 — open PR → never reset (left for detect_stale_in_progress to push)
# ---------------------------------------------------------------------------


def test_open_pr_guard_no_action_and_not_managed():
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1471: [_url("backend", 50)]}),
        pr_state_fetcher=_pr_state_fetcher({("backend", 50): "OPEN"}),
    )
    assert actions == []
    # Ambiguous (open PR) → NOT managed → detect_stale_in_progress will push.
    assert managed == set()
    # …but the clock is preserved so if the PR later merges we recover promptly.
    assert detail[0]["issue_num"] == 1471
    assert detail[0]["first_seen_ts"] == NOW - 700


# ---------------------------------------------------------------------------
# Guard 3 (workspace#1503) — open PR discovered ONLY via the cross-reference
# timeline (PR-body `Refs #N` / `Closes #N`), with no comment and a placeholder
# `Repos affected` entry. This is the exact false-recovery that hit #1494.
# ---------------------------------------------------------------------------


def test_open_xref_pr_blocks_reset():
    """The #1503 regression: body + comments have NO PR refs (placeholder
    `Repos affected`), but a PR references the issue via the timeline and is
    OPEN → must NOT recover, and must flow to the human-alert push."""
    prev = [_detail(1494, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1494)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher(),  # no body/comment PR refs at all
        xref_pr_fetcher=_xref_fetcher({1494: [("workspace", 1497)]}),
        pr_state_fetcher=_pr_state_fetcher({("workspace", 1497): "OPEN"}),
    )
    assert actions == []
    # Ambiguous (open xref PR) → NOT managed → detect_stale_in_progress pushes.
    assert managed == set()
    # …clock preserved so a later merge recovers promptly.
    assert detail[0]["issue_num"] == 1494
    assert detail[0]["first_seen_ts"] == NOW - 700


def test_merged_xref_pr_does_not_block_reset():
    """A MERGED xref PR means work landed → re-dispatch safe; it's recorded in
    dropped_pr_refs just like a body-discovered one."""
    prev = [_detail(1494, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_issue(1494)],
        previously_detail=prev,
        xref_pr_fetcher=_xref_fetcher({1494: [("workspace", 1497)]}),
        pr_state_fetcher=_pr_state_fetcher({("workspace", 1497): "MERGED"}),
    )
    assert len(actions) == 1
    assert actions[0].dropped_pr_refs == ("workspace#1497",)
    assert 1494 in managed


def test_xref_fetcher_raises_failsafe_no_action():
    """If the cross-reference timeline can't be fetched, we can't prove no open
    PR exists → fail-safe block, keep the clock."""
    def raising(num):
        raise RuntimeError("gh graphql down")

    prev = [_detail(1494, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1494)],
        previously_detail=prev,
        xref_pr_fetcher=raising,
    )
    assert actions == []
    assert managed == set()
    assert detail[0]["issue_num"] == 1494  # clock kept; next tick retries


def test_xref_and_body_pr_deduped():
    """Same PR discovered via BOTH the body and the timeline → counted once."""
    prev = [_detail(1494, NOW - 700)]
    actions, _, _ = _decide(
        in_progress_issues=[_issue(1494)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1494: [_url("workspace", 1497)]}),
        xref_pr_fetcher=_xref_fetcher({1494: [("workspace", 1497)]}),
        pr_state_fetcher=_pr_state_fetcher({("workspace", 1497): "MERGED"}),
    )
    assert len(actions) == 1
    assert actions[0].dropped_pr_refs == ("workspace#1497",)


def test_open_xref_blocks_even_when_body_pr_merged():
    """A merged body PR alone would allow recovery, but an OPEN xref PR must
    still block — covers the partial-progress mid-session case."""
    prev = [_detail(1494, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_issue(1494)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1494: [_url("workspace", 1497)]}),
        xref_pr_fetcher=_xref_fetcher({1494: [("backend", 700)]}),
        pr_state_fetcher=_pr_state_fetcher(
            {("workspace", 1497): "MERGED", ("backend", 700): "OPEN"}
        ),
    )
    assert actions == []
    assert managed == set()


def test_merged_pr_does_not_block_reset():
    """A MERGED/CLOSED PR means work landed or was abandoned — re-dispatch safe."""
    prev = [_detail(1471, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1471: [_url("backend", 50)]}),
        pr_state_fetcher=_pr_state_fetcher({("backend", 50): "MERGED"}),
    )
    assert len(actions) == 1
    assert actions[0].dropped_pr_refs == ("backend#50",)
    assert 1471 in managed


def test_one_open_among_merged_blocks_reset():
    """If ANY referenced PR is OPEN, the whole issue is blocked."""
    prev = [_detail(1471, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher(
            {1471: [_url("backend", 50), _url("frontend", 9)]}
        ),
        pr_state_fetcher=_pr_state_fetcher(
            {("backend", 50): "MERGED", ("frontend", 9): "OPEN"}
        ),
    )
    assert actions == []
    assert managed == set()


# ---------------------------------------------------------------------------
# Fail-safe — unknown PR state → do not reset
# ---------------------------------------------------------------------------


def test_unknown_pr_state_failsafe_no_action():
    """pr_state_fetcher returns None (gh outage) → treat as blocked."""
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1471: [_url("backend", 50)]}),
        pr_state_fetcher=_pr_state_fetcher({}),  # missing key → None
    )
    assert actions == []
    assert managed == set()
    assert detail[0]["issue_num"] == 1471  # clock kept; next tick retries


def test_pr_fetcher_raises_failsafe_no_action():
    def raising(full_repo, pr_num):
        raise RuntimeError("gh down")

    prev = [_detail(1471, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=_body_fetcher({1471: [_url("backend", 50)]}),
        pr_state_fetcher=raising,
    )
    assert actions == []
    assert managed == set()


def test_body_fetcher_raises_failsafe_no_action():
    """If we can't even fetch the body to discover PRs, do not reset."""
    def raising(num):
        raise RuntimeError("gh down")

    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        issue_body_fetcher=raising,
    )
    assert actions == []
    assert managed == set()
    assert detail[0]["issue_num"] == 1471  # clock kept; next tick retries


# ---------------------------------------------------------------------------
# Guard 4 — concurrent close (exclude set)
# ---------------------------------------------------------------------------


def test_excluded_issue_skipped():
    """An issue close_on_dev_merge is closing this tick is skipped entirely."""
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471)],
        previously_detail=prev,
        exclude_issue_nums={1471},
    )
    assert actions == []
    assert detail == []  # dropped; not our concern
    assert managed == set()


# ---------------------------------------------------------------------------
# Guard 5 — claimed-by skip
# ---------------------------------------------------------------------------


def test_claimed_by_skipped():
    labels = [{"name": "otto:state:in-progress"},
              {"name": "otto:claimed-by:laptop"}]
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(1471, labels=labels)],
        previously_detail=prev,
    )
    assert actions == []
    assert detail == []
    assert managed == set()


# ---------------------------------------------------------------------------
# Guard 6 — multi-VM dispatch scope (only the owning VM recovers an issue)
# ---------------------------------------------------------------------------


def _assignee_issue(num, assignee, first_seen=None):
    labels = [{"name": "otto:state:in-progress"}]
    if assignee is not None:
        labels.append({"name": f"otto:assignee:{assignee}"})
    return _issue(num, labels=labels)


def test_out_of_scope_assignee_skipped():
    """A non-default VM (scope = {'alice'}) must NOT recover an `any` orphan —
    the default VM owns it. Prevents cross-VM double-dispatch."""
    prev = [_detail(1471, NOW - 700)]
    actions, detail, managed = _decide(
        in_progress_issues=[_assignee_issue(1471, "any")],
        previously_detail=prev,
        recoverable_assignees=frozenset({"alice"}),
    )
    assert actions == []
    assert detail == []  # not our concern → dropped
    assert managed == set()


def test_in_scope_assignee_recovers():
    """The default VM (scope includes 'any') recovers an `any` orphan."""
    prev = [_detail(1471, NOW - 700)]
    actions, _, managed = _decide(
        in_progress_issues=[_assignee_issue(1471, "any")],
        previously_detail=prev,
        recoverable_assignees=frozenset({"bob", "any"}),
    )
    assert [a.issue_num for a in actions] == [1471]
    assert managed == {1471}


def test_default_vm_recovers_unlabeled_as_any():
    """A no-assignee-label orphan resolves to 'any' (dispatch convention) →
    the default VM (scope includes 'any') recovers it."""
    prev = [_detail(20, NOW - 700)]
    actions, _, _ = _decide(
        in_progress_issues=[_assignee_issue(20, None)],  # no assignee label
        previously_detail=prev,
        recoverable_assignees=frozenset({"bob", "any"}),
    )
    assert [a.issue_num for a in actions] == [20]


def test_non_default_vm_recovers_only_own_engineer():
    """Non-default VM (scope = {'alice'}) recovers its own assignee, skips others."""
    prev = [_detail(10, NOW - 700), _detail(20, NOW - 700)]
    actions, _, _ = _decide(
        in_progress_issues=[
            _assignee_issue(10, "alice"),  # ours
            _assignee_issue(20, "bob"),   # the default VM's — skip
        ],
        previously_detail=prev,
        recoverable_assignees=frozenset({"alice"}),
        cap=2,
    )
    assert [a.issue_num for a in actions] == [10]


# ---------------------------------------------------------------------------
# Cap — at most N recoveries per tick
# ---------------------------------------------------------------------------


def test_cap_limits_recoveries_per_tick():
    """Two eligible orphans, cap=1 → one action; the other stays tracked +
    managed (no push) for next tick."""
    prev = [_detail(100, NOW - 700), _detail(200, NOW - 800)]
    actions, detail, managed = _decide(
        in_progress_issues=[_issue(100), _issue(200)],
        previously_detail=prev,
        cap=1,
    )
    assert len(actions) == 1
    # Longest-stale-first: #200 (stale 800s) recovers before #100 (700s).
    assert actions[0].issue_num == 200
    # The capped-but-eligible #100 stays tracked + managed (self-healing → no push).
    tracked = {d["issue_num"] for d in detail}
    assert 100 in tracked
    assert managed == {100, 200}


def test_cap_two_allows_both():
    prev = [_detail(100, NOW - 700), _detail(200, NOW - 800)]
    actions, _, _ = _decide(
        in_progress_issues=[_issue(100), _issue(200)],
        previously_detail=prev,
        cap=2,
    )
    assert {a.issue_num for a in actions} == {100, 200}


# ---------------------------------------------------------------------------
# Detail churn — issues leaving the stale set drop from the journal
# ---------------------------------------------------------------------------


def test_issue_no_longer_in_progress_drops_from_detail():
    """Tracked last tick, now absent from the in-progress list (label flipped)
    → drops from current_detail so the debounce re-arms."""
    prev = [_detail(1471, NOW - 300)]
    actions, detail, managed = _decide(
        in_progress_issues=[],  # gone
        previously_detail=prev,
    )
    assert actions == []
    assert detail == []
    assert managed == set()


def test_malformed_issue_number_skipped_safely():
    actions, detail, managed = _decide(
        in_progress_issues=[
            {"title": "no number"},
            {"number": "nope", "title": "bad"},
            _issue(500),
        ],
    )
    # 500 is a fresh sighting → tracked, no action yet.
    assert actions == []
    assert {d["issue_num"] for d in detail} == {500}
