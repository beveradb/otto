import json

import pytest

from otto.commands import status


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    from otto import state
    from otto.commands import status as status_mod
    from otto.commands import tail
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(tail, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(status_mod, "CLAUDE_PROJECT_DIR", tmp_path / "claude")
    monkeypatch.setattr(status_mod, "LOG_PATH", tmp_path / "log.jsonl")
    (tmp_path / "claude").mkdir()

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UUID-C", name="wfm-worker-C")
    state.set_active_worker(s, "A", issue_num=712, issue_title="Fix X", claude_session_uuid="abc-123")
    state.save(s)

    f = tmp_path / "claude" / "abc-123.jsonl"
    f.write_text(
        json.dumps({
            "type": "assistant",
            "message": {
                "stop_reason": "tool_use",
                "content": [{"type": "text", "text": "working"}],
            },
        }) + "\n"
    )
    return tmp_path


def test_status_all_human(fake_env, capsys):
    status.status(slot="all", json_output=False)
    out = capsys.readouterr().out
    assert "A" in out and "712" in out and "Fix X" in out
    assert "B" in out and "(idle)" in out


def test_status_one_slot(fake_env, capsys):
    status.status(slot="A", json_output=False)
    out = capsys.readouterr().out
    assert "712" in out
    assert "B" not in out.split("\n")[0]  # B not in first line


def test_status_json(fake_env, capsys):
    status.status(slot="all", json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert "A" in data["workers"]
    assert data["workers"]["A"]["issue_num"] == 712
    assert data["workers"]["B"] is None


# --- Issue #32: state column wired into status output -----------------------


def test_status_text_output_has_state_column(fake_env, capsys):
    """STATE column must appear in human output between SLOT and ISSUE."""
    status.status(slot="all", json_output=False)
    out = capsys.readouterr().out
    header = out.splitlines()[0]
    # Header order: SLOT STATE ISSUE ELAPSED TITLE LATEST
    assert header.index("SLOT") < header.index("STATE") < header.index("ISSUE")
    # Slot A's row should carry a state token (running because mtime is fresh).
    a_row = next(line for line in out.splitlines() if line.startswith("A "))
    assert "running" in a_row


def test_status_json_exposes_state_fields(fake_env, capsys):
    """The Phase-2 daemon (#29) consumes these fields — make them stable."""
    status.status(slot="all", json_output=True)
    data = json.loads(capsys.readouterr().out)
    a = data["workers"]["A"]
    assert "state" in a
    assert "state_reason" in a
    assert "last_assistant_age_s" in a
    assert a["state"] == "running"
    assert isinstance(a["state_reason"], str) and a["state_reason"]


def test_status_state_for_slot_without_uuid(fake_env, monkeypatch, capsys):
    """If dispatch failed to capture the UUID (#37 failure path), state is
    'unknown' with a clear reason — not a crash."""
    from otto import state
    s = state.load()
    s["active_workers"]["A"]["claude_session_uuid"] = None
    state.save(s)

    status.status(slot="A", json_output=True)
    data = json.loads(capsys.readouterr().out)
    assert data["workers"]["A"]["state"] == "unknown"
    assert "claude_session_uuid" in data["workers"]["A"]["state_reason"]


def test_status_inactive_slot_renders_idle_in_text(fake_env, capsys):
    """Slots with no active worker stay rendered as `(idle)` for human output."""
    status.status(slot="all", json_output=False)
    out = capsys.readouterr().out
    b_lines = [line for line in out.splitlines() if line.startswith("B ")]
    assert b_lines and "(idle)" in b_lines[0]


# --- Issue #70: CONTEXT column + ctx_* JSON fields ---------------------------


@pytest.fixture
def fake_env_with_usage(fake_env, tmp_path):
    """Augment fake_env's JSONL with a real ``message.usage`` so the context
    reader has something to compute a percentage from."""
    f = tmp_path / "claude" / "abc-123.jsonl"
    f.write_text(
        json.dumps({
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-7",
                "stop_reason": "tool_use",
                "usage": {
                    "input_tokens": 1,
                    "cache_creation_input_tokens": 9,
                    "cache_read_input_tokens": 99_990,
                    "output_tokens": 0,
                },
                "content": [{"type": "text", "text": "working"}],
            },
        }) + "\n"
    )
    return tmp_path


def test_status_text_output_has_context_column(fake_env_with_usage, capsys):
    """Header order: SLOT STATE ISSUE ELAPSED CONTEXT TITLE LATEST."""
    status.status(slot="all", json_output=False)
    out = capsys.readouterr().out
    header = out.splitlines()[0]
    assert (
        header.index("SLOT") < header.index("STATE") < header.index("ISSUE")
        < header.index("ELAPSED") < header.index("CONTEXT") < header.index("TITLE")
    )
    a_row = next(line for line in out.splitlines() if line.startswith("A "))
    # 100k of 1M ⇒ "10%" / "1M" cell
    assert "10%" in a_row
    assert "1M" in a_row


def test_status_json_exposes_ctx_fields(fake_env_with_usage, capsys):
    """Phase-2 daemon (#70 wiring) consumes these — make them stable."""
    status.status(slot="all", json_output=True)
    data = json.loads(capsys.readouterr().out)
    a = data["workers"]["A"]
    assert a["ctx_used"] == 1 + 9 + 99_990 + 0
    assert a["ctx_max"] == 1_000_000
    assert a["ctx_pct"] == 10.0
    assert a["ctx_model"] == "claude-opus-4-7"
    assert a["ctx_above_threshold"] is False


def test_status_above_threshold_flagged(fake_env, tmp_path, capsys, monkeypatch):
    """A pane over the threshold gets ⚠ in text + ctx_above_threshold=True."""
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    f = tmp_path / "claude" / "abc-123.jsonl"
    f.write_text(
        json.dumps({
            "type": "assistant",
            "message": {
                "model": "claude-opus-4-7",
                "stop_reason": "end_turn",
                "usage": {
                    "input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 800_000,
                    "output_tokens": 0,
                },
                "content": [{"type": "text", "text": "ok"}],
            },
        }) + "\n"
    )

    status.status(slot="A", json_output=True)
    data = json.loads(capsys.readouterr().out)
    assert data["workers"]["A"]["ctx_above_threshold"] is True

    status.status(slot="A", json_output=False)
    out = capsys.readouterr().out
    assert "⚠" in out


def test_status_ctx_fields_None_when_no_usage_yet(fake_env, capsys):
    """A session whose JSONL has no assistant-with-usage entry yet shouldn't
    blow up — ctx_* fields render as None / ``-``."""
    # fake_env's JSONL has an assistant entry but no `usage` block.
    status.status(slot="A", json_output=True)
    data = json.loads(capsys.readouterr().out)
    a = data["workers"]["A"]
    assert a["ctx_used"] is None
    assert a["ctx_max"] is None
    assert a["ctx_pct"] is None
    assert a["ctx_above_threshold"] is False

    status.status(slot="A", json_output=False)
    out = capsys.readouterr().out
    a_row = next(line for line in out.splitlines() if line.startswith("A "))
    # Cell should fall back to the "-" placeholder, not crash.
    assert "-" in a_row
