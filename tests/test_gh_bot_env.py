"""Tests for otto.gh bot-token auth switching (workspace#1424)."""
from otto import gh, github_app


def test_bot_env_none_when_no_repo():
    assert gh._bot_env(None) is None
    assert gh._bot_env("") is None


def test_bot_env_none_when_no_token(monkeypatch):
    monkeypatch.setattr(github_app, "token_for_repo", lambda repo: None)
    assert gh._bot_env("acme/protocol") is None


def test_bot_env_overrides_gh_token(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "pat_alice")
    monkeypatch.setattr(github_app, "token_for_repo", lambda repo: "ghs_bot")
    env = gh._bot_env("acme/workspace")
    assert env is not None
    assert env["GH_TOKEN"] == "ghs_bot"
    assert env["GITHUB_TOKEN"] == "ghs_bot"
    # Inherits the rest of the environment (so gh still finds PATH, HOME, etc.).
    assert "PATH" in env


def test_bot_env_failsoft_on_exception(monkeypatch):
    def boom(repo):
        raise RuntimeError("mint exploded")

    monkeypatch.setattr(github_app, "token_for_repo", boom)
    # Must swallow and fall back to the PAT (None), never propagate.
    assert gh._bot_env("acme/workspace") is None


def test_issue_comment_uses_bot_env(monkeypatch):
    """issue_comment threads the per-repo bot env into the subprocess call."""
    monkeypatch.setattr(github_app, "token_for_repo", lambda repo: "ghs_bot")
    captured = {}

    class _Proc:
        returncode = 0
        stdout = '{"html_url": "u", "created_at": "t"}'
        stderr = ""

    def fake_run(cmd, **kw):
        captured["env"] = kw.get("env")
        return _Proc()

    monkeypatch.setattr(gh.subprocess, "run", fake_run)
    gh.issue_comment(123, repo="acme/workspace", body="hi")
    assert captured["env"] is not None
    assert captured["env"]["GH_TOKEN"] == "ghs_bot"


def test_issue_comment_failsoft_uses_default_env(monkeypatch):
    """When the bot is unconfigured, env=None → subprocess inherits the PAT."""
    monkeypatch.setattr(github_app, "token_for_repo", lambda repo: None)
    captured = {}

    class _Proc:
        returncode = 0
        stdout = '{"html_url": "u", "created_at": "t"}'
        stderr = ""

    def fake_run(cmd, **kw):
        captured["env"] = kw.get("env")
        return _Proc()

    monkeypatch.setattr(gh.subprocess, "run", fake_run)
    gh.issue_comment(123, repo="acme/protocol", body="hi")
    assert captured["env"] is None
