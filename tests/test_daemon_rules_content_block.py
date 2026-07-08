"""Tests for the detect_content_block rule (workspace#436, workspace#553, workspace#859)."""
from __future__ import annotations

import os
import time
from unittest.mock import MagicMock

import pytest

from otto import safe_prompts
from otto.daemon.actions import (
    AutoResolveContentBlockAction,
    ContentBlockPushbulletAction,
)
from otto.daemon.rules import detect_content_block


# --- Fixtures (mirror test_pane_content.py) ---

ACTIVE_FOOTER = """\
* Shipping + verifying… (1m 12s)
  expand)

────────────────────────────────────────
❯
────────────────────────────────────────
  ⏵⏵ auto mode on · 2 shells, 1 monito
  ✗ Auto-update failed · Try claude d…
"""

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

# A second classifier overlay with different command text — different
# fingerprint, same kind. Used for liveness-changed scenarios.
PERMISSION_CLASSIFIER_DIFFERENT = """\
some other tool output

╭─ Bash command ─────────────────────────────────╮
│                                                │
│  gcloud run services describe my-service \\    │
│    --region=us-central1                        │
│                                                │
│ ❯ 1. Yes                                       │
│   2. Yes, and don't ask again                  │
│   3. No, and tell Claude what to do (esc)      │
│                                                │
╰────────────────────────────────────────────────╯
"""

UNKNOWN_OVERLAY = """\
╭─ Some New Modal We've Never Seen ──────────────╮
│                                                │
│  This is a future Claude Code feature.         │
│                                                │
╰────────────────────────────────────────────────╯
"""


def _state(active):
    return {
        "panes": {
            "A": {"iterm_session_uuid": "U-A"},
            "B": {"iterm_session_uuid": "U-B"},
            "C": {"iterm_session_uuid": "U-C"},
        },
        "active_workers": active,
    }


def _make_jsonl(dir_, uuid: str, age_seconds: float):
    """Create a JSONL file with a controlled mtime.

    Workspace#553 dropped the JSONL-mtime liveness gate; this helper is
    kept only because some tests still want the file to exist (the rule
    accepts ``claude_dir`` for callsite compat but no longer reads it).
    """
    p = dir_ / f"{uuid}.jsonl"
    p.write_text("{}\n")
    mtime = time.time() - age_seconds
    os.utime(p, (mtime, mtime))
    return p


def _backend_returning(text_per_uuid: dict[str, str]):
    """Build a mock backend whose read_contents(uuid) returns the mapped text."""
    backend = MagicMock()
    backend.read_contents = lambda uuid: text_per_uuid.get(uuid, "")
    return backend


# --- Empty / negative paths ---


def test_no_active_workers_no_action(tmp_path):
    backend = _backend_returning({})
    actions, current = detect_content_block.decide(
        state=_state({"A": None, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == []


def test_no_backend_returns_empty(tmp_path):
    """When detect_backend() raised upstream, the rule no-ops cleanly."""
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}}),
        backend=None,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A"},
    )
    assert actions == []
    assert current == []


def test_active_footer_no_block(tmp_path):
    """REGRESSION GUARD: the persistent ✗ Auto-update footer banner that
    appears on every active pane must NOT trigger AUTO_UPDATE_MODAL."""
    backend = _backend_returning({"U-A": ACTIVE_FOOTER})
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == []


def test_jsonl_streaming_does_not_skip_pane_capture(tmp_path):
    """Workspace#553 regression: even when the worker's JSONL was
    touched recently (Claude Code streams partial messages every few
    seconds), a held overlay must still fire ContentBlockPushbulletAction.
    Pre-fix: a 60s ``_FRESH_TRANSCRIPT_AGE_S`` gate skipped pane capture
    for any worker whose JSONL was mtime'd recently. Post-fix: we
    capture every tick unconditionally.
    """
    # Fresh JSONL — under the old 60s gate this would have skipped capture.
    _make_jsonl(tmp_path, "uA", 5)
    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 389, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(actions) == 1
    assert isinstance(actions[0], ContentBlockPushbulletAction)
    assert actions[0].kind == "permission-classifier"
    assert len(current) == 1


