"""Tests for apply_recycle_idle_worker (workspace#518)."""
from __future__ import annotations

import json
import signal
from unittest.mock import MagicMock, patch

import pytest

from otto import state as state_mod
from otto.daemon import apply as apply_mod
from otto.daemon.actions import RecycleIdleWorkerAction


@pytest.fixture
def registered_state(tmp_path):
    """state.json with slot B registered, no active worker. Returns the
    state dict so tests can read field updates back."""
    s = state_mod.empty_state()
    state_mod.register_pane(
        s, "manager", iterm_session_uuid="U-M", name="wfm-manager",
    )
    for slot, uuid in (("A", "U-A"), ("B", "U-B"), ("C", "U-C")):
        state_mod.register_pane(
            s, slot, iterm_session_uuid=uuid, name=f"wfm-worker-{slot}",
        )
    state_mod.save_atomic(s)
    return s


@pytest.fixture
def fake_backend(monkeypatch):
    """Stub detect_backend() → tmux-kind backend with capture for
    send_text / submit_return calls. Also tightens grace windows so
    tests that exercise the SIGKILL fallback don't sleep for real
    seconds."""
    backend = MagicMock()
    backend.kind = "tmux"
    monkeypatch.setattr(
        "otto.daemon.apply.detect_backend", lambda: backend,
    )
    # Make the real-clock deadline-driven _wait_for_exit return promptly.
    monkeypatch.setattr("otto.daemon.apply._SIGTERM_GRACE_S", 0.05)
    monkeypatch.setattr("otto.daemon.apply._SIGKILL_GRACE_S", 0.01)
    monkeypatch.setattr("otto.daemon.apply._POLL_INTERVAL_S", 0.01)
    # Workspace#908 — tighten the post-respawn consent-dialog poll so
    # tests that don't override _pane_capture don't burn 12s waiting for
    # a dialog they never sent. Tests that exercise the dismiss path
    # directly will still see their captured pane content because the
    # poll runs at least one iteration before checking the deadline.
    monkeypatch.setattr("otto.daemon.apply._CONSENT_POLL_SECONDS", 0.1)
    # Default pane capture returns empty so the consent regex doesn't
    # match and the dismiss helper just returns False quickly. Tests
    # that exercise the dismiss path override this with their own
    # capture sequence.
    monkeypatch.setattr("otto.daemon.apply._pane_capture", lambda _: "")
    return backend


def test_apply_iterm2_raises(registered_state, monkeypatch):
    """Defense in depth: if the rule somehow emitted on an iTerm2
    backend (it shouldn't), apply must refuse to attempt the kill."""
    backend = MagicMock()
    backend.kind = "iterm2"
    monkeypatch.setattr(
        "otto.daemon.apply.detect_backend", lambda: backend,
    )
    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    with pytest.raises(apply_mod.ApplyError, match="tmux"):
        apply_mod.apply_recycle_idle_worker(action)


def test_apply_unregistered_pane_raises(tmp_path, fake_backend):
    """No pane registered for the slot — fail loud rather than silently
    no-op. (Daemon's tick wrapper logs and continues.)"""
    s = state_mod.empty_state()
    # Don't register any worker panes.
    state_mod.save_atomic(s)
    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    with pytest.raises(apply_mod.ApplyError, match="iterm_session_uuid"):
        apply_mod.apply_recycle_idle_worker(action)


def test_apply_kills_claude_with_sigterm_then_respawns(
    registered_state, fake_backend, monkeypatch
):
    """Happy path: SIGTERM kills cleanly within timeout, no SIGKILL
    needed, respawn command sent, last_recycled_at persisted."""
    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid",
        lambda pane_id: 12340,
    )
    # Walked descendants: claude (12345) + node mcp (12350)
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants",
        lambda pid: [12345, 12350],
    )
    # claude PID is 12345 (rest are MCP children)
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 12345 else "node",
    )
    # Simulate clean SIGTERM exit: alive once, then dead.
    alive_calls = {"n": 0}
    def fake_alive(pid):
        # claude alive on first poll, dead thereafter; MCP child dead always
        # (it exited when claude's stdio closed).
        if pid == 12345:
            alive_calls["n"] += 1
            return alive_calls["n"] == 1
        return False
    monkeypatch.setattr("otto.daemon.apply._alive", fake_alive)

    kill_log: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "otto.daemon.apply._send_signal",
        lambda pid, sig: kill_log.append((pid, sig)),
    )
    # Skip the real sleep so the test runs fast.
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    result = apply_mod.apply_recycle_idle_worker(action)

    assert result["status"] == "ok"
    assert result["exit_method"] == "sigterm"
    # SIGTERM to claude only, no SIGKILL for the clean-exit case.
    assert (12345, signal.SIGTERM) in kill_log
    assert (12345, signal.SIGKILL) not in kill_log
    # Respawn command sent to the pane.
    fake_backend.send_text.assert_called_once()
    sent_text = fake_backend.send_text.call_args.args[1]
    assert "claude --permission-mode auto" in sent_text
    assert "U-B" == fake_backend.send_text.call_args.args[0]
    fake_backend.submit_return.assert_called_once_with("U-B")
    # last_recycled_at persisted.
    s_after = state_mod.load()
    assert s_after["panes"]["B"].get("last_recycled_at")


