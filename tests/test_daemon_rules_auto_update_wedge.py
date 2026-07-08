"""Tests for the detect_auto_update_wedge rule (workspace#766).

Reference incident workspace#766: ``wfm-auto-update.service`` bailed for
~4h on untracked sibling worktree dirs in the main clone. ~10 PRs merged
un-deployed before Alice noticed manually. Pre-fix the bail wasn't
logged at all, and even after we started logging it the daemon needed
an explicit rule to turn the bail-event stream into a single
user-actionable Pushbullet.

This rule fires HUMAN_INPUT_REQUIRED when the most-recent N (default 3)
``vm.auto_update`` events in ``runtime/log.jsonl`` are all
``result="bailed"``. Dedup by ``reason`` so the same dirty file
re-bailing every 60s doesn't re-push.
"""
from __future__ import annotations

import json
from pathlib import Path

from otto.daemon.actions import AutoUpdateWedgePushAction
from otto.daemon.rules import detect_auto_update_wedge


def _write_log(log_path: Path, entries: list[dict]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def _bail(ts: str, reason: str = "tracked_diff", files: str = "README.md") -> dict:
    return {
        "ts": ts,
        "cmd": "vm.auto_update",
        "args": {"reason": reason, "files": files},
        "result": "bailed",
        "by_pane": "wfm-auto-update",
        "wfm_pid": 1234,
    }


def _deploy(ts: str, before: str = "abc1234", after: str = "def5678") -> dict:
    return {
        "ts": ts,
        "cmd": "vm.auto_update",
        "args": {"before_sha": before, "after_sha": after},
        "result": "deployed",
        "by_pane": "wfm-auto-update",
        "wfm_pid": 1234,
    }


def _other(ts: str, cmd: str = "task.add") -> dict:
    """Non-vm.auto_update entry — must be ignored by the rule."""
    return {
        "ts": ts,
        "cmd": cmd,
        "args": {},
        "result": "ok",
        "by_pane": "manager",
        "wfm_pid": 1234,
    }


# ---------------------------------------------------------------------------
# Negative cases — predicate not met
# ---------------------------------------------------------------------------


def test_no_log_file(tmp_path):
    """Missing log.jsonl — no events to consider, nothing to push."""
    log_path = tmp_path / "log.jsonl"
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert actions == []
    assert fp is None


def test_empty_log(tmp_path):
    log_path = tmp_path / "log.jsonl"
    _write_log(log_path, [])
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert actions == []
    assert fp is None


def test_only_one_bail_below_threshold(tmp_path):
    """One bail isn't enough — need 3 consecutive."""
    log_path = tmp_path / "log.jsonl"
    _write_log(log_path, [_bail("2026-05-02T20:08:30Z")])
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert actions == []
    assert fp is None


def test_recent_deploy_resets_fingerprint(tmp_path):
    """A successful deploy in the recent window means we're not wedged.
    Even if the most recent event is a bail, a deploy intervened."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T19:00:00Z"),
            _deploy("2026-05-02T20:00:00Z"),
            _bail("2026-05-02T20:08:30Z"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint="tracked_diff",
    )
    assert actions == []
    assert fp is None  # reset


def test_bails_interleaved_with_other_cmds(tmp_path):
    """Other-cmd entries between bails don't reset the rule — only
    deploys (or non-bail vm.auto_update) do. Three consecutive
    vm.auto_update bails with task.add events between them must still
    trip the rule."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T20:06:30Z"),
            _other("2026-05-02T20:07:00Z"),
            _bail("2026-05-02T20:07:30Z"),
            _other("2026-05-02T20:08:00Z"),
            _bail("2026-05-02T20:08:30Z"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert len(actions) == 1
    assert isinstance(actions[0], AutoUpdateWedgePushAction)
    assert fp == "tracked_diff"


# ---------------------------------------------------------------------------
# Positive: predicate met → push
# ---------------------------------------------------------------------------


def test_three_consecutive_bails_push(tmp_path):
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T20:06:30Z"),
            _bail("2026-05-02T20:07:30Z"),
            _bail("2026-05-02T20:08:30Z"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, AutoUpdateWedgePushAction)
    assert a.consecutive_bails == 3
    assert a.reason == "tracked_diff"
    assert a.last_bail_ts == "2026-05-02T20:08:30Z"
    assert fp == "tracked_diff"


def test_dedup_same_reason_no_repush(tmp_path):
    """Same reason as already-pushed → silent."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T20:06:30Z"),
            _bail("2026-05-02T20:07:30Z"),
            _bail("2026-05-02T20:08:30Z"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint="tracked_diff",
    )
    assert actions == []
    # Fingerprint is preserved — we still hold the same dedup key.
    assert fp == "tracked_diff"


def test_new_reason_repushes_immediately(tmp_path):
    """Reason changed (different files dirty now) — re-push immediately."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T20:06:30Z", reason="new_reason"),
            _bail("2026-05-02T20:07:30Z", reason="new_reason"),
            _bail("2026-05-02T20:08:30Z", reason="new_reason"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint="tracked_diff",
    )
    assert len(actions) == 1
    assert actions[0].reason == "new_reason"
    assert fp == "new_reason"