def test_jsonl_streaming_block_fires_within_2_ticks(tmp_path):
    """Acceptance criterion (workspace#553): with JSONL mtime touched
    every 5s, the rule fires ContentBlockPushbulletAction within 2 ticks
    of detecting a block.
    """
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    state_dict = _state({"A": {"issue_num": 389, "claude_session_uuid": "uA"}, "B": None, "C": None})
    pane_text = PERMISSION_CLASSIFIER

    # Tick 1: JSONL touched 3s ago. Rule fires.
    _make_jsonl(tmp_path, "uA", 3)
    backend = _backend_returning({"U-A": pane_text})
    t0 = time.time()
    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert len(actions1) == 1
    assert isinstance(actions1[0], ContentBlockPushbulletAction)
    assert len(current1) == 1

    # Tick 2: JSONL touched 5s ago (still fresh). Same pane → dedup, no
    # fresh push, but the detail entry stays in current_blocked_detail
    # so the manager loop sees the held block.
    _make_jsonl(tmp_path, "uA", 5)
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert actions2 == []
    assert len(current2) == 1
    # The first_seen_ts carries forward.
    assert current2[0]["first_seen_ts"] == current1[0]["first_seen_ts"]


# --- Auto-resolve path ---


def test_auto_update_modal_emits_auto_resolve_action(tmp_path):
    """A worker showing the auto-update modal → AutoResolveContentBlockAction
    fires on the **second** consecutive tick (workspace#859 activity gate).
    Tick 1 just records the detail; tick 2 with the same fingerprint
    confirms the overlay isn't a transient render artifact and fires the
    keystroke.
    """
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    state_dict = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    # Tick 1 — fresh detection, no action yet.
    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert actions1 == []
    assert len(current1) == 1
    detail1 = current1[0]
    assert detail1["slot"] == "A"
    assert detail1["issue_num"] == 100
    assert detail1["kind"] == "auto-update-modal"
    assert detail1["last_pushed_threshold_s"] == 0
    assert detail1["fingerprint"].startswith("A:100:auto-update-modal:")
    assert detail1["auto_resolve_emitted"] is False
    assert "first_seen_at" in detail1
    assert "first_seen_ts" in detail1
    assert "pane_fingerprint" in detail1

    # Tick 2 — same fingerprint, activity gate cleared → emit.
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert len(actions2) == 1
    a = actions2[0]
    assert isinstance(a, AutoResolveContentBlockAction)
    assert a.slot == "A"
    assert a.issue_num == 100
    assert a.kind == "auto-update-modal"
    assert a.safe_keystroke == "Escape"
    assert a.safe_response is None
    assert len(current2) == 1
    assert current2[0]["auto_resolve_emitted"] is True


# --- Pushbullet path ---


def test_permission_classifier_emits_pushbullet_action(tmp_path):
    """A permission classifier overlay has no built-in safe response (Phase 1) →
    ContentBlockPushbulletAction so the manager surfaces it."""
    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 389, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, ContentBlockPushbulletAction)
    assert a.slot == "A"
    assert a.issue_num == 389
    assert a.kind == "permission-classifier"
    assert "1. Yes" in a.pane_tail
    assert a.re_escalation_age_s is None  # first detection, not a re-push


def test_unknown_overlay_emits_pushbullet_action(tmp_path):
    """Future Claude Code modals we haven't catalogued → escalate as unknown."""
    backend = _backend_returning({"U-A": UNKNOWN_OVERLAY})
    actions, _ = detect_content_block.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, ContentBlockPushbulletAction)
    assert a.kind == "unknown-overlay"


# --- workspace#1381: survey overlay on a paused review slot ---

SURVEY_OVERLAY_SESSION = """\
╭─────────────────────────────────────────────╮
│ How is Claude doing this session?           │
│                                             │
│  ❯ 1. Great                                 │
│    2. Fine                                  │
│    0. Dismiss                               │
╰─────────────────────────────────────────────╯
"""


