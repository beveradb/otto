"""Tests for the pr_review_auto_release daemon rule (workspace#1381).

Pure-function rule: reproduces the worker's workspace#1120 engagement-based
auto-release timer daemon-side so a wedged/exited review-required worker no
longer holds its slot past the 1h mark.
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

import pytest

from otto.daemon.rules import pr_review_auto_release as rule
from otto.daemon.actions import PrReviewAutoReleaseAction

NOW = 1_900_000_000.0
APPROVE_AUTHORS = ("alice", "bob")
CLAUDE_DIR = Path("/tmp/wfm-test-claude")
MAX_WAIT = 4 * 3600
# The (full_repo, pr_num) a polling worker's transcript yields.
PR_REF = ("acme/workspace", 55)


def _iso(epoch: float) -> str:
    return (
        datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _state(slot="A", issue_num=1381, manual=False, uuid="uA", paused_epoch=None):
    worker = {
        "issue_num": issue_num, "issue_title": "t",
        "started_at": _iso(NOW - 99999), "claude_session_uuid": uuid,
    }
    if manual:
        worker["manual"] = True
    if paused_epoch is not None:
        # workspace#1417 — authoritative review-pause stamp written by
        # `otto pause-mark` at the worker's pause block.
        worker["review_paused_at"] = _iso(paused_epoch)
    return {"active_workers": {slot: worker, "B": None, "C": None}}


def _labels(state="in-progress", autonomy="pr-review-required"):
    out = [{"name": f"otto:state:{state}"}]
    if autonomy:
        out.append({"name": f"otto:autonomy:{autonomy}"})
    return out


def _issue(
    *, state="in-progress", autonomy="pr-review-required",
    body="## Repos affected\n- [ ] workspace — _PR will go here once opened_\n",
    comments=None, gh_state="OPEN",
):
    # NOTE: the body deliberately carries the PR PLACEHOLDER — discovery is via
    # the transcript (pr_refs_extractor), not the issue body, since a paused
    # worker hasn't run `otto complete` to stamp the real PR URL.
    return {
        "state": gh_state,
        "labels": _labels(state, autonomy),
        "body": body,
        "comments": comments or [],
    }


def _pr_info(*, created_epoch, comments=None):
    return {
        "createdAt": _iso(created_epoch),
        "state": "OPEN",
        "comments": comments or [],
    }


def _decide(*, issue, pr_info, pr_refs=(PR_REF,), timeout=3600, max_wait=MAX_WAIT, now=NOW, state=None):
    return rule.decide(
        state=state or _state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: issue,
        pr_info_fetcher=lambda repo, num: pr_info,
        pr_refs_extractor=lambda jsonl_path: list(pr_refs),
        timeout_seconds=timeout,
        max_wait_seconds=max_wait,
        now=now,
    )


def test_fires_when_paused_past_timeout():
    # PR opened 2h ago, no human engagement → past the 1h timeout.
    actions = _decide(
        issue=_issue(),
        pr_info=_pr_info(created_epoch=NOW - 7200),
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, PrReviewAutoReleaseAction)
    assert a.slot == "A"
    assert a.issue_num == 1381
    assert a.autonomy == "pr-review-required"
    assert a.pr_ref == "acme/workspace#55"
    assert a.timeout_seconds == 3600
    assert a.elapsed_seconds >= 7200


def test_does_not_fire_under_timeout():
    actions = _decide(
        issue=_issue(),
        pr_info=_pr_info(created_epoch=NOW - 600),  # paused only 10min
    )
    assert actions == []


def test_skips_when_no_pr_in_transcript_yet():
    # Worker still building — transcript shows no PR URL yet (extractor → []).
    actions = _decide(
        issue=_issue(),
        pr_info=_pr_info(created_epoch=NOW - 7200),
        pr_refs=(),
    )
    assert actions == []


def test_human_engagement_resets_clock():
    # PR opened 2h ago BUT Alice commented 10min ago → clock reset, no fire.
    issue = _issue(comments=[
        {"author": {"login": "alice"}, "createdAt": _iso(NOW - 600), "body": "looking"},
    ])
    actions = _decide(issue=issue, pr_info=_pr_info(created_epoch=NOW - 7200))
    assert actions == []


def test_bot_comment_does_not_reset_clock():
    # A bot comment 10min ago must NOT reset the clock — only humans count.
    issue = _issue(comments=[
        {"author": {"login": "github-actions"}, "createdAt": _iso(NOW - 600), "body": "ci"},
    ])
    actions = _decide(issue=issue, pr_info=_pr_info(created_epoch=NOW - 7200))
    assert len(actions) == 1


def test_wfm_bot_comment_does_not_reset_clock():
    # Workspace#1424 — a WFM-toolchain comment (now authored by the bot) must
    # NOT reset the engagement clock. This is the self-comment masquerade
    # (workspace#1351) closed at the source: even within the hard cap the
    # bot's own post can't keep the slot held.
    issue = _issue(comments=[
        {"author": {"login": "otto-bot[bot]"}, "createdAt": _iso(NOW - 300),
         "body": "auto-release pending"},
    ])
    actions = _decide(issue=issue, pr_info=_pr_info(created_epoch=NOW - 7200))
    assert len(actions) == 1


def test_hard_cap_fires_despite_recent_engagement():
    """Workspace#1351 footgun: a paused worker's own comment is authored under
    the same alice PAT as Alice, so it 'resets' the engagement clock. The
    hard cap fires once now - pause_started_at >= max_wait regardless."""
    # PR opened 5h ago; a 'alice' comment 5min ago keeps resetting the 1h
    # timer — but 5h > 4h max_wait, so it fires anyway.
    issue = _issue(comments=[
        {"author": {"login": "alice"}, "createdAt": _iso(NOW - 300), "body": "still polling"},
    ])
    actions = _decide(
        issue=issue,
        pr_info=_pr_info(created_epoch=NOW - 5 * 3600),
        max_wait=4 * 3600,
    )
    assert len(actions) == 1
    assert actions[0].elapsed_seconds >= 5 * 3600


def test_recent_engagement_within_cap_does_not_fire():
    """Engagement still suppresses release while under BOTH the 1h timer and
    the hard cap (PR opened 2h ago, under the 4h cap)."""
    issue = _issue(comments=[
        {"author": {"login": "alice"}, "createdAt": _iso(NOW - 300), "body": "looking"},
    ])
    actions = _decide(
        issue=issue,
        pr_info=_pr_info(created_epoch=NOW - 7200),
        max_wait=4 * 3600,
    )
    assert actions == []


def test_engagement_on_pr_resets_clock():
    pr = _pr_info(
        created_epoch=NOW - 7200,
        comments=[{"author": {"login": "bob"}, "createdAt": _iso(NOW - 300), "body": "wait"}],
    )
    actions = _decide(issue=_issue(), pr_info=pr)
    assert actions == []


def test_non_review_autonomy_ignored():
    actions = _decide(
        issue=_issue(autonomy="full"),
        pr_info=_pr_info(created_epoch=NOW - 7200),
    )
    assert actions == []


def test_plan_review_autonomy_fires():
    actions = _decide(
        issue=_issue(autonomy="plan-review-required"),
        pr_info=_pr_info(created_epoch=NOW - 7200),
    )
    assert len(actions) == 1
    assert actions[0].autonomy == "plan-review-required"


def test_awaiting_input_state_ignored():
    # Worker already self-transitioned (or release_idle handles it) — skip.
    actions = _decide(
        issue=_issue(state="awaiting-input"),
        pr_info=_pr_info(created_epoch=NOW - 7200),
    )
    assert actions == []


def test_closed_issue_ignored():
    actions = _decide(
        issue=_issue(gh_state="CLOSED"),
        pr_info=_pr_info(created_epoch=NOW - 7200),
    )
    assert actions == []


def test_manual_slot_ignored():
    actions = rule.decide(
        state=_state(manual=True),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda r, n: _pr_info(created_epoch=NOW - 7200),
        pr_refs_extractor=lambda p: [PR_REF],
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []


def test_issue_fetcher_exception_fail_safe():
    def _boom(n):
        raise RuntimeError("gh down")

    actions = rule.decide(
        state=_state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=_boom,
        pr_info_fetcher=lambda r, n: _pr_info(created_epoch=NOW - 7200),
        pr_refs_extractor=lambda p: [PR_REF],
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []


def test_pr_refs_extractor_exception_fail_safe():
    def _boom(p):
        raise RuntimeError("jsonl read error")

    actions = rule.decide(
        state=_state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda r, n: _pr_info(created_epoch=NOW - 7200),
        pr_refs_extractor=_boom,
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []


def test_no_session_uuid_skips():
    # A worker entry without a claude_session_uuid can't be located on disk.
    actions = rule.decide(
        state=_state(uuid=None),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda r, n: _pr_info(created_epoch=NOW - 7200),
        pr_refs_extractor=lambda p: [PR_REF],
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []


def test_pr_info_unavailable_skips():
    # PR discovered in transcript but pr_info_fetcher returns None (can't
    # establish pause time) → skip rather than release blindly.
    actions = _decide(issue=_issue(), pr_info=None)
    assert actions == []


def test_idle_slot_ignored():
    state = {"active_workers": {"A": None, "B": None, "C": None}}
    actions = rule.decide(
        state=state,
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda r, n: _pr_info(created_epoch=NOW - 7200),
        pr_refs_extractor=lambda p: [PR_REF],
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []


# --- workspace#1417: the authoritative `review_paused_at` stamp makes the hard
# cap fire INDEPENDENTLY of transcript PR-discovery. The 22h-wedge root cause
# was that pause_started_at could ONLY be established from a transcript-discovered
# PR; when that discovery failed, the rule skipped the slot forever and the cap
# never ran. A stamp written by `otto pause-mark` at the worker's pause block is
# proof the worker reached the pause AND an authoritative pause-start. ---

def test_stamp_hard_cap_fires_despite_self_comments_and_no_pr():
    """THE #1417 regression. The worker's own alice-PAT poll comments keep
    resetting the 1h engagement timer, AND transcript PR-discovery fails
    (pr_refs empty). With a 5h-old stamp the hard cap fires regardless —
    exactly the case that previously wedged for 22h."""
    issue = _issue(comments=[
        {"author": {"login": "alice"}, "createdAt": _iso(NOW - 300),
         "body": "still polling for /approve"},
    ])
    actions = _decide(
        issue=issue,
        pr_info=None,
        pr_refs=(),  # discovery FAILED — the bug condition
        state=_state(paused_epoch=NOW - 5 * 3600),  # stamped 5h ago > 4h cap
    )
    assert len(actions) == 1
    assert actions[0].slot == "A"
    assert actions[0].autonomy == "pr-review-required"


def test_stamp_fires_at_timeout_without_engagement_and_no_pr():
    """With a stamp and genuinely no engagement, the 1h silence timeout fires
    even with no discoverable PR — a quiet wedge need not wait the full cap."""
    actions = _decide(
        issue=_issue(),
        pr_info=None,
        pr_refs=(),
        state=_state(paused_epoch=NOW - 5400),  # 90min > 1h timeout, < 4h cap
    )
    assert len(actions) == 1


def test_stamp_under_timeout_and_no_pr_does_not_fire():
    """A fresh stamp (10min) with no PR and no engagement stays under both the
    1h timeout and the 4h cap → no fire."""
    actions = _decide(
        issue=_issue(),
        pr_info=None,
        pr_refs=(),
        state=_state(paused_epoch=NOW - 600),
    )
    assert actions == []


def test_stamp_is_authoritative_pause_start_over_pr_createdat():
    """When stamped, pause_started_at is the STAMP, not the (possibly much
    later) discovered-PR createdAt. A 5h-old stamp fires the cap even though
    the discovered PR was opened only 1h ago."""
    actions = _decide(
        issue=_issue(),
        pr_info=_pr_info(created_epoch=NOW - 1800),  # PR only 30min old (under 1h)
        pr_refs=(PR_REF,),
        state=_state(paused_epoch=NOW - 5 * 3600),
    )
    assert len(actions) == 1


def test_no_stamp_no_pr_still_skips():
    """Belt: without a stamp AND without a discoverable PR, still skip — an
    actively-building worker that hasn't reached its pause must never be
    released. Preserves the pre-#1417 guarantee."""
    actions = _decide(
        issue=_issue(),
        pr_info=None,
        pr_refs=(),
        state=_state(),  # no paused_epoch, no PR
    )
    assert actions == []