def test_apply_falls_back_to_sigkill_when_sigterm_doesnt_take(
    registered_state, fake_backend, monkeypatch
):
    """SIGTERM didn't make claude exit within timeout → SIGKILL fallback,
    exit_method reported as 'sigkill'."""
    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid",
        lambda pane_id: 12340,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants",
        lambda pid: [12345],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid", lambda pid: "claude",
    )
    # claude stays alive past the SIGTERM grace window AND past
    # the SIGKILL grace too — but we still report sigkill (we tried).
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: True)
    kill_log: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "otto.daemon.apply._send_signal",
        lambda pid, sig: kill_log.append((pid, sig)),
    )
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    result = apply_mod.apply_recycle_idle_worker(action)

    assert result["exit_method"] == "sigkill"
    assert (12345, signal.SIGTERM) in kill_log
    assert (12345, signal.SIGKILL) in kill_log


def test_apply_sweeps_orphan_descendants(
    registered_state, fake_backend, monkeypatch
):
    """MCP children that survive parent death get SIGKILLed individually."""
    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid",
        lambda pane_id: 12340,
    )
    # claude + 2 MCP children captured before signaling
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants",
        lambda pid: [12345, 12350, 12360],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 12345 else "node",
    )
    # claude exits quickly; the two MCP children are stragglers.
    survival = {12345: 0, 12350: 999, 12360: 999}
    def fake_alive(pid):
        survival[pid] = max(0, survival[pid] - 1)
        return survival[pid] > 0
    # claude dies after first poll; MCPs still alive.
    survival[12345] = 1
    monkeypatch.setattr("otto.daemon.apply._alive", fake_alive)
    kill_log: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "otto.daemon.apply._send_signal",
        lambda pid, sig: kill_log.append((pid, sig)),
    )
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    result = apply_mod.apply_recycle_idle_worker(action)

    assert result["status"] == "ok"
    # claude was SIGTERM'd
    assert (12345, signal.SIGTERM) in kill_log
    # MCP stragglers were SIGKILL'd
    assert (12350, signal.SIGKILL) in kill_log
    assert (12360, signal.SIGKILL) in kill_log


def test_apply_audit_log_entry(
    registered_state, fake_backend, tmp_path, monkeypatch
):
    """A recycle writes a structured entry to log.jsonl with slot,
    idle_seconds, and the kill-mode."""
    # Redirect audit log to tmp_path
    from otto import log as audit_log
    monkeypatch.setattr(audit_log, "LOG_PATH", tmp_path / "log.jsonl")

    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 12340,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants", lambda pid: [12345],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid", lambda pid: "claude",
    )
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    apply_mod.apply_recycle_idle_worker(action)

    log_path = tmp_path / "log.jsonl"
    assert log_path.exists(), "audit log not written"
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    recycle_entries = [e for e in entries if e["cmd"] == "daemon.recycle-idle-worker"]
    assert len(recycle_entries) == 1
    e = recycle_entries[0]
    assert e["args"]["slot"] == "B"
    assert e["args"]["idle_seconds"] == 700
    assert "exit_method" in e["args"]


def test_apply_no_claude_pid_still_respawns(
    registered_state, fake_backend, monkeypatch
):
    """If we can't find the claude PID (already dead?), still attempt
    the respawn — the pane needs a claude regardless. Log the missing
    PID for forensics."""
    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 12340,
    )
    # No descendants — the claude process already died for some reason
    monkeypatch.setattr("otto.daemon.apply._walk_descendants", lambda pid: [])
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    result = apply_mod.apply_recycle_idle_worker(action)

    assert result["status"] == "ok"
    assert result["exit_method"] == "no-claude-found"
    # Respawn must still happen.
    fake_backend.send_text.assert_called_once()
    fake_backend.submit_return.assert_called_once()


