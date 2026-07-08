"""Tests for the recycle_idle rule (workspace#518)."""
from __future__ import annotations

import datetime
import os
import time

from otto.daemon.rules import recycle_idle


def _now_iso(offset_s: float = 0.0) -> str:
    """ISO-8601 timestamp at now + offset_s. Negative offset = in the past."""
    dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=offset_s)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _state(*, panes_extra=None, active=None):
    """Default 3-pane state with all slots idle. ``panes_extra`` merges per-slot
    fields (e.g. ``last_claude_session_uuid``, ``last_recycled_at``)."""
    panes_extra = panes_extra or {}
    panes = {}
    for slot in ("A", "B", "C"):
        record = {
            "iterm_session_uuid": f"U-{slot}",
            "name": f"wfm-worker-{slot}",
            # Default registered far in the past so registered_at fallback
            # alone wouldn't gate any test that expects "no recycle".
            "registered_at": _now_iso(offset_s=-86400),
        }
        record.update(panes_extra.get(slot, {}))
        panes[slot] = record
    return {
        "panes": panes,
        "active_workers": active or {"A": None, "B": None, "C": None},
    }


def _make_jsonl(dir_, uuid: str, age_seconds: float):
    p = dir_ / f"{uuid}.jsonl"
    p.write_text("{}\n")
    mtime = time.time() - age_seconds
    os.utime(p, (mtime, mtime))
    return p


