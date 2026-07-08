"""otto hygiene — periodic all-idle session hygiene (workspace#788).

Runs on a 1-hour systemd timer (`wfm-session-hygiene.timer`). Only does
work when ALL workers are quiescent — every slot idle, no in-progress
issue, no recent JSONL activity, no eligible-for-dispatch backlog.

What it does on a quiescence-pass:

1. For each worker pane (A/B/C — NEVER manager): graceful `/exit` →
   SIGTERM/SIGKILL fallback → ``claude update`` in the shell → respawn
   ``claude --permission-mode auto`` → dismiss the auto-mode consent
   prompt (#797) if it fires.
2. Worktree sweep across all repos: merged-clean → remove; merged-dirty
   → file follow-up + remove; open-PR → leave; stale-no-PR → file
   follow-up only.
3. Stray-file sweep: ``/tmp/wfm-screen*.png``, ``workspace-*-results/``.
4. Append a structured ``vm.session_hygiene`` entry to
   ``runtime/log.jsonl`` so the run is visible in the activity feed.

Architectural note. We mirror the #358 ``wfm-auto-update.timer``
pattern (timer → service → CLI) instead of adding a daemon rule because
``claude update`` can take 30s–2min — too heavy to run inside a daemon
tick which targets ~1s. The shipped per-slot recycle rule
(``recycle_idle.py``, #518) is left untouched and continues to handle
single-slot drift between hygiene runs.

Manager-pane safety invariant. The recycle loop iterates
``WORKER_SLOTS = ("A", "B", "C")`` only. The manager pane id is never
resolved, never killed, never sent any keystrokes. Tested directly
(see ``test_session_hygiene.py``) so future drift fails loudly.
"""
from __future__ import annotations

import contextlib
import dataclasses
import datetime
import fcntl
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from otto import claude_consent, gh, log, state
from otto.config import (
    CLAUDE_PROJECT_DIR,
    LABEL_PREFIX,
    LOG_PATH,
    REPOS,
    RUNTIME_DIR,
    OTTO_ROOT,
    WORKER_SLOTS,
    WORKSPACE_REPO,
    state_label,
)


# ---------------------------------------------------------------------------
# Tunables (env-overrideable)
# ---------------------------------------------------------------------------

# Quiescence threshold — JSONL mtime must be older than this for predicate 3
# to pass. Larger than per-slot recycle (600s) so this runs AFTER per-slot
# recycle has had a chance to clear obvious cases.
QUIESCENCE_SECONDS = int(os.environ.get("OTTO_HYGIENE_QUIESCENCE_SECONDS", "900"))

# Hard timeout for `claude update` to complete in a worker pane shell.
# Real upgrades take ~30-90s; 180s is a comfortable cap.
CLAUDE_UPDATE_TIMEOUT_S = int(os.environ.get("OTTO_HYGIENE_UPDATE_TIMEOUT_S", "180"))

# Marker echoed after `claude update` so we can detect completion without
# parsing prompt text. Random-ish to avoid colliding with claude output.
_UPDATE_MARKER = "OTTO_HYGIENE_UPDATE_DONE_8e4b1f2a"

# How long to poll for the auto-mode consent prompt after respawning claude.
# Prompt fires within a few seconds of `claude` startup if it fires at all.
CONSENT_PROMPT_POLL_S = int(os.environ.get("OTTO_HYGIENE_CONSENT_POLL_S", "12"))

# Stale-but-unmerged worktree threshold — file a follow-up issue if last
# commit is older than this AND no PR exists.
STALE_UNMERGED_DAYS = int(os.environ.get("OTTO_HYGIENE_STALE_UNMERGED_DAYS", "14"))

# Repos to sweep. Each name maps to the main-clone subdirectory under the
# workspace root. Matches the `/start` repo vocabulary — sourced from the
# configured repo roster (otto.yaml) rather than restated here.
SWEEP_REPOS: tuple[str, ...] = REPOS


# ---------------------------------------------------------------------------
# Quiescence predicates (pure functions, fully unit-testable)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class QuiescenceResult:
    passed: bool
    skip_reason: str | None  # None iff passed
    details: dict[str, Any]


