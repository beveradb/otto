"""De-brand regression tests for otto._engineer (Task 5).

Locks in the brand-free resolution contract: the module reads ``OTTO_*`` env
vars (not ``OTTO_*`` / ``OTTO_*``), derives a generic ``workspace`` root, and
falls back to ``$USER`` (never a hardcoded engineer name).
"""
import otto._engineer as eng


def test_no_aquarius_env_or_path(monkeypatch):
    monkeypatch.delenv("OTTO_WORKSPACE_ROOT", raising=False)
    monkeypatch.delenv("OTTO_WORKSPACE_ROOT", raising=False)
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "sam")
    root = eng.workspace_root()
    assert "aquarius" not in root.lower()
    assert eng.engineer_name() == "sam"


def test_workspace_root_prefers_otto_env(monkeypatch):
    monkeypatch.setenv("OTTO_WORKSPACE_ROOT", "/srv/project")
    assert eng.workspace_root() == "/srv/project"


def test_engineer_name_falls_back_to_user_not_alice(monkeypatch):
    monkeypatch.delenv("OTTO_ENGINEER_NAME", raising=False)
    monkeypatch.setenv("USER", "casey")
    assert eng.engineer_name() == "casey"
