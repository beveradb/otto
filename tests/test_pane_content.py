"""Tests for the pane content classifier (workspace#436)."""
from __future__ import annotations

import textwrap

import pytest

from otto import pane_content, safe_prompts
from otto.pane_content import BlockKind, classify, is_active_status_line


# --- Fixtures: the actual TUI shapes we want the classifier to recognise ---

# Footer banner that appears on EVERY active worker pane. Contains "Auto-update
# failed" but is NOT a modal — must classify as NONE / NONE.
ACTIVE_FOOTER = """\
  ⎿  Allowed by auto mode

* Shipping + verifying… (1m 12s)
  expand)

* Shipping + verifying… (1m 29s)
      'PYEOF'
      """ + """\

  ⎿  Running…

* Shipping + verifying… (2m 0s)
     ctly/.venv/lib/python3.11/site
     … +20 lines (ctrl+o to expand)
  ⎿  Allowed by auto mode

────────────────────────────────────────
❯
────────────────────────────────────────
  ⏵⏵ auto mode on · 2 shells, 1 monito
  ✗ Auto-update failed · Try claude d…
"""


# Auto-update modal — text appears INSIDE a framed box
AUTO_UPDATE_MODAL = """\
some output earlier in the session

╭─────────────────────────────────────────────╮
│  Auto-update failed                         │
│                                             │
│  Run `claude doctor` for details.           │
│                                             │
│  Press Esc to dismiss.                      │
╰─────────────────────────────────────────────╯
"""


# Permission classifier prompt — yes/no/no-with-feedback menu inside a box
PERMISSION_CLASSIFIER = """\
some prior tool output

╭─ Bash command ─────────────────────────────────╮
│                                                │
│  gcloud firestore documents read \\            │
│    projects/your-gcp-project/...       │
│                                                │
│ ❯ 1. Yes                                       │
│   2. Yes, and don't ask again                  │
│   3. No, and tell Claude what to do (esc)      │
│                                                │
╰────────────────────────────────────────────────╯
"""


# Survey overlay — feedback prompt
SURVEY_OVERLAY = """\
╭─────────────────────────────────────────────╮
│ How was Claude Code today?                  │
│                                             │
│  ❯ 1. Great                                 │
│    2. Okay                                  │
│    3. Bad                                   │
│                                             │
╰─────────────────────────────────────────────╯
"""


# /btw Tip overlay — appears stand-alone after the worker has gone quiet.
# (When the worker is still spinning, the tip is decorative and we don't
# want to dismiss it; the active-status-line short-circuit handles that.)
TIP_OVERLAY = """\
some prior tool output
  ⎿  Tip: Use /btw to ask a quick side
     question without interrupting
     Claude's current work

───────────────────────────────────────
❯
"""


UNKNOWN_OVERLAY = """\
╭─ Some New Modal We've Never Seen ──────────────╮
│                                                │
│  This is a future Claude Code feature.         │
│  No safe response defined yet.                 │
│                                                │
╰────────────────────────────────────────────────╯
"""


# --- is_active_status_line ---


def test_active_status_line_detects_shipping_verifying():
    text = "* Shipping + verifying… (2m 0s)\n     output\n"
    assert is_active_status_line(text) is True


def test_active_status_line_detects_six_pointed_star():
    text = "✻ Crunched for 4m 26s · 1 shell still running\n"
    assert is_active_status_line(text) is True


def test_active_status_line_detects_bullet_investigating():
    text = "✶ Investigating workspace#389 stuck pattern…\n"
    assert is_active_status_line(text) is True


def test_active_status_line_does_not_match_assistant_bullet():
    """● is for tool invocations like ``● Bash(...)``, not liveness."""
    text = "● Bash(git status)\n  ⎿  Running…\n"
    assert is_active_status_line(text) is False


def test_active_status_line_does_not_match_plain_prose():
    text = "We are running tests now and shipping fixes.\n"
    assert is_active_status_line(text) is False