def test_no_idle_panes_no_action(tmp_path):
    """Fresh registered_at on every slot → none are over threshold."""
    s = _state(panes_extra={
        "A": {"registered_at": _now_iso(offset_s=-30)},
        "B": {"registered_at": _now_iso(offset_s=-30)},
        "C": {"registered_at": _now_iso(offset_s=-30)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert actions == []


def test_idle_pane_emits_recycle_action(tmp_path):
    """Slot B has a JSONL aged 700s — past 600s threshold → fire."""
    _make_jsonl(tmp_path, "uB", 700)
    s = _state(panes_extra={
        "B": {"last_claude_session_uuid": "uB"},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    # Slot A and C also fall back to their (very old) registered_at, so they
    # also fire. We assert B is in the set rather than asserting len == 1.
    slots_recycled = {a.slot for a in actions}
    assert "B" in slots_recycled


def test_active_worker_skipped(tmp_path):
    """Slot with active_workers entry must never be recycled, regardless of
    JSONL age. This is the load-bearing safety invariant."""
    _make_jsonl(tmp_path, "uA", 7200)  # very stale, but slot is busy
    s = _state(
        panes_extra={"A": {"last_claude_session_uuid": "uA"}},
        active={
            "A": {"issue_num": 100, "claude_session_uuid": "uA"},
            "B": None, "C": None,
        },
    )
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert "A" not in {a.slot for a in actions}


def test_ghost_pane_skipped(tmp_path):
    """Pane not in live_uuids is a ghost — let detect_ghost handle it. We
    must not try to recycle a pane whose tmux session has disappeared."""
    s = _state(panes_extra={
        "A": {"registered_at": _now_iso(offset_s=-3600)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-B", "U-C"},  # A is ghost
        backend_kind="tmux",
    )
    assert "A" not in {a.slot for a in actions}


def test_under_threshold_skipped(tmp_path):
    """JSONL aged 300s with 600s threshold → no fire."""
    _make_jsonl(tmp_path, "uA", 300)
    s = _state(panes_extra={
        "A": {
            "last_claude_session_uuid": "uA",
            "registered_at": _now_iso(offset_s=-30),
        },
        "B": {"registered_at": _now_iso(offset_s=-30)},
        "C": {"registered_at": _now_iso(offset_s=-30)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert actions == []


def test_recently_recycled_skipped(tmp_path):
    """Cooldown via last_recycled_at: recycle within threshold ago → skip."""
    _make_jsonl(tmp_path, "uA", 7200)  # very stale JSONL...
    s = _state(panes_extra={
        "A": {
            "last_claude_session_uuid": "uA",
            # ...but recycled 60s ago, threshold is 600s → cooldown active
            "last_recycled_at": _now_iso(offset_s=-60),
        },
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert "A" not in {a.slot for a in actions}


def test_recycled_long_ago_re_emits(tmp_path):
    """If last_recycled_at is older than threshold, recycle can fire again."""
    _make_jsonl(tmp_path, "uA", 7200)
    s = _state(panes_extra={
        "A": {
            "last_claude_session_uuid": "uA",
            "last_recycled_at": _now_iso(offset_s=-1200),  # 20 min ago
        },
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert "A" in {a.slot for a in actions}


def test_no_jsonl_uses_registered_at_fallback(tmp_path):
    """Slot never dispatched → no last_claude_session_uuid → use registered_at.
    With registered_at 700s ago and 600s threshold, recycle fires."""
    s = _state(panes_extra={
        "A": {"registered_at": _now_iso(offset_s=-700)},
        "B": {"registered_at": _now_iso(offset_s=-30)},
        "C": {"registered_at": _now_iso(offset_s=-30)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert "A" in {a.slot for a in actions}


def test_missing_jsonl_falls_back_to_registered_at(tmp_path):
    """last_claude_session_uuid points to a file that doesn't exist (e.g. log
    rotation) — should fall back to registered_at instead of crashing."""
    s = _state(panes_extra={
        "A": {
            "last_claude_session_uuid": "uA-missing",
            "registered_at": _now_iso(offset_s=-30),  # fresh
        },
        "B": {"registered_at": _now_iso(offset_s=-30)},
        "C": {"registered_at": _now_iso(offset_s=-30)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    # registered_at fresh → no recycle
    assert actions == []


def test_iterm2_backend_no_actions(tmp_path):
    """Laptop iTerm2 backend is a no-op for v1; rule must emit zero actions
    even when slots would otherwise qualify."""
    _make_jsonl(tmp_path, "uA", 7200)
    s = _state(panes_extra={
        "A": {"last_claude_session_uuid": "uA"},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="iterm2",
    )
    assert actions == []


def test_no_backend_kind_no_actions(tmp_path):
    """When detect_backend() raised NoSupportedBackend upstream, tick.py
    passes backend_kind=None — rule must no-op."""
    _make_jsonl(tmp_path, "uA", 7200)
    s = _state(panes_extra={
        "A": {"last_claude_session_uuid": "uA"},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids=set(), backend_kind=None,
    )
    assert actions == []


def test_action_carries_idle_seconds(tmp_path):
    """The emitted action must include idle_seconds for the apply layer's
    audit-log entry. Use registered_at fallback for a precise expected value."""
    s = _state(panes_extra={
        "A": {"registered_at": _now_iso(offset_s=-650)},
        "B": {"registered_at": _now_iso(offset_s=-30)},
        "C": {"registered_at": _now_iso(offset_s=-30)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    a = next(a for a in actions if a.slot == "A")
    assert 600 <= a.idle_seconds <= 700


def test_multiple_idle_panes_all_emit(tmp_path):
    """If A, B, C are all idle past threshold, all three get actions in one
    tick. (Unlike dispatch_to_idle which caps at one.) Recycle is cheap and
    independent per-slot — no need to spread across ticks."""
    s = _state(panes_extra={
        "A": {"registered_at": _now_iso(offset_s=-700)},
        "B": {"registered_at": _now_iso(offset_s=-700)},
        "C": {"registered_at": _now_iso(offset_s=-700)},
    })
    actions = recycle_idle.decide(
        state=s, claude_dir=tmp_path, idle_threshold_seconds=600,
        live_uuids={"U-A", "U-B", "U-C"}, backend_kind="tmux",
    )
    assert {a.slot for a in actions} == {"A", "B", "C"}
