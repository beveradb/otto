"""Integration tests: tick_once against fixtured world."""
import json
from unittest.mock import MagicMock

import pytest

from otto import config, gh, log, state
from otto.backends import base as backend_base
from otto.commands import dispatch as dispatch_cmd
from otto.daemon import tick as tick_mod


@pytest.fixture
def fake_world(tmp_path, monkeypatch):
    """Fake state.json + gh + backend + claude --print, all isolated to tmp_path."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(config, "DAEMON_LOG_PATH", tmp_path / "daemon.jsonl")
    monkeypatch.setattr(config, "TRIAGE_DECISIONS_PATH", tmp_path / "triage.jsonl")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(config, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_cmd, "CLAUDE_PROJECT_DIR", claude_dir)

    # Templates
    templates = tmp_path / "templates"
    templates.mkdir()
    (templates / "kickoff.md").write_text("Slot {{slot}} on #{{issue_num}}")
    monkeypatch.setattr(dispatch_cmd, "KICKOFF_TEMPLATE", templates / "kickoff.md")
    monkeypatch.setattr(dispatch_cmd, "RUNTIME_DIR", tmp_path / "kickoffs")

    # state with one idle pane B and two busy A/C
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="U-M", name="m")
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="C")
    state.set_active_worker(s, "A", issue_num=500, issue_title="t", claude_session_uuid="uA")
    state.set_active_worker(s, "C", issue_num=501, issue_title="t", claude_session_uuid="uC")
    s["daemon_enabled"] = True
    state.save_atomic(s)

    # Fake gh — return canned data based on labels filter
    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            return [{
                "number": 600,
                "labels": [
                    {"name": "otto:state:backlog"},
                    {"name": "otto:priority:p2"},
                    {"name": "otto:assignee:alice"},
                ],
                "createdAt": "2026-04-26T00:00:00Z",
            }]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "t", "body": "## Brief\nb", "state": "OPEN",
        "labels": [
            {"name": "otto:state:backlog"},
            {"name": "otto:assignee:alice"},
        ],
        "comments": [],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)

    # Backend that reports A,B,C,M as live
    backend = MagicMock()
    backend.live_session_uuids = MagicMock(return_value={"U-M", "U-A", "U-B", "U-C"})
    backend.send_text = MagicMock()
    backend.focus_pane = MagicMock()
    backend.submit_return = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)
    # Force iterm path in detect_backend
    monkeypatch.setenv("ITERM_SESSION_ID", "U-M")
    monkeypatch.setattr(dispatch_cmd, "_capture_claude_session_uuid", lambda *a, **k: "fake-uuid")
    # Issue #91: dispatch's /clear is strict-blocking. Mock to succeed for
    # tick tests that exercise the full flow without a real worker pane.
    monkeypatch.setattr(dispatch_cmd, "_clear_pane_and_wait", lambda **kw: True)

    return tmp_path


def test_full_tick_dispatches_to_idle_b(fake_world):
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert entry["paused"] is False
    assert entry["action_count"] == 1
    assert any(
        a.get("type") == "dispatch" and a.get("slot") == "B"
        for a in entry["actions"]
    )
    s = state.load()
    assert s["active_workers"]["B"] is not None
    assert s["active_workers"]["B"]["issue_num"] == 600


def test_tick_releases_closed_slot_then_dispatches(fake_world, monkeypatch):
    """Workspace#1119: a slot pointing at a CLOSED issue is freed by
    release_closed_slot AND the freed slot can claim a backlog item in
    the SAME tick because the new rule runs before dispatch_to_idle.

    fake_world seeds slot A on issue 500, slot C on 501, slot B idle. We
    replace A's active worker with a stale entry pointing at issue 999,
    teach gh.issue_view that 999 is CLOSED, and assert:
      1. action list carries a release-closed-slot for A
      2. runtime/log.jsonl has the structured release entry
      3. slot A is either freed OR holds the backlog #600 dispatched
         in the same tick (dispatch_to_idle runs after the release rule)
    """
    s = state.load()
    s["active_workers"]["A"] = {
        "issue_num": 999,
        "claude_session_uuid": "uA",
        "started_at": "2026-05-13T00:00:00Z",
    }
    state.save_atomic(s)

    def _issue_view(num, *, repo, fields=("body", "title", "labels", "state")):
        if num == 999:
            return {"state": "CLOSED", "closedAt": "2026-05-13T22:16:52Z"}
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [
                {"name": "otto:state:backlog"},
                {"name": "otto:assignee:alice"},
            ],
            "comments": [],
        }
    monkeypatch.setattr(gh, "issue_view", _issue_view)

    from otto.commands import archive_and_clear as archive_mod
    monkeypatch.setattr(archive_mod, "archive_and_clear",
                        lambda **kw: {"archive_status": "skipped",
                                      "clear_status": "skipped",
                                      "gcs_jsonl_uri": None,
                                      "release_path": kw["release_path"],
                                      "slot": kw["slot"], "issue_num": 999})

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    release_actions = [
        a for a in entry["actions"]
        if a.get("type") == "release-closed-slot"
    ]
    assert len(release_actions) == 1, entry["actions"]
    assert release_actions[0]["slot"] == "A"
    assert release_actions[0]["closed_issue_num"] == 999

    s_after = state.load()
    a_worker = s_after["active_workers"]["A"]
    # Slot A is either idle (freed, awaiting next tick) or already holds
    # the backlog #600 (dispatch_to_idle ran in the same tick).
    assert a_worker is None or a_worker["issue_num"] == 600

    # runtime/log.jsonl carries the structured release record.
    log_lines = (fake_world / "log.jsonl").read_text().strip().splitlines()
    entries = [json.loads(line) for line in log_lines]
    release_entries = [
        e for e in entries if e["cmd"] == "daemon.release-closed-slot"
    ]
    assert len(release_entries) == 1
    rel = release_entries[0]
    assert rel["args"]["slot"] == "A"
    assert rel["args"]["closed_issue_num"] == 999
    assert rel["args"]["closed_at"] == "2026-05-13T22:16:52Z"
    assert rel["args"]["elapsed_since_close_s"] >= 0


def test_tick_releases_idle_slot_in_terminal_state(fake_world, monkeypatch):
    """Workspace#1222: slot bound to an OPEN issue carrying one of the
    three otto:state:* terminal labels, with a JSONL idle past the
    configured threshold, is released by
    ``release_idle_in_terminal_state``.

    Mirrors test_tick_releases_closed_slot_then_dispatches but exercises
    the OPEN+terminal path on each of the three labels parametrically.
    """
    import json as _json
    import os
    import time

    # Force a very low threshold to keep the test fast.
    monkeypatch.setenv("OTTO_TERMINAL_STATE_IDLE_RELEASE_SECONDS", "30")

    for terminal_label in (
        "otto:state:awaiting-input",
        "otto:state:triage-blocked",
        "otto:state:done",
    ):
        # Re-seed slot A bound to a fresh issue per iteration.
        s = state.load()
        s["active_workers"]["A"] = {
            "issue_num": 5500,
            "claude_session_uuid": "uA-stuck",
            "started_at": "2026-05-20T19:00:00Z",
        }
        s["panes"]["A"]["last_claude_session_uuid"] = "uA-stuck"
        state.save_atomic(s)

        # JSONL with stale mtime — well past 30s threshold.
        jsonl = fake_world / "claude" / "uA-stuck.jsonl"
        jsonl.write_text("{}\n")
        stale = time.time() - 600
        os.utime(jsonl, (stale, stale))

        def _issue_view(num, *, repo, fields=("body", "title", "labels", "state")):
            if num == 5500:
                return {
                    "state": "OPEN",
                    "closedAt": None,
                    "labels": [{"name": terminal_label}],
                }
            return {
                "title": "t", "body": "## Brief\nb", "state": "OPEN",
                "labels": [
                    {"name": "otto:state:backlog"},
                    {"name": "otto:assignee:alice"},
                ],
                "comments": [],
            }
        monkeypatch.setattr(gh, "issue_view", _issue_view)

        from otto.commands import archive_and_clear as archive_mod
        monkeypatch.setattr(
            archive_mod, "archive_and_clear",
            lambda **kw: {
                "archive_status": "skipped",
                "clear_status": "skipped",
                "gcs_jsonl_uri": None,
                "release_path": kw["release_path"],
                "slot": kw["slot"],
                "issue_num": 5500,
            },
        )

        entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

        release_actions = [
            a for a in entry["actions"]
            if a.get("type") == "release-idle-in-terminal-state"
        ]
        assert len(release_actions) == 1, (
            f"expected one release-idle-in-terminal-state for "
            f"{terminal_label!r}; got {entry['actions']}"
        )
        rel = release_actions[0]
        assert rel["slot"] == "A"
        assert rel["issue_num"] == 5500
        assert rel["terminal_label"] == terminal_label
        assert rel["idle_seconds"] >= 30

        # Slot A is either freed (None) or holds the backlog #600 already
        # picked up by dispatch_to_idle in this same tick.
        s_after = state.load()
        a_worker = s_after["active_workers"]["A"]
        assert a_worker is None or a_worker["issue_num"] == 600

        # log.jsonl carries the structured release record.
        log_lines = (fake_world / "log.jsonl").read_text().strip().splitlines()
        entries = [_json.loads(line) for line in log_lines]
        release_entries = [
            e for e in entries
            if e["cmd"] == "daemon.release-idle-in-terminal-state"
            and e["args"].get("terminal_label") == terminal_label
        ]
        assert len(release_entries) == 1
        assert release_entries[0]["args"]["slot"] == "A"
        assert release_entries[0]["args"]["issue_num"] == 5500
        assert release_entries[0]["args"]["idle_seconds"] >= 30


def test_tick_does_not_release_open_non_terminal_slot(fake_world, monkeypatch):
    """Workspace#1222: a slot bound to an OPEN issue WITHOUT a terminal
    label (e.g. otto:state:in-progress, which is the normal case) is NOT
    released, even if the JSONL is idle."""
    import os
    import time

    monkeypatch.setenv("OTTO_TERMINAL_STATE_IDLE_RELEASE_SECONDS", "30")

    s = state.load()
    s["active_workers"]["A"] = {
        "issue_num": 5500,
        "claude_session_uuid": "uA-running",
        "started_at": "2026-05-20T19:00:00Z",
    }
    s["panes"]["A"]["last_claude_session_uuid"] = "uA-running"
    state.save_atomic(s)

    jsonl = fake_world / "claude" / "uA-running.jsonl"
    jsonl.write_text("{}\n")
    stale = time.time() - 600
    os.utime(jsonl, (stale, stale))

    def _issue_view(num, *, repo, fields=("body", "title", "labels", "state")):
        if num == 5500:
            return {
                "state": "OPEN",
                "closedAt": None,
                "labels": [{"name": "otto:state:in-progress"}],
            }
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [
                {"name": "otto:state:backlog"},
                {"name": "otto:assignee:alice"},
            ],
            "comments": [],
        }
    monkeypatch.setattr(gh, "issue_view", _issue_view)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    release_actions = [
        a for a in entry["actions"]
        if a.get("type") == "release-idle-in-terminal-state"
    ]
    assert release_actions == [], (
        "in-progress label is not terminal; rule must not fire"
    )

    # Slot A still bound to #5500.
    s_after = state.load()
    assert s_after["active_workers"]["A"]["issue_num"] == 5500


def test_paused_tick_no_action(fake_world):
    s = state.load()
    s["daemon_enabled"] = False
    state.save_atomic(s)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert entry["paused"] is True
    assert entry["action_count"] == 0


def test_tick_log_appends(fake_world):
    log_path = fake_world / "daemon.jsonl"
    tick_mod.tick_once(log_path=log_path)
    tick_mod.tick_once(log_path=log_path)
    lines = log_path.read_text().strip().splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["tick_num"] == 2


def test_dispatch_disabled_via_env(fake_world, monkeypatch):
    monkeypatch.setenv("OTTO_DAEMON_DISPATCH_ENABLED", "false")
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    # Should not dispatch even though slot B is idle and #600 is in backlog
    assert not any(a.get("type") == "dispatch" for a in entry["actions"])


def test_tick_emits_checkpoint_action_for_overloaded_idle_worker(
    fake_world, monkeypatch,
):
    """Issue #70 — when an active worker's JSONL shows ctx_pct above threshold
    and pane state is idle, the tick emits a CheckpointAction. We mock the
    apply layer to avoid actually rotating, and just assert the action lands
    in the journal."""
    import json as _json
    from otto.daemon import apply as apply_mod

    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    monkeypatch.setenv("OTTO_CONTEXT_MAX_TOKENS", "1000000")

    # Write a JSONL for slot A with ctx ≥ 80 % AND end_turn so pane_state
    # classifies the pane as idle.
    claude_dir = fake_world / "claude"
    jsonl = claude_dir / "uA.jsonl"
    jsonl.write_text(_json.dumps({
        "type": "assistant",
        "message": {
            "model": "claude-opus-4-7",
            "stop_reason": "end_turn",
            "usage": {
                "input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 850_000,
                "output_tokens": 0,
            },
            "content": [{"type": "text", "text": "done"}],
        },
    }) + "\n")
    # Make mtime stale so pane_state sees end_turn (not running-by-recency).
    import os, time
    stale = time.time() - 600
    os.utime(jsonl, (stale, stale))

    # Stub out apply_checkpoint so we don't actually run the rotation.
    captured: list = []
    monkeypatch.setattr(apply_mod, "apply_checkpoint", lambda a: captured.append(a) or {"status": "ok"})
    apply_mod._DISPATCH_TABLE[apply_mod.CheckpointAction] = apply_mod.apply_checkpoint

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    actions = entry.get("actions") or []
    checkpoints = [a for a in actions if a.get("type") == "checkpoint"]
    assert len(checkpoints) == 1
    assert checkpoints[0]["slot"] == "A"
    assert checkpoints[0]["issue"] == 500
    assert len(captured) == 1


def test_daemon_dispatches_any_escalation(fake_world, monkeypatch):
    """Issue #72 regression (Plan A multi-VM update): a worker-escalation
    stamped otto:assignee:any must be picked up by the default VM's
    auto-dispatch. The daemon must NOT pre-filter the GH query by assignee
    label — fetch by state, then post-filter by config.assignee_scope().
    """
    from otto import gh

    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        assert "otto:assignee:alice" not in labels_t, (
            "regression: daemon is hard-filtering by assignee:alice again "
            "and will miss worker-escalations"
        )
        if "otto:state:backlog" in labels_t:
            return [{
                "number": 999,
                "labels": [
                    {"name": "otto:state:backlog"},
                    {"name": "otto:priority:p1"},
                    {"name": "otto:assignee:any"},
                    {"name": "otto:source:worker-escalation"},
                ],
                "createdAt": "2026-04-26T00:00:00Z",
            }]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert any(
        a.get("type") == "dispatch" and a.get("issue") == 999
        for a in entry["actions"]
    ), f"daemon failed to dispatch the any-assigned escalation; actions={entry['actions']}"


def test_escalate_output_is_dispatchable_by_default_vm(fake_world, monkeypatch):
    """workspace#703 regression: the labels ``otto escalate`` produces must
    survive the daemon's dispatch-scope filter on a default VM.

    This is the producer↔consumer contract. The pre-existing
    ``test_daemon_dispatches_any_escalation`` covers the daemon side
    (hardcoded ``:any`` labels → dispatch); ``test_escalate_confirm_new_creates_issue``
    covers the escalate side (labels include ``:any``). This test wires both
    together end-to-end so a future regression on either side fails CI.

    Reference incident: 2026-05-01 — escalate.py:107 was missed in the
    Plan A multi-VM migration (workspace#663) and kept stamping
    ``:unassigned``. Four worker escalations (#691/#692/#698/#699) were
    silently invisible to the dispatcher for ~16h.
    """
    from otto import gh
    from otto.commands import escalate as escalate_mod

    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")

    captured: dict = {}

    def fake_create(**kw):
        captured.update(kw)
        return "https://github.com/x/y/issues/703"

    monkeypatch.setattr(gh, "issue_create", fake_create)

    escalate_mod.escalate(
        duplicate_of=None,
        confirm_new=True,
        title="dispatchable?",
        body="b",
        repos=["workspace"],
        priority="p2",
        dedup_checked="",
        dedup_rationale="",
        note=None,
        by_pane="A",
    )

    escalation_labels = [{"name": n} for n in captured["labels"]]

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            return [{
                "number": 703,
                "labels": escalation_labels,
                "createdAt": "2026-05-01T16:55:00Z",
            }]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert any(
        a.get("type") == "dispatch" and a.get("issue") == 703
        for a in entry["actions"]
    ), (
        f"daemon failed to dispatch a freshly-escalated issue; this means "
        f"escalate's labels {captured['labels']!r} fall outside the default "
        f"VM's dispatch scope ({{engineer, 'any'}}). actions={entry['actions']}"
    )


def test_daemon_skips_peer_engineer_assignee(fake_world, monkeypatch):
    """Plan A multi-VM: alice's default VM must not pick up bob's queue.
    Dispatch scope on a default VM is (engineer, "any") — peers are skipped.
    """
    from otto import gh

    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            return [{
                "number": 888,
                "labels": [
                    {"name": "otto:state:backlog"},
                    {"name": "otto:priority:p1"},
                    {"name": "otto:assignee:bob"},
                ],
                "createdAt": "2026-04-26T00:00:00Z",
            }]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert not any(a.get("type") == "dispatch" for a in entry["actions"]), (
        "regression: alice's default VM picked up a bob-assigned issue"
    )


def test_daemon_non_default_vm_excludes_any(fake_world, monkeypatch):
    """Plan A multi-VM: a non-default VM (OTTO_DEFAULT_VM=false) does NOT
    resolve otto:assignee:any — that's the default VM's responsibility.
    Bob's VM only picks up bob's own queue.
    """
    from otto import gh

    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "false")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            return [
                {
                    "number": 777,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:priority:p1"},
                        {"name": "otto:assignee:any"},
                    ],
                    "createdAt": "2026-04-26T00:00:00Z",
                },
                {
                    "number": 778,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:priority:p1"},
                        {"name": "otto:assignee:bob"},
                    ],
                    "createdAt": "2026-04-26T00:00:00Z",
                },
            ]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    dispatched = {a.get("issue") for a in entry["actions"] if a.get("type") == "dispatch"}
    assert 777 not in dispatched, "non-default VM picked up an :any issue"
    assert 778 in dispatched, "non-default VM failed to pick up its own engineer's issue"


def test_daemon_default_vm_dispatches_engineer_plus_any(fake_world, monkeypatch):
    """Plan A multi-VM: default VM picks up its own engineer's queue AND :any."""
    from otto import gh

    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            return [
                {
                    "number": 600,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:priority:p2"},
                        {"name": "otto:assignee:alice"},
                    ],
                    "createdAt": "2026-04-26T00:00:00Z",
                },
                {
                    "number": 601,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:priority:p1"},
                        {"name": "otto:assignee:any"},
                    ],
                    "createdAt": "2026-04-26T00:00:00Z",
                },
            ]
        return []

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    dispatched = {a.get("issue") for a in entry["actions"] if a.get("type") == "dispatch"}
    # Only one slot is idle in the fixture (B), so only one issue dispatches.
    # The higher-priority one (601, p1) wins — proving :any is in scope and
    # the priority sort picked it ahead of the alice-assigned p2.
    assert 601 in dispatched, "default VM did not pick up the :any issue"


