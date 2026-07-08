"""Tests for otto hygiene — periodic all-idle session hygiene (workspace#788)."""
from __future__ import annotations

import time
from pathlib import Path

import pytest

from otto.commands import hygiene


# ---------------------------------------------------------------------------
# Quiescence predicates
# ---------------------------------------------------------------------------


def _all_idle_state():
    return {
        "panes": {
            "A": {"iterm_session_uuid": "%A", "last_claude_session_uuid": "ua"},
            "B": {"iterm_session_uuid": "%B", "last_claude_session_uuid": "ub"},
            "C": {"iterm_session_uuid": "%C", "last_claude_session_uuid": "uc"},
        },
        "manager_pane": {"iterm_session_uuid": "%MGR"},
        "active_workers": {"A": None, "B": None, "C": None},
    }


def test_quiescence_passes_when_all_predicates_met():
    now = 1_000_000.0
    s = _all_idle_state()
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=0,
        # All JSONL mtimes well outside the quiescence window.
        pane_jsonl_mtimes={"A": now - 5000, "B": now - 5000, "C": now - 5000},
        eligible_backlog_count=0,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is True
    assert result.skip_reason is None


def test_quiescence_fails_when_active_worker_busy():
    now = 1_000_000.0
    s = _all_idle_state()
    s["active_workers"]["B"] = {"issue": 999}
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=0,
        pane_jsonl_mtimes={"A": now - 5000, "B": now - 5000, "C": now - 5000},
        eligible_backlog_count=0,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is False
    assert result.skip_reason == "active-worker-slot"
    assert result.details["busy_slots"] == ["B"]


def test_quiescence_fails_when_in_progress_label_open():
    now = 1_000_000.0
    s = _all_idle_state()
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=1,
        pane_jsonl_mtimes={"A": now - 5000, "B": now - 5000, "C": now - 5000},
        eligible_backlog_count=0,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is False
    assert result.skip_reason == "in-progress-label"


def test_quiescence_fails_on_recent_pane_activity():
    now = 1_000_000.0
    s = _all_idle_state()
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=0,
        # Slot C wrote JSONL within the window.
        pane_jsonl_mtimes={"A": now - 5000, "B": now - 5000, "C": now - 60},
        eligible_backlog_count=0,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is False
    assert result.skip_reason == "recent-pane-activity"
    assert result.details["recent_panes"][0]["slot"] == "C"


def test_quiescence_fails_when_eligible_backlog_present():
    now = 1_000_000.0
    s = _all_idle_state()
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=0,
        pane_jsonl_mtimes={"A": now - 5000, "B": now - 5000, "C": now - 5000},
        eligible_backlog_count=1,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is False
    assert result.skip_reason == "eligible-backlog"


def test_quiescence_treats_missing_jsonl_as_quiescent():
    """Fresh pane with no JSONL yet — treat as quiescent."""
    now = 1_000_000.0
    s = _all_idle_state()
    result = hygiene.evaluate_quiescence(
        state_dict=s,
        in_progress_issue_count=0,
        pane_jsonl_mtimes={"A": None, "B": None, "C": None},
        eligible_backlog_count=0,
        now=now,
        quiescence_seconds=900,
    )
    assert result.passed is True


# ---------------------------------------------------------------------------
# Worktree disposition rules
# ---------------------------------------------------------------------------


def test_classify_merged_clean_worktree_remove():
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=False,
        pr_state="MERGED", last_commit_age_days=2.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "remove"


def test_classify_merged_dirty_worktree_followup_then_remove():
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=True,
        pr_state="MERGED", last_commit_age_days=2.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "file_followup_then_remove"


def test_classify_open_pr_worktree_left_alone():
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=False,
        pr_state="OPEN", last_commit_age_days=1.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "leave"


def test_classify_recent_no_pr_worktree_left_alone():
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=False,
        pr_state=None, last_commit_age_days=3.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "leave"