def test_apply_dispatch_table_routes_recycle_action(
    registered_state, fake_backend, monkeypatch
):
    """The top-level apply() dispatches RecycleIdleWorkerAction correctly."""
    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 12340,
    )
    monkeypatch.setattr("otto.daemon.apply._walk_descendants", lambda pid: [])
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    result = apply_mod.apply(action)
    assert result["status"] == "ok"


# ---------- workspace#908 — race-with-dispatch + consent-gate defenses ------- #


def test_apply_aborts_when_slot_claimed_since_decide(
    registered_state, fake_backend, monkeypatch
):
    """workspace#908: dispatch_to_idle and recycle_idle both run on the
    same state snapshot in one tick. Apply order is dispatch → recycle.
    apply_dispatch claims the slot (sets active_workers[slot]); the
    recycle that follows must re-check active_workers under fresh state
    load and abort as a no-op. Pre-fix it blindly SIGTERM'd the
    just-dispatched claude. Smoking gun in 2026-05-06 daemon log:
    `dispatch slot=B issue=906` at 22:44:07 followed by
    `recycle-idle-worker slot=B exit_method=sigterm` at 22:44:08."""
    s = state_mod.load()
    state_mod.set_active_worker(
        s, "B",
        issue_num=906,
        issue_title="dispatch claimed in same tick",
        claude_session_uuid="U-claude-fresh",
        kickoff_prompt_path="/tmp/kickoff-906-B.md",
    )
    state_mod.save_atomic(s)

    kill_calls: list[str] = []
    monkeypatch.setattr(
        "otto.daemon.apply.kill_claude_in_pane",
        lambda pane_id: kill_calls.append(pane_id) or {
            "claude_pid": 200, "exit_method": "test-stub",
            "descendants_total": 0, "stragglers_killed": 0,
        },
    )

    action = RecycleIdleWorkerAction(slot="B", idle_seconds=1218)
    result = apply_mod.apply_recycle_idle_worker(action)

    assert result["status"] == "aborted-slot-claimed"
    assert result["issue_num"] == 906
    # Load-bearing: kill must NOT have happened.
    assert kill_calls == []
    # Respawn keystrokes must NOT have been sent.
    fake_backend.send_text.assert_not_called()
    fake_backend.submit_return.assert_not_called()


def test_apply_abort_writes_audit_log_entry(
    registered_state, fake_backend, tmp_path, monkeypatch
):
    """workspace#908: the abort path is forensically observable —
    a structured audit-log entry distinguishes it from a real recycle."""
    from otto import log as audit_log
    monkeypatch.setattr(audit_log, "LOG_PATH", tmp_path / "log.jsonl")

    s = state_mod.load()
    state_mod.set_active_worker(
        s, "B",
        issue_num=906, issue_title="t",
        claude_session_uuid="U-claude",
        kickoff_prompt_path=None,
    )
    state_mod.save_atomic(s)

    monkeypatch.setattr(
        "otto.daemon.apply.kill_claude_in_pane",
        lambda pane_id: pytest.fail("must not call kill on aborted slot"),
    )

    apply_mod.apply_recycle_idle_worker(
        RecycleIdleWorkerAction(slot="B", idle_seconds=1500)
    )

    log_path = tmp_path / "log.jsonl"
    assert log_path.exists()
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    abort_entries = [
        e for e in entries
        if e["cmd"] == "daemon.recycle-idle-worker"
        and e.get("result", {}).get("status") == "aborted-slot-claimed"
    ]
    assert len(abort_entries) == 1
    e = abort_entries[0]
    assert e["args"]["slot"] == "B"
    assert e["args"]["idle_seconds"] == 1500
    assert e["result"]["issue_num"] == 906


