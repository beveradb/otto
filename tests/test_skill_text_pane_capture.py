"""Regression guard for workspace#977: the manager skill text must reference
`otto pane capture` for the 30-min screencap rule, NOT `otto tail`.

The bug this guards against: a future skill rewrite reverts to "capture via
`otto tail <slot> | tail -80`", which reads the JSONL transcript and misses
TUI overlays. The 2026-05-10 incident (25h survey wedge) is the proof point.

These tests are pure-text regressions — they don't exercise the runtime;
they pin the contract between the workflow-manager Python package and the
two skill files that direct the manager LLM.
"""
from pathlib import Path

import pytest

# Locate the workspace root by walking up from this test file. The skill
# files live OUTSIDE the .workflow-manager package (they're consumed by the
# Claude Code harness at the workspace root), so we need a stable anchor.
_WORKSPACE_ROOT = Path(__file__).resolve().parents[2]
_CHECK_IN_PATH = _WORKSPACE_ROOT / ".claude" / "commands" / "wfm-check-in.md"
_SKILL_PATH = (
    _WORKSPACE_ROOT
    / ".claude"
    / "skills"
    / "otto-workflow-manager"
    / "SKILL.md"
)


def _read(path: Path) -> str:
    if not path.exists():
        pytest.skip(
            f"skill file {path} missing — this test must run from a checkout "
            f"that has the .claude/ tree (workspace repo)."
        )
    return path.read_text()


def test_check_in_step_2b_uses_pane_capture_not_wfm_tail():
    """Step 2b's screencap command must be `otto pane capture`, not `otto tail`.

    Failure mode this guards against: someone "simplifies" step 2b back to
    `otto tail <slot> | tail -80`, which silently re-introduces the JSONL-
    vs-pane confusion from the workspace#977 incident.
    """
    body = _read(_CHECK_IN_PATH)
    # The 2b block must contain the live-pane capture command.
    assert "otto pane capture" in body, (
        "Step 2b must use `otto pane capture <slot>` — the JSONL-reading "
        "`otto tail` cannot see TUI overlays (workspace#977)."
    )
    # Carve out the long-elapsed drill section (step 2b through step 3) and
    # confirm THAT section doesn't pipe `otto tail <slot> | tail`. The plain
    # "otto tail" reference IS allowed in the file (the CLI quick-reference
    # row in step 2a's prose mentions it as the JSONL tool) — what we
    # forbid is using it AS the screencap command in the elapsed drill.
    drill_start = body.find("2b. **Long-elapsed worker drill")
    drill_end = body.find("\n3.", drill_start)
    assert drill_start != -1 and drill_end != -1, (
        "Could not locate step 2b in wfm-check-in.md — the section heading "
        "may have been renamed; update this test if so."
    )
    drill_section = body[drill_start:drill_end]
    assert "otto tail <slot> | tail" not in drill_section, (
        "Step 2b must not pipe `otto tail <slot> | tail`. That reads the "
        "JSONL transcript, not the live pane (workspace#977)."
    )


def test_check_in_step_2b_forbids_stable_verdict_without_active_status():
    """The forbidden-verdict rule must be spelled out in step 2b.

    Failure mode this guards against: someone rewrites step 2b to drop the
    "stable is forbidden" rule, restoring the workspace#977 behaviour
    where transcript-unchanged got treated as healthy.
    """
    body = _read(_CHECK_IN_PATH)
    drill_start = body.find("2b. **Long-elapsed worker drill")
    drill_end = body.find("\n3.", drill_start)
    drill_section = body[drill_start:drill_end].lower()
    # The rule's text needn't be verbatim, but it must mention BOTH the
    # forbidden conclusion ("stable" or "unchanged") AND the gate
    # ("active_status" / "active status" — i.e. the spinner check).
    assert "forbidden" in drill_section, (
        "Step 2b must call out the forbidden-verdict rule explicitly."
    )
    assert "stable" in drill_section or "unchanged" in drill_section, (
        "Step 2b must name the forbidden verdict ('stable' / 'unchanged')."
    )
    assert "active_status" in drill_section or "active status" in drill_section, (
        "Step 2b must reference active_status as the override condition."
    )


def test_skill_long_elapsed_section_references_pane_capture():
    """SKILL.md's long-elapsed drill description must say `otto pane capture`.

    Failure mode: someone rewrites the periodic-check-in section in SKILL.md
    and drops the live-pane capture command, leaving wfm-check-in.md correct
    but SKILL.md (the manager LLM's primary skill text) pointing back at
    `otto tail`. The text in the two places must stay aligned.
    """
    body = _read(_SKILL_PATH)
    assert "otto pane capture" in body, (
        "SKILL.md must reference `otto pane capture` as the screencap command."
    )
    # Carve out the long-elapsed-drill section. The numbered step starts at
    # "3. **Long-elapsed worker drill" in the periodic check-in lifecycle.
    drill_idx = body.find("**Long-elapsed worker drill")
    assert drill_idx != -1, (
        "Could not locate the long-elapsed-drill section in SKILL.md — "
        "the heading may have been renamed; update this test if so."
    )
    # Look at the 1500 chars following the heading; that's the drill body
    # before the next list item / heading.
    drill_section = body[drill_idx:drill_idx + 1500].lower()
    assert "otto pane capture" in drill_section, (
        "The long-elapsed-drill paragraph must spell out `otto pane capture`."
    )
    assert "forbidden" in drill_section, (
        "The long-elapsed-drill paragraph must name the forbidden-verdict rule."
    )


def test_skill_30min_screencap_rule_references_workspace_977():
    """The 30-min-screencap-rule paragraph must reference workspace#977 as
    a precedent incident, so a future skill rewrite can't quietly forget
    the underlying reason without removing the reference."""
    body = _read(_SKILL_PATH)
    # The "30-min screencap rule is non-negotiable" paragraph carries
    # both incident references.
    rule_idx = body.find("30-min screencap rule is non-negotiable")
    assert rule_idx != -1, (
        "The 30-min screencap rule paragraph is missing from SKILL.md."
    )
    rule_section = body[rule_idx:rule_idx + 2500]
    assert "workspace#553" in rule_section, (
        "30-min screencap rule must reference workspace#553."
    )
    assert "workspace#977" in rule_section, (
        "30-min screencap rule must reference workspace#977."
    )


def test_skill_cli_table_includes_pane_capture():
    """The CLI quick-reference table must include a `otto pane capture` row
    so the manager LLM has a direct reminder near the rest of the surface."""
    body = _read(_SKILL_PATH)
    # Find the CLI quick reference section.
    cli_idx = body.find("## CLI quick reference")
    assert cli_idx != -1, "CLI quick reference section missing from SKILL.md."
    cli_section = body[cli_idx:cli_idx + 4000]
    assert "otto pane capture" in cli_section, (
        "CLI quick reference must include a `otto pane capture` row."
    )
