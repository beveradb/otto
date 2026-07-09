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