def evaluate_quiescence(
    *,
    state_dict: dict,
    in_progress_issue_count: int,
    pane_jsonl_mtimes: dict[str, float | None],  # slot -> POSIX epoch or None
    eligible_backlog_count: int,
    now: float,
    quiescence_seconds: int,
) -> QuiescenceResult:
    """Evaluate the four predicates that gate a hygiene run.

    All must pass; first failing predicate names the ``skip_reason``.
    """
    active = state_dict.get("active_workers", {}) or {}
    busy_slots = [s for s in WORKER_SLOTS if active.get(s) is not None]
    if busy_slots:
        return QuiescenceResult(
            passed=False,
            skip_reason="active-worker-slot",
            details={"busy_slots": busy_slots},
        )

    if in_progress_issue_count > 0:
        return QuiescenceResult(
            passed=False,
            skip_reason="in-progress-label",
            details={"in_progress_issue_count": in_progress_issue_count},
        )

    too_recent: list[tuple[str, float]] = []
    for slot in WORKER_SLOTS:
        mtime = pane_jsonl_mtimes.get(slot)
        if mtime is None:
            # No JSONL yet — fresh pane. Treat as quiescent (no recent activity).
            continue
        idle_age = now - mtime
        if idle_age < quiescence_seconds:
            too_recent.append((slot, idle_age))
    if too_recent:
        return QuiescenceResult(
            passed=False,
            skip_reason="recent-pane-activity",
            details={"recent_panes": [
                {"slot": s, "idle_age_s": int(a)} for s, a in too_recent
            ]},
        )

    if eligible_backlog_count > 0:
        return QuiescenceResult(
            passed=False,
            skip_reason="eligible-backlog",
            details={"eligible_backlog_count": eligible_backlog_count},
        )

    return QuiescenceResult(passed=True, skip_reason=None, details={})


# ---------------------------------------------------------------------------
# Worktree disposition (pure function)
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class WorktreeFacts:
    path: str
    branch: str
    dirty: bool
    pr_state: str | None  # "MERGED" | "OPEN" | "CLOSED" | None (no PR)
    last_commit_age_days: float


@dataclasses.dataclass(frozen=True)
class WorktreeDisposition:
    action: str  # "remove" | "file_followup_then_remove" | "leave" | "file_followup_only"
    reason: str


# Permanent read-only mirror worktrees (workspace#1486). The `*-dev-readonly`
# and `*-main-readonly` siblings are intentional, always-clean reflections of
# origin/dev and origin/main maintained by
# `docs/archive/scripts/refresh-mirrors.sh`. They never have a PR and go
# "stale" whenever their repo's dev/main branch hasn't received a commit
# within STALE_UNMERGED_DAYS, which used to trip the file_followup_only path
# and file recurring false-positive triage issues. Skip them unconditionally.
MIRROR_WORKTREE_SUFFIXES: tuple[str, ...] = ("-dev-readonly", "-main-readonly")


def _is_protected_mirror_worktree(path: str) -> bool:
    """True iff ``path``'s basename ends in a protected mirror suffix.

    Suffix match (not substring) so an incidental ``backend-readonly-feature``
    branch worktree is still swept normally.
    """
    return Path(path).name.endswith(MIRROR_WORKTREE_SUFFIXES)


def classify_worktree(facts: WorktreeFacts, *, stale_threshold_days: int = STALE_UNMERGED_DAYS) -> WorktreeDisposition:
    """Decide what to do with a worktree given its branch + PR + dirty state."""
    # Permanent read-only dev/main mirror worktrees are never swept — they
    # have no PR and intentionally track origin/dev|main forever (workspace#1486).
    if _is_protected_mirror_worktree(facts.path):
        return WorktreeDisposition(
            action="leave",
            reason="protected read-only dev/main mirror worktree",
        )
    if facts.pr_state == "MERGED":
        if facts.dirty:
            return WorktreeDisposition(
                action="file_followup_then_remove",
                reason=f"PR merged but worktree {facts.path} has uncommitted changes",
            )
        return WorktreeDisposition(action="remove", reason="PR merged and worktree clean")
    if facts.pr_state == "OPEN":
        return WorktreeDisposition(action="leave", reason="PR is open")
    # No PR (None) or PR CLOSED-without-merge — both treated the same:
    # if recent work, leave alone; if stale, file a follow-up.
    if facts.last_commit_age_days <= stale_threshold_days:
        return WorktreeDisposition(action="leave", reason="recent activity, no PR")
    return WorktreeDisposition(
        action="file_followup_only",
        reason=f"no PR and last commit {int(facts.last_commit_age_days)}d ago",
    )


# ---------------------------------------------------------------------------
# Stray-file pattern matching (pure)
# ---------------------------------------------------------------------------


_STRAY_TMP_RE = re.compile(r"wfm-screen.*\.png$")
_STRAY_RESULTS_DIR_RE = re.compile(r"^workspace-.*-results$")


def is_stray_tmp_file(name: str) -> bool:
    return bool(_STRAY_TMP_RE.search(name))


def is_stray_results_dir(name: str) -> bool:
    return bool(_STRAY_RESULTS_DIR_RE.match(name))


