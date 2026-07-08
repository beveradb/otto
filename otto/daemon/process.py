"""Daemon process lifecycle: fork/detach, pidfile management, signal handling."""
from __future__ import annotations

import os
import signal
import sys
import time

from otto import config


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists but we can't signal
    return True


def _read_pid() -> int | None:
    path = config.DAEMON_PID_PATH
    if not path.exists():
        return None
    raw = path.read_text().strip()
    try:
        return int(raw)
    except ValueError:
        return None


def status() -> dict:
    """Return {running, pid, [stale]} for the daemon process."""
    pid = _read_pid()
    if pid is None:
        return {"running": False, "pid": None}
    if _is_pid_alive(pid):
        return {"running": True, "pid": pid}
    return {"running": False, "pid": pid, "stale": True}


def start(*, foreground: bool = False) -> int:
    """Start the daemon. Returns the daemon's PID. If foreground=True, blocks here."""
    s = status()
    if s["running"]:
        raise RuntimeError(f"daemon already running (pid {s['pid']})")
    if s.get("stale"):
        config.DAEMON_PID_PATH.unlink()

    config.DAEMON_PID_PATH.parent.mkdir(parents=True, exist_ok=True)

    if foreground:
        from otto.daemon import tick
        config.DAEMON_PID_PATH.write_text(str(os.getpid()))
        try:
            tick.run_forever()
        finally:
            try:
                config.DAEMON_PID_PATH.unlink()
            except FileNotFoundError:
                pass
        return os.getpid()

    # Detach via double-fork (POSIX)
    pid = os.fork()
    if pid > 0:
        # Parent — wait briefly for child to write pidfile
        for _ in range(50):
            if config.DAEMON_PID_PATH.exists():
                return int(config.DAEMON_PID_PATH.read_text().strip())
            time.sleep(0.1)
        raise RuntimeError("daemon child failed to write pidfile within 5s")

    # First child
    os.setsid()
    pid = os.fork()
    if pid > 0:
        os._exit(0)

    # Second child = the daemon. Redirect stdio.
    sys.stdout.flush()
    sys.stderr.flush()
    devnull = open(os.devnull, "rb")
    stderr_log = open(config.DAEMON_STDERR_PATH, "ab")
    os.dup2(devnull.fileno(), sys.stdin.fileno())
    os.dup2(stderr_log.fileno(), sys.stdout.fileno())
    os.dup2(stderr_log.fileno(), sys.stderr.fileno())

    config.DAEMON_PID_PATH.write_text(str(os.getpid()))
    try:
        from otto.daemon import tick
        tick.run_forever()
    finally:
        try:
            config.DAEMON_PID_PATH.unlink()
        except FileNotFoundError:
            pass
    os._exit(0)


def stop() -> dict:
    """SIGTERM the daemon (if running). Returns the previous status."""
    s = status()
    if not s["running"]:
        if s.get("stale"):
            try:
                config.DAEMON_PID_PATH.unlink()
            except FileNotFoundError:
                pass
        return s
    pid = s["pid"]
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    # Wait up to 5 s for clean shutdown
    for _ in range(50):
        if not _is_pid_alive(pid):
            break
        time.sleep(0.1)
    if _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if config.DAEMON_PID_PATH.exists():
        try:
            config.DAEMON_PID_PATH.unlink()
        except FileNotFoundError:
            pass
    return s
