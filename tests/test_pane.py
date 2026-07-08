import json
from io import StringIO
from unittest.mock import MagicMock

import pytest

from otto.commands import pane
from otto.backends.base import PaneInfo


@pytest.fixture
def fake_state(monkeypatch, tmp_path):
    from otto import state, log
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")


def test_list_human(fake_state, capsys):
    from otto import state
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.save(s)

    pane.list_panes(json_output=False)
    out = capsys.readouterr().out
    assert "manager" in out
    assert "wfm-manager" in out
    assert "UUID-M" in out
    assert "A" in out


def test_list_json(fake_state, capsys):
    from otto import state
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.save(s)

    pane.list_panes(json_output=True)
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["manager_pane"]["iterm_session_uuid"] == "UUID-M"


def test_register_writes_state(fake_state):
    from otto import state
    backend = MagicMock()
    backend.current_session_id.return_value = "UUID-X"
    backend.list_panes.return_value = {
        "UUID-X": PaneInfo(session_id="UUID-X", name="some-name", tty="/dev/ttys001"),
    }
    pane.register(slot="A", backend=backend, interactive=False)

    s = state.load()
    assert s["panes"]["A"]["iterm_session_uuid"] == "UUID-X"


def test_register_unknown_slot_errors(fake_state):
    backend = MagicMock()
    backend.current_session_id.return_value = "UUID-X"
    with pytest.raises(pane.PaneError):
        pane.register(slot="Z", backend=backend, interactive=False)


def test_register_no_current_session_errors(fake_state):
    backend = MagicMock()
    backend.current_session_id.return_value = None
    with pytest.raises(pane.PaneError):
        pane.register(slot="A", backend=backend, interactive=False)