# ---------------------------------------------------------------------------
# Backend operations: pane content polling, claude kill, /exit, claude update
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def _pane_capture(pane_id: str) -> str:
    """Capture the visible pane contents via tmux. Empty string on error."""
    try:
        proc = subprocess.run(
            ["tmux", "capture-pane", "-t", pane_id, "-p"],
            capture_output=True, text=True, check=False,
        )
        return proc.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def _pane_send_text(pane_id: str, text: str) -> None:
    """Send literal text into the pane (no Enter — caller follows with submit_return)."""
    subprocess.run(
        ["tmux", "send-keys", "-t", pane_id, text],
        check=True,
    )


def _pane_submit_return(pane_id: str) -> None:
    """Press Enter in the pane."""
    subprocess.run(
        ["tmux", "send-keys", "-t", pane_id, "Enter"],
        check=True,
    )


def _pane_press(pane_id: str, key: str) -> None:
    """Press a single named key (e.g. ``Escape``, ``1``)."""
    subprocess.run(
        ["tmux", "send-keys", "-t", pane_id, key],
        check=True,
    )


def _wait_for_marker(pane_id: str, marker: str, deadline_s: float, *, poll_interval: float = 1.0) -> bool:
    """Poll pane content for ``marker`` until found or deadline elapses.

    Returns True if marker found, False on timeout.
    """
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        content = _pane_capture(pane_id)
        if marker in content:
            return True
        time.sleep(poll_interval)
    return False


# Auto-mode consent prompt signature (#797). The prompt looks like:
#   ❯1. Yes, and make it my default mode
#     2. Yes, enable auto mode
#     3. No, exit
#
# Match on "make it my default mode" — distinctive enough that it can't
# collide with normal claude output, robust to minor wording changes.
_CONSENT_PROMPT_SIGNATURE = re.compile(
    r"make it my default mode|Yes, enable auto mode",
    re.IGNORECASE,
)


def _maybe_dismiss_consent_prompt(pane_id: str, *, poll_seconds: int) -> bool:
    """Poll for the auto-mode consent prompt; if seen, send "1" + Enter to dismiss.

    Returns True iff a prompt was seen and dismissed. False means no prompt
    fired in the poll window — also a normal/expected outcome.

    Direct fix for #797: hygiene runs that trigger a real ``claude update``
    have high probability of hitting the consent prompt on respawn. Without
    this helper hygiene would re-create the very wedge it's trying to clear.
    """
    deadline = time.time() + poll_seconds
    while time.time() < deadline:
        content = _pane_capture(pane_id)
        if _CONSENT_PROMPT_SIGNATURE.search(content):
            # "1" selects "Yes, and make it my default mode" — same as
            # what Alice has consented to historically; persists for
            # future launches so the prompt won't re-fire on next respawn.
            _pane_press(pane_id, "1")
            time.sleep(0.3)
            _pane_submit_return(pane_id)
            return True
        time.sleep(1.0)
    return False


# Process-tree helpers — read /proc directly. Mirrors apply.py's helpers
# so hygiene can work without depending on daemon import surface.
def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
    except OSError:
        return False


def _resolve_pane_pid(pane_id: str) -> int:
    """The PID of the bash process inside the pane (tmux records it)."""
    proc = subprocess.run(
        ["tmux", "display-message", "-p", "-t", pane_id, "#{pane_pid}"],
        capture_output=True, text=True, check=True,
    )
    return int(proc.stdout.strip())


def _comm(pid: int) -> str:
    try:
        return Path(f"/proc/{pid}/comm").read_text().strip()
    except OSError:
        return ""


def _walk_descendants(root_pid: int) -> list[int]:
    """All descendant PIDs (DFS), root excluded. Single /proc snapshot."""
    by_parent: dict[int, list[int]] = {}
    try:
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            # /proc/<pid>/stat: pid (comm) state ppid ...
            # comm can contain spaces; find the closing paren and then split.
            close_paren = stat.rfind(")")
            if close_paren < 0:
                continue
            tail = stat[close_paren + 2 :].split()
            if len(tail) < 2:
                continue
            ppid = int(tail[1])
            try:
                pid = int(entry.name)
            except ValueError:
                continue
            by_parent.setdefault(ppid, []).append(pid)
    except OSError:
        return []
    out: list[int] = []
    stack = list(by_parent.get(root_pid, []))
    while stack:
        pid = stack.pop()
        out.append(pid)
        stack.extend(by_parent.get(pid, []))
    return out


def _find_claude_pid(pane_pid: int) -> int | None:
    for pid in _walk_descendants(pane_pid):
        if _comm(pid) == "claude":
            return pid
    return None


def _wait_for_exit(pid: int, deadline_s: float) -> bool:
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.2)
    return not _alive(pid)


