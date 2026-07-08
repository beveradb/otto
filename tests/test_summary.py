"""Tests for `otto summary` — one-line digest for routine manager checks.

Issue #71. The summary subcommand exists so the manager Claude session can
run a routine status check without flooding its main context with the full
`otto status` / `otto queue` / `otto daemon status` output. Each summary call
returns ONE line ≤ 200 chars with an ``OK`` or ``ATTENTION`` prefix.
"""
from __future__ import annotations

import json

import pytest

from otto import state
from otto.commands import summary


# ---------------------------------------------------------------------------
# Pure function tests — compose_summary(state, daemon_running, last_tick, ...)
# ---------------------------------------------------------------------------


def _build_state(active_issues: dict[str, int] | None = None) -> dict:
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UUID-C", name="wfm-worker-C")
    if active_issues:
        for slot, num in active_issues.items():
            state.set_active_worker(
                s, slot, issue_num=num, issue_title=f"Test #{num}",
                claude_session_uuid=f"uuid-{slot}",
            )
    return s


def test_all_quiet_yields_OK_prefix():
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "OK"
    assert "daemon=running" in result["line"]
    assert "Q=0" in result["line"]
    assert len(result["line"]) <= 200


def test_idle_panes_render_as_idle():
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    line = result["line"]
    for slot in ("A", "B", "C"):
        assert f"{slot}:idle" in line


def test_running_workers_show_issue_and_elapsed():
    s = _build_state(active_issues={"A": 70})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"A": ("running", "0m")},
    )
    line = result["line"]
    assert "A:running#70" in line
    assert "(0m)" in line
    assert result["prefix"] == "OK"


def test_daemon_stopped_triggers_ATTENTION():
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=False,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"
    assert "daemon=stopped" in result["line"]
    assert any("daemon" in r.lower() for r in result["reasons"])


def test_daemon_paused_is_noted_but_not_ATTENTION():
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=True,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert "daemon=paused" in result["line"]
    assert result["prefix"] == "OK"


