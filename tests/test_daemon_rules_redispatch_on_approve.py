"""Tests for the redispatch_on_approve rule (workspace#1229)."""
from __future__ import annotations

from otto.daemon.actions import RedispatchOnApproveAction
from otto.daemon.rules import redispatch_on_approve


def _autonomy_label(level: str) -> dict:
    return {"name": f"otto:autonomy:{level}"}


def _awaiting_input_issue(
    num: int,
    *,
    autonomy: str = "pr-review-required",
    last_approve_seen: str = "",
    issue_comments: list[dict] | None = None,
    body_override: str | None = None,
    plan_approved_label: bool = False,
) -> dict:
    if body_override is not None:
        body = body_override
    else:
        marker_line = (
            f"last_approve_seen_comment: {last_approve_seen}\n"
            if last_approve_seen
            else ""
        )
        body = (
            "## Repos affected\n"
            "- [ ] backend — _PR will go here once opened_\n"
            "\n## Brief\n(b)\n"
            "\n<!-- wfm-tracking\n"
            + marker_line
            + "-->\n"
        )
    labels = [
        {"name": "otto:state:awaiting-input"},
        _autonomy_label(autonomy),
    ]
    if plan_approved_label:
        labels.append({"name": "otto:plan-approved"})
    return {
        "number": num,
        "body": body,
        "labels": labels,
        "comments": issue_comments or [],
    }


def _approve_comment(
    author: str, created_at: str, body: str = "/approve",
) -> dict:
    return {"author": {"login": author}, "createdAt": created_at, "body": body}


def _no_pr_comments_fetcher(_repo: str, _num: int) -> list[dict]:
    return []


def test_approve_on_issue_emits_action():
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[_approve_comment("alice", "2026-05-21T10:00:00Z")],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert actions == [
        RedispatchOnApproveAction(
            issue_num=1229,
            new_comment_marker="2026-05-21T10:00:00Z",
            source="issue",
            approver="alice",
        )
    ]


def test_approve_on_linked_pr_emits_action():
    body = (
        "## Repos affected\n"
        "- [x] backend — https://github.com/acme/backend/pull/1089\n"
        "\n## Brief\n(b)\n"
        "\n<!-- wfm-tracking\n-->\n"
    )
    issue = _awaiting_input_issue(1226, body_override=body)

    def fetcher(repo, num):
        assert (repo, num) == ("backend", 1089)
        return [_approve_comment("alice", "2026-05-21T11:30:00Z")]

    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=fetcher,
    )
    assert actions == [
        RedispatchOnApproveAction(
            issue_num=1226,
            new_comment_marker="2026-05-21T11:30:00Z",
            source="pr:backend#1089",
            approver="alice",
        )
    ]