def _send_signal_safe(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


# ---------------------------------------------------------------------------
# Per-pane recycle: /exit → fallback kill → claude update → respawn → consent
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class RecycleOutcome:
    slot: str
    exit_method: str  # "exit-keyword" | "sigterm-fallback" | "sigkill-fallback" | "no-claude-found"
    claude_update_completed: bool
    consent_prompt_dismissed: bool
    respawn_sent: bool
    error: str | None = None


def recycle_worker(
    *,
    slot: str,
    pane_id: str,
    workspace_root: str,
    update_timeout_s: int = CLAUDE_UPDATE_TIMEOUT_S,
    consent_poll_s: int = CONSENT_PROMPT_POLL_S,
) -> RecycleOutcome:
    """End-to-end recycle of a single worker pane.

    Order: ``/exit`` (graceful) → SIGTERM/SIGKILL (fallback) → ``claude
    update`` → respawn ``claude --permission-mode auto`` → maybe dismiss
    consent prompt. Each step is fail-soft — a failed claude update still
    triggers respawn (worker comes up on the OLD binary, but is at least
    not wedged).
    """
    try:
        pane_pid = _resolve_pane_pid(pane_id)
    except (subprocess.CalledProcessError, ValueError) as e:
        return RecycleOutcome(
            slot=slot,
            exit_method="no-claude-found",
            claude_update_completed=False,
            consent_prompt_dismissed=False,
            respawn_sent=False,
            error=f"could not resolve pane pid: {e}",
        )

    # Step 1: /exit graceful path. Send into claude TUI.
    claude_pid = _find_claude_pid(pane_pid)
    exit_method: str
    if claude_pid is None:
        exit_method = "no-claude-found"
    else:
        try:
            _pane_send_text(pane_id, "/exit")
            _pane_submit_return(pane_id)
        except subprocess.CalledProcessError:
            pass
        if _wait_for_exit(claude_pid, deadline_s=8.0):
            exit_method = "exit-keyword"
        else:
            # Fallback: SIGTERM, then SIGKILL.
            _send_signal_safe(claude_pid, signal.SIGTERM)
            if _wait_for_exit(claude_pid, deadline_s=8.0):
                exit_method = "sigterm-fallback"
            else:
                _send_signal_safe(claude_pid, signal.SIGKILL)
                _wait_for_exit(claude_pid, deadline_s=4.0)
                exit_method = "sigkill-fallback"

        # Sweep stragglers (orphan MCP children that survived their parent).
        for pid in _walk_descendants(pane_pid):
            if _comm(pid) and _alive(pid):
                # Don't kill the bash shell — it's the pane's pane_pid path's
                # main process. We're walking descendants, so bash isn't in
                # this list anyway, but be defensive.
                if pid == pane_pid:
                    continue
                _send_signal_safe(pid, signal.SIGKILL)

    # Brief pause so bash redraws prompt before we type the next command.
    time.sleep(0.4)

    # Step 2: claude update; echo MARKER. We use a marker to detect completion
    # robustly without parsing prompt glyphs.
    try:
        _pane_send_text(pane_id, f"claude update; echo {_UPDATE_MARKER}")
        _pane_submit_return(pane_id)
    except subprocess.CalledProcessError as e:
        return RecycleOutcome(
            slot=slot,
            exit_method=exit_method,
            claude_update_completed=False,
            consent_prompt_dismissed=False,
            respawn_sent=False,
            error=f"failed to send claude update: {e}",
        )

    update_completed = _wait_for_marker(
        pane_id, _UPDATE_MARKER, deadline_s=update_timeout_s,
    )

    # Workspace#908 — re-ensure the auto-mode consent flag in
    # ~/.claude/settings.json BEFORE respawning. workspace#797 set the
    # flag on `otto setup`, but the file has been observed drifting (the
    # claude binary itself rewrites settings.json when mutating
    # enabledPlugins, dropping unknown keys like skipAutoPermissionPrompt).
    # Idempotent — no-op when already set.
    #
    # Catch BROADLY (Exception): the systemd timer-spawned hygiene service
    # may have ``ProtectHome=read-only`` without ``~/.claude`` in
    # ``ReadWritePaths``, in which case the atomic write raises ``OSError:
    # [Errno 30] Read-only file system``. The dismiss helper below is the
    # runtime backstop. Failure to re-ensure must not block recycle.
    try:
        claude_consent.ensure_skip_auto_permission_prompt()
    except Exception:  # noqa: BLE001 — best-effort, must not block recycle
        pass

    # Step 3: respawn claude. Same command setup.py uses.
    try:
        _pane_send_text(pane_id, f'cd "{workspace_root}" && claude --permission-mode auto')
        _pane_submit_return(pane_id)
        respawn_sent = True
    except subprocess.CalledProcessError as e:
        return RecycleOutcome(
            slot=slot,
            exit_method=exit_method,
            claude_update_completed=update_completed,
            consent_prompt_dismissed=False,
            respawn_sent=False,
            error=f"failed to send respawn: {e}",
        )

    # Step 4: Maybe dismiss the auto-mode consent prompt (#797).
    consent_dismissed = _maybe_dismiss_consent_prompt(pane_id, poll_seconds=consent_poll_s)

    return RecycleOutcome(
        slot=slot,
        exit_method=exit_method,
        claude_update_completed=update_completed,
        consent_prompt_dismissed=consent_dismissed,
        respawn_sent=respawn_sent,
    )


# ---------------------------------------------------------------------------
# Worktree sweep
# ---------------------------------------------------------------------------


def _list_worktrees(repo_dir: Path) -> list[dict[str, str]]:
    """Run ``git worktree list --porcelain`` in ``repo_dir`` and return parsed records."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "worktree", "list", "--porcelain"],
            capture_output=True, text=True, check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return []
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        if " " in line:
            key, _, value = line.partition(" ")
            current[key] = value
        else:
            current[line] = ""
    if current:
        records.append(current)
    return records


def _branch_for_worktree(record: dict[str, str]) -> str | None:
    """Extract branch name from a worktree porcelain record (refs/heads/<name>)."""
    branch_ref = record.get("branch")
    if not branch_ref:
        return None
    if branch_ref.startswith("refs/heads/"):
        return branch_ref[len("refs/heads/"):]
    return branch_ref


def _is_dirty(worktree_path: Path) -> bool:
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "status", "--porcelain"],
            capture_output=True, text=True, check=True,
        )
        return bool(proc.stdout.strip())
    except (FileNotFoundError, subprocess.CalledProcessError):
        # Couldn't determine — treat as dirty to be safe (won't auto-remove).
        return True


def _last_commit_age_days(worktree_path: Path) -> float:
    """Days since the last commit on the worktree's HEAD. ``inf`` on error."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "log", "-1", "--format=%ct"],
            capture_output=True, text=True, check=True,
        )
        ts = int(proc.stdout.strip())
        return (time.time() - ts) / 86400.0
    except (FileNotFoundError, subprocess.CalledProcessError, ValueError):
        return float("inf")