def test_apply_respawn_re_ensures_skip_auto_permission_prompt(
    registered_state, fake_backend, tmp_path, monkeypatch
):
    """workspace#908 defense 1: every respawn re-ensures the consent flag.
    The original otto setup wrote it, but ~/.claude/settings.json on the
    VM is now missing it (claude binary likely rewrote the file when
    adding enabledPlugins, dropping unknown keys). Recycle path must
    re-write before sending claude --permission-mode auto. Idempotent —
    no-op if already set."""
    from otto import claude_consent

    fake_home = tmp_path
    settings = fake_home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "permissions": {"defaultMode": "auto"},
        "enabledPlugins": {"superpowers@x": True},
    }))
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: settings,
    )

    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 100,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants", lambda pid: [200],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 200 else "",
    )
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)
    # Stub away the post-respawn consent dialog poller so this test is
    # only about the pre-respawn ensure step.
    monkeypatch.setattr(
        "otto.daemon.apply._maybe_dismiss_consent_prompt_after_respawn",
        lambda pane_id: False,
    )

    apply_mod.apply_recycle_idle_worker(
        RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    )

    written = json.loads(settings.read_text())
    assert written["skipAutoPermissionPrompt"] is True, (
        "respawn path must re-ensure skipAutoPermissionPrompt before "
        "spawning claude --permission-mode auto"
    )
    # Other keys preserved.
    assert written["permissions"] == {"defaultMode": "auto"}
    assert written["enabledPlugins"] == {"superpowers@x": True}


def test_apply_respawn_consent_oserror_does_not_block_recycle(
    registered_state, fake_backend, monkeypatch
):
    """workspace#908 hot-fix regression guard: when the daemon's systemd
    sandbox doesn't include ~/.claude in ReadWritePaths, the consent
    ensure call raises ``OSError: [Errno 30] Read-only file system``.
    The recycle MUST continue (kill + respawn) regardless — the
    post-respawn dismiss helper is the runtime backstop.

    Pre-hot-fix this OSError propagated up through apply_recycle_idle_worker
    and the daemon logged ``daemon.apply`` with ``error: [Errno 30]
    Read-only file system: '/home/.../.claude/.settings.*.json'`` every
    tick. last_recycled_at never advanced. Slot recycle wedged. See the
    in-prod incident at 2026-05-06 23:50–23:53Z (15 errors in <4min).
    Fix: catch ``Exception`` broadly in the consent-ensure block."""
    from otto import claude_consent

    def boom(*args, **kwargs):
        raise OSError(30, "Read-only file system", "/fake/path/.settings.tmp.json")

    monkeypatch.setattr(
        claude_consent, "ensure_skip_auto_permission_prompt", boom,
    )

    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 100,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants", lambda pid: [200],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 200 else "",
    )
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    result = apply_mod.apply_recycle_idle_worker(
        RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    )

    # Recycle proceeds despite the OSError — kill ran, respawn sent.
    assert result["status"] == "ok"
    assert result["consent_write_status"].startswith("error: OSError")
    fake_backend.send_text.assert_called_once()
    sent_text = fake_backend.send_text.call_args.args[1]
    assert "claude --permission-mode auto" in sent_text


def test_apply_respawn_polls_and_dismisses_consent_dialog(
    registered_state, fake_backend, tmp_path, monkeypatch
):
    """workspace#908 defense 2: if the consent dialog appears post-respawn
    (e.g. ensure_skip_auto_permission_prompt couldn't reach the right
    settings file, or claude version skipped reading userSettings), the
    apply path polls the pane and sends '1' to dismiss with the safe
    'Yes, and make it my default mode' choice — same dismissal as
    workspace#797's hygiene path."""
    from otto import claude_consent
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"skipAutoPermissionPrompt": True})  # already set, no rewrite
    )
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: settings,
    )

    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 100,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants", lambda pid: [200],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 200 else "",
    )
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    captures = iter([
        "shell prompt $ ",
        "shell prompt $ claude --permission-mode auto\n",
        (
            "Enable auto mode?\n"
            "❯ 1. Yes, and make it my default mode\n"
            "  2. Yes, enable auto mode\n"
            "  3. No, exit\n"
        ),
    ])
    monkeypatch.setattr(
        "otto.daemon.apply._pane_capture",
        lambda _: next(captures, ""),
    )
    pressed: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "otto.daemon.apply._pane_press",
        lambda pane_id, key: pressed.append(("press", pane_id, key)),
    )
    submitted: list[str] = []
    monkeypatch.setattr(
        "otto.daemon.apply._pane_submit_return",
        lambda pane_id: submitted.append(pane_id),
    )

    result = apply_mod.apply_recycle_idle_worker(
        RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    )

    assert result.get("consent_prompt_dismissed") is True
    assert ("press", "U-B", "1") in pressed
    assert "U-B" in submitted