def test_active_status_line_only_inspects_tail():
    """An old busy line in scrollback must not mask a current block.

    We push the busy line well past the _ACTIVE_TAIL_CHARS (800) window
    by padding with 1500 chars of plain prose so the tail sees only the
    modal, not the long-ago spinner.
    """
    padding = "x " * 800  # 1600 chars of non-spinner text
    text = "* Shipping + verifying… (1m 0s)\n" + padding + "\n" + AUTO_UPDATE_MODAL
    assert is_active_status_line(text) is False


# --- classify: NONE / NO BLOCK paths ---


def test_classify_empty_text_returns_none():
    c = classify("")
    assert c.kind == BlockKind.NONE
    assert c.safe_response is None
    assert c.safe_keystroke is None


def test_classify_active_footer_returns_none():
    """REGRESSION GUARD: footer banner with "Auto-update failed" must NOT
    fire AUTO_UPDATE_MODAL — it shows on every running pane."""
    c = classify(ACTIVE_FOOTER)
    assert c.kind == BlockKind.NONE, (
        f"Active-pane footer with 'Auto-update failed' classified as "
        f"{c.kind!r} — would false-positively dismiss every running worker."
    )


def test_classify_plain_transcript_output_returns_none():
    text = """\
  Implementation done. Tests pass.

  - Backend PR merged
  - Frontend PR open

  End of turn.
"""
    c = classify(text)
    assert c.kind == BlockKind.NONE


# --- classify: built-in heuristics ---


def test_classify_auto_update_modal():
    c = classify(AUTO_UPDATE_MODAL)
    assert c.kind == BlockKind.AUTO_UPDATE_MODAL
    assert c.safe_keystroke == "Escape"
    assert c.safe_response is None


def test_classify_permission_classifier():
    c = classify(PERMISSION_CLASSIFIER)
    assert c.kind == BlockKind.PERMISSION_CLASSIFIER
    # Permission classifier — phase 1 has no auto-resolution; surfaces only.
    assert c.safe_keystroke is None
    assert c.safe_response is None


def test_classify_survey_overlay():
    # Workspace#1381 — survey is dismissed via the "0" (Dismiss) option, NOT
    # Escape (Escape does not clear the session-quality survey).
    c = classify(SURVEY_OVERLAY)
    assert c.kind == BlockKind.SURVEY_OVERLAY
    assert c.safe_response == "0"
    assert c.safe_keystroke is None


def test_classify_survey_overlay_session_header():
    """Workspace#1381 — the live 'How is Claude doing this session?' header
    (which the prior phrase list missed) must classify as SURVEY_OVERLAY."""
    overlay = (
        "╭─────────────────────────────────────────────╮\n"
        "│ How is Claude doing this session?           │\n"
        "│                                             │\n"
        "│  ❯ 1. Great                                 │\n"
        "│    2. Fine                                  │\n"
        "│    0. Dismiss                               │\n"
        "╰─────────────────────────────────────────────╯\n"
    )
    c = classify(overlay)
    assert c.kind == BlockKind.SURVEY_OVERLAY
    assert c.safe_response == "0"


def test_classify_tip_overlay():
    c = classify(TIP_OVERLAY)
    assert c.kind == BlockKind.TIP_OVERLAY
    assert c.safe_keystroke == "Escape"


def test_classify_unknown_overlay():
    c = classify(UNKNOWN_OVERLAY)
    assert c.kind == BlockKind.UNKNOWN_OVERLAY
    # No safe response — must escalate.
    assert c.safe_keystroke is None
    assert c.safe_response is None


def test_classify_returns_pane_tail():
    c = classify(AUTO_UPDATE_MODAL)
    assert "Auto-update failed" in c.pane_tail
    # Bounded length to keep Pushbullet body small
    assert len(c.pane_tail) <= 4096


def test_classify_returns_stable_fingerprint():
    c1 = classify(AUTO_UPDATE_MODAL)
    c2 = classify(AUTO_UPDATE_MODAL)
    assert c1.fingerprint == c2.fingerprint
    # Fingerprint is short hex
    assert len(c1.fingerprint) == 16


