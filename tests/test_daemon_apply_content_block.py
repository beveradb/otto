"""Apply-handler tests for content-block actions (workspace#436)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from otto.daemon import apply as apply_mod
from otto.daemon.actions import (
    AutoResolveContentBlockAction,
    ContentBlockPushbulletAction,
)


def _state_with_pane_a(monkeypatch):
    fake_state = {
        "panes": {"A": {"iterm_session_uuid": "U-A"}},
        "active_workers": {"A": {"issue_num": 100}},
    }
    monkeypatch.setattr(
        "otto.daemon.apply.state_mod.load", lambda: fake_state,
    )
    return fake_state


def test_auto_resolve_uses_send_key_for_keystroke(monkeypatch, tmp_path):
    """``safe_keystroke`` path → backend.send_key + audit log."""
    _state_with_pane_a(monkeypatch)
    backend = MagicMock()
    monkeypatch.setattr(
        "otto.daemon.apply.detect_backend", lambda: backend,
    )

    audit_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = AutoResolveContentBlockAction(
        slot="A", issue_num=100, kind="auto-update-modal",
        fingerprint="A:100:auto-update-modal:abcd1234",
        pattern_id=None,
        safe_response=None, safe_keystroke="Escape",
    )
    result = apply_mod.apply_auto_resolve_content_block(action)

    assert result == {"status": "ok", "method": "send_key", "sent": "Escape"}
    backend.send_key.assert_called_once_with("U-A", "Escape")
    backend.send_text.assert_not_called()
    backend.submit_return.assert_not_called()

    # Audit logged with right shape
    assert len(audit_calls) == 1
    log_args = audit_calls[0]["args"]
    assert log_args["slot"] == "A"
    assert log_args["kind"] == "auto-update-modal"
    assert log_args["method"] == "send_key"
    assert log_args["sent"] == "Escape"
    assert log_args["pattern_id"] == "built-in"


def test_auto_resolve_uses_send_text_plus_enter_for_response(monkeypatch):
    """``safe_response`` path → send_text + submit_return (with Enter)."""
    _state_with_pane_a(monkeypatch)
    backend = MagicMock()
    monkeypatch.setattr("otto.daemon.apply.detect_backend", lambda: backend)
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append", lambda **kw: None,
    )

    action = AutoResolveContentBlockAction(
        slot="A", issue_num=100, kind="permission-classifier",
        fingerprint="A:100:permission-classifier:abcd1234",
        pattern_id="prod-firestore-read",
        safe_response="1", safe_keystroke=None,
    )
    result = apply_mod.apply_auto_resolve_content_block(action)

    assert result == {"status": "ok", "method": "send_text+submit_return", "sent": "1"}
    backend.send_text.assert_called_once_with("U-A", "1")
    backend.submit_return.assert_called_once_with("U-A")
    backend.send_key.assert_not_called()


def test_auto_resolve_response_wins_when_both_set(monkeypatch):
    """``safe_response`` wins over ``safe_keystroke`` when both present
    (per the docstring contract)."""
    _state_with_pane_a(monkeypatch)
    backend = MagicMock()
    monkeypatch.setattr("otto.daemon.apply.detect_backend", lambda: backend)
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append", lambda **kw: None,
    )

    action = AutoResolveContentBlockAction(
        slot="A", issue_num=100, kind="x", fingerprint="A:100:x:f",
        pattern_id="p", safe_response="2", safe_keystroke="Escape",
    )
    apply_mod.apply_auto_resolve_content_block(action)

    backend.send_text.assert_called_once_with("U-A", "2")
    backend.send_key.assert_not_called()


def test_auto_resolve_raises_on_neither_set(monkeypatch):
    _state_with_pane_a(monkeypatch)
    monkeypatch.setattr("otto.daemon.apply.detect_backend", MagicMock())
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append", lambda **kw: None,
    )

    action = AutoResolveContentBlockAction(
        slot="A", issue_num=100, kind="x", fingerprint="A:100:x:f",
        pattern_id=None, safe_response=None, safe_keystroke=None,
    )
    with pytest.raises(apply_mod.ApplyError, match="neither safe_response"):
        apply_mod.apply_auto_resolve_content_block(action)


def test_auto_resolve_raises_when_pane_unregistered(monkeypatch):
    """No iterm_session_uuid for the slot → ApplyError, no backend call."""
    monkeypatch.setattr(
        "otto.daemon.apply.state_mod.load",
        lambda: {"panes": {}, "active_workers": {}},
    )
    backend = MagicMock()
    monkeypatch.setattr("otto.daemon.apply.detect_backend", lambda: backend)

    action = AutoResolveContentBlockAction(
        slot="A", issue_num=100, kind="x", fingerprint="A:100:x:f",
        pattern_id=None, safe_response=None, safe_keystroke="Escape",
    )
    with pytest.raises(apply_mod.ApplyError, match="no iterm_session_uuid"):
        apply_mod.apply_auto_resolve_content_block(action)


def test_content_block_pushbullet_sends_human_input_required(monkeypatch):
    """ContentBlockPushbulletAction routes through push_cmd.push with
    HUMAN_INPUT_REQUIRED — same channel as stuck-Pushbullet so workspace#166's
    audit trail covers it."""
    push_calls = []

    def fake_push(*, message, title, by_pane, reason):
        push_calls.append({
            "message": message, "title": title,
            "by_pane": by_pane, "reason": reason,
        })

    from otto.commands import push as push_cmd
    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)

    action = ContentBlockPushbulletAction(
        slot="A", issue_num=389, kind="permission-classifier",
        fingerprint="A:389:permission-classifier:deadbeef",
        pane_tail="\n  ❯ 1. Yes\n    2. Yes, allow all\n    3. No\n",
    )
    result = apply_mod.apply_content_block_pushbullet(action)
    assert result == {"status": "ok"}

    assert len(push_calls) == 1
    p = push_calls[0]
    assert "pane A" in p["title"]
    assert "#389" in p["title"]
    assert "permission-classifier" in p["title"]
    assert "1. Yes" in p["message"]
    assert p["by_pane"] == "daemon"
    assert p["reason"] == push_cmd.PushReason.HUMAN_INPUT_REQUIRED


def test_dispatch_table_routes_new_actions():
    """The dispatch table covers both new action types — `apply()` for
    each must NOT raise ``no apply handler``."""
    assert AutoResolveContentBlockAction in apply_mod._DISPATCH_TABLE
    assert ContentBlockPushbulletAction in apply_mod._DISPATCH_TABLE


def test_re_escalation_pushbullet_titles_with_age(monkeypatch):
    """Workspace#553. When ``re_escalation_age_s`` is set, the title and
    body of the Pushbullet should call out the persistence age explicitly
    so Alice can tell the block has rotted past a threshold."""
    push_calls = []

    def fake_push(*, message, title, by_pane, reason):
        push_calls.append({"message": message, "title": title})

    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)

    action = ContentBlockPushbulletAction(
        slot="C", issue_num=512, kind="permission-classifier",
        fingerprint="C:512:permission-classifier:abc12345",
        pane_tail="\n  ❯ 1. Yes\n    2. Yes, allow all\n    3. No\n",
        re_escalation_age_s=30 * 60,
    )
    apply_mod.apply_content_block_pushbullet(action)

    assert len(push_calls) == 1
    p = push_calls[0]
    assert "still blocked" in p["title"].lower()
    assert "30m+" in p["title"]
    assert "STILL" in p["message"]
    assert "first push may have been missed" in p["message"]


def test_re_escalation_at_1h_renders_compact_age(monkeypatch):
    """1h+ ladder rung → "1h+" in the title."""
    push_calls = []

    def fake_push(*, message, title, by_pane, reason):
        push_calls.append({"title": title})

    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)

    action = ContentBlockPushbulletAction(
        slot="C", issue_num=512, kind="permission-classifier",
        fingerprint="C:512:permission-classifier:abc12345",
        pane_tail="x",
        re_escalation_age_s=60 * 60,
    )
    apply_mod.apply_content_block_pushbullet(action)
    assert "1h+" in push_calls[0]["title"]


def test_first_detection_pushbullet_no_still_blocked_in_title(monkeypatch):
    """When ``re_escalation_age_s`` is None, the first-detection title
    is used (no "still blocked" prefix)."""
    push_calls = []

    def fake_push(*, message, title, by_pane, reason):
        push_calls.append({"title": title, "message": message})

    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)

    action = ContentBlockPushbulletAction(
        slot="A", issue_num=389, kind="permission-classifier",
        fingerprint="A:389:permission-classifier:deadbeef",
        pane_tail="x",
    )
    apply_mod.apply_content_block_pushbullet(action)
    assert "otto content-block" in push_calls[0]["title"]
    assert "still blocked" not in push_calls[0]["title"].lower()
    assert "STILL" not in push_calls[0]["message"]