def test_recycle_idle_emits_action_for_long_idle_slot(fake_world, monkeypatch):
    """Workspace#518 — slot B is idle and B's pane registered_at is far enough
    in the past that it crosses the 60s test threshold. The recycle rule
    fires; we mock the apply handler so we don't actually try to kill claude
    in the test environment."""
    import datetime
    from otto.daemon import apply as apply_mod

    # Switch the test backend to advertise tmux kind so the rule's gate
    # (backend_kind == "tmux") allows it through.
    from otto.backends import base as backend_base
    backend = MagicMock()
    backend.kind = "tmux"
    backend.live_session_uuids = MagicMock(
        return_value={"U-M", "U-A", "U-B", "U-C"},
    )
    backend.send_text = MagicMock()
    backend.focus_pane = MagicMock()
    backend.submit_return = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)
    monkeypatch.setattr(backend_base, "_tmux_backend_factory", lambda: backend)

    # Tighten the threshold so the test doesn't have to age JSONLs by 10min.
    monkeypatch.setenv("OTTO_WORKER_IDLE_RECYCLE_SECONDS", "60")

    # Backdate B's registered_at to 120s ago (no JSONL → falls back to
    # registered_at as the activity signal).
    s = state.load()
    backdate = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(seconds=120)
    ).isoformat(timespec="seconds").replace("+00:00", "Z")
    s["panes"]["B"]["registered_at"] = backdate
    state.save_atomic(s)

    captured: list = []
    monkeypatch.setattr(
        apply_mod, "apply_recycle_idle_worker",
        lambda a: captured.append(a) or {"status": "ok", "exit_method": "test"},
    )
    apply_mod._DISPATCH_TABLE[apply_mod.RecycleIdleWorkerAction] = (
        apply_mod.apply_recycle_idle_worker
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    recycles = [
        a for a in entry["actions"] if a.get("type") == "recycle-idle-worker"
    ]
    assert len(recycles) == 1, (
        f"expected one recycle-idle-worker action; got {entry['actions']}"
    )
    assert recycles[0]["slot"] == "B"
    assert recycles[0]["idle_seconds"] >= 60
    assert len(captured) == 1


def test_ghost_pane_b_no_dispatch(fake_world, monkeypatch):
    """If B's UUID isn't in live set, don't dispatch to it."""
    from otto.backends import base as backend_base
    backend = MagicMock()
    # B is missing from live set → ghost
    backend.live_session_uuids = MagicMock(return_value={"U-M", "U-A", "U-C"})
    backend.send_text = MagicMock()
    backend.focus_pane = MagicMock()
    backend.submit_return = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert not any(a.get("type") == "dispatch" for a in entry["actions"])
    # B is idle (active_workers[B] is None), so no ghost-pushbullet either
    assert not any(a.get("type") == "ghost-pushbullet" for a in entry["actions"])


# ---------------------------------------------------------------------------
# Issue #122: stuck-pane dedup over multiple ticks
# ---------------------------------------------------------------------------


def test_stuck_dedup_persists_across_ticks(fake_world, monkeypatch):
    """Workspace#106 reproducer: a worker silent past threshold for 5 consecutive
    ticks produces ONE stuck-pushbullet action (tick 1) then suppressed
    no-action ticks 2-5. The journal records ``stuck_panes`` so the next tick
    can recognise the fingerprint as already-pushed.
    """
    import os as _os
    import time as _time

    # Slot A's transcript is 45 minutes old → past the 30-min default threshold.
    claude_dir = fake_world / "claude"
    jsonl = claude_dir / "uA.jsonl"
    jsonl.write_text("{}\n")
    stale = _time.time() - 60 * 45
    _os.utime(jsonl, (stale, stale))

    log_path = fake_world / "daemon.jsonl"

    # Tick 1 — fires.
    e1 = tick_mod.tick_once(log_path=log_path)
    stuck1 = [a for a in e1["actions"] if a.get("type") == "stuck-pushbullet"]
    assert len(stuck1) == 1
    assert stuck1[0]["fingerprint"] == "A:500"
    assert e1["stuck_panes"] == ["A:500"]

    # Ticks 2-5 — same fingerprint, suppressed at the rule level.
    for _ in range(4):
        e = tick_mod.tick_once(log_path=log_path)
        stuck = [a for a in e["actions"] if a.get("type") == "stuck-pushbullet"]
        assert stuck == []
        assert e["stuck_panes"] == ["A:500"]


def test_stuck_dedup_prunes_when_worker_recovers(fake_world, monkeypatch):
    """If the worker emits text (transcript fresh again), the stuck fingerprint
    drops out of ``stuck_panes`` — so a *future* re-stuck event would push again.
    """
    import os as _os
    import time as _time

    claude_dir = fake_world / "claude"
    jsonl = claude_dir / "uA.jsonl"
    jsonl.write_text("{}\n")
    stale = _time.time() - 60 * 45
    _os.utime(jsonl, (stale, stale))

    log_path = fake_world / "daemon.jsonl"
    e1 = tick_mod.tick_once(log_path=log_path)
    assert e1["stuck_panes"] == ["A:500"]

    # Worker emits a message — bump mtime to "now" (fresh).
    fresh = _time.time()
    _os.utime(jsonl, (fresh, fresh))

    e2 = tick_mod.tick_once(log_path=log_path)
    assert e2["stuck_panes"] == []  # fingerprint pruned from current set


# ---------------------------------------------------------------------------
# workspace#207: autonomy review checkpoint exemption
# ---------------------------------------------------------------------------


def test_awaiting_review_slots_helper_returns_paused_slots(fake_world, monkeypatch):
    """`_awaiting_review_slots` reads autonomy off each active worker's issue
    and returns the slots whose level pauses the worker for review.
    """
    from otto import gh

    def fake_issue_view(num, **kw):
        if num == 500:
            return {"labels": [
                {"name": "otto:state:in-progress"},
                {"name": "otto:autonomy:pr-review-required"},
            ]}
        if num == 501:
            return {"labels": [
                {"name": "otto:state:in-progress"},
                {"name": "otto:autonomy:full"},
            ]}
        return {"labels": []}
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)

    s = state.load()
    assert tick_mod._awaiting_review_slots(s) == {"A"}