def test_classify_stale_no_pr_worktree_files_followup_only():
    """Worktree with no PR and last commit > 14d → file_followup_only.

    Don't auto-remove (might be active offline work) — just file an issue
    asking what to do.
    """
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=False,
        pr_state=None, last_commit_age_days=30.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "file_followup_only"
    assert "30d" in disp.reason


def test_classify_closed_unmerged_pr_treated_as_no_pr():
    """A CLOSED-without-merge PR is the same as no PR for our purposes."""
    facts = hygiene.WorktreeFacts(
        path="/tmp/wt", branch="feature-x", dirty=False,
        pr_state="CLOSED", last_commit_age_days=30.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "file_followup_only"


def test_classify_dev_readonly_mirror_left_alone(tmp_path):
    """A permanent *-dev-readonly mirror worktree (branch dev, no PR, stale)
    must be left alone, NOT flagged file_followup_only (workspace#1486).

    These are intentional read-only reflections of origin/dev maintained by
    refresh-mirrors.sh; they have no PR and go 'stale' whenever their repo's
    dev branch hasn't received a commit within STALE_UNMERGED_DAYS.
    """
    facts = hygiene.WorktreeFacts(
        path=str(tmp_path / "bot-dev-readonly"), branch="dev", dirty=False,
        pr_state=None, last_commit_age_days=30.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "leave"
    assert "mirror" in disp.reason.lower()


def test_classify_main_readonly_mirror_left_alone(tmp_path):
    """A *-main-readonly mirror (branch main, no PR, stale) is also protected."""
    facts = hygiene.WorktreeFacts(
        path=str(tmp_path / "backend-main-readonly"), branch="main", dirty=False,
        pr_state=None, last_commit_age_days=99.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "leave"
    assert "mirror" in disp.reason.lower()


def test_classify_non_mirror_lookalike_not_protected():
    """A worktree whose name merely contains 'readonly' but doesn't end in the
    mirror suffix is NOT protected — guard is precise, not a substring match."""
    facts = hygiene.WorktreeFacts(
        path="/tmp/backend-readonly-feature", branch="feature-x", dirty=False,
        pr_state=None, last_commit_age_days=30.0,
    )
    disp = hygiene.classify_worktree(facts)
    assert disp.action == "file_followup_only"


def test_is_protected_mirror_worktree_suffix_matching():
    """Unit-level coverage of the basename suffix guard."""
    assert hygiene._is_protected_mirror_worktree("/a/b/bot-dev-readonly")
    assert hygiene._is_protected_mirror_worktree("/a/b/backend-main-readonly")
    assert hygiene._is_protected_mirror_worktree("/a/b/frontend-dev-readonly")
    assert not hygiene._is_protected_mirror_worktree("/a/b/backend-fix-auth")
    assert not hygiene._is_protected_mirror_worktree("/a/b/dev-readonly-thing")
    assert not hygiene._is_protected_mirror_worktree("/a/b/readonly")


# ---------------------------------------------------------------------------
# Stray-file pattern matching
# ---------------------------------------------------------------------------


def test_is_stray_tmp_file_matches_wfm_screenshots():
    assert hygiene.is_stray_tmp_file("wfm-screen-1234.png")
    assert hygiene.is_stray_tmp_file("wfm-screenshot-foo.png")
    assert hygiene.is_stray_tmp_file("wfm-screen.png")


def test_is_stray_tmp_file_rejects_unrelated_files():
    assert not hygiene.is_stray_tmp_file("foo.png")
    assert not hygiene.is_stray_tmp_file("snap.txt")
    assert not hygiene.is_stray_tmp_file("wfm-other.txt")


def test_is_stray_results_dir_matches_workspace_results():
    assert hygiene.is_stray_results_dir("workspace-654-results")
    assert hygiene.is_stray_results_dir("workspace-704-detect-silent-results")


def test_is_stray_results_dir_rejects_other_workspace_dirs():
    """workspace-*-summary etc. are NOT in the stray-file scope.

    Those are worktrees (or similar) that need the more careful worktree-
    sweep path — never blanket-deleted.
    """
    assert not hygiene.is_stray_results_dir("workspace-654-summary")
    assert not hygiene.is_stray_results_dir("workspace-788-session-hygiene")
    assert not hygiene.is_stray_results_dir("backend-results")


# ---------------------------------------------------------------------------
# Stray-file sweep (filesystem mock)
# ---------------------------------------------------------------------------


def test_sweep_strays_removes_screenshots_and_results_dirs(tmp_path):
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Strays
    (tmp_dir / "wfm-screen-A.png").write_text("png-bytes")
    (tmp_dir / "wfm-screen-B.png").write_text("png-bytes")
    results_dir = workspace / "workspace-704-results"
    results_dir.mkdir()
    (results_dir / "junit.xml").write_text("<results/>")

    # Non-strays — must be left alone
    (tmp_dir / "unrelated.png").write_text("png-bytes")
    (workspace / "workspace-704-summary").mkdir()
    (workspace / "backend-feature").mkdir()

    actions = hygiene.sweep_strays(
        tmp_dir=tmp_dir, workspace_root=workspace, dry_run=False,
    )

    removed_paths = {a.path for a in actions if a.removed}
    assert str(tmp_dir / "wfm-screen-A.png") in removed_paths
    assert str(tmp_dir / "wfm-screen-B.png") in removed_paths
    assert str(results_dir) in removed_paths

    assert (tmp_dir / "unrelated.png").exists()
    assert (workspace / "workspace-704-summary").exists()
    assert (workspace / "backend-feature").exists()


def test_sweep_strays_dry_run_does_not_delete(tmp_path):
    tmp_dir = tmp_path / "tmp"
    tmp_dir.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_dir / "wfm-screen-X.png").write_text("png")

    actions = hygiene.sweep_strays(
        tmp_dir=tmp_dir, workspace_root=workspace, dry_run=True,
    )
    assert len(actions) == 1
    assert actions[0].removed is False
    assert (tmp_dir / "wfm-screen-X.png").exists()


# ---------------------------------------------------------------------------
# Manager-pane safety invariant — load-bearing test
# ---------------------------------------------------------------------------


def test_recycle_iterates_only_worker_slots_never_manager(monkeypatch):
    """Confirm WORKER_SLOTS is the only thing the recycle loop walks.

    The actual recycle path uses tmux send-keys against the resolved
    pane_id. We monkeypatch the low-level send helpers and assert the
    manager pane's id is never the target.

    This is the structural fix for the "hygiene must never kill the
    manager pane" invariant from #788's acceptance criteria.
    """
    sent_to: list[str] = []

    def _spy_send_text(pane_id, text):
        sent_to.append(pane_id)

    def _spy_submit_return(pane_id):
        sent_to.append(pane_id)

    def _spy_press(pane_id, key):
        sent_to.append(pane_id)

    monkeypatch.setattr(hygiene, "_pane_send_text", _spy_send_text)
    monkeypatch.setattr(hygiene, "_pane_submit_return", _spy_submit_return)
    monkeypatch.setattr(hygiene, "_pane_press", _spy_press)

    # Make /proc-walking a no-op — we're testing the loop structure, not
    # process discovery. Returning None for claude_pid skips the kill phase.
    monkeypatch.setattr(hygiene, "_resolve_pane_pid", lambda pid: 12345)
    monkeypatch.setattr(hygiene, "_find_claude_pid", lambda pid: None)
    monkeypatch.setattr(hygiene, "_walk_descendants", lambda pid: [])
    monkeypatch.setattr(
        hygiene, "_wait_for_marker", lambda pid, marker, deadline_s, **kw: True
    )
    monkeypatch.setattr(hygiene, "_maybe_dismiss_consent_prompt",
                        lambda pid, *, poll_seconds: False)

    manager_pane_id = "%MGR"

    # Iterate the same WORKER_SLOTS the real `run` iterates and call
    # recycle_worker — verify manager_pane_id never appears in sent_to.
    for slot, pane_id in [("A", "%A"), ("B", "%B"), ("C", "%C")]:
        hygiene.recycle_worker(
            slot=slot, pane_id=pane_id, workspace_root="/tmp",
            update_timeout_s=1, consent_poll_s=0,
        )

    assert manager_pane_id not in sent_to, (
        f"manager pane received commands — invariant violated. "
        f"sent_to={sent_to}"
    )


def test_worker_slots_constant_excludes_manager():
    """The WORKER_SLOTS tuple the run loop uses must NOT include "manager".

    A future contributor adding "manager" to WORKER_SLOTS would silently
    break the invariant — this test gates that mutation.
    """
    from otto.config import WORKER_SLOTS
    assert WORKER_SLOTS == ("A", "B", "C")
    assert "manager" not in WORKER_SLOTS
    # Also verify hygiene reads the same constant (not a hardcoded duplicate).
    assert hygiene.WORKER_SLOTS == WORKER_SLOTS


# ---------------------------------------------------------------------------
# Auto-mode consent prompt dismissal (#797)
# ---------------------------------------------------------------------------


def test_consent_prompt_dismissed_when_signature_seen(monkeypatch):
    captures = iter([
        "starting up...",
        "Yes, and make it my default mode\n  2. Yes, enable auto mode",
    ])
    monkeypatch.setattr(hygiene, "_pane_capture", lambda pid: next(captures))

    pressed: list[tuple[str, str]] = []
    monkeypatch.setattr(hygiene, "_pane_press",
                        lambda pid, key: pressed.append((pid, key)))
    monkeypatch.setattr(hygiene, "_pane_submit_return",
                        lambda pid: pressed.append((pid, "Enter")))
    # Speed up the time.sleep loops.
    monkeypatch.setattr("time.sleep", lambda s: None)

    dismissed = hygiene._maybe_dismiss_consent_prompt("%A", poll_seconds=5)

    assert dismissed is True
    # Verify "1" was pressed in the right pane, then Enter.
    keys = [k for _, k in pressed]
    assert "1" in keys
    assert "Enter" in keys


def test_consent_prompt_no_dismiss_when_absent(monkeypatch):
    monkeypatch.setattr(hygiene, "_pane_capture", lambda pid: "claude welcome\n❯ ")
    pressed: list = []
    monkeypatch.setattr(hygiene, "_pane_press",
                        lambda pid, key: pressed.append((pid, key)))
    monkeypatch.setattr(hygiene, "_pane_submit_return",
                        lambda pid: pressed.append((pid, "Enter")))
    monkeypatch.setattr("time.sleep", lambda s: None)

    # Use a tiny poll window so the test doesn't actually sleep.
    dismissed = hygiene._maybe_dismiss_consent_prompt("%A", poll_seconds=2)

    assert dismissed is False
    assert pressed == []


def test_recycle_worker_re_ensures_skip_auto_permission_prompt(tmp_path, monkeypatch):
    """workspace#908: hygiene's recycle_worker also re-ensures the consent
    flag before respawning claude. Symmetry with apply_recycle_idle_worker
    on the daemon side — both respawn paths must protect the gate, not
    just rely on `otto setup` to have set it once."""
    import json as _json
    from otto import claude_consent

    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(_json.dumps({
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "permissions": {"defaultMode": "auto"},
        # NOTE: skipAutoPermissionPrompt MISSING — exactly the state the
        # otto VM was in on 2026-05-06 when this issue reproduced.
    }))
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: settings,
    )

    # Stub the rest of recycle_worker so this test only exercises the
    # consent-flag write step.
    monkeypatch.setattr(hygiene, "_resolve_pane_pid", lambda pid: 12345)
    monkeypatch.setattr(hygiene, "_find_claude_pid", lambda pid: None)
    monkeypatch.setattr(hygiene, "_walk_descendants", lambda pid: [])
    monkeypatch.setattr(
        hygiene, "_wait_for_marker", lambda pid, marker, deadline_s, **kw: True
    )
    monkeypatch.setattr(
        hygiene, "_maybe_dismiss_consent_prompt",
        lambda pid, *, poll_seconds: False,
    )
    monkeypatch.setattr(hygiene, "_pane_send_text", lambda pid, text: None)
    monkeypatch.setattr(hygiene, "_pane_submit_return", lambda pid: None)
    monkeypatch.setattr(hygiene, "_pane_press", lambda pid, key: None)
    monkeypatch.setattr("time.sleep", lambda s: None)

    hygiene.recycle_worker(
        slot="A", pane_id="%A", workspace_root="/tmp",
        update_timeout_s=1, consent_poll_s=0,
    )

    written = _json.loads(settings.read_text())
    assert written["skipAutoPermissionPrompt"] is True
    assert written["permissions"] == {"defaultMode": "auto"}


# ---------------------------------------------------------------------------
# Patch-equivalence detection for squash-merged branches
# ---------------------------------------------------------------------------


def test_is_patch_merged_returns_true_when_cherry_lists_no_unique(tmp_path, monkeypatch):
    """`git cherry` outputting only `-` lines means the branch is patch-merged."""
    fake_calls = []

    def fake_run(cmd, *, capture_output, text, check, **kw):
        fake_calls.append(cmd)
        if "rev-parse" in cmd:
            return type("R", (), {"stdout": "deadbeef\n"})()
        if "cherry" in cmd:
            return type("R", (), {"stdout": "- abc1234 squashed-into-main\n- def5678 also-merged\n"})()
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr("subprocess.run", fake_run)

    assert hygiene._is_patch_merged_to_main(tmp_path / "wt", tmp_path / "main") is True


def test_is_patch_merged_returns_false_when_unique_commit_present(tmp_path, monkeypatch):
    """A `+` line in cherry output means the branch has unmerged commits."""
    def fake_run(cmd, *, capture_output, text, check, **kw):
        if "rev-parse" in cmd:
            return type("R", (), {"stdout": "deadbeef\n"})()
        if "cherry" in cmd:
            return type("R", (), {"stdout": "- abc1234 merged\n+ def5678 not-yet-merged\n"})()
        raise AssertionError(f"unexpected cmd: {cmd}")

    monkeypatch.setattr("subprocess.run", fake_run)

    assert hygiene._is_patch_merged_to_main(tmp_path / "wt", tmp_path / "main") is False


def test_is_patch_merged_returns_false_on_git_error(tmp_path, monkeypatch):
    """A failing git invocation must default to False, not crash."""
    import subprocess as _sub
    def fake_run(cmd, *, capture_output, text, check, **kw):
        raise _sub.CalledProcessError(returncode=128, cmd=cmd, stderr="bad object")

    monkeypatch.setattr("subprocess.run", fake_run)

    assert hygiene._is_patch_merged_to_main(tmp_path / "wt", tmp_path / "main") is False


# ---------------------------------------------------------------------------
# Worktree porcelain parsing (regression test for git format quirks)
# ---------------------------------------------------------------------------


def test_branch_for_worktree_strips_refs_heads_prefix():
    record = {"worktree": "/tmp/wt", "branch": "refs/heads/feature-x"}
    assert hygiene._branch_for_worktree(record) == "feature-x"


def test_branch_for_worktree_handles_detached():
    record = {"worktree": "/tmp/wt"}  # no branch key
    assert hygiene._branch_for_worktree(record) is None


def test_sweep_leaves_dev_readonly_mirror_without_gh_call(tmp_path, monkeypatch):
    """End-to-end sweep: a `*-dev-readonly` mirror (branch dev, no PR, stale)
    is dispositioned 'leave' and never triggers a `gh pr list` round-trip
    (workspace#1486). Reproduces #1486's bot-dev-readonly false positive.
    """
    # Lay out a fake workspace: backend-main-readonly clone with a sibling
    # backend-dev-readonly mirror worktree registered against it.
    main_clone = tmp_path / "backend-main-readonly"
    main_clone.mkdir()
    mirror = tmp_path / "backend-dev-readonly"
    mirror.mkdir()

    monkeypatch.setattr(hygiene, "SWEEP_REPOS", ("backend",))
    monkeypatch.setattr(
        hygiene, "_list_worktrees",
        lambda clone: [
            {"worktree": str(main_clone), "branch": "refs/heads/main"},
            {"worktree": str(mirror), "branch": "refs/heads/dev"},
        ],
    )
    # Mirror is clean and ancient — exactly the stale-no-PR shape that used to
    # be flagged file_followup_only.
    monkeypatch.setattr(hygiene, "_is_dirty", lambda p: False)
    monkeypatch.setattr(hygiene, "_last_commit_age_days", lambda p: 30.0)

    gh_calls: list[str] = []

    def _boom_gh(branch, repo=None):  # pragma: no cover - must never run
        gh_calls.append(branch)
        raise AssertionError(f"gh pr list should not run for mirror (branch={branch})")

    monkeypatch.setattr(hygiene, "_gh_pr_state_for_branch", _boom_gh)

    followups: list[tuple[str, str]] = []

    actions = hygiene.sweep_worktrees(
        workspace_root=tmp_path,
        dry_run=False,
        file_followup=lambda title, body: followups.append((title, body)) or "url",
    )

    mirror_actions = [a for a in actions if a.path == str(mirror)]
    assert len(mirror_actions) == 1
    assert mirror_actions[0].disposition == "leave"
    assert gh_calls == []
    assert followups == []


# ---------------------------------------------------------------------------
# Top-level orchestration: log entry shape
# ---------------------------------------------------------------------------


def test_run_writes_session_hygiene_log_entry_on_skip(tmp_path, monkeypatch):
    """A skipped run still produces a structured log entry — that's how
    retro analysis spots whether the timer is firing too often."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    log_path = runtime_dir / "log.jsonl"

    # Force config to use our temp runtime so the log entry lands here.
    monkeypatch.setattr(hygiene, "RUNTIME_DIR", runtime_dir)
    monkeypatch.setattr("otto.log.LOG_PATH", log_path)

    # State.json says everything's idle, but we also force a non-quiescence
    # by raising in_progress_issue_count via the gh.issue_list shim.
    monkeypatch.setattr(hygiene, "_gather_in_progress_count", lambda: 1)
    monkeypatch.setattr(hygiene, "_gather_eligible_backlog_count", lambda: 0)
    monkeypatch.setattr(hygiene, "_gather_pane_jsonl_mtimes",
                        lambda s: {"A": None, "B": None, "C": None})
    # Make state.load() return all-idle state without touching disk.
    monkeypatch.setattr("otto.state.load", _all_idle_state)

    result = hygiene.run(trigger="timer")

    assert result["decision"] == "skipped"
    assert result["skip_reason"] == "in-progress-label"

    log_lines = log_path.read_text().strip().splitlines()
    assert len(log_lines) == 1
    import json
    entry = json.loads(log_lines[0])
    assert entry["cmd"] == "vm.session_hygiene"
    assert entry["args"]["decision"] == "skipped"
    assert entry["args"]["trigger"] == "timer"


def test_busy_error_when_lock_held(tmp_path, monkeypatch):
    """Concurrent invocations refuse-if-locked rather than racing."""
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setattr(hygiene, "RUNTIME_DIR", runtime_dir)

    # Hold the lock manually, then attempt a second hygiene run.
    import fcntl
    lock_path = runtime_dir / "session_hygiene.lock"
    fh = open(lock_path, "w")
    fcntl.flock(fh, fcntl.LOCK_EX)
    try:
        with pytest.raises(hygiene.HygieneBusyError):
            with hygiene._hygiene_lock():
                pass  # pragma: no cover — should not reach here
    finally:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