def test_apply_respawn_no_dismiss_when_dialog_absent(
    registered_state, fake_backend, tmp_path, monkeypatch
):
    """workspace#908 defense 2: when the consent dialog does NOT appear
    (the common path post-fix because ensure_skip_auto_permission_prompt
    set the flag), the dismiss helper just times out and returns False —
    no spurious '1' keystroke into the new claude session."""
    from otto import claude_consent
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"skipAutoPermissionPrompt": True}))
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: settings,
    )

    monkeypatch.setattr(
        "otto.daemon.apply._resolve_pane_pid", lambda pane_id: 100,
    )
    monkeypatch.setattr(
        "otto.daemon.apply._walk_descendants", lambda pid: [200],
    )
    monkeypatch.setattr(
        "otto.daemon.apply._comm_for_pid",
        lambda pid: "claude" if pid == 200 else "",
    )
    monkeypatch.setattr("otto.daemon.apply._alive", lambda pid: False)
    monkeypatch.setattr("otto.daemon.apply._send_signal", lambda *_: None)
    monkeypatch.setattr("otto.daemon.apply.time.sleep", lambda *_: None)

    monkeypatch.setattr(
        "otto.daemon.apply._pane_capture",
        lambda _: (
            "shell prompt $ claude --permission-mode auto\n"
            "  Welcome to Claude Code\n"
        ),
    )
    pressed: list = []
    monkeypatch.setattr(
        "otto.daemon.apply._pane_press",
        lambda pane_id, key: pressed.append((pane_id, key)),
    )
    # Tighten the dismiss poll window so this test runs fast.
    monkeypatch.setattr(
        "otto.daemon.apply._CONSENT_POLL_SECONDS", 0.05,
    )

    result = apply_mod.apply_recycle_idle_worker(
        RecycleIdleWorkerAction(slot="B", idle_seconds=700)
    )

    assert result.get("consent_prompt_dismissed") is False
    assert pressed == []


# ---------- workspace#559 — kill_claude_in_pane (extracted helper) ------- #


def test_kill_claude_in_pane_returns_kill_summary(monkeypatch):
    """workspace#559 — kill_claude_in_pane is the reusable kill primitive
    extracted from apply_recycle_idle_worker. It runs the same SIGTERM →
    SIGKILL → straggler sweep flow and returns a dict for audit logging."""
    from otto.daemon import apply as apply_mod

    sent_signals: list[tuple] = []
    alive_pids: set[int] = {200, 300, 400}  # claude + 2 children

    monkeypatch.setattr(apply_mod, "_resolve_pane_pid", lambda pid: 100)
    monkeypatch.setattr(apply_mod, "_walk_descendants", lambda ppid: [200, 300, 400])
    monkeypatch.setattr(apply_mod, "_comm_for_pid",
                        lambda pid: "claude" if pid == 200 else "node")
    def fake_alive(pid):
        return pid in alive_pids
    monkeypatch.setattr(apply_mod, "_alive", fake_alive)
    def fake_send(pid, sig):
        sent_signals.append((pid, sig))
        # Pretend SIGTERM made claude exit; SIGKILL on stragglers makes them exit.
        import signal as s
        if (pid, sig) == (200, s.SIGTERM):
            alive_pids.discard(200)
        if sig == s.SIGKILL:
            alive_pids.discard(pid)
    monkeypatch.setattr(apply_mod, "_send_signal", fake_send)
    # Tighten the wait windows so tests finish fast.
    monkeypatch.setattr(apply_mod, "_SIGTERM_GRACE_S", 0.05)
    monkeypatch.setattr(apply_mod, "_SIGKILL_GRACE_S", 0.05)
    monkeypatch.setattr(apply_mod, "_POLL_INTERVAL_S", 0.01)

    result = apply_mod.kill_claude_in_pane("%fake-pane")
    assert result["claude_pid"] == 200
    assert result["exit_method"] == "sigterm"
    assert result["descendants_total"] == 3
    assert result["stragglers_killed"] == 2
    # Verify SIGTERM-then-stragglers ordering.
    import signal as s
    assert (200, s.SIGTERM) in sent_signals
    assert (300, s.SIGKILL) in sent_signals
    assert (400, s.SIGKILL) in sent_signals