def test_classify_fingerprints_differ_for_different_overlays():
    c1 = classify(AUTO_UPDATE_MODAL)
    c2 = classify(SURVEY_OVERLAY)
    assert c1.fingerprint != c2.fingerprint


# --- classify: catalog integration ---


def test_classify_catalog_match_overrides_heuristics(tmp_path):
    """An operator-tuned catalog entry wins over built-in heuristics."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: custom-permission-allow
            block_kind: permission-classifier
            match_any:
              - "1. Yes"
            require_all:
              - "gcloud firestore documents read"
            safe_response: "1"
            rationale: Read-only Firestore access; safe to auto-allow.
    """).lstrip())
    catalog = safe_prompts.load(yaml_path)

    c = classify(PERMISSION_CLASSIFIER, catalog=catalog)

    assert c.kind == BlockKind.PERMISSION_CLASSIFIER
    assert c.matched_pattern_id == "custom-permission-allow"
    assert c.safe_response == "1"
    assert c.safe_keystroke is None


def test_classify_catalog_with_safe_keystroke(tmp_path):
    """YAML with safe_keystroke produces a Classification carrying it."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: dismiss-update
            block_kind: auto-update-modal
            match_any:
              - "Auto-update failed"
            require_all:
              - "│"
            safe_keystroke: Escape
    """).lstrip())
    catalog = safe_prompts.load(yaml_path)

    c = classify(AUTO_UPDATE_MODAL, catalog=catalog)

    assert c.kind == BlockKind.AUTO_UPDATE_MODAL
    assert c.matched_pattern_id == "dismiss-update"
    assert c.safe_keystroke == "Escape"


def test_classify_catalog_unknown_block_kind_falls_back(tmp_path):
    """A YAML entry with a block_kind not in BlockKind enum becomes UNKNOWN_OVERLAY."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: future-thing
            block_kind: some-future-kind
            match_any:
              - "Auto-update failed"
            safe_keystroke: Escape
    """).lstrip())
    catalog = safe_prompts.load(yaml_path)

    c = classify(AUTO_UPDATE_MODAL, catalog=catalog)

    assert c.kind == BlockKind.UNKNOWN_OVERLAY
    assert c.matched_pattern_id == "future-thing"


def test_classify_catalog_no_block_kind_treated_as_unknown(tmp_path):
    """Legacy YAML entries without block_kind classify as UNKNOWN_OVERLAY
    when matched (preserves backwards compat with workspace#82 catalog)."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: legacy-entry
            match_any:
              - "Auto-update failed"
            safe_response: "1"
    """).lstrip())
    catalog = safe_prompts.load(yaml_path)

    c = classify(AUTO_UPDATE_MODAL, catalog=catalog)

    assert c.kind == BlockKind.UNKNOWN_OVERLAY
    assert c.matched_pattern_id == "legacy-entry"


def test_classify_active_pane_short_circuits_catalog(tmp_path):
    """Even with a catalog match, an active spinner means worker is alive
    and we should not dismiss anything."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: dismiss-anything
            match_any: ["Auto-update failed"]
            safe_keystroke: Escape
            block_kind: auto-update-modal
    """).lstrip())
    catalog = safe_prompts.load(yaml_path)

    c = classify(ACTIVE_FOOTER, catalog=catalog)

    assert c.kind == BlockKind.NONE
    assert c.matched_pattern_id is None


# --- Schema extension on safe_prompts.Pattern ---


