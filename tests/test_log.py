import json
from pathlib import Path

import pytest

from otto import log


@pytest.fixture
def tmp_log_path(tmp_path, monkeypatch):
    p = tmp_path / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", p)
    return p


def test_append_writes_one_line(tmp_log_path):
    log.append(cmd="dispatch", args={"issue_num": 712, "pane": "A"}, result="ok", by_pane="manager")
    lines = tmp_log_path.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["cmd"] == "dispatch"
    assert entry["args"] == {"issue_num": 712, "pane": "A"}
    assert entry["result"] == "ok"
    assert entry["by_pane"] == "manager"
    assert "ts" in entry
    assert "wfm_pid" in entry


def test_multiple_appends_accumulate(tmp_log_path):
    log.append(cmd="setup", args={}, result="ok", by_pane="manager")
    log.append(cmd="dispatch", args={"issue_num": 1}, result="ok", by_pane="manager")
    lines = tmp_log_path.read_text().splitlines()
    assert len(lines) == 2


def test_append_creates_runtime_dir(tmp_path, monkeypatch):
    p = tmp_path / "runtime" / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", p)
    log.append(cmd="x", args={}, result="ok", by_pane="manager")
    assert p.exists()


def test_tail_returns_last_n_entries(tmp_log_path):
    for i in range(5):
        log.append(cmd=f"cmd{i}", args={}, result="ok", by_pane="manager")
    entries = log.tail(n=2)
    assert len(entries) == 2
    assert entries[0]["cmd"] == "cmd3"
    assert entries[1]["cmd"] == "cmd4"


def test_tail_handles_missing_log(tmp_path, monkeypatch):
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "nope.jsonl")
    assert log.tail() == []
