"""Regression tests for workspace#324.

The 2026-04-28 incident: VM rebooted at ~15:31 UTC, tmux session was
recreated without ``otto setup --rebuild``, state.json kept stale pane
registrations. Daemon ran 1962 ticks logging ``ghost_panes: ["A","B","C"]``
without escalating — invisible silent failure for 3.5 hours until Alice
SSH'd in and noticed ``pgrep claude`` returned nothing.

The fix: track per-slot consecutive-ghost-tick counts in the daemon
journal, and emit a structured ``needs_rebuild`` alert in the tick entry
when any slot crosses the configurable threshold (default 5 ticks ≈ 5
minutes). The alert tells the manager to recommend ``otto setup --rebuild``
on its next /wfm-check-in.
"""
from __future__ import annotations

from otto.daemon import tick as tick_mod


class TestComputeGhostTickCounts:
    def test_first_ghost_tick_starts_at_one(self):
        result = tick_mod._compute_ghost_tick_counts(
            current_ghosts={"A"}, previous_counts={},
        )
        assert result == {"A": 1}

    def test_persistent_ghost_increments(self):
        result = tick_mod._compute_ghost_tick_counts(
            current_ghosts={"A", "B"}, previous_counts={"A": 3, "B": 1},
        )
        assert result == {"A": 4, "B": 2}

    def test_recovered_slot_dropped(self):
        """When a slot is no longer ghost, it MUST drop from the count map
        entirely so the counter resets cleanly when it goes ghost again."""
        result = tick_mod._compute_ghost_tick_counts(
            current_ghosts={"B"}, previous_counts={"A": 5, "B": 2},
        )
        assert result == {"B": 3}
        assert "A" not in result

    def test_all_recovered_returns_empty(self):
        result = tick_mod._compute_ghost_tick_counts(
            current_ghosts=set(), previous_counts={"A": 5, "B": 3, "C": 1},
        )
        assert result == {}

    def test_new_ghost_joins_persistent_set(self):
        """Mixed scenario: A has been ghost a while, B/C just went ghost."""
        result = tick_mod._compute_ghost_tick_counts(
            current_ghosts={"A", "B", "C"}, previous_counts={"A": 7},
        )
        assert result == {"A": 8, "B": 1, "C": 1}


class TestNeedsRebuildAlert:
    def test_below_threshold_returns_none(self):
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 3, "B": 1},
            threshold=5, tick_num=42, now_iso="2026-04-28T19:00:00Z",
            previous_since_tick=None, previous_since_ts=None,
        )
        assert result is None

    def test_first_crossing_uses_current_tick_as_since(self):
        """When ``previous_since_*`` is None, this is the FIRST tick the
        threshold was crossed. Use ``tick_num`` / ``now_iso`` as the
        persistence-window onset."""
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 5},
            threshold=5, tick_num=42, now_iso="2026-04-28T19:00:00Z",
            previous_since_tick=None, previous_since_ts=None,
        )
        assert result is not None
        assert result["ghost_slots"] == ["A"]
        assert result["consecutive_ticks"] == 5
        assert result["threshold"] == 5
        assert result["since_tick"] == 42
        assert result["since_ts"] == "2026-04-28T19:00:00Z"
        assert "otto setup --rebuild" in result["recovery"]

    def test_subsequent_ticks_preserve_first_crossing_since(self):
        """REGRESSION: previously the alert always reported ``since_tick`` as
        the *current* tick, hiding the persistence duration. The 2026-04-28
        incident's 3.5h would have read as "1 minute" via the journal.

        Once the alert is active, ``since_tick`` and ``since_ts`` MUST stay
        pinned to the first tick the threshold was crossed, even as the
        consecutive count climbs and the current tick advances."""
        # Simulate tick #100 with prior alert active since tick #42.
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 63},  # 100 - 42 + 5 = 63 ticks of persistence
            threshold=5, tick_num=100, now_iso="2026-04-28T20:00:00Z",
            previous_since_tick=42, previous_since_ts="2026-04-28T19:00:00Z",
        )
        assert result is not None
        # The alert MUST report the first-crossing tick, not the current one.
        assert result["since_tick"] == 42
        assert result["since_ts"] == "2026-04-28T19:00:00Z"
        # consecutive_ticks reflects the *current* persistence count.
        assert result["consecutive_ticks"] == 63

    def test_includes_only_slots_over_threshold(self):
        """Alert lists only slots that crossed; slots still under threshold
        are tracked in counts but don't show up in the alert."""
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 7, "B": 2, "C": 6},
            threshold=5, tick_num=100, now_iso="2026-04-28T19:00:00Z",
            previous_since_tick=None, previous_since_ts=None,
        )
        assert result is not None
        assert result["ghost_slots"] == ["A", "C"]
        assert result["consecutive_ticks"] == 7  # max of A=7, C=6

    def test_no_ghosts_returns_none(self):
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={},
            threshold=5, tick_num=1, now_iso="2026-04-28T19:00:00Z",
            previous_since_tick=None, previous_since_ts=None,
        )
        assert result is None

    def test_no_ghosts_clears_active_alert(self):
        """When all slots drop below threshold, the alert returns None even
        if a prior alert was active (clearing the persistence window so the
        next crossing starts fresh). The caller is responsible for not
        carrying forward stale ``since_*`` values when this happens."""
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 2},  # under threshold
            threshold=5, tick_num=200, now_iso="2026-04-28T21:00:00Z",
            previous_since_tick=42, previous_since_ts="2026-04-28T19:00:00Z",
        )
        assert result is None

    def test_threshold_one_immediate_alert(self):
        """A threshold of 1 is essentially "alert on first ghost tick" — a
        regression-test edge case that should still produce a structured alert."""
        result = tick_mod._needs_rebuild_alert(
            ghost_tick_counts={"A": 1},
            threshold=1, tick_num=1, now_iso="2026-04-28T19:00:00Z",
            previous_since_tick=None, previous_since_ts=None,
        )
        assert result is not None
        assert result["ghost_slots"] == ["A"]
        assert result["threshold"] == 1


