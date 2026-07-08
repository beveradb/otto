"""Tests for the daemon process lifecycle: status, stop, stale-pidfile recovery."""
import os

import pytest

from otto import config
from otto.daemon import process


def test_status_when_no_pidfile(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DAEMON_PID_PATH", tmp_path / "daemon.pid")
    assert process.status() == {"running": False, "pid": None}


def test_status_with_dead_pid(tmp_path, monkeypatch):
    pid_path = tmp_path / "daemon.pid"
    pid_path.write_text("99999999")  # nonexistent PID
    monkeypatch.setattr(config, "DAEMON_PID_PATH", pid_path)
    s = process.status()
    assert s == {"running": False, "pid": 99999999, "stale": True}


def test_status_with_live_pid(tmp_path, monkeypatch):
    pid_path = tmp_path / "daemon.pid"
    pid_path.write_text(str(os.getpid()))  # use the test process's own pid
    monkeypatch.setattr(config, "DAEMON_PID_PATH", pid_path)
    s = process.status()
    assert s["running"] is True
    assert s["pid"] == os.getpid()


def test_status_with_unparseable_pidfile(tmp_path, monkeypatch):
    pid_path = tmp_path / "daemon.pid"
    pid_path.write_text("not-a-number")
    monkeypatch.setattr(config, "DAEMON_PID_PATH", pid_path)
    assert process.status() == {"running": False, "pid": None}


def test_stop_with_no_pidfile_no_op(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DAEMON_PID_PATH", tmp_path / "daemon.pid")
    s = process.stop()  # should not raise
    assert s["running"] is False


def test_stop_clears_stale_pidfile(tmp_path, monkeypatch):
    pid_path = tmp_path / "daemon.pid"
    pid_path.write_text("99999999")
    monkeypatch.setattr(config, "DAEMON_PID_PATH", pid_path)
    process.stop()
    assert not pid_path.exists()


def test_start_rejects_when_already_running(tmp_path, monkeypatch):
    """If pidfile shows live pid, start() refuses."""
    pid_path = tmp_path / "daemon.pid"
    pid_path.write_text(str(os.getpid()))
    monkeypatch.setattr(config, "DAEMON_PID_PATH", pid_path)
    with pytest.raises(RuntimeError, match="already running"):
        process.start(foreground=False)
