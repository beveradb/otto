"""otto daemon — start/stop/status/tick/pause/resume."""
from __future__ import annotations

import json
import sys

from otto import config, state
from otto.daemon import process, tick as tick_mod


def cmd_start(*, foreground: bool = False) -> int:
    pid = process.start(foreground=foreground)
    print(f"daemon started (pid {pid})", file=sys.stderr)
    return 0


def cmd_stop() -> int:
    s = process.stop()
    if s["running"]:
        print(f"daemon stopped (was pid {s['pid']})", file=sys.stderr)
    else:
        print("daemon was not running", file=sys.stderr)
    return 0


def cmd_status(*, json_output: bool = False) -> int:
    s = process.status()
    log_path = config.DAEMON_LOG_PATH
    last_lines: list[dict] = []
    if log_path.exists():
        with open(log_path) as fh:
            tail = fh.readlines()[-5:]
        for line in tail:
            try:
                last_lines.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    info = {
        "running": s["running"],
        "pid": s.get("pid"),
        "log_path": str(log_path),
        "recent_ticks": last_lines,
    }
    if json_output:
        json.dump(info, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    state_word = "running" if s["running"] else "stopped"
    pid_disp = s.get("pid")
    print(f"otto daemon: {state_word} (pid {pid_disp})")
    print(f"log:        {log_path}")
    if last_lines:
        last = last_lines[-1]
        print(
            f"last tick:  {last.get('ts')} (#{last.get('tick_num')}, "
            f"action_count={last.get('action_count')})"
        )
    return 0


def cmd_tick() -> int:
    entry = tick_mod.tick_once()
    print(
        f"tick #{entry['tick_num']}: {entry['action_count']} action(s)",
        file=sys.stderr,
    )
    json.dump(entry, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


def cmd_pause() -> int:
    state.set_daemon_enabled(False)
    print("daemon paused (process keeps running but ticks no-op)", file=sys.stderr)
    return 0


def cmd_resume() -> int:
    state.set_daemon_enabled(True)
    print("daemon resumed", file=sys.stderr)
    return 0


def cmd_agent_mode(*, mode: str | None) -> int:
    """Show or set the daemon's wake-pipe agent mode (workspace#208).

    ``mode is None`` ⇒ show current value. Otherwise persist the new value
    in state.json and confirm. Validation lives in ``state.set_agent_mode``.
    """
    if mode is None:
        print(state.get_agent_mode())
        return 0
    state.set_agent_mode(mode)
    print(f"daemon agent-mode: {mode}", file=sys.stderr)
    return 0