def _gh_pr_state_for_branch(branch: str, *, repo: str) -> str | None:
    """Look up the PR state for a head branch. Returns "MERGED"/"OPEN"/"CLOSED" or None."""
    try:
        proc = subprocess.run(
            [
                "gh", "pr", "list", "--repo", repo,
                "--head", branch, "--state", "all",
                "--json", "state,mergedAt", "--limit", "5",
            ],
            capture_output=True, text=True, check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None
    import json as _json
    try:
        prs = _json.loads(proc.stdout)
    except _json.JSONDecodeError:
        return None
    if not prs:
        return None
    # Multiple PRs on same branch is rare; prefer most recently merged, else first.
    merged = [p for p in prs if p.get("mergedAt")]
    if merged:
        return "MERGED"
    open_ = [p for p in prs if p.get("state") == "OPEN"]
    if open_:
        return "OPEN"
    return "CLOSED"


def _is_patch_merged_to_main(worktree_path: Path, main_clone: Path) -> bool:
    """Detect a squash-merged branch via patch-equivalence to origin/main.

    `git cherry origin/main <branch-tip>` lists branch commits that are
    NOT already in origin/main *as patch-equivalents*. If the output is
    empty (no unique commits), all branch commits have been incorporated
    into main — typically via a squash-merge that deleted the head ref.

    This is the "merged + branch deleted" path that ``gh pr list --head``
    can't see (the head ref no longer exists, so GH search returns
    nothing). Without this fallback, squash-merged worktrees would sit
    on disk indefinitely until they cross the 14-day stale threshold.

    Returns True iff every commit on the worktree's HEAD has a
    patch-equivalent on origin/main. Returns False on any error so the
    caller falls back to the no-PR path (safer than auto-removing).
    """
    try:
        # Resolve worktree HEAD SHA.
        head = subprocess.run(
            ["git", "-C", str(worktree_path), "rev-parse", "HEAD"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False

    # `git cherry` outputs lines starting with `+` for unique commits and
    # `-` for patch-equivalent commits. We want zero `+` lines for "fully
    # merged". Use --abbrev=0 form for stable parsing.
    try:
        proc = subprocess.run(
            ["git", "-C", str(main_clone), "cherry", "origin/main", head],
            capture_output=True, text=True, check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return False

    for line in proc.stdout.splitlines():
        if line.startswith("+ "):
            return False
    return True


def _gh_repo_url(repo_short: str) -> str | None:
    """Map ``backend`` → ``<owner>/backend`` etc.

    The owner is taken from the configured workspace repo (otto.yaml), so a
    ``repo_short`` resolves to ``<owner>/<repo_short>``. Returns ``None`` when
    no owner is configured.
    """
    owner = WORKSPACE_REPO.split("/", 1)[0] if WORKSPACE_REPO else ""
    return f"{owner}/{repo_short}" if owner else None


@dataclasses.dataclass
class WorktreeAction:
    repo: str
    path: str
    branch: str
    disposition: str
    reason: str
    followup_issue_url: str | None = None
    removed: bool = False


def sweep_worktrees(
    *,
    workspace_root: Path,
    dry_run: bool = False,
    file_followup: Callable[[str, str], str] | None = None,
) -> list[WorktreeAction]:
    """Walk every repo's worktrees, classify, and act.

    ``file_followup``: callback (title, body) → issue_url. Injectable for
    testing. Real callers pass a wrapper around ``otto.commands.task.add``.
    """
    actions: list[WorktreeAction] = []

    for repo_short in SWEEP_REPOS:
        main_clone = workspace_root / f"{repo_short}-main-readonly"
        if repo_short == "workspace":
            # The workspace repo's own clone IS the workspace_root itself,
            # not a sibling subdirectory.
            main_clone = workspace_root

        if not main_clone.exists():
            continue

        records = _list_worktrees(main_clone)
        for rec in records:
            wt_path_str = rec.get("worktree", "")
            if not wt_path_str:
                continue
            wt_path = Path(wt_path_str)
            # Skip the main clone itself — never remove.
            try:
                if wt_path.resolve() == main_clone.resolve():
                    continue
            except OSError:
                continue

            branch = _branch_for_worktree(rec)
            if branch is None:
                continue

            # Permanent read-only dev/main mirror worktrees: never swept, and
            # skip the per-hour `gh pr list` round-trip entirely (workspace#1486).
            if _is_protected_mirror_worktree(str(wt_path)):
                actions.append(
                    WorktreeAction(
                        repo=repo_short,
                        path=str(wt_path),
                        branch=branch,
                        disposition="leave",
                        reason="protected read-only dev/main mirror worktree",
                    )
                )
                continue

            dirty = _is_dirty(wt_path)
            age_days = _last_commit_age_days(wt_path)
            pr_state = _gh_pr_state_for_branch(branch, repo=_gh_repo_url(repo_short))

            # If no PR was found via `gh pr list --head` (typical for
            # squash-merged branches whose head ref was deleted), check
            # patch-equivalence against origin/main directly. This catches
            # the "merged + branch deleted" path that gh search misses.
            if pr_state is None and _is_patch_merged_to_main(wt_path, main_clone):
                pr_state = "MERGED"

            facts = WorktreeFacts(
                path=str(wt_path),
                branch=branch,
                dirty=dirty,
                pr_state=pr_state,
                last_commit_age_days=age_days,
            )
            disp = classify_worktree(facts)

            action = WorktreeAction(
                repo=repo_short,
                path=str(wt_path),
                branch=branch,
                disposition=disp.action,
                reason=disp.reason,
            )

            if dry_run:
                actions.append(action)
                continue

            if disp.action == "remove":
                _remove_worktree(main_clone, wt_path)
                action.removed = True
            elif disp.action == "file_followup_then_remove":
                if file_followup is not None:
                    diff_snippet = _capture_diff(wt_path)
                    body = (
                        f"Worktree at `{wt_path}` (branch `{branch}`, repo `{repo_short}`) "
                        f"has a merged PR but uncommitted changes were found by the "
                        f"otto session-hygiene sweep. Review and either commit/discard "
                        f"the changes, or close this issue if the diff is harmless.\n\n"
                        f"## Diff snippet\n```\n{diff_snippet[:4000]}\n```\n\n"
                        f"_Filed by `otto hygiene` (workspace#788)._"
                    )
                    title = f"hygiene: post-merge dirty leftovers in {wt_path.name}"
                    action.followup_issue_url = file_followup(title, body)
                _remove_worktree(main_clone, wt_path)
                action.removed = True
            elif disp.action == "file_followup_only":
                if file_followup is not None:
                    body = (
                        f"Worktree at `{wt_path}` (branch `{branch}`, repo `{repo_short}`) "
                        f"has no associated PR and the last commit is "
                        f"{int(age_days)}d old. The otto session-hygiene sweep flagged "
                        f"this for human review — decide whether to ship the work, "
                        f"abandon the branch, or convert it into a tracked issue.\n\n"
                        f"_Filed by `otto hygiene` (workspace#788)._"
                    )
                    title = f"hygiene: stale unmerged worktree {wt_path.name}"
                    action.followup_issue_url = file_followup(title, body)
            # "leave" → no-op.

            actions.append(action)

    return actions


def _capture_diff(worktree_path: Path) -> str:
    """Return ``git diff HEAD`` output for a worktree (uncommitted changes)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(worktree_path), "diff", "HEAD"],
            capture_output=True, text=True, check=False,
        )
        return proc.stdout
    except (FileNotFoundError, subprocess.CalledProcessError):
        return ""


def _remove_worktree(main_clone: Path, worktree_path: Path) -> None:
    """Best-effort ``git worktree remove``; falls back to ``--force`` on lock."""
    try:
        subprocess.run(
            ["git", "-C", str(main_clone), "worktree", "remove", str(worktree_path)],
            check=True, capture_output=True, text=True,
        )
        return
    except subprocess.CalledProcessError:
        pass
    # Force path — locked or working-copy-modified worktrees.
    subprocess.run(
        ["git", "-C", str(main_clone), "worktree", "remove", "--force", str(worktree_path)],
        check=False, capture_output=True, text=True,
    )


# ---------------------------------------------------------------------------
# Stray-file sweep
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class StraySweepAction:
    path: str
    kind: str  # "tmp-screen" | "results-dir"
    removed: bool


def sweep_strays(
    *,
    tmp_dir: Path = Path("/tmp"),
    workspace_root: Path,
    dry_run: bool = False,
) -> list[StraySweepAction]:
    actions: list[StraySweepAction] = []

    # /tmp/wfm-screen*.png
    if tmp_dir.exists():
        for entry in tmp_dir.iterdir():
            if entry.is_file() and is_stray_tmp_file(entry.name):
                action = StraySweepAction(path=str(entry), kind="tmp-screen", removed=False)
                if not dry_run:
                    try:
                        entry.unlink()
                        action.removed = True
                    except OSError:
                        pass
                actions.append(action)

    # workspace_root/workspace-*-results/
    if workspace_root.exists():
        for entry in workspace_root.iterdir():
            if entry.is_dir() and is_stray_results_dir(entry.name):
                action = StraySweepAction(path=str(entry), kind="results-dir", removed=False)
                if not dry_run:
                    try:
                        import shutil
                        shutil.rmtree(entry)
                        action.removed = True
                    except OSError:
                        pass
                actions.append(action)

    return actions


# ---------------------------------------------------------------------------
# Top-level orchestration
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def _hygiene_lock():
    """Refuse-if-locked flock on runtime/session_hygiene.lock.

    Raises ``HygieneBusyError`` if another invocation is in progress.
    """
    RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = RUNTIME_DIR / "session_hygiene.lock"
    fh = open(lock_path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        fh.close()
        raise HygieneBusyError(
            "another otto hygiene run is in progress (lock held); "
            "wait for it to finish or remove the lock manually"
        )
    try:
        yield
    finally:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


class HygieneBusyError(RuntimeError):
    """Raised when the hygiene flock can't be acquired (concurrent run)."""


def _gather_in_progress_count() -> int:
    """Count open issues with ``wfm:state:in-progress`` label."""
    try:
        issues = gh.issue_list(
            repo=WORKSPACE_REPO,
            labels=[state_label("in-progress")],
            state="open",
            limit=50,
        )
    except gh.GhError:
        # Conservative: treat as "non-quiescent" if we can't tell. This errs
        # toward not running hygiene, which is the safer side of the bet.
        return 1_000_000
    return len(issues)


def _gather_eligible_backlog_count() -> int:
    """Count open backlog/needs-triage issues without gating, claim, or pause labels."""
    try:
        issues = gh.issue_list(
            repo=WORKSPACE_REPO,
            labels=[state_label("backlog")],
            state="open",
            limit=50,
        )
    except gh.GhError:
        return 1_000_000
    eligible = 0
    for issue_dict in issues:
        labels = {lab.get("name", "") for lab in issue_dict.get("labels", [])}
        if any(lab.startswith(f"{LABEL_PREFIX}claimed-by:") for lab in labels):
            continue
        if state_label("gated") in labels:
            continue
        if f"{LABEL_PREFIX}rate-limit-pause" in labels:
            continue
        eligible += 1
    return eligible


def _gather_pane_jsonl_mtimes(state_dict: dict) -> dict[str, float | None]:
    """Map slot → most recent JSONL mtime for that slot's last_claude_session_uuid."""
    out: dict[str, float | None] = {}
    panes = state_dict.get("panes", {}) or {}
    for slot in WORKER_SLOTS:
        pane = panes.get(slot, {})
        uuid = pane.get("last_claude_session_uuid") if isinstance(pane, dict) else None
        if not uuid:
            out[slot] = None
            continue
        jsonl = CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"
        try:
            out[slot] = jsonl.stat().st_mtime
        except OSError:
            out[slot] = None
    return out


def run(
    *,
    trigger: str = "manual",
    force: bool = False,
    dry_run: bool = False,
    skip_recycle: bool = False,
    skip_worktrees: bool = False,
    skip_strays: bool = False,
    by_pane: str = "hygiene",
) -> dict[str, Any]:
    """Top-level entrypoint. Acquires the hygiene flock, evaluates predicates,
    runs sub-tasks, emits a structured ``vm.session_hygiene`` log entry.

    Returns the entry dict (also persisted to ``runtime/log.jsonl``).
    """
    started = time.time()
    workspace_root = Path(os.environ.get("OTTO_WORKSPACE_ROOT", str(OTTO_ROOT.parent)))

    with _hygiene_lock():
        s = state.load()
        in_progress = _gather_in_progress_count()
        eligible = _gather_eligible_backlog_count()
        jsonl_mtimes = _gather_pane_jsonl_mtimes(s)
        quiescence = evaluate_quiescence(
            state_dict=s,
            in_progress_issue_count=in_progress,
            pane_jsonl_mtimes=jsonl_mtimes,
            eligible_backlog_count=eligible,
            now=time.time(),
            quiescence_seconds=QUIESCENCE_SECONDS,
        )

        if not quiescence.passed and not force:
            entry_args = {
                "trigger": trigger,
                "decision": "skipped",
                "skip_reason": quiescence.skip_reason,
                "quiescence_details": quiescence.details,
                "panes_recycled": [],
                "worktrees_actioned": [],
                "follow_up_issues_filed": [],
                "stray_files_swept": [],
                "duration_seconds": int(time.time() - started),
            }
            log.append(cmd="vm.session_hygiene", args=entry_args, result="ok", by_pane=by_pane)
            return entry_args

        # Recycle phase
        recycle_outcomes: list[dict[str, Any]] = []
        if not skip_recycle and not dry_run:
            for slot in WORKER_SLOTS:
                pane = s.get("panes", {}).get(slot)
                if pane is None:
                    continue
                pane_id = pane.get("iterm_session_uuid")
                if not pane_id:
                    continue
                outcome = recycle_worker(
                    slot=slot,
                    pane_id=pane_id,
                    workspace_root=str(workspace_root),
                )
                recycle_outcomes.append(dataclasses.asdict(outcome))

                # Persist last_recycled_at the same way apply_recycle_idle_worker does.
                def _mut(s_inner, slot_=slot):
                    pane_inner = s_inner.get("panes", {}).get(slot_)
                    if pane_inner is not None:
                        pane_inner["last_recycled_at"] = _now_iso()
                state.locked_update(_mut)

        # Worktree sweep phase
        worktree_actions: list[WorktreeAction] = []
        followups: list[dict[str, str]] = []
        if not skip_worktrees:
            def _file_followup(title: str, body: str) -> str:
                from otto.commands import task as task_cmd
                url = task_cmd.add(
                    raw_text=f"{title}\n\n{body}",
                    source="auditor",
                    by_pane="hygiene",
                )
                followups.append({"title": title, "url": url})
                return url
            cb = None if dry_run else _file_followup
            worktree_actions = sweep_worktrees(
                workspace_root=workspace_root,
                dry_run=dry_run,
                file_followup=cb,
            )

        # Stray-file sweep phase
        stray_actions: list[StraySweepAction] = []
        if not skip_strays:
            stray_actions = sweep_strays(
                workspace_root=workspace_root,
                dry_run=dry_run,
            )

        entry_args = {
            "trigger": trigger,
            "decision": "ran",
            "skip_reason": None,
            "force": force,
            "dry_run": dry_run,
            "panes_recycled": recycle_outcomes,
            "worktrees_actioned": [dataclasses.asdict(a) for a in worktree_actions],
            "follow_up_issues_filed": followups,
            "stray_files_swept": [dataclasses.asdict(s) for s in stray_actions],
            "duration_seconds": int(time.time() - started),
        }
        log.append(cmd="vm.session_hygiene", args=entry_args, result="ok", by_pane=by_pane)
        return entry_args


# ---------------------------------------------------------------------------
# CLI entry — registered from cli.py
# ---------------------------------------------------------------------------


def cli(args) -> int:
    try:
        result = run(
            trigger=args.trigger,
            force=args.force,
            dry_run=args.dry_run,
            skip_recycle=args.skip_recycle,
            skip_worktrees=args.skip_worktrees,
            skip_strays=args.skip_strays,
        )
    except HygieneBusyError as e:
        print(f"otto hygiene: {e}", file=sys.stderr)
        return 2

    decision = result.get("decision")
    if decision == "skipped":
        print(
            f"otto hygiene: skipped — {result.get('skip_reason')} "
            f"({result.get('quiescence_details', {})})",
            file=sys.stderr,
        )
    else:
        recycled = result.get("panes_recycled", [])
        wt = result.get("worktrees_actioned", [])
        strays = result.get("stray_files_swept", [])
        followups = result.get("follow_up_issues_filed", [])
        print(
            f"otto hygiene: ran ({result.get('duration_seconds')}s) — "
            f"{len(recycled)} pane(s) recycled, "
            f"{len(wt)} worktree(s) actioned, "
            f"{len(followups)} follow-up issue(s) filed, "
            f"{len(strays)} stray(s) swept",
            file=sys.stderr,
        )
    return 0