def test_awaiting_review_slots_helper_handles_no_label(fake_world, monkeypatch):
    """A worker on an issue with no autonomy label is NOT exempt — back-compat
    path. Same as 'full': normal stuck-detection applies.
    """
    from otto import gh

    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {"labels": [
        {"name": "otto:state:in-progress"},
    ]})

    s = state.load()
    assert tick_mod._awaiting_review_slots(s) == set()


def test_awaiting_review_slots_helper_tolerates_gh_errors(fake_world, monkeypatch):
    """If `gh issue view` blows up, the helper returns the slot OUT of the
    set so stuck-detection still fires. Better one false push than silent
    loss of oversight when GH itself is misbehaving."""
    from otto import gh

    def boom(num, **kw):
        raise gh.GhError("simulated network error")
    monkeypatch.setattr(gh, "issue_view", boom)

    s = state.load()
    assert tick_mod._awaiting_review_slots(s) == set()


def test_paused_worker_does_not_trip_stuck_pushbullet(fake_world, monkeypatch):
    """Full integration: a worker silent for 45 min on a pr-review-required
    issue produces ZERO stuck-Pushbullet actions through the tick.
    """
    import os as _os
    import time as _time
    from otto import gh

    claude_dir = fake_world / "claude"
    jsonl = claude_dir / "uA.jsonl"
    jsonl.write_text("{}\n")
    stale = _time.time() - 60 * 45
    _os.utime(jsonl, (stale, stale))

    def fake_issue_view(num, **kw):
        if num == 500:
            return {
                "title": "x", "body": "## Brief\nb", "state": "OPEN",
                "comments": [],
                "labels": [
                    {"name": "otto:state:in-progress"},
                    {"name": "otto:autonomy:pr-review-required"},
                ],
            }
        return {
            "title": "x", "body": "## Brief\nb", "state": "OPEN",
            "comments": [],
            "labels": [{"name": "otto:state:in-progress"}],
        }
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)

    log_path = fake_world / "daemon.jsonl"
    entry = tick_mod.tick_once(log_path=log_path)

    stuck = [a for a in entry["actions"] if a.get("type") == "stuck-pushbullet"]
    assert stuck == [], f"expected no stuck-pushbullet for paused worker, got {stuck}"
    assert "A:500" not in entry["stuck_panes"], (
        "paused slot must NOT enter stuck_panes — otherwise the dedup gate "
        "would suppress the FIRST real push after the worker resumes"
    )