def test_safe_prompts_pattern_round_trips_safe_keystroke(tmp_path):
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: esc-modal
            match_any: ["something"]
            safe_keystroke: Escape
            block_kind: auto-update-modal
    """).lstrip())
    cat = safe_prompts.load(yaml_path)
    assert len(cat.patterns) == 1
    p = cat.patterns[0]
    assert p.safe_keystroke == "Escape"
    assert p.block_kind == "auto-update-modal"


def test_safe_prompts_legacy_yaml_still_loads(tmp_path):
    """Pre-workspace#436 catalog YAMLs (no safe_keystroke / block_kind) load fine."""
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: legacy
            match_any: ["foo"]
            safe_response: "1"
    """).lstrip())
    cat = safe_prompts.load(yaml_path)
    assert cat.patterns[0].safe_keystroke == ""
    assert cat.patterns[0].block_kind == ""
    assert cat.patterns[0].safe_response == "1"


# ---------------------------------------------------------------------------
# Workspace#615 — Claude rate-limit detection
# ---------------------------------------------------------------------------


SUBSCRIPTION_LIMIT_BANNER = """\
Some prior tool output here.

⏺ Bash(echo hello)
  ⎿ hello

Claude usage limit reached. Your usage will reset at 14:00 (UTC).

  ⏵⏵ auto mode on · 1 shell
"""


SUBSCRIPTION_LIMIT_VARIANT = """\
Earlier session activity, scrolled past.

> 5-hour usage limit hit; please retry after the reset window.
"""


API_429_TRANSCRIPT_PASTE = """\
Tool output prior to the error.

⏺ Bash(claude api ...)
  ⎿ Error: rate_limit_exceeded — too many requests
"""


API_429_RAW = """\
Earlier output...

HTTP 429 Too Many Requests — rate limit exceeded.
"""


PERMISSION_CLASSIFIER_WITH_RATE_LIMIT_TEXT = """\
some prior tool output

╭─ Bash command ─────────────────────────────────╮
│                                                │
│  curl https://api.anthropic.com/v1/messages \\ │
│    --data '{"rate_limit": "test"}'             │
│                                                │
│ ❯ 1. Yes                                       │
│   2. Yes, and don't ask again                  │
│   3. No, and tell Claude what to do (esc)      │
│                                                │
╰────────────────────────────────────────────────╯
"""


def test_classify_subscription_limit_banner_returns_claude_rate_limit():
    """The plain-text Claude usage banner classifies as CLAUDE_RATE_LIMIT —
    no box drawing required, and no auto-resolution offered."""
    c = classify(SUBSCRIPTION_LIMIT_BANNER)
    assert c.kind == BlockKind.CLAUDE_RATE_LIMIT
    assert c.safe_response is None
    assert c.safe_keystroke is None
    assert c.matched_pattern_id is None
    # Stable fingerprint — same input → same fp across calls.
    again = classify(SUBSCRIPTION_LIMIT_BANNER)
    assert again.fingerprint == c.fingerprint


def test_classify_subscription_limit_variant_phrases():
    """Each phrase variant in _RATE_LIMIT_PHRASES is recognised on its own."""
    c = classify(SUBSCRIPTION_LIMIT_VARIANT)
    assert c.kind == BlockKind.CLAUDE_RATE_LIMIT


def test_classify_api_rate_limit_exceeded_string():
    """The 'rate_limit_exceeded' SDK error string also classifies."""
    c = classify(API_429_TRANSCRIPT_PASTE)
    assert c.kind == BlockKind.CLAUDE_RATE_LIMIT


def test_classify_429_in_context_is_detected():
    """The 429 literal co-occurring with rate/limit context classifies."""
    c = classify(API_429_RAW)
    assert c.kind == BlockKind.CLAUDE_RATE_LIMIT


def test_classify_bare_429_in_path_does_not_false_positive():
    """A standalone '429' in a file path / port / pid string is NOT a
    rate-limit signal — only co-occurrence with rate/limit context counts.
    """
    pane = "Edited /tmp/sess-429-foo.log\nPID 4290 spawned cleanly.\n"
    c = classify(pane)
    assert c.kind == BlockKind.NONE


def test_classify_active_pane_short_circuits_rate_limit():
    """An active spinner means the worker is alive — even if 'rate limit'
    appears somewhere in scrollback, we MUST NOT classify as rate-limited
    while the pane is actively progressing."""
    pane = "rate limit reached earlier\n* Galloping… (running tests · 1m 12s)\n"
    c = classify(pane)
    assert c.kind == BlockKind.NONE


def test_classify_permission_classifier_with_rate_limit_text_in_command():
    """Workspace#615 footgun guard — a permission-classifier overlay whose
    command happens to mention 'rate_limit' as a config key (not as part
    of an actual rate-limit error/banner phrase) must classify as
    PERMISSION_CLASSIFIER, not CLAUDE_RATE_LIMIT.

    This is why the _RATE_LIMIT_PHRASES list is specific ("rate_limit_exceeded",
    "rate limit exceeded", "rate limit reached") instead of bare "rate_limit"
    or "rate limit": those substrings show up in legitimate command bodies
    and would false-positive."""
    c = classify(PERMISSION_CLASSIFIER_WITH_RATE_LIMIT_TEXT)
    assert c.kind == BlockKind.PERMISSION_CLASSIFIER


# ---------------------------------------------------------------------------
# Workspace#908 — auto-mode consent dialog catalog backstop
# ---------------------------------------------------------------------------


CLAUDE_AUTO_MODE_CONSENT_PANE = """\
some startup output

