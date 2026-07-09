"""Unit tests for ``dispatch._render_kickoff`` (workspace#1417).

The autonomy review blocks (``{{pr_review_block}}`` / ``{{plan_review_block}}``)
contain their own ``{{issue_num}}`` / ``{{slot}}`` placeholders. They MUST be
injected before the scalar substitutions run, otherwise those inner
placeholders survive literally into the dispatched kickoff — a latent bug that
left pr-review workers with un-substituted ``otto pause-mark {{issue_num}}
--slot {{slot}}`` / ``gh issue view {{issue_num}}`` instructions.
"""
from __future__ import annotations

import pytest

from otto.autonomy import blocks_for
from otto.commands.dispatch import _render_kickoff
from otto.render import UnresolvedTokenError


def test_autonomy_block_inner_placeholders_resolve():
    template = "Issue {{issue_num}} slot {{slot}}.{{pr_review_block}}{{plan_review_block}}"
    block = (
        "\n> run `otto pause-mark {{issue_num}} --slot {{slot}}` then poll "
        "#{{issue_num}}."
    )
    out = _render_kickoff(
        template,
        substitutions={"{{slot}}": "A", "{{issue_num}}": "1417", "{{title}}": "t"},
        autonomy_blocks={
            "pr_review_block": block,
            "plan_review_block": "",
            "plan_pr_merge_instruction": "",
        },
    )
    assert "{{issue_num}}" not in out
    assert "{{slot}}" not in out
    assert "otto pause-mark 1417 --slot A" in out
    assert "poll #1417" in out


def test_full_autonomy_is_byte_identical_to_plain_fill():
    """Back-compat: empty blocks (``full`` autonomy) leave the kickoff text
    identical to a plain scalar fill."""
    template = "Issue {{issue_num}} ({{title}}).{{pr_review_block}}{{plan_review_block}}"
    out = _render_kickoff(
        template,
        substitutions={"{{issue_num}}": "5", "{{title}}": "hi"},
        autonomy_blocks={
            "pr_review_block": "",
            "plan_review_block": "",
            "plan_pr_merge_instruction": "",
        },
    )
    assert out == "Issue 5 (hi)."


# ---------------------------------------------------------------------------
# workspace#1494 — {{plan_pr_merge_instruction}} is autonomy-aware.
# ---------------------------------------------------------------------------

def test_plan_pr_merge_instruction_substituted():
    template = "Open the plan PR{{plan_pr_merge_instruction}}. Then go."
    out = _render_kickoff(
        template,
        substitutions={},
        autonomy_blocks={
            "pr_review_block": "",
            "plan_review_block": "",
            "plan_pr_merge_instruction": " (set auto-merge)",
        },
    )
    assert out == "Open the plan PR (set auto-merge). Then go."
    assert "{{plan_pr_merge_instruction}}" not in out


def test_full_kickoff_plan_clause_unchanged_vs_legacy_hardcoded():
    """Regression guard: rendering the REAL step-1 line for ``full`` autonomy
    reproduces the exact legacy hard-coded clause (the pre-#1494 text), so the
    autonomy-aware refactor is a no-op for full / pr-review workers."""
    # The literal pre-#1494 step-1 sentence (hard-coded auto-merge clause).
    legacy = (
        "**Open a PR with a thorough plan doc as your first artifact** "
        "(set auto-merge so the plan doc lands on `main` as soon as CI passes "
        "— this gives the workflow manager visibility into your direction). "
        "Plan files go in `docs/archive/` per workspace convention."
    )
    # The new templated form + the full-autonomy substitution.
    templated = (
        "**Open a PR with a thorough plan doc as your first artifact**"
        "{{plan_pr_merge_instruction}}. "
        "Plan files go in `docs/archive/` per workspace convention."
    )
    out = _render_kickoff(
        templated, substitutions={}, autonomy_blocks=blocks_for("full")
    )
    assert out == legacy


def test_plan_review_kickoff_forbids_merge():
    templated = (
        "**Open a PR with a thorough plan doc as your first artifact**"
        "{{plan_pr_merge_instruction}}. Plan files go in `docs/archive/`."
    )
    out = _render_kickoff(
        templated,
        substitutions={},
        autonomy_blocks=blocks_for("plan-review-required"),
    )
    assert "do NOT merge this plan PR" in out
    assert "set auto-merge" not in out


# ---------------------------------------------------------------------------
# Phase 4 — project vars + fail-loud guard through _render_kickoff.
# ---------------------------------------------------------------------------

def test_render_kickoff_fills_project_vars_and_strips_hint():
    template = (
        "You are a {{PROJECT_NAME}} worker on #{{issue_num}}."
        "<!-- {{PROJECT_NAME}} set in otto.yaml / your profile -->"
    )
    out = _render_kickoff(
        template,
        substitutions={"{{issue_num}}": "7"},
        autonomy_blocks={"pr_review_block": "", "plan_review_block": "",
                         "plan_pr_merge_instruction": ""},
        project_vars={"PROJECT_NAME": "Acme"},
    )
    assert out == "You are a Acme worker on #7."


def test_render_kickoff_raises_on_unresolved_project_var():
    with pytest.raises(UnresolvedTokenError):
        _render_kickoff(
            "app at {{APP_URL}}",
            substitutions={},
            autonomy_blocks={"pr_review_block": "", "plan_review_block": "",
                             "plan_pr_merge_instruction": ""},
            project_vars={},
        )