# ---------------------------------------------------------------------------
# Issue #211 — archive-deferred backstop, full-tick integration
# ---------------------------------------------------------------------------


def test_tick_picks_up_deferred_sidecar_and_marks_ok(fake_world, monkeypatch):
    """Seed a deferred sidecar in fake_world's runtime dir, mock GCS to
    succeed, and assert: (a) action ran, (b) sidecar rewritten to
    archive_status: ok, (c) audit-log entry for archive-and-clear-backstop."""
    from otto.commands import archive_and_clear as archive_mod

    # Seed a transcript file the retry can upload.
    (fake_world / "claude" / "uX.jsonl").write_text("hello\n")

    # Seed the deferred sidecar.
    sidecar = fake_world / "archive-77-A-2026-04-28T10-00-00Z.metadata.json"
    sidecar.write_text(json.dumps({
        "schema_version": "1",
        "issue_num": 77,
        "slot": "A",
        "claude_session_uuid": "uX",
        "dispatch_at": "2026-04-28T10:00:00Z",
        "archive_status": "deferred",
        "archive_attempts_backstop": 0,
        "archive_first_deferred_at": "2026-04-28T10:00:00Z",
        "archive_next_attempt_at": "2020-01-01T00:00:00Z",  # past → due
        "archive_last_error": "first: x | second: y",
        "archive_gcs_jsonl_uri":
            "gs://otto-archive/2026/04/28/77-A-2026-04-28T10-00-00Z.jsonl",
        "archive_gcs_metadata_uri":
            "gs://otto-archive/2026/04/28/77-A-2026-04-28T10-00-00Z.metadata.json",
    }) + "\n")

    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(archive_mod, "_safe_push", lambda **kw: None)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert entry["paused"] is False

    # An archive-retry action should have fired.
    archive_actions = [a for a in entry["actions"] if a.get("type") == "archive-retry"]
    assert len(archive_actions) == 1
    assert archive_actions[0]["issue"] == 77
    assert archive_actions[0]["slot"] == "A"
    assert archive_actions[0]["attempt"] == 1
    assert archive_actions[0]["result"]["archive_status"] == "ok"

    # Sidecar on disk should now be in terminal-ok state.
    on_disk = json.loads(sidecar.read_text())
    assert on_disk["archive_status"] == "ok"
    assert on_disk["archive_attempts_backstop"] == 1


def test_tick_skips_terminal_sidecars(fake_world, monkeypatch):
    """Files in archive_status: ok or abandoned must not produce actions
    on subsequent ticks — the rule's terminal-state filter."""
    from otto.commands import archive_and_clear as archive_mod

    (fake_world / "archive-77-A-2026-04-28T10-00-00Z.metadata.json").write_text(
        json.dumps({"slot": "A", "issue_num": 77, "archive_status": "ok"})
    )
    (fake_world / "archive-78-A-2026-04-28T10-00-00Z.metadata.json").write_text(
        json.dumps({"slot": "A", "issue_num": 78, "archive_status": "abandoned"})
    )
    cp_calls = []
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: cp_calls.append(kw) or (True, None),
    )

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    archive_actions = [a for a in entry["actions"] if a.get("type") == "archive-retry"]
    assert archive_actions == []
    assert cp_calls == []  # no upload attempted at all


# ---------------------------------------------------------------------------
# workspace#436 — content-block detection wired into tick_once
# ---------------------------------------------------------------------------


_BLOCKED_PANE = """\
some output earlier in the session

╭─────────────────────────────────────────────╮
│  Auto-update failed                         │
│                                             │
│  Press Esc to dismiss.                      │
╰─────────────────────────────────────────────╯
"""

_PERMISSION_BLOCKED_PANE = """\
prior tool output

╭─ Bash command ─────────────────────────────────╮
│                                                │
│  gcloud firestore documents read ...           │
│                                                │
│ ❯ 1. Yes                                       │
│   2. Yes, and don't ask again                  │
│   3. No, and tell Claude what to do (esc)      │
│                                                │
╰────────────────────────────────────────────────╯
"""


def _stale_jsonl(claude_dir, uuid: str, age_s: float):
    """Materialise a JSONL whose mtime is age_s seconds in the past."""
    import os, time
    p = claude_dir / f"{uuid}.jsonl"
    p.write_text("{}\n")
    mtime = time.time() - age_s
    os.utime(p, (mtime, mtime))
    return p