class TestJournalRoundTripPreservesCounts:
    """The journal-state loader must round-trip ghost_tick_counts through a
    daemon.jsonl line so consecutive-tick counts survive across ticks."""

    def test_load_journal_state_reads_ghost_tick_counts(self, tmp_path):
        log_path = tmp_path / "daemon.jsonl"
        log_path.write_text(
            '{"ts": "2026-04-28T19:00:00Z", "tick_num": 7, "ghost_panes": ["A","B"], '
            '"ghost_tick_counts": {"A": 3, "B": 1}, "push_timestamps": []}\n'
        )
        loaded = tick_mod._load_journal_state(log_path)
        assert loaded["previously_ghost_tick_counts"] == {"A": 3, "B": 1}
        assert loaded["previously_ghost"] == {"A", "B"}

    def test_load_journal_state_handles_missing_counts(self, tmp_path):
        """Pre-workspace#324 tick entries don't have ghost_tick_counts. The
        loader must default to {} so the daemon can roll forward without
        crashing on the first post-upgrade tick."""
        log_path = tmp_path / "daemon.jsonl"
        log_path.write_text(
            '{"ts": "2026-04-28T15:00:00Z", "tick_num": 1, "ghost_panes": ["A"], '
            '"push_timestamps": []}\n'
        )
        loaded = tick_mod._load_journal_state(log_path)
        assert loaded["previously_ghost_tick_counts"] == {}

    def test_load_journal_state_handles_empty_log(self, tmp_path):
        log_path = tmp_path / "daemon.jsonl"
        loaded = tick_mod._load_journal_state(log_path)
        assert loaded["previously_ghost_tick_counts"] == {}

    def test_load_journal_state_reads_rebuild_since_when_alert_active(self, tmp_path):
        """When the prior tick had a needs_rebuild alert active, the
        first-crossing since_tick and since_ts must round-trip through the
        journal so the next tick can preserve them."""
        log_path = tmp_path / "daemon.jsonl"
        log_path.write_text(
            '{"ts": "2026-04-28T20:00:00Z", "tick_num": 100, '
            '"ghost_panes": ["A"], "ghost_tick_counts": {"A": 63}, '
            '"needs_rebuild": {"since_tick": 42, '
            '"since_ts": "2026-04-28T19:00:00Z", "ghost_slots": ["A"], '
            '"consecutive_ticks": 63, "threshold": 5}, '
            '"push_timestamps": []}\n'
        )
        loaded = tick_mod._load_journal_state(log_path)
        assert loaded["previously_rebuild_since_tick"] == 42
        assert loaded["previously_rebuild_since_ts"] == "2026-04-28T19:00:00Z"

    def test_load_journal_state_returns_none_when_no_alert(self, tmp_path):
        """When the prior tick had no needs_rebuild alert (no ghosts, or
        below threshold), the since_* fields must be None so the next
        crossing starts fresh."""
        log_path = tmp_path / "daemon.jsonl"
        log_path.write_text(
            '{"ts": "2026-04-28T19:00:00Z", "tick_num": 7, '
            '"ghost_panes": [], "ghost_tick_counts": {}, '
            '"push_timestamps": []}\n'
        )
        loaded = tick_mod._load_journal_state(log_path)
        assert loaded["previously_rebuild_since_tick"] is None
        assert loaded["previously_rebuild_since_ts"] is None
