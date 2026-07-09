from pathlib import Path

import pytest

from otto.project_config import (
    DEFAULT_CONFIG,
    ProjectConfig,
    load_project_config,
)


def test_default_config_is_generic_and_trunk():
    assert DEFAULT_CONFIG.branch_model == "trunk"
    assert DEFAULT_CONFIG.label_prefix == "otto:"
    # No Aquarius identifiers anywhere in the shipped default.
    blob = repr(DEFAULT_CONFIG).lower()
    assert "aquarius" not in blob
    assert DEFAULT_CONFIG.owner == ""  # must be set by the user


def test_no_file_returns_default(tmp_path, monkeypatch):
    monkeypatch.delenv("OTTO_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_project_config() is DEFAULT_CONFIG


def test_loads_explicit_path(tmp_path):
    cfg = tmp_path / "otto.yaml"
    cfg.write_text(
        "owner: acme\n"
        "repos: [web, api]\n"
        "default_branch: main\n"
        "assignees: [alice, any]\n"
        "worker_slots: [A, B]\n"
        "branch_model: trunk\n"
    )
    pc = load_project_config(cfg)
    assert pc.owner == "acme"
    assert pc.repos == ("web", "api")
    assert pc.assignees == ("alice", "any")
    assert pc.worker_slots == ("A", "B")


def test_partial_config_merges_over_default(tmp_path):
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("owner: acme\n")  # only owner set
    pc = load_project_config(cfg)
    assert pc.owner == "acme"
    assert pc.branch_model == DEFAULT_CONFIG.branch_model  # inherited
    assert pc.label_prefix == DEFAULT_CONFIG.label_prefix


def test_env_var_discovery(tmp_path, monkeypatch):
    cfg = tmp_path / "custom.yaml"
    cfg.write_text("owner: fromenv\n")
    monkeypatch.setenv("OTTO_CONFIG", str(cfg))
    assert load_project_config().owner == "fromenv"


def test_ancestor_search(tmp_path, monkeypatch):
    (tmp_path / "otto.yaml").write_text("owner: ancestor\n")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.delenv("OTTO_CONFIG", raising=False)
    monkeypatch.chdir(sub)
    assert load_project_config().owner == "ancestor"


def test_vars_absent_is_empty_map(tmp_path):
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("owner: acme\n")
    pc = load_project_config(cfg)
    assert pc.vars == ()
    assert pc.vars_map == {}


def test_vars_coerced_to_map(tmp_path):
    cfg = tmp_path / "otto.yaml"
    cfg.write_text(
        "owner: acme\n"
        "vars:\n"
        "  PROJECT_NAME: Acme\n"
        "  APP_URL: https://acme.example.com\n"
    )
    pc = load_project_config(cfg)
    assert pc.vars_map == {
        "PROJECT_NAME": "Acme",
        "APP_URL": "https://acme.example.com",
    }
    # stored immutably (hashable tuple-of-pairs)
    assert isinstance(pc.vars, tuple)
    hash(pc.vars)  # must not raise


def test_default_config_has_empty_vars():
    assert DEFAULT_CONFIG.vars == ()
    assert DEFAULT_CONFIG.vars_map == {}


def _write_profile(root, name, body):
    d = root / "profiles" / name
    d.mkdir(parents=True)
    (d / "otto.yaml").write_text(body)
    return d


def test_profile_selected_by_key_supplies_vars(tmp_path, monkeypatch):
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    _write_profile(tmp_path, "acme", "vars:\n  APP_URL: https://acme.example.com\n")
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("owner: acme\nprofile: acme\n")
    pc = load_project_config(cfg)
    assert pc.owner == "acme"
    assert pc.vars_map["APP_URL"] == "https://acme.example.com"


def test_otto_yaml_overrides_profile_per_key(tmp_path, monkeypatch):
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    _write_profile(
        tmp_path, "acme",
        "branch_model: dev-first\n"
        "vars:\n  APP_URL: https://profile.example.com\n  DEV_URL: https://dev.example.com\n",
    )
    cfg = tmp_path / "otto.yaml"
    cfg.write_text(
        "profile: acme\n"
        "vars:\n  APP_URL: https://override.example.com\n"  # overrides one key
    )
    pc = load_project_config(cfg)
    assert pc.branch_model == "dev-first"                     # from profile
    assert pc.vars_map["APP_URL"] == "https://override.example.com"  # otto.yaml wins
    assert pc.vars_map["DEV_URL"] == "https://dev.example.com"       # profile key kept


def test_env_profile_overrides_key(tmp_path, monkeypatch):
    _write_profile(tmp_path, "envp", "vars:\n  PROJECT_NAME: FromEnvProfile\n")
    _write_profile(tmp_path, "keyp", "vars:\n  PROJECT_NAME: FromKeyProfile\n")
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("profile: keyp\n")
    monkeypatch.setenv("OTTO_PROFILE", "envp")
    pc = load_project_config(cfg)
    assert pc.vars_map["PROJECT_NAME"] == "FromEnvProfile"


def test_unknown_profile_is_ignored(tmp_path, monkeypatch):
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("owner: acme\nprofile: does-not-exist\n")
    pc = load_project_config(cfg)  # must not raise
    assert pc.owner == "acme"
    assert pc.vars_map == {}


def test_active_profile_dir_resolves(tmp_path, monkeypatch):
    from otto.project_config import active_profile_dir
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    d = _write_profile(tmp_path, "acme", "vars: {}\n")
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("profile: acme\n")
    assert active_profile_dir(cfg) == d


def test_env_profile_without_otto_yaml_loads_bundled_vars(tmp_path, monkeypatch):
    # No otto.yaml anywhere; OTTO_PROFILE alone selects the bundled starter.
    # load_project_config must agree with active_profile_dir and still load the
    # profile's vars (regression: it used to early-return DEFAULT_CONFIG).
    monkeypatch.delenv("OTTO_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OTTO_PROFILE", "starter")
    pc = load_project_config()
    assert pc.vars_map["PROJECT_NAME"] == "Example"
    assert pc.vars_map["APP_URL"] == "https://example.com"


def test_no_file_no_profile_still_returns_default(tmp_path, monkeypatch):
    monkeypatch.delenv("OTTO_CONFIG", raising=False)
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)
    assert load_project_config() is DEFAULT_CONFIG


def test_bundled_starter_profile_loads(tmp_path, monkeypatch):
    from otto.project_config import resolve_profile_dir
    monkeypatch.delenv("OTTO_PROFILE", raising=False)
    # The bundled starter resolves even from an unrelated config dir (no
    # profiles/ next to this otto.yaml → falls through to the package copy).
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("profile: starter\n")
    d = resolve_profile_dir("starter", cfg)
    assert d is not None and (d / "otto.yaml").is_file()
    pc = load_project_config(cfg)
    for key in ("PROJECT_NAME", "APP_URL", "DEV_URL", "TEST_COMMAND",
                "DEPLOY_STEP", "REPOS"):
        assert key in pc.vars_map