def test_tick_emits_auto_resolve_for_auto_update_modal(fake_world, monkeypatch):
    """Workspace#436 + workspace#859 — a worker whose JSONL is stale AND
    whose pane shows the auto-update modal must trigger an
    AutoResolveContentBlockAction. With the workspace#859 activity gate
    the auto-resolve emission is deferred by one tick: tick 1 records the
    overlay, tick 2 confirms persistence (same pane fingerprint) and
    fires the keystroke. The journal entry's content_blocks list must
    include the fingerprint on both ticks."""
    # A's JSONL is stale → eligible for content_block check
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 600)  # 10 min ago

    # Backend's read_contents returns the modal text for U-A
    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _BLOCKED_PANE if u == "U-A" else ""
    ))
    backend.send_key = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    # Don't actually fire pushes
    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: None)

    log_path = fake_world / "daemon.jsonl"

    # Tick 1 — fresh detection, no auto-resolve yet (activity gate).
    entry1 = tick_mod.tick_once(log_path=log_path)
    assert any(
        ":auto-update-modal:" in fp for fp in entry1.get("content_blocks", [])
    ), entry1.get("content_blocks")
    auto1 = [a for a in entry1["actions"] if a.get("type") == "auto-resolve-content-block"]
    assert auto1 == [], entry1["actions"]
    backend.send_key.assert_not_called()

    # Tick 2 — overlay persisted with same fingerprint → emit + apply.
    entry2 = tick_mod.tick_once(log_path=log_path)
    assert any(
        ":auto-update-modal:" in fp for fp in entry2.get("content_blocks", [])
    ), entry2.get("content_blocks")
    auto2 = [a for a in entry2["actions"] if a.get("type") == "auto-resolve-content-block"]
    assert len(auto2) == 1, entry2["actions"]
    assert auto2[0]["safe_keystroke"] == "Escape"
    backend.send_key.assert_called_once_with("U-A", "Escape")


def test_tick_emits_pushbullet_for_permission_classifier(fake_world, monkeypatch):
    """Workspace#436 — permission classifier (no built-in safe response)
    surfaces as a ContentBlockPushbulletAction; the journal entry carries
    the fingerprint so the manager check-in flips to ATTENTION."""
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 600)

    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _PERMISSION_BLOCKED_PANE if u == "U-A" else ""
    ))
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    push_calls = []
    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: push_calls.append(kw))

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # Fingerprint must appear in the journal
    assert any(
        ":permission-classifier:" in fp for fp in entry.get("content_blocks", [])
    ), entry.get("content_blocks")

    # And a Pushbullet must have been emitted
    assert len(push_calls) == 1, push_calls
    assert "permission-classifier" in push_calls[0]["title"]
    assert push_calls[0]["reason"] == push_cmd.PushReason.HUMAN_INPUT_REQUIRED


def test_tick_content_block_dedup_across_ticks(fake_world, monkeypatch):
    """Workspace#436 + workspace#859 — same auto-update modal across
    consecutive ticks fires AutoResolve exactly ONCE per fingerprint.
    With the workspace#859 activity gate: tick 1 defers, tick 2 fires
    (the activity-gated emission), tick 3 dedups.
    """
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 600)
    _stale_jsonl(claude_dir, "uC", 600)

    backend = backend_base._iterm2_backend_factory()
    # Only A is blocked; C is clean so we don't double-trigger.
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _BLOCKED_PANE if u == "U-A" else "  end of turn.\n"
    ))
    backend.send_key = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: None)

    log_path = fake_world / "daemon.jsonl"
    entry1 = tick_mod.tick_once(log_path=log_path)
    entry2 = tick_mod.tick_once(log_path=log_path)
    entry3 = tick_mod.tick_once(log_path=log_path)

    auto1 = [a for a in entry1["actions"] if a.get("type") == "auto-resolve-content-block"]
    auto2 = [a for a in entry2["actions"] if a.get("type") == "auto-resolve-content-block"]
    auto3 = [a for a in entry3["actions"] if a.get("type") == "auto-resolve-content-block"]
    # Tick 1: deferred (activity gate). Tick 2: emit. Tick 3: dedup.
    assert auto1 == []
    assert len(auto2) == 1
    assert auto3 == []
    # All three ticks must still carry the fingerprint in content_blocks
    # (the overlay is held the whole time).
    assert entry1["content_blocks"] == entry2["content_blocks"] == entry3["content_blocks"]


def test_paused_tick_preserves_content_blocks(fake_world, monkeypatch):
    """Workspace#436 — when daemon is paused, the next tick's journal
    must preserve content_blocks (so unpause doesn't re-fire)."""
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 600)
    _stale_jsonl(claude_dir, "uC", 600)
    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _BLOCKED_PANE if u == "U-A" else "  end of turn.\n"
    ))
    backend.send_key = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)
    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: None)

    log_path = fake_world / "daemon.jsonl"
    entry1 = tick_mod.tick_once(log_path=log_path)
    assert entry1["content_blocks"]

    # Pause and tick again
    s = state.load()
    s["daemon_enabled"] = False
    state.save_atomic(s)
    entry2 = tick_mod.tick_once(log_path=log_path)
    assert entry2["paused"] is True
    assert entry2["content_blocks"] == entry1["content_blocks"]



def test_dispatch_paused_skips_dispatch_but_keeps_ticking(fake_world):
    """workspace#559 — ``dispatch_paused=True`` short-circuits
    ``dispatch_to_idle.decide()`` while leaving the rest of the tick alive.
    Distinct from ``daemon_enabled=False`` which no-ops the entire tick.

    Sets the flag, runs a tick, asserts no dispatch action lands but the
    journal entry is otherwise complete (paused field NOT set, since the
    daemon as a whole is still running).
    """
    s = state.load()
    s["dispatch_paused"] = True
    s["dispatch_paused_at"] = "2026-04-30T03:50:00Z"
    s["dispatch_paused_by"] = "alice@example.com"
    state.save_atomic(s)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    # No dispatch action even though slot B is idle and #600 is in backlog.
    assert not any(a.get("type") == "dispatch" for a in entry["actions"])
    # The daemon is still running — the entry is not the "paused" stub
    # produced by the daemon_enabled=False branch.
    assert entry.get("paused") is not True
    # And the queue depth was still measured (the tick is otherwise alive).
    assert entry.get("queue_depth") == 1


def test_dispatch_paused_resume_dispatches_on_next_tick(fake_world):
    """workspace#559 — clearing ``dispatch_paused`` re-enables dispatch
    on the very next tick. End-to-end check the toggle round-trips."""
    s = state.load()
    s["dispatch_paused"] = True
    state.save_atomic(s)
    entry1 = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert not any(a.get("type") == "dispatch" for a in entry1["actions"])

    # Resume.
    s = state.load()
    s["dispatch_paused"] = False
    state.save_atomic(s)
    entry2 = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert any(a.get("type") == "dispatch" for a in entry2["actions"])


_RATE_LIMIT_PANE = """\
Some prior tool output.

⏺ Bash(echo hello)
  ⎿ hello

Claude usage limit reached. Your usage will reset at 14:00 (UTC).

  ⏵⏵ auto mode on · 1 shell
"""


def test_tick_emits_rate_limit_pause_and_suppresses_stuck(fake_world, monkeypatch):
    """Workspace#615 end-to-end: a worker pane showing the Claude rate-limit
    banner produces exactly ONE rate_limit_pause action for that slot AND
    NO stuck-pushbullet for that slot in the same tick (AC#5).
    """
    import os, time as time_mod
    # Pane A is silent past the stuck threshold AND its pane shows the
    # rate-limit banner. Without the new rule, detect_stuck would fire.
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 60 * 45)  # 45 min silent

    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _RATE_LIMIT_PANE if u == "U-A" else ""
    ))
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    from otto.commands import push as push_cmd
    push_calls = []
    monkeypatch.setattr(push_cmd, "push", lambda **kw: push_calls.append(kw))

    # Avoid doing a real GH issue_comment / issue_edit during the tick.
    comment_calls = []
    label_calls = []
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: comment_calls.append(num))
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: label_calls.append({"num": num, **kw}))

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # Exactly one rate_limit_pause action was applied.
    pause_actions = [a for a in entry["actions"] if a.get("type") == "rate_limit_pause"]
    assert len(pause_actions) == 1, entry["actions"]
    assert pause_actions[0]["slot"] == "A"

    # No stuck-pushbullet for slot A in the same tick.
    stuck_a = [
        a for a in entry["actions"]
        if a.get("type") == "stuck-pushbullet" and a.get("slot") == "A"
    ]
    assert stuck_a == []
    # And no Pushbullet was actually emitted for the stuck path.
    assert not any("stuck" in (k.get("title", "").lower()) for k in push_calls)

    # The label was applied to the worker's tracking issue (#500).
    assert any(
        c["num"] == 500 and c.get("add_labels") == ["otto:rate-limit-pause"]
        for c in label_calls
    ), label_calls

    # And the issue comment was written.
    assert 500 in comment_calls

    # State carries the new pane fields for next-tick dedup.
    s_after = state.load()
    assert s_after["panes"]["A"]["rate_limit_paused_at"].endswith("Z")
    assert s_after["panes"]["A"]["rate_limit_paused_issue"] == 500


