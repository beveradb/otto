import json
from pathlib import Path

import pytest

from otto.commands import tail


@pytest.fixture
def fake_claude_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(tail, "CLAUDE_PROJECT_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def fake_state(monkeypatch, tmp_path):
    from otto import state
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.set_active_worker(s, "A", issue_num=712, issue_title="X", claude_session_uuid="abc-123")
    state.save(s)
    return s


def test_tail_returns_last_assistant_text(fake_claude_dir, fake_state, capsys):
    f = fake_claude_dir / "abc-123.jsonl"
    f.write_text(
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "first reply"}]}}) + "\n"
        + json.dumps({"type": "user", "message": {"content": "user msg"}}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "second reply"}]}}) + "\n"
    )
    tail.tail(slot="A", lines=None, follow=False, json_output=False)
    out = capsys.readouterr().out
    assert "second reply" in out


def test_tail_unknown_slot_errors(fake_claude_dir, fake_state):
    with pytest.raises(tail.TailError):
        tail.tail(slot="Z", lines=None, follow=False, json_output=False)


def test_tail_no_active_worker_errors(fake_claude_dir, monkeypatch, tmp_path):
    from otto import state
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.save(s)
    with pytest.raises(tail.TailError):
        tail.tail(slot="A", lines=None, follow=False, json_output=False)


def test_tail_json_output(fake_claude_dir, fake_state, capsys):
    f = fake_claude_dir / "abc-123.jsonl"
    f.write_text(
        json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "reply"}]}}) + "\n"
    )
    tail.tail(slot="A", lines=None, follow=False, json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["last_assistant_text"] == "reply"
    assert data["claude_session_uuid"] == "abc-123"