# --- Integration: the REAL transcript-based PR discovery (the workspace#1381
# bug was here — the body has no PR URL at pause time, so discovery must come
# from the worker's JSONL transcript). No pr_refs_extractor override. ---

def _polling_jsonl(path: Path, repo: str, pr_num: int):
    """A realistic paused-pr-review transcript: the worker opened a PR then
    polls `gh pr view <url>` — exactly what `_extract_pr_refs` keys on."""
    pr_url = f"https://github.com/{repo}/pull/{pr_num}"
    path.parent.mkdir(parents=True, exist_ok=True)
    entries = [
        {
            "type": "assistant",
            "message": {"content": [
                {"type": "text", "text": f"Opened PR {pr_url}; polling for /approve."},
                {"type": "tool_use", "name": "Bash",
                 "input": {"command": f"gh pr view {pr_url} --json comments"}},
            ], "stop_reason": "tool_use"},
            "timestamp": "2026-05-27T12:00:00.000Z",
        },
    ]
    with open(path, "w") as fh:
        for e in entries:
            fh.write(json.dumps(e) + "\n")


def test_real_transcript_discovery_fires(tmp_path):
    uuid = "real-uuid"
    _polling_jsonl(tmp_path / f"{uuid}.jsonl", "acme/workspace", 77)
    actions = rule.decide(
        state=_state(uuid=uuid),
        claude_dir=tmp_path,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda repo, num: _pr_info(created_epoch=NOW - 7200),
        timeout_seconds=3600, max_wait_seconds=MAX_WAIT,  # default real extractor
        now=NOW,
    )
    assert len(actions) == 1
    assert actions[0].pr_ref == "acme/workspace#77"


def test_real_transcript_no_pr_skips(tmp_path):
    # Transcript with no PR URL / no `gh pr` command → extractor returns [].
    uuid = "building-uuid"
    p = tmp_path / f"{uuid}.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "type": "assistant",
        "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "make test"}},
        ], "stop_reason": "tool_use"},
        "timestamp": "2026-05-27T12:00:00.000Z",
    }) + "\n")
    actions = rule.decide(
        state=_state(uuid=uuid),
        claude_dir=tmp_path,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda repo, num: _pr_info(created_epoch=NOW - 7200),
        timeout_seconds=3600,
        max_wait_seconds=MAX_WAIT,
        now=NOW,
    )
    assert actions == []