def test_tick_rate_limit_dedup_does_not_re_pause_next_tick(fake_world, monkeypatch):
    """Workspace#615: a slot already paused (rate_limit_paused_at set) does
    NOT emit a fresh pause action on subsequent ticks."""
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 60 * 45)

    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: (
        _RATE_LIMIT_PANE if u == "U-A" else ""
    ))
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: None)
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: None)
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: None)

    # Tick 1 — pause is emitted.
    entry1 = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert any(a.get("type") == "rate_limit_pause" for a in entry1["actions"])

    # Tick 2 — same pane state, but state.json now carries paused_at →
    # detect_rate_limit dedup skips, so no new pause action.
    entry2 = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    pause_actions = [a for a in entry2["actions"] if a.get("type") == "rate_limit_pause"]
    assert pause_actions == [], entry2["actions"]


def test_tick_rate_limit_auto_resume_after_window(fake_world, monkeypatch):
    """Workspace#615: once the cooldown elapses AND the pane no longer
    shows the rate-limit banner, the next tick emits a rate_limit_resume
    action."""
    import os
    # Force a tiny reset window so the test runs in <1s.
    monkeypatch.setenv("OTTO_RATE_LIMIT_RESET_MINUTES", "1")
    claude_dir = fake_world / "claude"
    _stale_jsonl(claude_dir, "uA", 60 * 45)

    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(side_effect=lambda u: "")  # clean pane
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    from otto.commands import push as push_cmd
    monkeypatch.setattr(push_cmd, "push", lambda **kw: None)
    label_calls = []
    monkeypatch.setattr(gh, "issue_comment", lambda num, **kw: None)
    monkeypatch.setattr(gh, "issue_edit", lambda num, **kw: label_calls.append({"num": num, **kw}))

    # Seed: slot A already paused 2 minutes ago (window is 1 min).
    s = state.load()
    s["panes"]["A"]["rate_limit_paused_at"] = "2024-01-01T00:00:00Z"  # very old
    s["panes"]["A"]["rate_limit_paused_issue"] = 500
    state.save_atomic(s)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    resume_actions = [a for a in entry["actions"] if a.get("type") == "rate_limit_resume"]
    assert len(resume_actions) == 1, entry["actions"]
    assert resume_actions[0]["slot"] == "A"

    # Label was removed from the tracking issue.
    assert any(
        c["num"] == 500 and c.get("remove_labels") == ["otto:rate-limit-pause"]
        for c in label_calls
    ), label_calls

    # State cleared so next tick is normal.
    s_after = state.load()
    assert "rate_limit_paused_at" not in s_after["panes"]["A"]


# ---------------------------------------------------------------------------
# workspace#751 — pr_conflict_block wired into tick_once
# ---------------------------------------------------------------------------


def _polling_jsonl(claude_dir, uuid: str, age_s: float, repo: str, pr_num: int):
    """Materialise a JSONL transcript that's actively polling auto-merge."""
    import json
    import os
    import time as time_mod

    p = claude_dir / f"{uuid}.jsonl"
    pr_url = f"https://github.com/{repo}/pull/{pr_num}"
    lines = [
        {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "text",
                    "text": f"Set auto-merge on {pr_url}.",
                }],
                "stop_reason": "end_turn",
            },
            "timestamp": "2026-05-02T18:00:00.000Z",
        },
        {
            "type": "assistant",
            "message": {
                "content": [{
                    "type": "tool_use",
                    "name": "Bash",
                    "input": {
                        "command": (
                            f"gh pr view {pr_num} --repo {repo} "
                            "--json mergeable,mergeStateStatus,state"
                        ),
                    },
                }],
                "stop_reason": "tool_use",
            },
            "timestamp": "2026-05-02T18:01:00.000Z",
        },
    ]
    with open(p, "w") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")
    mtime = time_mod.time() - age_s
    os.utime(p, (mtime, mtime))
    return p


def _set_started_at(slot: str, elapsed_minutes: float) -> None:
    """Backdate ``active_workers[slot].started_at`` by ``elapsed_minutes``."""
    import time as time_mod
    started_ts = time_mod.time() - elapsed_minutes * 60
    started_at_iso = time_mod.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time_mod.gmtime(started_ts),
    )
    s = state.load()
    s["active_workers"][slot]["started_at"] = started_at_iso
    state.save_atomic(s)


