"""Regression guards for ``wfm/autonomy.py`` kickoff-block content.

Workspace#1120 introduced a worker-self-release 1h auto-release recipe inside
these blocks. Workspace#1381 MOVED that enforcement into the always-on daemon
(``daemon/rules/pr_review_auto_release.py``) so a wedged/exited worker no
longer holds its slot. The kickoff blocks therefore no longer carry the
self-release bash recipe — they now tell the worker the daemon enforces the
timeout for it.

These tests are the trip-wire against a regression in either direction:
the blocks must NOT reintroduce a worker self-release recipe (single enforcer,
no double-comment race), and must keep telling the worker the daemon owns the
release + referencing the shared timeout env var.
"""
from __future__ import annotations

from otto.autonomy import (
    _DEFAULT_PLAN_PR_MERGE,
    _PLAN_REVIEW_BLOCK,
    _PLAN_REVIEW_PLAN_PR_MERGE,
    _PR_REVIEW_BLOCK,
    blocks_for,
)


# Sentinels present in BOTH review blocks (workspace#1381 daemon-enforced text).
DAEMON_ENFORCE_SENTINEL = "You do NOT self-release (workspace#1381)"
TIMEOUT_ENV_VAR_SENTINEL = "${OTTO_REVIEW_REQUIRED_TIMEOUT_S:-3600}"

# Substrings from the REMOVED worker self-release recipe. Their absence is the
# guard against re-introducing the brittle worker-process enforcement.
REMOVED_RELEASE_SENTINEL = "otto release {{slot}} --force"
REMOVED_LABEL_FLIP_SENTINEL = (
    "--remove-label otto:state:in-progress --add-label otto:state:awaiting-input"
)


def test_pr_review_block_is_daemon_enforced():
    assert DAEMON_ENFORCE_SENTINEL in _PR_REVIEW_BLOCK
    assert TIMEOUT_ENV_VAR_SENTINEL in _PR_REVIEW_BLOCK


def test_plan_review_block_is_daemon_enforced():
    assert DAEMON_ENFORCE_SENTINEL in _PLAN_REVIEW_BLOCK
    assert TIMEOUT_ENV_VAR_SENTINEL in _PLAN_REVIEW_BLOCK


def test_pr_review_block_has_no_worker_self_release_recipe():
    """workspace#1381 — the daemon is the sole enforcer; the worker must NOT
    carry a self-release recipe (avoids the double-comment race)."""
    assert REMOVED_RELEASE_SENTINEL not in _PR_REVIEW_BLOCK
    assert REMOVED_LABEL_FLIP_SENTINEL not in _PR_REVIEW_BLOCK


def test_plan_review_block_has_no_worker_self_release_recipe():
    assert REMOVED_RELEASE_SENTINEL not in _PLAN_REVIEW_BLOCK
    assert REMOVED_LABEL_FLIP_SENTINEL not in _PLAN_REVIEW_BLOCK


def test_blocks_for_pr_review_propagates_daemon_clause():
    blocks = blocks_for("pr-review-required")
    assert DAEMON_ENFORCE_SENTINEL in blocks["pr_review_block"]
    assert blocks["plan_review_block"] == ""


def test_blocks_for_plan_review_propagates_daemon_clause():
    blocks = blocks_for("plan-review-required")
    assert DAEMON_ENFORCE_SENTINEL in blocks["plan_review_block"]
    assert blocks["pr_review_block"] == ""


def test_blocks_for_full_has_no_review_clause():
    """Back-compat guard: ``full`` autonomy must not leak the review text."""
    blocks = blocks_for("full")
    assert blocks["pr_review_block"] == ""
    assert blocks["plan_review_block"] == ""
    assert DAEMON_ENFORCE_SENTINEL not in blocks["pr_review_block"]
    assert DAEMON_ENFORCE_SENTINEL not in blocks["plan_review_block"]