def test_needs_triage_backlog_alone_does_not_trigger_ATTENTION():
    """workspace#482 — needs-triage is self-healing (the daemon auto-triages
    on the next tick without human input), so an NT-only backlog must not
    flip the banner / digest to ATTENTION. The count is still surfaced via
    ``digest["needs_triage"]`` and the ``NT=N`` line segment so the manager
    card's NT badge keeps working — visibility without over-claim.

    Also re-affirms (workspace#506) that NT alone doesn't introduce the
    new awaiting-input or triage-blocked reasons either — the three
    label-driven counts are independent."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 3,
                   "awaiting_input_depth": 0, "triage_blocked_depth": 0,
                   "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "OK"
    assert result["needs_triage"] == 3
    assert "NT=3" in result["line"]
    assert not any("needs-triage" in r for r in result["reasons"])
    assert not any("awaiting-input" in r for r in result["reasons"])
    assert not any("triage-blocked" in r for r in result["reasons"])


def test_needs_triage_with_ghost_pane_still_ATTENTION():
    """Removing the NT escalation must not weaken concurrent reasons —
    a ghost pane alongside an NT backlog still triggers ATTENTION on the
    ghost-pane reason alone, and the NT reason is no longer added."""
    s = _build_state(active_issues={"A": 12})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 5,
                   "awaiting_input_depth": 0, "ghost_panes": ["A"]},
        pane_states={"A": ("running", "5m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "NT=5" in result["line"]
    assert any("ghost" in r.lower() for r in result["reasons"])
    assert not any("needs-triage" in r for r in result["reasons"])


def test_awaiting_input_pane_triggers_ATTENTION():
    s = _build_state(active_issues={"B": 70})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"B": ("awaiting-input", "1h")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "B:awaiting-input#70" in result["line"]


def test_awaiting_input_depth_alone_triggers_ATTENTION():
    """workspace#506 — an unanswered awaiting-input issue is by definition
    a human-input-required condition (workspace#166). The banner must
    escalate even if no worker pane is currently *presenting* on it
    (the ``pane_state == "awaiting-input"`` path is a strict subset of
    the issues with the label). Surfaced count-only — the banner reasons
    stay compact and the per-issue list lives behind ``/awaiting-input``."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 3, "triage_blocked_depth": 0,
                   "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"
    assert result["awaiting_input"] == 3
    assert "AI=3" in result["line"]
    assert any(r == "3 awaiting-input" for r in result["reasons"])


def test_triage_blocked_depth_alone_triggers_ATTENTION():
    """workspace#506 — every triage-blocked issue is parked waiting on
    Alice's reply on the GH thread (set by ``otto task triage-blocked``,
    cleared when Alice removes the label). Unambiguously human-input
    -required, so the banner must escalate on the count alone."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "triage_blocked_depth": 1,
                   "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"
    assert result["triage_blocked"] == 1
    assert any(r == "1 triage-blocked" for r in result["reasons"])


def test_ai_and_tb_both_surface_when_both_present():
    """When both label-driven human-input conditions fire on the same
    tick, both reasons surface — the banner shouldn't hide one behind
    the other."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 2, "triage_blocked_depth": 1,
                   "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"
    assert any(r == "2 awaiting-input" for r in result["reasons"])
    assert any(r == "1 triage-blocked" for r in result["reasons"])


def test_triage_blocked_depth_missing_from_old_journal_does_not_crash():
    """Backwards compat: daemon journal entries written before the
    ``triage_blocked_depth`` field was added (workspace#506) lack the
    key entirely. ``compose_summary`` must tolerate that and treat it
    as zero — same behavior as before the change."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        # Note: no `triage_blocked_depth` key — old-format journal entry.
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "OK"
    assert result["triage_blocked"] == 0
    assert not any("triage-blocked" in r for r in result["reasons"])


def test_ai_pane_and_ai_depth_both_surface_independent_reasons():
    """The pane-state-based ``<slot> awaiting-input on #N`` reason and the
    new ``N awaiting-input`` count reason fire from independent code
    paths — different abstraction levels (pane behavior vs. queue
    depth). When both apply on the same tick, both should surface."""
    s = _build_state(active_issues={"B": 70})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 3, "triage_blocked_depth": 0,
                   "ghost_panes": []},
        pane_states={"B": ("awaiting-input", "1h")},
    )
    assert result["prefix"] == "ATTENTION"
    assert any("B awaiting-input on #70" in r for r in result["reasons"])
    assert any(r == "3 awaiting-input" for r in result["reasons"])


def test_errored_pane_triggers_ATTENTION():
    s = _build_state(active_issues={"C": 71})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"C": ("errored", "5m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "C:errored#71" in result["line"]


def test_ghost_pane_triggers_ATTENTION():
    s = _build_state(active_issues={"A": 12})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": ["A"]},
        pane_states={"A": ("running", "5m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "ghost" in result["line"].lower()


def test_no_daemon_journal_falls_back_to_zero_counts():
    """When daemon never ran, last_tick is None — fall back gracefully."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=False,
        daemon_paused=False,
        last_tick=None,
        pane_states={},
    )
    assert "Q=?" in result["line"]
    assert "NT=?" in result["line"]
    # Stopped daemon with no journal is still ATTENTION.
    assert result["prefix"] == "ATTENTION"


def test_line_stays_under_200_chars_in_busy_scenario():
    """Even with all 3 panes running and several backlog items, line stays compact."""
    s = _build_state(active_issues={"A": 100, "B": 200, "C": 300})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 25, "needs_triage_depth": 7,
                   "awaiting_input_depth": 2, "ghost_panes": []},
        pane_states={
            "A": ("running", "1h2m"),
            "B": ("running", "23m"),
            "C": ("awaiting-input", "47m"),
        },
    )
    assert len(result["line"]) <= 200, result["line"]


# ---------------------------------------------------------------------------
# I/O wrapper tests — summary.summary(json_output=...)
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    """Monkeypatch state + daemon paths into tmp_path so summary() runs hermetically."""
    from otto import state as state_mod
    from otto import config
    from otto.commands import summary as summary_mod
    monkeypatch.setattr(state_mod, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "DAEMON_LOG_PATH", tmp_path / "daemon.jsonl")
    monkeypatch.setattr(config, "DAEMON_PID_PATH", tmp_path / "daemon.pid")
    # Avoid having pane_state.infer_pane_state hit real Claude project files.
    monkeypatch.setattr(summary_mod, "_pane_state_for_slot", lambda *a, **kw: ("idle", "0m"))
    s = _build_state()
    state_mod.save(s)
    return tmp_path