def test_tick_pr_conflict_warm_up_then_nudge(fake_world, monkeypatch):
    """Workspace#751 end-to-end across two ticks:

    * Tick 1: A is polling a DIRTY PR but the warm-up gate suppresses the
      nudge. Detail entry recorded in the journal.
    * Tick 2: same fingerprint still held → ``PrConflictNudgeAction`` is
      emitted and applied (backend.send_text + submit_return called).
    """
    claude_dir = fake_world / "claude"
    _polling_jsonl(claude_dir, "uA", 5, "acme/backend", 835)
    _set_started_at("A", 30)

    # Stub gh.pr_view to return DIRTY for the PR under test.
    monkeypatch.setattr(
        "otto.daemon.rules.pr_conflict_block.gh.pr_view",
        lambda num, *, repo: {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    )

    # Backend sends — capture them.
    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(return_value="")  # no content_block overlay
    backend.send_key = MagicMock()
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    log_path = fake_world / "daemon.jsonl"

    # Tick 1: warm-up — no nudge.
    entry1 = tick_mod.tick_once(log_path=log_path)
    nudges1 = [a for a in entry1["actions"] if a.get("type") == "pr-conflict-nudge"]
    assert nudges1 == [], "warm-up tick must not emit a nudge"
    detail1 = entry1.get("pr_conflict_detail", [])
    assert len(detail1) == 1
    assert detail1[0]["pr_num"] == 835
    assert detail1[0]["nudged_at"] is None

    # Tick 2: nudge fires.
    entry2 = tick_mod.tick_once(log_path=log_path)
    nudges2 = [a for a in entry2["actions"] if a.get("type") == "pr-conflict-nudge"]
    assert len(nudges2) == 1, entry2["actions"]
    assert nudges2[0]["pr_num"] == 835
    assert nudges2[0]["merge_state_status"] == "DIRTY"
    # The apply layer typed the nudge into the pane.
    assert backend.send_text.called
    typed_body = backend.send_text.call_args[0][1]
    assert "github.com/acme/backend/pull/835" in typed_body
    assert "DIRTY" in typed_body
    # Detail carries forward with nudged_at set.
    detail2 = entry2.get("pr_conflict_detail", [])
    assert len(detail2) == 1
    assert detail2[0]["nudged_at"] is not None


def test_tick_pr_conflict_blocked_on_checks_no_nudge(fake_world, monkeypatch):
    """A PR ``BLOCKED`` solely on required checks → no nudge across ticks."""
    claude_dir = fake_world / "claude"
    _polling_jsonl(claude_dir, "uA", 5, "acme/backend", 836)
    _set_started_at("A", 30)

    monkeypatch.setattr(
        "otto.daemon.rules.pr_conflict_block.gh.pr_view",
        lambda num, *, repo: {
            "state": "OPEN",
            "mergeStateStatus": "BLOCKED",
            "mergeable": "MERGEABLE",  # not conflicting
            "createdAt": "2026-05-02T17:00:00Z",
        },
    )

    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(return_value="")
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    log_path = fake_world / "daemon.jsonl"
    entry1 = tick_mod.tick_once(log_path=log_path)
    entry2 = tick_mod.tick_once(log_path=log_path)
    for e in (entry1, entry2):
        nudges = [a for a in e["actions"] if a.get("type") == "pr-conflict-nudge"]
        assert nudges == []
        assert e.get("pr_conflict_detail", []) == []


def test_tick_pr_conflict_paused_state_round_trips(fake_world, monkeypatch):
    """When daemon is paused, the next tick's journal must preserve
    ``pr_conflict_detail`` so unpause doesn't reset the warm-up."""
    claude_dir = fake_world / "claude"
    _polling_jsonl(claude_dir, "uA", 5, "acme/backend", 835)
    _set_started_at("A", 30)

    monkeypatch.setattr(
        "otto.daemon.rules.pr_conflict_block.gh.pr_view",
        lambda num, *, repo: {
            "state": "OPEN",
            "mergeStateStatus": "DIRTY",
            "mergeable": "CONFLICTING",
            "createdAt": "2026-05-02T17:00:00Z",
        },
    )
    backend = backend_base._iterm2_backend_factory()
    backend.read_contents = MagicMock(return_value="")
    monkeypatch.setattr(backend_base, "_iterm2_backend_factory", lambda: backend)

    log_path = fake_world / "daemon.jsonl"
    entry1 = tick_mod.tick_once(log_path=log_path)
    assert entry1["pr_conflict_detail"]

    # Pause and tick again — the detail must be preserved.
    s = state.load()
    s["daemon_enabled"] = False
    state.save_atomic(s)
    entry2 = tick_mod.tick_once(log_path=log_path)
    assert entry2["paused"] is True
    assert entry2["pr_conflict_detail"] == entry1["pr_conflict_detail"]


# ---------------------------------------------------------------------------
# workspace#704 — silent-starvation integration tests
# ---------------------------------------------------------------------------


def test_tick_silent_starvation_fields_emitted_in_healthy_state(fake_world):
    """Default ``fake_world`` has 1 in-scope backlog issue + 1 idle slot —
    predicate is NOT met (in_scope > 0), so the rule should reset to
    counter=0 and emit no silent-starvation action."""
    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert entry["silent_starvation_consecutive_ticks"] == 0
    assert entry["silent_starvation_pushed_fingerprint"] is None
    assert entry["total_open_backlog_count"] == 1
    silent = [
        a for a in entry["actions"]
        if a.get("type") == "silent-starvation-pushbullet"
    ]
    assert silent == []


def test_tick_silent_starvation_increments_counter_when_predicate_met(
    fake_world, monkeypatch,
):
    """Stage the workspace#703 scenario: 4 backlog issues whose
    ``otto:assignee:unassigned`` keeps them out of the alice-default
    scope. After dispatch settles slot B, the rule must see in-scope=0
    and total=4, increment the counter, and (under threshold=5) NOT
    yet push."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:backlog" in labels_t:
            # 4 escalations, each with the wrong assignee — invisible to
            # the daemon's {alice, any} scope.
            return [
                {
                    "number": 600 + i,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:priority:p2"},
                        {"name": "otto:assignee:unassigned"},
                    ],
                    "createdAt": "2026-05-01T00:00:00Z",
                }
                for i in range(4)
            ]
        return []

    monkeypatch.setattr("otto.gh.issue_list", fake_issue_list)
    # Mark all worker slots idle so an idle slot exists.
    s = state.load()
    s["active_workers"] = {"manager": None, "A": None, "B": None, "C": None}
    state.save_atomic(s)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # in_scope = 0 (all 4 are :unassigned, out of scope), total = 4.
    assert entry["queue_depth"] == 0
    assert entry["total_open_backlog_count"] == 4
    # Counter increments on tick 1; threshold is 5 so no push yet.
    assert entry["silent_starvation_consecutive_ticks"] == 1
    assert entry["silent_starvation_pushed_fingerprint"] is None
    silent = [
        a for a in entry["actions"]
        if a.get("type") == "silent-starvation-pushbullet"
    ]
    assert silent == []


def test_tick_silent_starvation_pushes_at_threshold(fake_world, monkeypatch):
    """After 5 consecutive starved ticks, the rule emits the
    silent-starvation push and writes the fingerprint into the journal."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    # Threshold of 1 collapses the test to a single tick so we don't have
    # to drive 5 ticks through the full integration path. The rule-level
    # tests cover the multi-tick debounce explicitly.
    monkeypatch.setenv("OTTO_DAEMON_SILENT_STARVATION_THRESHOLD", "1")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        if "otto:state:backlog" in (labels or []):
            return [
                {
                    "number": 700,
                    "labels": [
                        {"name": "otto:state:backlog"},
                        {"name": "otto:assignee:unassigned"},
                    ],
                    "createdAt": "2026-05-01T00:00:00Z",
                },
            ]
        return []

    monkeypatch.setattr("otto.gh.issue_list", fake_issue_list)

    # Stub the apply layer's push so the test doesn't depend on the
    # web-push fan-out. Asserting the action lands in the journal is
    # enough to prove the rule fired — the apply-layer test covers the
    # push-routing shape separately.
    monkeypatch.setattr(
        "otto.daemon.apply.push_cmd.push", lambda **kw: None,
    )
    s = state.load()
    s["active_workers"] = {"manager": None, "A": None, "B": None, "C": None}
    state.save_atomic(s)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    silent = [
        a for a in entry["actions"]
        if a.get("type") == "silent-starvation-pushbullet"
    ]
    assert len(silent) == 1
    assert silent[0]["in_scope_count"] == 0
    assert silent[0]["total_open_backlog_count"] == 1
    assert entry["silent_starvation_consecutive_ticks"] == 1
    assert entry["silent_starvation_pushed_fingerprint"] == [0, 1]


def test_tick_silent_starvation_paused_state_round_trips(fake_world, monkeypatch):
    """When the daemon is paused, the next tick's journal must preserve
    ``silent_starvation_consecutive_ticks`` and the pushed-fingerprint
    so unpause doesn't roll the counter back to 0 and re-fire on the
    same numbers."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    monkeypatch.setenv("OTTO_DAEMON_SILENT_STARVATION_THRESHOLD", "1")

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        if "otto:state:backlog" in (labels or []):
            return [{
                "number": 700,
                "labels": [
                    {"name": "otto:state:backlog"},
                    {"name": "otto:assignee:unassigned"},
                ],
                "createdAt": "2026-05-01T00:00:00Z",
            }]
        return []

    monkeypatch.setattr("otto.gh.issue_list", fake_issue_list)
    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", lambda **kw: None)
    s = state.load()
    s["active_workers"] = {"manager": None, "A": None, "B": None, "C": None}
    state.save_atomic(s)

    log_path = fake_world / "daemon.jsonl"
    entry1 = tick_mod.tick_once(log_path=log_path)
    assert entry1["silent_starvation_consecutive_ticks"] == 1
    assert entry1["silent_starvation_pushed_fingerprint"] == [0, 1]

    # Pause and tick again — both fields must round-trip through the
    # paused branch unchanged.
    s = state.load()
    s["daemon_enabled"] = False
    state.save_atomic(s)
    entry2 = tick_mod.tick_once(log_path=log_path)
    assert entry2["paused"] is True
    assert entry2["silent_starvation_consecutive_ticks"] == 1
    assert entry2["silent_starvation_pushed_fingerprint"] == [0, 1]


def test_tick_auto_ungates_when_gating_target_closed(fake_world, monkeypatch):
    """Workspace#848: a tick run with one open ``otto:state:gated`` issue
    whose ``gating: #N`` target is CLOSED produces an ``auto-ungate``
    action in the journal entry. End-to-end: rule decides → apply mutates
    → action lands in tick log.
    """
    from otto import gh
    from otto.daemon import apply as apply_mod

    # Capture gh side effects from apply_auto_ungate so we can assert
    # the body+labels are mutated correctly without hitting real gh.
    captured_edits: list[dict] = []
    captured_comments: list[dict] = []

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        # Backlog list returns empty so dispatch_to_idle is a no-op.
        if "otto:state:gated" in labels_t:
            return [{
                "number": 843,
                "body": (
                    "## Brief\nbrief\n\n## Acceptance criteria\n- ac\n\n"
                    "<!-- wfm-tracking\n"
                    "priority: p2\nsource: user\nautonomy: full\n"
                    "gating: #841\n-->\n"
                ),
                "labels": [
                    {"name": "otto:state:gated"},
                    {"name": "otto:priority:p2"},
                    {"name": "otto:repo:workspace"},
                    {"name": "otto:assignee:alice"},
                ],
            }]
        return []

    def fake_issue_view(num, **kw):
        # Rule asks gh.issue_view(841, fields=("state",)) — return CLOSED
        if num == 841:
            return {"state": "CLOSED"}
        # Apply layer asks gh.issue_view(843, ...) for the full body+labels
        if num == 843:
            return {
                "number": 843,
                "title": "the gated one",
                "body": (
                    "## Brief\nbrief\n\n## Acceptance criteria\n- ac\n\n"
                    "<!-- wfm-tracking\n"
                    "priority: p2\nsource: user\nautonomy: full\n"
                    "gating: #841\n-->\n"
                ),
                "labels": [
                    {"name": "otto:state:gated"},
                    {"name": "otto:priority:p2"},
                    {"name": "otto:repo:workspace"},
                ],
            }
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [], "comments": [],
        }

    def fake_issue_edit(num, **kw):
        captured_edits.append({"num": num, **kw})

    def fake_issue_comment(num, *, repo, body):
        captured_comments.append({"num": num, "body": body})
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": "2026-05-03T12:00:00Z",
        }

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)
    monkeypatch.setattr(gh, "issue_edit", fake_issue_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_issue_comment)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # Action of type 'auto-ungate' landed in the journal.
    auto_ungates = [
        a for a in entry["actions"] if a.get("type") == "auto-ungate"
    ]
    assert len(auto_ungates) == 1
    assert auto_ungates[0]["issue"] == 843
    assert auto_ungates[0]["gating_num"] == 841
    assert auto_ungates[0]["target_state"] == "backlog"
    assert auto_ungates[0]["result"]["status"] == "ok"

    # Apply layer mutated GH: one edit (body strip + label flip) + one comment.
    edit = next(e for e in captured_edits if e["num"] == 843)
    assert edit["add_labels"] == ["otto:state:backlog"]
    assert edit["remove_labels"] == ["otto:state:gated"]
    assert "gating:" not in edit["body"]
    # Other tracking metadata preserved.
    assert "priority: p2" in edit["body"]

    assert any(c["num"] == 843 and "#841" in c["body"] for c in captured_comments)


def test_tick_does_not_auto_ungate_when_gating_target_open(
    fake_world, monkeypatch,
):
    """Workspace#848 negative case: same fixture but the gating target is
    OPEN. The tick must not emit an auto-ungate action."""
    from otto import gh

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        labels_t = tuple(sorted(labels or []))
        if "otto:state:gated" in labels_t:
            return [{
                "number": 843,
                "body": (
                    "## Brief\nbrief\n\n"
                    "<!-- wfm-tracking\ngating: #841\n-->\n"
                ),
                "labels": [{"name": "otto:state:gated"}],
            }]
        return []

    def fake_issue_view(num, **kw):
        if num == 841:
            return {"state": "OPEN"}
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [], "comments": [],
        }

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert not any(
        a.get("type") == "auto-ungate" for a in entry["actions"]
    )


def test_tick_orphan_to_triage_labels_an_orphan_issue(fake_world, monkeypatch):
    """Workspace#1152: a tick run with one open orphan issue (no
    ``otto:state:*`` label) produces an ``orphan-to-triage`` action in
    the journal entry that attaches ``otto:state:needs-triage``.
    End-to-end: rule decides → apply mutates → action lands in tick log.
    """
    from otto import gh

    captured_edits: list[dict] = []

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        # Backlog / needs-triage / awaiting-input / etc. all empty so
        # dispatch_to_idle and the other label-filtered lookups are
        # no-ops. The orphan rule calls with ``labels=None`` and that's
        # where the fixture orphan lives.
        if labels is None:
            return [{
                "number": 1234,
                "title": "an orphan issue",
                "labels": [{"name": "otto:priority:p2"}],
                "createdAt": "2026-05-19T22:00:00Z",
                "author": {"login": "alice"},
            }]
        return []

    def fake_issue_view(num, **kw):
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [], "comments": [],
        }

    def fake_issue_edit(num, **kw):
        captured_edits.append({"num": num, **kw})

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)
    monkeypatch.setattr(gh, "issue_edit", fake_issue_edit)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    # Action of type 'orphan-to-triage' landed in the journal.
    orphans = [
        a for a in entry["actions"] if a.get("type") == "orphan-to-triage"
    ]
    assert len(orphans) == 1
    assert orphans[0]["issue"] == 1234
    assert orphans[0]["author"] == "alice"
    assert orphans[0]["title"] == "an orphan issue"
    assert orphans[0]["created_at"] == "2026-05-19T22:00:00Z"
    assert orphans[0]["result"]["status"] == "ok"
    assert orphans[0]["result"]["label_applied"] == "otto:state:needs-triage"

    # Apply layer attached the needs-triage label via one gh.issue_edit
    # call, no remove_labels (additive only — preserves the priority
    # label the orphan was carrying).
    orphan_edit = next(e for e in captured_edits if e["num"] == 1234)
    assert orphan_edit["add_labels"] == ["otto:state:needs-triage"]
    assert orphan_edit.get("remove_labels") is None


def test_tick_does_not_re_label_already_labelled_issue(
    fake_world, monkeypatch,
):
    """Workspace#1152 negative case: an open issue that already carries
    a ``otto:state:*`` label is NOT touched by the orphan rule. Without
    this guard, the rule would re-apply ``needs-triage`` to in-progress
    issues every tick."""
    from otto import gh

    captured_edits: list[dict] = []

    def fake_issue_list(*, repo, labels=None, state="open", limit=50):
        # Even when called with labels=None (the orphan rule's path),
        # the only open issue carries otto:state:in-progress.
        if labels is None:
            return [{
                "number": 1234,
                "title": "in-flight",
                "labels": [{"name": "otto:state:in-progress"}],
                "createdAt": "2026-05-19T22:00:00Z",
                "author": {"login": "alice"},
            }]
        if labels and "otto:state:in-progress" in labels:
            return [{
                "number": 1234,
                "title": "in-flight",
                "labels": [{"name": "otto:state:in-progress"}],
            }]
        return []

    def fake_issue_view(num, **kw):
        return {
            "title": "t", "body": "## Brief\nb", "state": "OPEN",
            "labels": [{"name": "otto:state:in-progress"}], "comments": [],
        }

    def fake_issue_edit(num, **kw):
        captured_edits.append({"num": num, **kw})

    monkeypatch.setattr(gh, "issue_list", fake_issue_list)
    monkeypatch.setattr(gh, "issue_view", fake_issue_view)
    monkeypatch.setattr(gh, "issue_edit", fake_issue_edit)

    entry = tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")

    assert not any(
        a.get("type") == "orphan-to-triage" for a in entry["actions"]
    )
    # The orphan rule did NOT issue an edit for #1234.
    assert not any(
        e["num"] == 1234 and "otto:state:needs-triage" in (e.get("add_labels") or [])
        for e in captured_edits
    )


def test_close_on_dev_merge_gated_by_completion_policy(fake_world, monkeypatch):
    """Phase 5: the close-on-dev-merge backstop runs only under dev-first. Under
    trunk (GitHub-native `Closes #N` closes the issue on the default-branch
    merge), the tick must not even call the rule."""
    from otto.completion_policy import make_policy

    calls = []
    monkeypatch.setattr(
        tick_mod.close_on_dev_merge, "decide",
        lambda **kw: (calls.append("called"), [])[1],
    )

    # trunk → backstop off → decide NOT called.
    monkeypatch.setattr(config, "COMPLETION_POLICY", make_policy("trunk"))
    tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert calls == [], "close_on_dev_merge.decide must NOT run under trunk"

    # dev-first → backstop on → decide called exactly once.
    monkeypatch.setattr(config, "COMPLETION_POLICY", make_policy("dev-first"))
    tick_mod.tick_once(log_path=fake_world / "daemon.jsonl")
    assert calls == ["called"], "close_on_dev_merge.decide must run under dev-first"
