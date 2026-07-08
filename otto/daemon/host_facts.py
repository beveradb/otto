"""Per-VM operational fact collector for the dashboard heartbeat.

One module-level entry point: ``collect(workspace_path) -> dict``.
Each helper is private and individually testable. Every subprocess
call is wrapped with a 2 s timeout so a stuck `tmux` or `git` cannot
delay the daemon tick.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time as _time
from typing import Any

from otto.daemon import env_vars

logger = logging.getLogger(__name__)

_SUBPROC_TIMEOUT_S = 2.0
_PROC_UPTIME = "/proc/uptime"
_ENV_KEYS_FILE = "/etc/wfm/env.keys"

_GIT_FETCH_INTERVAL_S = 60
_last_git_fetch_ts: float = 0.0


def _uptime_seconds(*, proc_uptime: str = _PROC_UPTIME) -> int:
    """Return integer uptime seconds, or 0 on any error."""
    try:
        with open(proc_uptime, "r") as fh:
            first = fh.read().split()[0]
        return int(float(first))
    except (OSError, ValueError, IndexError):
        return 0


def _disk_usage(path: str) -> dict[str, Any]:
    """Return {used_gb, total_gb, pct} for the FS containing ``path``.

    Empty dict on missing path or any other shutil error.
    """
    try:
        usage = shutil.disk_usage(path)
    except (OSError, FileNotFoundError):
        return {}
    total, used, _ = usage
    total_gb = round(total / (1024 ** 3), 2)
    used_gb = round(used / (1024 ** 3), 2)
    pct = round((used / total) * 100) if total else 0
    return {"used_gb": used_gb, "total_gb": total_gb, "pct": pct}


def _run(args: list[str], **kw) -> subprocess.CompletedProcess:
    """``subprocess.run`` with our standard kwargs."""
    return subprocess.run(
        args,
        capture_output=True, text=True, check=False,
        timeout=_SUBPROC_TIMEOUT_S, **kw,
    )


def _git_head(workspace: str) -> dict[str, Any]:
    """Return git HEAD facts for ``workspace``. Empty dict on any error."""
    try:
        log = _run(["git", "-C", workspace, "log", "-1", "--format=%h\t%s"])
        if log.returncode != 0 or "\t" not in log.stdout:
            return {}
        sha, subject = log.stdout.strip().split("\t", 1)

        status = _run(["git", "-C", workspace, "status", "--porcelain"])
        untracked = sum(1 for line in status.stdout.splitlines() if line.startswith("?? "))
        # Modified counts any line where M appears in the index column (X)
        # or the worktree column (Y) of the 2-char porcelain XY code.
        # Catches `M `, ` M`, `MM`, `AM`, `RM`, `CM`, etc. — the cases
        # `M `/` M` covered most real-world dirty trees, but AM (added
        # then modified) and rename/copy variants were silently missed.
        modified = sum(
            1 for line in status.stdout.splitlines()
            if len(line) >= 2 and (line[0] == "M" or line[1] == "M")
        )

        # Quietly fetch origin/main, capped at one fetch per minute, so
        # `behind_origin` reflects current upstream rather than whatever was
        # local at last `git pull`. The fetch is best-effort: a network
        # blip leaves the cached count stale rather than crashing the tick.
        global _last_git_fetch_ts
        now = _time.time()
        if now - _last_git_fetch_ts >= _GIT_FETCH_INTERVAL_S:
            _last_git_fetch_ts = now
            try:
                _run(["git", "-C", workspace, "fetch", "origin", "main", "--quiet"])
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pass  # behind_origin will be stale this tick; not fatal

        rev = _run(["git", "-C", workspace, "rev-list", "--count", "HEAD..origin/main"])
        behind = int(rev.stdout.strip()) if rev.returncode == 0 and rev.stdout.strip().isdigit() else 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}
    return {
        "sha": sha,
        "subject": subject,
        "behind_origin": behind,
        "untracked_count": untracked,
        "modified_count": modified,
    }


def _systemctl_is_active(unit: str) -> str:
    """Return the systemctl state string ('active' / 'failed' / etc.).
    Empty string on subprocess failure."""
    try:
        cp = _run(["systemctl", "is-active", unit])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return (cp.stdout or "").strip()


def _tmux_pane_count(session: str) -> int:
    """Return the number of panes in the named tmux session, or 0 if no
    session / tmux unreachable."""
    try:
        cp = _run(["tmux", "list-panes", "-t", session, "-a", "-F", "#{pane_id}"])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    if cp.returncode != 0:
        return 0
    return sum(1 for line in cp.stdout.splitlines() if line.strip())


def _claude_pids() -> int:
    """Count of running ``claude --permission-mode auto`` processes."""
    try:
        cp = _run(["pgrep", "-fc", "claude --permission-mode auto"])
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return 0
    out = (cp.stdout or "0").strip()
    return int(out) if out.isdigit() else 0


def _collect_env_vars(
    *,
    env_keys_file: str = _ENV_KEYS_FILE,
    envrc_file: str | None = None,
    environ: dict[str, str] | None = None,
) -> list[dict]:
    """Combine /etc/wfm/env.keys + ~/workspace/.envrc into the heartbeat shape."""
    environ = os.environ if environ is None else environ
    if envrc_file is None:
        envrc_file = os.path.expanduser("~/workspace/.envrc")

    out: list[dict] = []
    seen: set[str] = set()

    # Source 1: /etc/wfm/env via the .keys sidecar.
    try:
        with open(env_keys_file, "r") as fh:
            keys = [k.strip() for k in fh.read().splitlines() if k.strip()]
    except OSError:
        keys = []
    for key in keys:
        if key in environ:
            out.append(env_vars.describe(key, environ[key], "/etc/wfm/env"))
            seen.add(key)

    # Source 2: ~/workspace/.envrc parsed directly.
    try:
        with open(envrc_file, "r") as fh:
            content = fh.read()
    except OSError as exc:
        logger.debug("_collect_env_vars: could not read %s: %s", envrc_file, exc)
        content = ""
    parsed = env_vars.parse_envrc(content)
    for key, value in parsed.items():
        if key in seen:
            continue
        out.append(env_vars.describe(key, value, "~/workspace/.envrc"))
        seen.add(key)

    return out


def collect(workspace_path: str) -> dict[str, Any]:
    """Return the full extended-heartbeat payload for this VM."""
    return {
        "uptime_seconds": _uptime_seconds(),
        "kernel": os.uname().release,
        "disk": {
            "root": _disk_usage("/"),
            "runtime": _disk_usage("/var/lib/wfm-runtime"),
        },
        "git_head": _git_head(workspace_path),
        "bootstrap_state": _systemctl_is_active("wfm-bootstrap.service"),
        "tmux_pane_count": _tmux_pane_count("otto"),
        "claude_pids": _claude_pids(),
        "env_vars": _collect_env_vars(),
    }