def test_recovery_then_re_wedge_pushes_again(tmp_path):
    """A deploy resets, then a fresh wedge starts — must push again
    even though the reason was the original."""
    log_path = tmp_path / "log.jsonl"
    # Phase 1: 3 bails → push, fingerprint=tracked_diff.
    _write_log(
        log_path,
        [
            _bail("2026-05-02T19:00:00Z"),
            _bail("2026-05-02T19:01:00Z"),
            _bail("2026-05-02T19:02:00Z"),
        ],
    )
    actions1, fp1 = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert len(actions1) == 1
    assert fp1 == "tracked_diff"

    # Phase 2: deploy lands → fingerprint reset.
    _write_log(
        log_path,
        [
            _bail("2026-05-02T19:00:00Z"),
            _bail("2026-05-02T19:01:00Z"),
            _bail("2026-05-02T19:02:00Z"),
            _deploy("2026-05-02T19:03:00Z"),
        ],
    )
    actions2, fp2 = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=fp1,
    )
    assert actions2 == []
    assert fp2 is None  # reset

    # Phase 3: fresh wedge → push again, even though the reason matches
    # the historical one (the dedup fingerprint was reset).
    _write_log(
        log_path,
        [
            _bail("2026-05-02T19:00:00Z"),
            _bail("2026-05-02T19:01:00Z"),
            _bail("2026-05-02T19:02:00Z"),
            _deploy("2026-05-02T19:03:00Z"),
            _bail("2026-05-02T20:00:00Z"),
            _bail("2026-05-02T20:01:00Z"),
            _bail("2026-05-02T20:02:00Z"),
        ],
    )
    actions3, fp3 = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=fp2,
    )
    assert len(actions3) == 1
    assert actions3[0].reason == "tracked_diff"
    assert fp3 == "tracked_diff"


# ---------------------------------------------------------------------------
# Robustness
# ---------------------------------------------------------------------------


def test_malformed_lines_are_skipped(tmp_path):
    """Non-JSON lines in log.jsonl shouldn't crash — they're just
    skipped (matches otto.log.tail tolerance)."""
    log_path = tmp_path / "log.jsonl"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w") as f:
        f.write(json.dumps(_bail("2026-05-02T20:06:30Z")) + "\n")
        f.write("this is not json\n")
        f.write(json.dumps(_bail("2026-05-02T20:07:30Z")) + "\n")
        f.write("\n")
        f.write(json.dumps(_bail("2026-05-02T20:08:30Z")) + "\n")
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert len(actions) == 1
    assert fp == "tracked_diff"


def test_missing_reason_field_falls_back_to_unknown(tmp_path):
    """Bail entry without args.reason — rule defaults to 'unknown'
    rather than crashing."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            {
                "ts": "2026-05-02T20:06:30Z",
                "cmd": "vm.auto_update",
                "args": {},
                "result": "bailed",
                "by_pane": "wfm-auto-update",
                "wfm_pid": 1234,
            },
            {
                "ts": "2026-05-02T20:07:30Z",
                "cmd": "vm.auto_update",
                "args": {},
                "result": "bailed",
                "by_pane": "wfm-auto-update",
                "wfm_pid": 1234,
            },
            {
                "ts": "2026-05-02T20:08:30Z",
                "cmd": "vm.auto_update",
                "args": {},
                "result": "bailed",
                "by_pane": "wfm-auto-update",
                "wfm_pid": 1234,
            },
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path, previously_pushed_fingerprint=None,
    )
    assert len(actions) == 1
    assert actions[0].reason == "unknown"
    assert fp == "unknown"


def test_threshold_override(tmp_path):
    """Custom threshold — 2 bails enough."""
    log_path = tmp_path / "log.jsonl"
    _write_log(
        log_path,
        [
            _bail("2026-05-02T20:07:30Z"),
            _bail("2026-05-02T20:08:30Z"),
        ],
    )
    actions, fp = detect_auto_update_wedge.decide(
        log_path=log_path,
        threshold_consecutive_bails=2,
        previously_pushed_fingerprint=None,
    )
    assert len(actions) == 1
    assert actions[0].consecutive_bails == 2