def test_blocks_for_none_and_unknown_fall_back_to_default():
    none_blocks = blocks_for(None)
    unknown_blocks = blocks_for("not-a-real-level")
    full_blocks = blocks_for("full")
    assert none_blocks == full_blocks
    assert unknown_blocks == full_blocks


# workspace#1417 — the worker stamps the authoritative pause-start via
# `otto pause-mark` so the daemon's hard cap fires independent of the fragile
# transcript PR-discovery that previously gated it (the 22h-wedge fix).
PAUSE_MARK_SENTINEL = "otto pause-mark {{issue_num}} --slot {{slot}}"


def test_pr_review_block_stamps_pause_start():
    assert PAUSE_MARK_SENTINEL in _PR_REVIEW_BLOCK


def test_plan_review_block_stamps_pause_start():
    assert PAUSE_MARK_SENTINEL in _PLAN_REVIEW_BLOCK


# ---------------------------------------------------------------------------
# workspace#1494 — autonomy-aware plan-PR merge instruction. The plan-review
# gate's dispatch-time half: plan-review-required workers must NOT merge their
# plan PR (the open PR is the pause artifact); other levels keep the default
# "set auto-merge" instruction.
# ---------------------------------------------------------------------------

# Substrings that prove each instruction's intent.
AUTOMERGE_SENTINEL = "set auto-merge"
NO_MERGE_SENTINEL = "do NOT merge this plan PR"


def test_default_plan_pr_merge_keeps_automerge_text():
    assert AUTOMERGE_SENTINEL in _DEFAULT_PLAN_PR_MERGE
    # The default must NOT carry the plan-review "do not merge" override.
    assert NO_MERGE_SENTINEL not in _DEFAULT_PLAN_PR_MERGE


def test_plan_review_plan_pr_merge_forbids_merge():
    """plan-review-required: forbids BOTH self-merge vectors (auto + direct)."""
    assert NO_MERGE_SENTINEL in _PLAN_REVIEW_PLAN_PR_MERGE
    assert "--auto" in _PLAN_REVIEW_PLAN_PR_MERGE
    assert "gh pr" in _PLAN_REVIEW_PLAN_PR_MERGE  # direct `gh pr merge`
    # It must NOT tell the worker to enable auto-merge.
    assert AUTOMERGE_SENTINEL not in _PLAN_REVIEW_PLAN_PR_MERGE


def test_blocks_for_full_uses_default_plan_pr_merge():
    """Back-compat: full autonomy keeps the auto-merge instruction."""
    blocks = blocks_for("full")
    assert blocks["plan_pr_merge_instruction"] == _DEFAULT_PLAN_PR_MERGE


def test_blocks_for_pr_review_uses_default_plan_pr_merge():
    """A pr-review worker's PLAN doc is not gated (only its final PR is), so it
    keeps the default auto-merge instruction."""
    blocks = blocks_for("pr-review-required")
    assert blocks["plan_pr_merge_instruction"] == _DEFAULT_PLAN_PR_MERGE


def test_blocks_for_plan_review_uses_no_merge_instruction():
    blocks = blocks_for("plan-review-required")
    assert blocks["plan_pr_merge_instruction"] == _PLAN_REVIEW_PLAN_PR_MERGE
    assert NO_MERGE_SENTINEL in blocks["plan_pr_merge_instruction"]


def test_blocks_for_none_and_unknown_get_default_plan_pr_merge():
    """None / unknown levels fall back to the full (default) instruction."""
    assert blocks_for(None)["plan_pr_merge_instruction"] == _DEFAULT_PLAN_PR_MERGE
    assert (
        blocks_for("not-a-real-level")["plan_pr_merge_instruction"]
        == _DEFAULT_PLAN_PR_MERGE
    )


def test_plan_review_block_forbids_premature_plan_pr_merge():
    """The STOP block itself reinforces 'do not merge the plan PR'
    (defense-in-depth alongside the step-1 instruction)."""
    assert "Do NOT merge the plan PR" in _PLAN_REVIEW_BLOCK