def test_unauthorized_author_ignored():
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[_approve_comment("randomuser", "2026-05-21T10:00:00Z")],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_bot_authored_approve_ignored():
    # Workspace#1424 — the otto system must not self-approve its own review gate.
    # A `/approve` authored by `otto-bot[bot]` is ignored even if the bot
    # login were somehow in the allowlist (it is passed here to prove the
    # is_bot_author guard, not the allowlist membership, is what blocks it).
    issue = _awaiting_input_issue(
        1424,
        issue_comments=[_approve_comment("otto-bot[bot]", "2026-05-21T10:00:00Z")],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob", "otto-bot[bot]"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_already_seen_marker_dedupes():
    issue = _awaiting_input_issue(
        1229,
        last_approve_seen="2026-05-21T10:00:00Z",
        issue_comments=[_approve_comment("alice", "2026-05-21T10:00:00Z")],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_newer_approve_after_marker_emits_action():
    issue = _awaiting_input_issue(
        1229,
        last_approve_seen="2026-05-21T09:00:00Z",
        issue_comments=[
            _approve_comment("alice", "2026-05-21T08:00:00Z"),
            _approve_comment("alice", "2026-05-21T10:00:00Z"),
        ],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].new_comment_marker == "2026-05-21T10:00:00Z"


def test_autonomy_filter_skips_non_review_required():
    issue = _awaiting_input_issue(
        1229,
        autonomy="full",
        issue_comments=[_approve_comment("alice", "2026-05-21T10:00:00Z")],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_plan_review_required_handled():
    issue = _awaiting_input_issue(
        1229,
        autonomy="plan-review-required",
        issue_comments=[_approve_comment("bob", "2026-05-21T10:00:00Z")],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].approver == "bob"


def test_one_action_per_tick_cap():
    """Cap matches the existing re_triage discipline."""
    issues = [
        _awaiting_input_issue(
            n,
            issue_comments=[
                _approve_comment("alice", "2026-05-21T10:00:00Z"),
            ],
        )
        for n in (1229, 1230, 1231)
    ]
    actions = redispatch_on_approve.decide(
        awaiting_input=issues,
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].issue_num == 1229


def test_approve_token_case_insensitive_and_leading_whitespace():
    """Workspace#1278: /approve must lead the comment (optionally preceded
    by whitespace). Case-insensitive."""
    for body in (
        "/APPROVE",
        "  /approve  ",
        "/Approve\n\nlooks good",
        "\n\n/approve\n",
    ):
        issue = _awaiting_input_issue(
            1229,
            issue_comments=[
                _approve_comment("alice", "2026-05-21T10:00:00Z", body=body),
            ],
        )
        actions = redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        assert len(actions) == 1, f"expected match for body={body!r}"


def test_approve_substring_in_word_does_not_match():
    """``/approver`` and ``disapprove`` must NOT count."""
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T10:00:00Z",
                body="not /approver and not disapprove",
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_pr_fetcher_error_skips_pr_but_continues_issue_scan():
    """A gh failure on one PR must not crash the whole tick."""
    body = (
        "## Repos affected\n"
        "- [x] backend — https://github.com/acme/backend/pull/1089\n"
        "\n## Brief\n(b)\n"
        "\n<!-- wfm-tracking\n-->\n"
    )
    issue = _awaiting_input_issue(1229, body_override=body)
    issue["comments"] = [_approve_comment("alice", "2026-05-21T10:00:00Z")]

    def raising_fetcher(repo, num):
        raise RuntimeError("gh down")

    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=raising_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].source == "issue"


# ---------------------------------------------------------------------------
# Self-trigger regression — workspace#1251
#
# The auto-release comment posted by `alice` (in approve_authors) contains
# the literal token `/approve` wrapped in backticks. The rule must treat a
# backtick-quoted token as a *reference* to the command, not an *invocation*.
# Without this, the daemon redispatch_on_approve fires on its own auto-release
# comment, creating an infinite worker dispatch loop on every pr-review-required
# or plan-review-required issue.
# ---------------------------------------------------------------------------


# Verbatim from workspace#1249 (2026-05-21T07:27:52Z) — this exact body
# triggered redispatch_on_approve in the wild.
_WORKSPACE_1249_AUTO_RELEASE_BODY = (
    "Auto-released after 60min waiting on `/approve` (workspace#1120). "
    "Slot returned to pool.\n\n"
    "- **Backend fix PR (pending review):** "
    "https://github.com/acme/backend/pull/1106\n"
    "- **Plan doc PR (pending review):** "
    "https://github.com/acme/workspace/pull/1250\n\n"
    "Comment `/approve` on this issue (or on either PR) to re-dispatch a "
    "fresh worker that resumes from step 4 (CI check, merge to `dev`, dev "
    "verification, `otto complete`)."
)


def test_self_trigger_workspace_1249_auto_release_body_ignored():
    """Regression for workspace#1251: the verbatim 07:27Z auto-release
    comment from workspace#1249 must NOT trigger redispatch.
    """
    issue = _awaiting_input_issue(
        1249,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T07:27:52Z",
                body=_WORKSPACE_1249_AUTO_RELEASE_BODY,
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_approve_in_inline_code_span_does_not_match():
    """Single-backtick code span — markdown convention for a literal token."""
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T10:00:00Z",
                body="To approve, comment `/approve` on this issue.",
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_approve_in_fenced_code_block_does_not_match():
    """Triple-backtick fenced block — also a quoted reference."""
    body = (
        "Here is how the approve flow works:\n\n"
        "```\n"
        "User types /approve in a comment.\n"
        "Daemon picks it up.\n"
        "```\n"
        "\nThat's the convention."
    )
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment("alice", "2026-05-21T10:00:00Z", body=body),
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_approve_in_html_comment_does_not_match():
    """HTML comments are invisible in rendered markdown — treat as code."""
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T10:00:00Z",
                body="hello\n<!-- TODO: handle /approve here -->\nworld",
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_leading_approve_still_matches_after_stripping():
    """The positive case must keep working: when /approve leads the
    comment (post workspace#1278), it's a real invocation, even when
    backticked references appear later in the body."""
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T10:00:00Z",
                body=(
                    "/approve\n\n"
                    "Note: the daemon will treat `/approve` in backticks as "
                    "a reference, but my leading /approve above is the real one."
                ),
            )
        ],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].approver == "alice"