╭─────────────────────────────────────────────────────╮
│ Enable auto mode?                                   │
│                                                     │
│ ❯ 1. Yes, and make it my default mode               │
│   2. Yes, enable auto mode                          │
│   3. No, exit                                       │
│                                                     │
│ Enter to confirm · Esc to cancel                    │
╰─────────────────────────────────────────────────────╯
"""


def test_classify_auto_mode_consent_dialog_via_template_catalog():
    """workspace#908 defense 3 — the bundled `templates/safe-prompts.yaml`
    carries a `claude-auto-mode-consent` pattern so `detect_content_block`
    can auto-resolve the first-run dialog with safe_response="1" if the
    daemon's recycle-respawn defenses (workspace#908 layers 1+2) ever
    fail to keep `skipAutoPermissionPrompt: true` set in the relevant
    settings file.

    Verifies end-to-end: the bundled template loads, classify() picks
    the right pattern, and the safe_response is "1" — the same dismissal
    Alice has historically chosen via `otto.commands.hygiene
    ._maybe_dismiss_consent_prompt`."""
    from pathlib import Path
    template_path = (
        Path(__file__).resolve().parents[1] / "templates" / "safe-prompts.yaml"
    )
    assert template_path.exists(), (
        f"templates/safe-prompts.yaml not found at {template_path}"
    )
    catalog = safe_prompts.load(template_path)
    c = classify(CLAUDE_AUTO_MODE_CONSENT_PANE, catalog=catalog)

    assert c.matched_pattern_id == "claude-auto-mode-consent"
    assert c.safe_response == "1"
    assert c.safe_keystroke is None


def test_classify_auto_mode_consent_dialog_no_false_match_on_active_session():
    """workspace#908 defense 3: an active session that mentions "auto mode"
    in scrollback (e.g. "✓ Allowed by auto mode" line in a tool-call
    summary) must NOT match the consent-dialog pattern. The pattern's
    require_all clause includes "Enable auto mode" + "make it my default
    mode" — both of those strings only appear in the actual dialog,
    not in routine output."""
    from pathlib import Path
    template_path = (
        Path(__file__).resolve().parents[1] / "templates" / "safe-prompts.yaml"
    )
    catalog = safe_prompts.load(template_path)

    benign_pane = (
        "─────────────────────────────────────────\n"
        "❯\n"
        "─────────────────────────────────────────\n"
        "  ⏵⏵ auto mode on · 2 shells, 1 monitor\n"
        "  ⎿ Allowed by auto mode\n"
        "  * Shipping + verifying… (1m 12s)\n"
    )
    c = classify(benign_pane, catalog=catalog)
    # Active spinner present → NONE regardless of catalog. Belt-and-braces:
    # also assert the pattern didn't match.
    assert c.kind == BlockKind.NONE
    assert c.matched_pattern_id is None