def test_summary_human_output_is_one_line(fake_env, capsys):
    summary.summary(json_output=False)
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.strip()]
    assert len(lines) == 1, f"expected one line, got {lines!r}"
    assert lines[0].endswith("OK") or "ATTENTION" in lines[0]


def test_summary_json_output_is_structured(fake_env, capsys):
    summary.summary(json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["prefix"] in ("OK", "ATTENTION")
    assert "line" in data
    assert "panes" in data
    assert "daemon" in data


def test_summary_under_byte_budget(fake_env, capsys):
    """Non-JSON output ≤ 200 chars on the digest line itself."""
    summary.summary(json_output=False)
    out = capsys.readouterr().out
    digest = out.strip()
    assert len(digest) <= 200, f"digest too long ({len(digest)} chars): {digest}"


# ---------------------------------------------------------------------------
# Token-budget simulation: 50 routine ticks × output bytes < limit
# ---------------------------------------------------------------------------


def test_50_summaries_fit_in_token_budget(fake_env, capsys):
    """Acceptance criterion #5: simulate 50 routine ticks; main-context growth
    stays well under the old 2K-tokens-per-tick pattern.

    The plan budget: 50 summaries × ≤ 200 chars = ≤ 10,000 chars total. Old
    pattern was ~50 × 2,000 tokens ≈ 8,000 chars per single tick output —
    so 50 summaries should weigh less than one full old-style tick.
    """
    total_chars = 0
    for _ in range(50):
        capsys.readouterr()  # drain any prior output
        summary.summary(json_output=False)
        total_chars += len(capsys.readouterr().out)
    assert total_chars < 10_000, f"50 summaries weighed {total_chars} chars"


# ---------------------------------------------------------------------------
# workspace#436: content-block surfacing
# ---------------------------------------------------------------------------


def test_content_block_triggers_ATTENTION():
    """A content_blocks fingerprint in the daemon's last tick must flip
    the summary to ATTENTION — that's the workspace#389 fix path. Without
    this, the manager keeps reporting the worker as `running` while it's
    actually wedged on a TUI overlay."""
    s = _build_state(active_issues={"A": 389})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": ["A:389:permission-classifier:abcd1234"],
        },
        pane_states={"A": ("running", "1h2m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "content-blocked" in result["line"]
    assert "permission-classifier" in result["line"]
    assert "#389" in result["line"]


def test_multiple_content_blocks_each_surfaced():
    """One reason per (slot, issue, kind), even if fingerprints repeat
    on subsequent ticks (the fingerprint includes a content hash that
    can churn while the same overlay is held)."""
    s = _build_state(active_issues={"A": 100, "B": 200})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": [
                "A:100:auto-update-modal:aaaa1111",
                "B:200:permission-classifier:bbbb2222",
            ],
        },
        pane_states={"A": ("running", "5m"), "B": ("running", "10m")},
    )
    assert result["prefix"] == "ATTENTION"
    reasons = result["reasons"]
    assert any("A content-blocked (auto-update-modal) on #100" in r for r in reasons)
    assert any("B content-blocked (permission-classifier) on #200" in r for r in reasons)


def test_content_blocks_dedup_per_slot_kind():
    """If a fingerprint appears twice with different content hashes (spinner
    inside the overlay caused churn), still surface ONE reason for that
    (slot, issue, kind) trio."""
    s = _build_state(active_issues={"A": 389})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": [
                "A:389:permission-classifier:abcd1234",
                "A:389:permission-classifier:xyz9876z",
            ],
        },
        pane_states={"A": ("running", "1h")},
    )
    matched = [r for r in result["reasons"] if "permission-classifier" in r]
    assert len(matched) == 1


def test_no_content_blocks_no_reason_added():
    """Empty list / missing key must not crash and not add reasons."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
        },
        pane_states={},
    )
    assert result["prefix"] == "OK"
    assert result["content_blocks"] == []


def test_malformed_fingerprint_silently_skipped():
    """A fingerprint that doesn't split into ≥3 parts must be ignored —
    don't crash compose_summary on a future schema change."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": ["malformed", "A:389:permission-classifier:hash"],
        },
        pane_states={},
    )
    # The malformed entry didn't crash; the well-formed one surfaced.
    assert result["prefix"] == "ATTENTION"
    assert any("permission-classifier" in r for r in result["reasons"])


