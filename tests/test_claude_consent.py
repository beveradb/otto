"""Tests for ``otto.claude_consent`` (workspace#797).

The helper ensures ``~/.claude/settings.json`` carries
``skipAutoPermissionPrompt: true`` so Claude Code's auto-mode opt-in
dialog never blocks worker spawn. Tests pin the contract:

- Missing file → created with the key set + a $schema hint.
- File exists, key absent → file is updated, other keys preserved.
- File exists, key already true → no-op (returns False).
- File exists, key set to non-true (False / "no" / etc.) → updated to True.
- File exists, malformed JSON → ClaudeConsentError raised.
- File exists, top-level value is array → ClaudeConsentError raised.
"""
from __future__ import annotations

import json

import pytest

from otto import claude_consent


def test_creates_file_when_missing(tmp_path):
    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is True
    settings = tmp_path / ".claude" / "settings.json"
    assert settings.exists()
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True
    # New files include the schema hint that Claude Code itself uses.
    assert data["$schema"].startswith("https://json.schemastore.org/")


def test_idempotent_when_already_set(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"skipAutoPermissionPrompt": True, "theme": "dark"}))

    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is False
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True
    assert data["theme"] == "dark"


def test_preserves_existing_keys(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    payload = {
        "$schema": "https://json.schemastore.org/claude-code-settings.json",
        "permissions": {"defaultMode": "auto"},
        "enabledPlugins": {"superpowers@claude-plugins-official": True},
        "theme": "dark",
    }
    settings.write_text(json.dumps(payload))

    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is True
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True
    assert data["permissions"] == {"defaultMode": "auto"}
    assert data["enabledPlugins"] == payload["enabledPlugins"]
    assert data["theme"] == "dark"
    # Original $schema is preserved (we don't override it).
    assert data["$schema"] == payload["$schema"]


def test_overwrites_falsey_value(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"skipAutoPermissionPrompt": False}))

    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is True
    assert json.loads(settings.read_text())["skipAutoPermissionPrompt"] is True


def test_overwrites_string_truthy_value(tmp_path):
    """The Claude Code binary accepts only literal ``true`` (the JS
    expression ``!!(H||$||q||K)`` short-circuits truthy strings, but
    we want byte-equivalence with what the dialog itself writes —
    literal ``true``, not ``"true"``)."""
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"skipAutoPermissionPrompt": "true"}))

    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is True
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True
    # Literal True, not string.
    assert isinstance(data["skipAutoPermissionPrompt"], bool)


def test_empty_file_treated_as_missing(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("")

    wrote = claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert wrote is True
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True


def test_raises_on_malformed_json(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("{not valid json")

    with pytest.raises(claude_consent.ClaudeConsentError) as exc:
        claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert "not valid JSON" in str(exc.value)
    # The original malformed content is preserved — we don't clobber.
    assert settings.read_text() == "{not valid json"


def test_raises_when_top_level_is_array(tmp_path):
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text("[1, 2, 3]")

    with pytest.raises(claude_consent.ClaudeConsentError) as exc:
        claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    assert "expected object" in str(exc.value)
    assert settings.read_text() == "[1, 2, 3]"


def test_settings_path_resolves_under_home(tmp_path):
    p = claude_consent.settings_path(home=tmp_path)
    assert p == tmp_path / ".claude" / "settings.json"


def test_atomic_write_no_partial_file(tmp_path, monkeypatch):
    """A failed mid-write leaves the existing file intact."""
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text(json.dumps({"theme": "dark"}))

    # Simulate failure during the rename step.
    real_replace = __import__("os").replace
    calls = []

    def boom(src, dst):
        calls.append((src, dst))
        raise OSError("simulated failure")

    monkeypatch.setattr("os.replace", boom)

    with pytest.raises(OSError, match="simulated failure"):
        claude_consent.ensure_skip_auto_permission_prompt(home=tmp_path)

    # The existing file is untouched; the tmp file is cleaned up.
    assert json.loads(settings.read_text()) == {"theme": "dark"}
    leftover_tmp = list(settings.parent.glob(".settings.*.json"))
    assert leftover_tmp == [], f"leaked tmp files: {leftover_tmp}"
