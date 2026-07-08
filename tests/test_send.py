from unittest.mock import MagicMock

import pytest

from otto.commands import send
from otto.backends.base import PaneInfo


@pytest.fixture
def fake_state(monkeypatch, tmp_path):
    from otto import state, log
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.save(s)
    return s


def test_send_text_to_slot_a(fake_state):
    backend = MagicMock()
    send.send(slot="A", text="hello", backend=backend)
    backend.send_text.assert_called_once_with("UUID-A", "hello")
    backend.focus_pane.assert_called_once_with("UUID-A")
    backend.submit_return.assert_called_once_with("UUID-A")


def test_send_from_file(fake_state, tmp_path):
    f = tmp_path / "prompt.md"
    f.write_text("multi\nline\ncontent\n")
    backend = MagicMock()
    send.send(slot="A", text=None, file=f, backend=backend)
    backend.send_text.assert_called_once_with("UUID-A", "multi\nline\ncontent\n")


def test_send_unknown_slot_errors(fake_state):
    backend = MagicMock()
    with pytest.raises(send.SendError):
        send.send(slot="Z", text="x", backend=backend)


def test_clear_sends_slash_clear(fake_state):
    backend = MagicMock()
    send.clear(slot="A", backend=backend)
    backend.send_text.assert_called_once_with("UUID-A", "/clear")
    backend.submit_return.assert_called_once()


def test_cleanup_sends_slash_cleanup(fake_state):
    backend = MagicMock()
    send.cleanup(slot="A", backend=backend)
    backend.send_text.assert_called_once_with("UUID-A", "/cleanup")


def test_send_rejects_both_file_and_text(fake_state, tmp_path):
    f = tmp_path / "prompt.md"
    f.write_text("from-file")
    backend = MagicMock()
    with pytest.raises(send.SendError, match="either --file or text"):
        send.send(slot="A", text="from-text", file=f, backend=backend)


def test_send_rejects_neither_file_nor_text(fake_state):
    backend = MagicMock()
    with pytest.raises(send.SendError, match="no text"):
        send.send(slot="A", text=None, backend=backend)