# --- Workspace#553: structured content_blocks_detail with age info ---


def test_content_blocks_detail_surfaces_age(monkeypatch):
    """Workspace#553. When the journal carries ``content_blocks_detail``,
    compose_summary surfaces per-block ``age_seconds`` and ``age_human``
    in the JSON output AND includes the elapsed in the human-line reason
    so a manager can see ``BLOCKED 1h29m`` directly without drilling.
    """
    import time as _time
    fixed_now = 1_777_500_000.0
    # 1h29m before fixed_now → 5340 seconds.
    first_seen_ts = fixed_now - (1 * 3600 + 29 * 60)
    monkeypatch.setattr(_time, "time", lambda: fixed_now)

    s = _build_state(active_issues={"C": 512})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": ["C:512:permission-classifier:abc12345"],
            "content_blocks_detail": [{
                "fingerprint": "C:512:permission-classifier:abc12345",
                "slot": "C",
                "issue_num": 512,
                "kind": "permission-classifier",
                "first_seen_at": "2026-04-30T01:32:14Z",
                "first_seen_ts": first_seen_ts,
                "last_pushed_threshold_s": 3600,
                "pane_fingerprint": "abc123def456",
            }],
        },
        pane_states={"C": ("running", "1h35m")},
    )
    assert result["prefix"] == "ATTENTION"
    # JSON shape: content_blocks is now the structured detail with age.
    assert isinstance(result["content_blocks"], list)
    assert len(result["content_blocks"]) == 1
    blk = result["content_blocks"][0]
    assert blk["slot"] == "C"
    assert blk["issue_num"] == 512
    assert blk["kind"] == "permission-classifier"
    assert blk["age_seconds"] == 1 * 3600 + 29 * 60
    assert blk["age_human"] == "1h29m"
    assert blk["last_pushed_threshold_s"] == 3600
    # The opaque legacy fingerprint list is still surfaced under its alias.
    assert result["content_block_fingerprints"] == [
        "C:512:permission-classifier:abc12345"
    ]
    # Human line carries the age.
    assert "1h29m" in result["line"]
    assert any("(1h29m)" in r for r in result["reasons"])


def test_content_blocks_detail_legacy_tick_falls_back_to_fingerprints(monkeypatch):
    """Old daemon journal entries (pre-553) carry ``content_blocks`` but
    no ``content_blocks_detail``. compose_summary must still produce a
    consistent JSON shape, with stub detail entries (age_seconds=None
    so consumers can branch on age-unknown vs. fresh-block).
    """
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: 1_777_500_000.0)
    s = _build_state(active_issues={"A": 389})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": ["A:389:permission-classifier:abcd1234"],
            # NO content_blocks_detail — old tick.
        },
        pane_states={"A": ("running", "30m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert len(result["content_blocks"]) == 1
    blk = result["content_blocks"][0]
    assert blk["slot"] == "A"
    assert blk["issue_num"] == 389
    assert blk["kind"] == "permission-classifier"
    assert blk["age_seconds"] is None  # signals "age unknown" to consumers
    assert blk["age_human"] is None
    # Human line stays in the no-age form for legacy entries.
    assert "content-blocked (permission-classifier) on #389" in result["line"]


def test_content_blocks_detail_dedup_human_reason_per_slot_kind(monkeypatch):
    """Two detail entries on the same (slot, issue, kind) — same kind,
    different fingerprint hashes — must still surface only ONE reason
    in the human line (matches the legacy-list behaviour)."""
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: 1_777_500_000.0)
    s = _build_state(active_issues={"A": 389})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={
            "queue_depth": 0, "needs_triage_depth": 0,
            "awaiting_input_depth": 0, "ghost_panes": [],
            "content_blocks": [
                "A:389:permission-classifier:abcd1234",
                "A:389:permission-classifier:xyz9876z",
            ],
            "content_blocks_detail": [
                {
                    "fingerprint": "A:389:permission-classifier:abcd1234",
                    "slot": "A", "issue_num": 389,
                    "kind": "permission-classifier",
                    "first_seen_ts": 1_777_500_000.0 - 600,
                    "first_seen_at": "2026-04-29T22:00:00Z",
                    "last_pushed_threshold_s": 0,
                    "pane_fingerprint": "f1",
                },
                {
                    "fingerprint": "A:389:permission-classifier:xyz9876z",
                    "slot": "A", "issue_num": 389,
                    "kind": "permission-classifier",
                    "first_seen_ts": 1_777_500_000.0 - 60,
                    "first_seen_at": "2026-04-29T22:09:00Z",
                    "last_pushed_threshold_s": 0,
                    "pane_fingerprint": "f2",
                },
            ],
        },
        pane_states={"A": ("running", "10m")},
    )
    matched = [r for r in result["reasons"] if "permission-classifier" in r]
    assert len(matched) == 1