def test_approve_only_in_code_span_does_not_match_even_if_other_text_present():
    """Defensive: /approve embedded ONLY inside backticks must not fire,
    no matter how much surrounding chatter there is."""
    issue = _awaiting_input_issue(
        1229,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-21T10:00:00Z",
                body=(
                    "Reminder for future-me: when reviewing one of these "
                    "pr-review-required worker pauses, the command is "
                    "`/approve` (case-insensitive). Hope this helps."
                ),
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


# ---------------------------------------------------------------------------
# Prose-mention regression — workspace#1278
#
# Workspace#1265 hit an N-worker dispatch loop because worker report comments
# used /approve as plain English ("Worker re-dispatched after /approve",
# "blocked after /approve was given"). The workspace#1253 strip pass handles
# markdown-quoted references (backticks, fences, HTML comments) but not
# unbacked prose. The fix tightens the regex to require /approve at the start
# of the comment (Option B from #1278).
# ---------------------------------------------------------------------------


# Verbatim from workspace#1265 (2026-05-22T09:18:22Z) — Worker 1's report
# heading triggered the second worker dispatch loop iteration in the wild.
_WORKSPACE_1265_PROSE_MENTION_BODY = (
    "## Worker re-dispatched after /approve — blocked by auto-mode classifier on the actual write\n\n"
    "Picked up your `/approve` on PR #1266 (thank you). Followed the plan to write a transactional "
    "Firestore mutation (matching `feature_flag_admin.py`'s `_commit` shape exactly: write "
    "`feature_flags/provider:gemini` doc + `feature_flag_audit` entry + bump "
    "`feature_flags_meta/version` — same end state as the admin API). The auto-mode classifier "
    "blocked the Write tool call.\n\n"
    "**Options** (whichever you prefer):\n\n"
    "1. **Reply `/approve` on this issue** — re-dispatches a fresh worker with cleaner classifier state, or\n"
    "2. **Run the script yourself**\n"
)


def test_workspace_1265_worker_report_prose_heading_ignored():
    """Regression for workspace#1278: the verbatim 09:18Z report heading
    from workspace#1265 must NOT trigger redispatch. The /approve in the
    heading is plain prose, not an invocation.
    """
    issue = _awaiting_input_issue(
        1265,
        issue_comments=[
            _approve_comment(
                "alice",
                "2026-05-22T09:18:22Z",
                body=_WORKSPACE_1265_PROSE_MENTION_BODY,
            )
        ],
    )
    assert (
        redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        == []
    )


def test_prose_mention_anywhere_in_body_ignored():
    """Generic prose mention of /approve in the middle of a comment must
    NOT trigger redispatch. Worker report comments routinely use phrases
    like "blocked after /approve" — these are semantic references, not
    invocations.
    """
    for body in (
        "Worker hit a wall — blocked after /approve was given. Reporting back.",
        "would need a fresh /approve to retry",
        "your /approve on PR #1266 kicked this off",
        "## Section heading mentioning /approve\n\nBody text.",
        "Some prefix /approve and then more text",
    ):
        issue = _awaiting_input_issue(
            1278,
            issue_comments=[
                _approve_comment("alice", "2026-05-22T10:00:00Z", body=body),
            ],
        )
        assert (
            redispatch_on_approve.decide(
                awaiting_input=[issue],
                approve_authors=("alice", "bob"),
                pr_comments_fetcher=_no_pr_comments_fetcher,
            )
            == []
        ), f"expected NO match for prose body={body!r}"


def test_leading_approve_with_body_after_matches():
    """The positive case: Alice's actual /approve comments always lead
    with the command, optionally followed by body text."""
    for body in (
        "/approve",
        "/approve\n\nPR is well-scoped, ship it.",
        "/approve — looks good!",
        "/Approve\nthanks for the quick turnaround",
    ):
        issue = _awaiting_input_issue(
            1278,
            issue_comments=[
                _approve_comment("alice", "2026-05-22T10:00:00Z", body=body),
            ],
        )
        actions = redispatch_on_approve.decide(
            awaiting_input=[issue],
            approve_authors=("alice", "bob"),
            pr_comments_fetcher=_no_pr_comments_fetcher,
        )
        assert len(actions) == 1, f"expected match for leading body={body!r}"


# ---------------------------------------------------------------------------
# otto:plan-approved label as an approval surface (workspace#1500). The kickoff
# template (`otto.autonomy._PLAN_REVIEW_BLOCK`) documents three approval
# surfaces — /approve on the PR, /approve on the issue, and the
# `otto:plan-approved` label — and promises the daemon routes the awaiting-input
# issue back to backlog when any fires. The label surface was never wired in.
# ---------------------------------------------------------------------------


def test_label_only_approval_emits_label_sourced_action():
    """An awaiting-input plan-review-required issue carrying only the
    otto:plan-approved label (no /approve comment) redispatches via the label.

    The label has no createdAt, so the action's marker is empty and
    idempotency is delegated to the apply layer consuming the label."""
    issue = _awaiting_input_issue(
        1500,
        autonomy="plan-review-required",
        plan_approved_label=True,
        issue_comments=[],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice", "bob"),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].source == "label"
    assert actions[0].new_comment_marker == ""
    assert actions[0].issue_num == 1500


def test_label_on_pr_review_required_also_honored():
    """The rule's outer gate admits both review-required levels; a
    plan-approved label on a pr-review-required issue is still an explicit
    human approval and redispatches."""
    issue = _awaiting_input_issue(
        1500,
        autonomy="pr-review-required",
        plan_approved_label=True,
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice",),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].source == "label"


def test_label_on_non_review_autonomy_ignored():
    """The label only counts on review-required issues — the same outer
    autonomy gate that the /approve path uses."""
    issue = _awaiting_input_issue(
        1500,
        autonomy="full",
        plan_approved_label=True,
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice",),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert actions == []


def test_comment_and_label_both_present_uses_comment_source():
    """When a fresh /approve comment AND the label are both present, the
    comment wins as the action source (it carries a real timestamp marker).
    The label is consumed by the apply layer regardless, so no loop."""
    issue = _awaiting_input_issue(
        1500,
        autonomy="plan-review-required",
        plan_approved_label=True,
        issue_comments=[_approve_comment("alice", "2026-06-14T10:00:00Z")],
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice",),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert len(actions) == 1
    assert actions[0].source == "issue"
    assert actions[0].new_comment_marker == "2026-06-14T10:00:00Z"


def test_no_label_and_no_comment_emits_nothing():
    """Sanity: an awaiting-input review-required issue with neither signal
    produces no action (the label being absent is just 'no approval')."""
    issue = _awaiting_input_issue(
        1500,
        autonomy="plan-review-required",
        plan_approved_label=False,
    )
    actions = redispatch_on_approve.decide(
        awaiting_input=[issue],
        approve_authors=("alice",),
        pr_comments_fetcher=_no_pr_comments_fetcher,
    )
    assert actions == []
