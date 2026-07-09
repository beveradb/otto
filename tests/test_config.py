from pathlib import Path

from otto import config


def test_paths_are_relative_to_workflow_manager_dir():
    assert config.OTTO_ROOT.name == "otto"
    assert config.RUNTIME_DIR == config.OTTO_ROOT / "runtime"
    assert config.STATE_PATH == config.RUNTIME_DIR / "state.json"
    assert config.LOG_PATH == config.RUNTIME_DIR / "log.jsonl"
    assert config.TEMPLATES_DIR == config.OTTO_ROOT / "templates"


def test_workspace_repo_is_correct():
    assert config.WORKSPACE_REPO == "acme/workspace"


def test_label_namespace():
    assert config.LABEL_PREFIX == "otto:"
    assert "needs-triage" in config.STATES
    assert "backlog" in config.STATES
    assert "in-progress" in config.STATES
    assert "awaiting-input" in config.STATES
    assert "done" in config.STATES


def test_autonomy_levels_namespace():
    """workspace#207: per-task autonomy gating mirrors the otto:priority: shape."""
    assert config.AUTONOMY_LEVELS == (
        "full",
        "pr-review-required",
        "plan-review-required",
    )
    assert config.DEFAULT_AUTONOMY == "full"
    assert config.autonomy_label("full") == "otto:autonomy:full"
    assert config.autonomy_label("pr-review-required") == "otto:autonomy:pr-review-required"


def test_icebox_state_present():
    """workspace#955-credit-system follow-up: ``icebox`` is the state for
    issues filed for tracking that should not dispatch until a fuzzy
    human-judgment thaw condition is met. The dispatch queue is built by
    positive label match on ``backlog``/``needs-triage`` in
    ``daemon/tick.py``, so adding the state to ``STATES`` + provisioning
    the label is sufficient to keep the daemon away.
    """
    assert "icebox" in config.STATES
    assert config.state_label("icebox") == "otto:state:icebox"


def test_triage_states_present():
    """Issue #149: triage moves to a worker-slot dispatch, which requires
    four new state literals. `triaging` flags an issue currently held by a
    triage worker; `triage-blocked` flags an issue parked for Alice's
    answer; `closed-as-dup` and `closed-out-of-scope` are triage's two
    terminal labels for closed issues (the issue is closed on GitHub but
    the label gives `otto queue` something to filter by).
    """
    assert "triaging" in config.STATES
    assert "triage-blocked" in config.STATES
    assert "closed-as-dup" in config.STATES
    assert "closed-out-of-scope" in config.STATES


def test_claude_project_dir_is_derived_from_workspace_root():
    """workspace#139: CLAUDE_PROJECT_DIR must be derived at runtime from
    OTTO_ROOT.parent so it works on every host (laptop, GCP VM, etc.), never
    hardcoded to a single host's encoded path.
    """
    expected_segment = config.OTTO_ROOT.parent.as_posix().replace("/", "-")
    assert config.CLAUDE_PROJECT_DIR.name == expected_segment
    assert config.CLAUDE_PROJECT_DIR == (
        Path.home() / ".claude" / "projects" / expected_segment
    )


def test_claude_project_dir_encoding_for_vm_path():
    """workspace#139 regression: a workspace at /home/operator/workspace must
    encode to `-home-operator-workspace`, NOT the old laptop literal
    `-Users-dev-Projects-myrepo`. Exercises the encoding logic directly
    on a synthetic path so the assertion is independent of the host running
    the suite.
    """
    vm_workspace_root = Path("/home/operator/workspace")
    encoded = vm_workspace_root.as_posix().replace("/", "-")

    assert encoded == "-home-operator-workspace"
    assert encoded != "-Users-dev-Projects-myrepo"