def test_dispatch_paused_token_appears_in_OK_line():
    """workspace#559 — operator-paused dispatch surfaces as PAUSED-DISPATCH
    token in the digest line. NOT an ATTENTION reason — explicit operator
    action, not a stuck condition."""
    s = _build_state()
    s["dispatch_paused"] = True
    s["dispatch_paused_at"] = "2026-04-30T03:50:00Z"
    s["dispatch_paused_by"] = "alice@example.com"
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "OK"  # not ATTENTION
    assert "PAUSED-DISPATCH" in result["line"]
    assert result["dispatch_paused"] is True
    assert result["dispatch_paused_by"] == "alice@example.com"
    assert result["dispatch_paused_at"] == "2026-04-30T03:50:00Z"


def test_dispatch_paused_absent_when_flag_off():
    """Default state.json (no flag) reads as not-paused; line carries no token."""
    s = _build_state()
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert "PAUSED-DISPATCH" not in result["line"]
    assert result["dispatch_paused"] is False


def test_dispatch_paused_appears_alongside_ATTENTION():
    """Pause is orthogonal to ATTENTION — both can be present."""
    s = _build_state()
    s["dispatch_paused"] = True
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=False,  # ATTENTION trigger
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={},
    )
    assert result["prefix"] == "ATTENTION"
    assert "PAUSED-DISPATCH" in result["line"]


# ---------------------------------------------------------------------------
# Verify-needs-attention surfacing (workspace#921)
#
# Reference incident: a worker session was correctly judged ``needs-attention``
# at 17:46 UTC (the LLM judge saw the worker mid-async-poll without a clear
# completion signal). The verdict was correct *for that snapshot* but the
# worker resumed shortly after, shipped its PR, and called ``otto complete``.
# The slot stayed in ``pending_verify`` with ``verify_decision=needs-attention``
# for 25 hours because:
#   1. The verify_pending daemon rule's retry budget was exhausted (5 attempts).
#   2. ``otto summary`` rendered the slot as ``idle#921(25h)`` because
#      ``_pane_state_for_slot`` only consulted the JSONL transcript inference
#      and ignored the ``pending_verify`` flag in state.json.
#
# These tests pin the visibility half of the fix: ``compose_summary`` must
# escalate to ATTENTION when a pane_state is in ``verify-needs-attention``
# or ``verify-ambiguous`` (the two non-clean-done verdict states), and
# ``_pane_state_for_slot`` must return those names instead of the inferred
# ``idle`` from the transcript.
# ---------------------------------------------------------------------------


def test_verify_needs_attention_pane_triggers_ATTENTION():
    """A slot with verify-needs-attention is gated awaiting a force-release
    or re-judge — by design (workspace#166) it is human-input-required, so
    the manager check-in's one-line digest must surface it as ATTENTION."""
    s = _build_state(active_issues={"C": 921})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"C": ("verify-needs-attention", "25h")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "C:verify-needs-attention#921" in result["line"]
    assert any("C verify-needs-attention on #921" in r for r in result["reasons"])


def test_verify_ambiguous_pane_triggers_ATTENTION():
    """``ambiguous`` past the re-judge threshold is also human-input-required —
    the verify-completion command has already pushed; the digest mirrors that."""
    s = _build_state(active_issues={"A": 444})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"A": ("verify-ambiguous", "12m")},
    )
    assert result["prefix"] == "ATTENTION"
    assert "A:verify-ambiguous#444" in result["line"]