def test_survey_overlay_on_review_slot_auto_resolves(tmp_path):
    """Workspace#1381 — a paused pr-review worker (in awaiting_review_slots)
    wedged on the session-quality survey gets the silent "0" auto-resolve.
    Every OTHER block kind on a review slot is still skipped (workspace#207).
    Fires on the second consecutive tick (workspace#859 activity gate).
    """
    backend = _backend_returning({"U-A": SURVEY_OVERLAY_SESSION})
    state_dict = _state({"A": {"issue_num": 1381, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[], awaiting_review_slots={"A"}, now=t0,
    )
    assert actions1 == []  # tick 1 records only
    assert len(current1) == 1
    assert current1[0]["kind"] == "survey-overlay"

    actions2, _ = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1, awaiting_review_slots={"A"}, now=t0 + 60,
    )
    assert len(actions2) == 1
    a = actions2[0]
    assert isinstance(a, AutoResolveContentBlockAction)
    assert a.kind == "survey-overlay"
    assert a.safe_response == "0"


def test_non_survey_overlay_on_review_slot_still_skipped(tmp_path):
    """A permission classifier on a paused review slot must STILL be skipped
    (workspace#207) — only the survey overlay is the #1381 exception."""
    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 1381, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        awaiting_review_slots={"A"},
    )
    assert actions == []
    assert current == []


def test_survey_overlay_on_review_slot_no_pushbullet_at_ladder(tmp_path):
    """Even after the 30min ladder rung, a survey overlay on a review slot
    emits only the auto-resolve — never a ContentBlockPushbulletAction
    (workspace#207 push exemption preserved)."""
    backend = _backend_returning({"U-A": SURVEY_OVERLAY_SESSION})
    state_dict = _state({"A": {"issue_num": 1381, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    _, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[], awaiting_review_slots={"A"}, now=t0,
    )
    # Jump well past the 30min rung on the held tick.
    actions2, _ = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1, awaiting_review_slots={"A"},
        now=t0 + 3600,
    )
    assert all(not isinstance(a, ContentBlockPushbulletAction) for a in actions2)


# --- Catalog match overrides built-in heuristic ---


def test_catalog_pattern_with_safe_response_takes_precedence(tmp_path):
    """Catalog match with safe_response → auto-resolve action — but still
    deferred by one tick (workspace#859 activity gate). Tick 1 records
    detail with auto_resolve_emitted=False; tick 2 emits the action.
    """
    yaml_path = tmp_path / "catalog.yaml"
    yaml_path.write_text("""
version: 1
patterns:
  - id: prod-firestore-read
    block_kind: permission-classifier
    match_any: ["1. Yes"]
    require_all: ["gcloud firestore documents read"]
    safe_response: "1"
    rationale: Read-only Firestore — safe to auto-allow.
""".lstrip())
    catalog = safe_prompts.load(yaml_path)

    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    state_dict = _state({"A": {"issue_num": 389, "claude_session_uuid": "uA"}, "B": None, "C": None})
    t0 = time.time()

    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert actions1 == []  # deferred
    assert current1[0]["auto_resolve_emitted"] is False

    actions2, _ = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert len(actions2) == 1
    a = actions2[0]
    assert isinstance(a, AutoResolveContentBlockAction)
    assert a.kind == "permission-classifier"
    assert a.safe_response == "1"
    assert a.pattern_id == "prod-firestore-read"


# --- Dedup ---


def test_dedup_suppresses_repeated_block(tmp_path):
    """Auto-resolve fires exactly once per fingerprint across the held
    sequence. With the workspace#859 activity gate this means: tick 1
    defers, tick 2 fires (the activity-gated emission), tick 3 dedups.
    """
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    state_dict = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    # Tick 1 — fresh detection, no action (deferred).
    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert actions1 == []
    assert len(current1) == 1
    assert current1[0]["auto_resolve_emitted"] is False

    # Tick 2 — same fingerprint, activity gate cleared → emit auto-resolve.
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert len(actions2) == 1
    assert isinstance(actions2[0], AutoResolveContentBlockAction)
    assert current2[0]["auto_resolve_emitted"] is True
    assert current2[0]["fingerprint"] == current1[0]["fingerprint"]
    assert current2[0]["first_seen_ts"] == current1[0]["first_seen_ts"]

    # Tick 3 — already emitted, no ladder rung crossed → silent.
    actions3, current3 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current2,
        now=t0 + 120,
    )
    assert actions3 == []
    assert len(current3) == 1
    assert current3[0]["auto_resolve_emitted"] is True