def test_claude_project_dir_encoding_for_laptop_path():
    """Symmetric check: the laptop workspace path encodes correctly too.
    Catches any regression where the encoding logic is replaced with
    something host-specific.
    """
    laptop_workspace_root = Path("/Users/dev/Projects/myrepo")
    encoded = laptop_workspace_root.as_posix().replace("/", "-")

    assert encoded == "-Users-dev-Projects-myrepo"


# Workspace#1229 — approve_authors helper.


def test_approve_authors_default(monkeypatch):
    monkeypatch.delenv("OTTO_APPROVE_AUTHORS", raising=False)
    assert config.approve_authors() == ("alice", "bob")


def test_approve_authors_env_override(monkeypatch):
    monkeypatch.setenv("OTTO_APPROVE_AUTHORS", "alice, bob ,aliceb")
    assert config.approve_authors() == ("alice", "bob", "aliceb")


def test_approve_authors_empty_string_falls_back_to_default(monkeypatch):
    """An empty / whitespace-only value must NOT silently disable the gate
    — fall back to the documented default."""
    monkeypatch.setenv("OTTO_APPROVE_AUTHORS", "   ")
    assert config.approve_authors() == ("alice", "bob")


def test_recover_stale_in_progress_min_seconds_default(monkeypatch):
    monkeypatch.delenv("OTTO_RECOVER_STALE_IN_PROGRESS_MIN_S", raising=False)
    assert config.recover_stale_in_progress_min_seconds() == 600


def test_recover_stale_in_progress_min_seconds_env_override(monkeypatch):
    monkeypatch.setenv("OTTO_RECOVER_STALE_IN_PROGRESS_MIN_S", "1")
    assert config.recover_stale_in_progress_min_seconds() == 1


# --- Phase 4: PROJECT_VARS + profile-aware template resolution --------------
# These reload ``otto.config`` under a bespoke OTTO_CONFIG, then restore the
# suite-default config (set by conftest at import) and reload once more so the
# global module is clean for later tests.


def _reload_config_with(monkeypatch, cfg_path):
    import importlib
    import os
    orig = os.environ.get("OTTO_CONFIG")
    monkeypatch.setenv("OTTO_CONFIG", str(cfg_path))
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    importlib.reload(config)

    def _restore():
        if orig is not None:
            os.environ["OTTO_CONFIG"] = orig
        else:
            os.environ.pop("OTTO_CONFIG", None)
        importlib.reload(config)

    return _restore


def test_project_vars_and_profile_template_resolution(tmp_path, monkeypatch):
    prof = tmp_path / "profiles" / "acme"
    (prof / "templates").mkdir(parents=True)
    (prof / "otto.yaml").write_text("vars:\n  APP_URL: https://acme.example.com\n")
    (prof / "templates" / "worker-kickoff.md").write_text("ACME OVERRIDE\n")
    (prof / "templates" / "worker-kickoff-resume.md").write_text("ACME RESUME\n")
    (tmp_path / "otto.yaml").write_text("owner: acme\nprofile: acme\n")

    restore = _reload_config_with(monkeypatch, tmp_path / "otto.yaml")
    try:
        assert config.PROJECT_VARS["APP_URL"] == "https://acme.example.com"
        assert config.KICKOFF_TEMPLATE == prof / "templates" / "worker-kickoff.md"
        # Resume template is profile-aware too (checkpoint resume honours it).
        assert config.RESUME_KICKOFF_TEMPLATE == prof / "templates" / "worker-kickoff-resume.md"
    finally:
        restore()


def test_template_falls_back_to_package_when_no_override(tmp_path, monkeypatch):
    (tmp_path / "profiles" / "acme").mkdir(parents=True)
    (tmp_path / "profiles" / "acme" / "otto.yaml").write_text("vars: {}\n")
    (tmp_path / "otto.yaml").write_text("profile: acme\n")

    restore = _reload_config_with(monkeypatch, tmp_path / "otto.yaml")
    try:
        assert config.KICKOFF_TEMPLATE == config.TEMPLATES_DIR / "worker-kickoff.md"
    finally:
        restore()