def test_pending_verify_alone_is_not_ATTENTION():
    """Plain ``pending-verify`` (no recorded verdict yet, judge in flight)
    is a normal transient — no escalation. Only the verdict-bearing
    ``verify-needs-attention`` / ``verify-ambiguous`` substates escalate."""
    s = _build_state(active_issues={"B": 70})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"B": ("pending-verify", "30s")},
    )
    assert result["prefix"] == "OK"


def test_cooling_alone_is_not_ATTENTION():
    """``cooling`` is the post-``otto complete`` Stop-hook-awaited transient —
    self-resolving in seconds. Don't escalate."""
    s = _build_state(active_issues={"B": 70})
    result = summary.compose_summary(
        state_dict=s,
        daemon_running=True,
        daemon_paused=False,
        last_tick={"queue_depth": 0, "needs_triage_depth": 0,
                   "awaiting_input_depth": 0, "ghost_panes": []},
        pane_states={"B": ("cooling", "5s")},
    )
    assert result["prefix"] == "OK"


def test_pane_state_for_slot_surfaces_verify_needs_attention(
    monkeypatch, tmp_path,
):
    """``_pane_state_for_slot`` must consult the active worker's pending_verify
    flag, not just the JSONL transcript inference. With ``pending_verify=True``
    and ``verify_decision="needs-attention"`` set on the slot, the helper must
    return ``"verify-needs-attention"`` even when the transcript inference
    would say ``idle`` (which it does after the Stop hook lands).

    This is the bug that masked workspace#921 from the manager loop for 25
    hours — the digest read ``idle`` while state.json had the slot gated.
    """
    from otto import pane_state as pane_state_mod
    from otto.commands import summary as summary_mod

    # Synthesize an active-worker dict identical to one a worker would produce
    # after `record_verify_decision` lands a needs-attention verdict.
    active = {
        "issue_num": 921,
        "issue_title": "stuck on async poll",
        "started_at": "2026-05-09T15:02:29Z",
        "claude_session_uuid": "uuid-921",
        "cooling": False,
        "pending_verify": True,
        "pending_verify_started_at": "2026-05-09T17:36:54Z",
        "verify_decision": "needs-attention",
        "verify_reasoning": "Worker stopped mid-task waiting for async polls",
        "verify_evidence_quote": "all 10 still running",
        "verify_attempts": 5,
        "verify_last_at": "2026-05-09T18:04:21Z",
    }

    # Force the JSONL inference to claim "idle" — the stale-Stop-hook path that
    # actually masked the bug. Even with that, the helper must still surface
    # the verdict-bearing state from state.json.
    class _FakePS:
        name = "idle"
    monkeypatch.setattr(
        pane_state_mod, "infer_pane_state", lambda **kwargs: _FakePS(),
    )

    # The helper expects a JSONL file path to exist — touch one.
    (tmp_path / f"{active['claude_session_uuid']}.jsonl").write_text("")

    state_name, _elapsed = summary_mod._pane_state_for_slot(
        active=active, claude_dir=tmp_path, log_path=tmp_path / "audit.jsonl",
    )
    assert state_name == "verify-needs-attention"


def test_pane_state_for_slot_surfaces_cooling(monkeypatch, tmp_path):
    """Symmetric override for cooling — same source-of-truth principle as
    ``verify-needs-attention``. Belt-and-braces: the digest's per-slot tokens
    should agree with ``otto status``'s STATE column for the same slot."""
    from otto import pane_state as pane_state_mod
    from otto.commands import summary as summary_mod

    active = {
        "issue_num": 70,
        "issue_title": "x",
        "started_at": "2026-05-09T15:00:00Z",
        "claude_session_uuid": "uuid-70",
        "cooling": True,
        "cooling_started_at": "2026-05-09T15:30:00Z",
    }

    class _FakePS:
        name = "running"  # JSONL still echoing post-Stop activity
    monkeypatch.setattr(
        pane_state_mod, "infer_pane_state", lambda **kwargs: _FakePS(),
    )
    (tmp_path / f"{active['claude_session_uuid']}.jsonl").write_text("")
    state_name, _elapsed = summary_mod._pane_state_for_slot(
        active=active, claude_dir=tmp_path, log_path=tmp_path / "audit.jsonl",
    )
    assert state_name == "cooling"