def test_transient_overlay_does_not_trigger_auto_resolve(tmp_path):
    """Workspace#859 / workspace#744 root cause #3. A transient overlay
    that appears for ONE tick and disappears on the next must NOT
    trigger AutoResolveContentBlockAction. Real incident: claude's
    bottom-of-pane ``Tip:`` line rendered for ~1s during a tool call,
    matched the tip-overlay classifier, and the daemon sent Escape into
    the working session, cancelling the in-flight Bash.

    The activity gate prevents this: tick 1 records the overlay but
    emits no auto-resolve action; tick 2 sees the overlay is gone (pane
    fingerprint changed → drop from current_detail per workspace#553);
    no Escape is sent.
    """
    state_dict = _state({"A": {"issue_num": 200, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    # Tick 1: transient overlay matches the auto-update modal classifier
    # (any pattern with safe_keystroke would do; AUTO_UPDATE_MODAL is
    # convenient because the test harness already has it).
    backend1 = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend1, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert actions1 == []  # deferred — activity gate
    assert len(current1) == 1
    assert current1[0]["auto_resolve_emitted"] is False

    # Tick 2: overlay is GONE — pane is back to normal active state.
    backend2 = _backend_returning({"U-A": ACTIVE_FOOTER})
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend2, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    # Critical assertion: no AutoResolveContentBlockAction was ever emitted.
    # The transient overlay never made it past the activity gate.
    assert actions2 == []
    assert current2 == []


def test_recovery_drops_fingerprint(tmp_path):
    """When the worker recovers (pane no longer matches), the fingerprint
    must drop out of current detail so a re-block fires fresh."""
    state_dict = _state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    backend1 = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    _, current1 = detect_content_block.decide(
        state=state_dict, backend=backend1, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert len(current1) == 1

    backend2 = _backend_returning({"U-A": "  end of turn.\n"})
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend2, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert actions2 == []
    assert current2 == []


# --- Workspace#553: pane-content-fingerprint liveness ---


def test_pane_fingerprint_changed_suppresses_action(tmp_path):
    """Workspace#553. When the pane content changes between ticks while
    the block kind stays the same, treat as genuine progress and suppress
    this tick's action AND drop the slot from current_blocked_detail.
    """
    state_dict = _state({"A": {"issue_num": 389, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    backend1 = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend1, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert len(actions1) == 1
    assert len(current1) == 1

    backend2 = _backend_returning({"U-A": PERMISSION_CLASSIFIER_DIFFERENT})
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend2, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert actions2 == []
    assert current2 == []


# --- Workspace#553: re-escalation ladder ---


def test_re_escalation_at_30min(tmp_path):
    """A block held continuously for 30min crosses the first ladder rung
    → emit a fresh ContentBlockPushbulletAction with re_escalation_age_s=1800.
    """
    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    state_dict = _state({"A": {"issue_num": 512, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    actions1, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert len(actions1) == 1
    assert actions1[0].re_escalation_age_s is None  # first detection

    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 29 * 60,
    )
    assert actions2 == []  # held, but not yet 30min

    actions3, current3 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current2,
        now=t0 + 30 * 60,
    )
    assert len(actions3) == 1
    a = actions3[0]
    assert isinstance(a, ContentBlockPushbulletAction)
    assert a.re_escalation_age_s == 30 * 60
    assert current3[0]["last_pushed_threshold_s"] == 30 * 60


def test_re_escalation_full_ladder(tmp_path):
    """Held blocks fire pushes at 30min, 1h, 2h, 4h — and only at those
    rungs. Capped at 4h: no further pushes past that.
    """
    backend = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    state_dict = _state({"A": {"issue_num": 512, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    _, current = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )

    fires_seen: list[int] = []
    for age in [
        15 * 60,
        30 * 60,
        45 * 60,
        60 * 60,
        90 * 60,
        2 * 60 * 60,
        3 * 60 * 60,
        4 * 60 * 60,
        5 * 60 * 60,
        6 * 60 * 60,
    ]:
        actions, current = detect_content_block.decide(
            state=state_dict, backend=backend, catalog=catalog,
            claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
            previously_blocked_detail=current,
            now=t0 + age,
        )
        if actions:
            assert len(actions) == 1
            assert actions[0].re_escalation_age_s == age
            fires_seen.append(age)

    assert fires_seen == [30 * 60, 60 * 60, 2 * 60 * 60, 4 * 60 * 60]


def test_re_escalation_skipped_when_pane_changes(tmp_path):
    """If the pane content fingerprint changes between ticks (worker
    making progress), the ladder does NOT fire even if 30min has elapsed
    — the liveness gate suppresses first."""
    state_dict = _state({"A": {"issue_num": 512, "claude_session_uuid": "uA"}, "B": None, "C": None})
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    backend1 = _backend_returning({"U-A": PERMISSION_CLASSIFIER})
    _, current1 = detect_content_block.decide(
        state=state_dict, backend=backend1, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )

    backend2 = _backend_returning({"U-A": PERMISSION_CLASSIFIER_DIFFERENT})
    actions2, current2 = detect_content_block.decide(
        state=state_dict, backend=backend2, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 30 * 60,
    )
    assert actions2 == []
    assert current2 == []


# --- Exemptions ---


def test_idle_pane_skipped(tmp_path):
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    actions, current = detect_content_block.decide(
        state=_state({"A": None, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []
    assert current == []


def test_manual_pane_skipped(tmp_path):
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    actions, _ = detect_content_block.decide(
        state=_state({
            "A": {"issue_num": 100, "claude_session_uuid": "uA", "manual": True},
            "B": None, "C": None,
        }),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
    )
    assert actions == []


def test_ghost_pane_skipped(tmp_path):
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    actions, _ = detect_content_block.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-B", "U-C"},  # A is ghost
    )
    assert actions == []


def test_awaiting_review_slot_skipped(tmp_path):
    backend = _backend_returning({"U-A": AUTO_UPDATE_MODAL})
    actions, current = detect_content_block.decide(
        state=_state({"A": {"issue_num": 100, "claude_session_uuid": "uA"}, "B": None, "C": None}),
        backend=backend,
        catalog=safe_prompts.Catalog(version=1, patterns=[]),
        claude_dir=tmp_path,
        live_uuids={"U-A", "U-B", "U-C"},
        awaiting_review_slots={"A"},
    )
    assert actions == []
    assert current == []


def test_backend_read_failure_is_silent(tmp_path):
    """A backend exception on read_contents must NOT crash the rule —
    other slots' classifications carry on; we just skip the failed slot."""

    def boom(uuid):
        if uuid == "U-A":
            raise RuntimeError("transient backend error")
        return AUTO_UPDATE_MODAL

    backend = MagicMock()
    backend.read_contents = boom

    state_dict = _state({
        "A": {"issue_num": 100, "claude_session_uuid": "uA"},
        "B": {"issue_num": 200, "claude_session_uuid": "uB"},
        "C": None,
    })
    catalog = safe_prompts.Catalog(version=1, patterns=[])
    t0 = time.time()

    # Tick 1 — slot A read fails, slot B detects fresh block (no action
    # yet — workspace#859 activity gate defers auto-resolve).
    _, current1 = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=[],
        now=t0,
    )
    assert len(current1) == 1
    assert current1[0]["slot"] == "B"

    # Tick 2 — slot A still fails, slot B's overlay persists →
    # AutoResolveContentBlockAction emitted for B; A is silent.
    actions, _ = detect_content_block.decide(
        state=state_dict, backend=backend, catalog=catalog,
        claude_dir=tmp_path, live_uuids={"U-A", "U-B", "U-C"},
        previously_blocked_detail=current1,
        now=t0 + 60,
    )
    assert len(actions) == 1
    assert actions[0].slot == "B"
