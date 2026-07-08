"""Tests for otto._engineer — operator-name + workspace-root resolution."""
from __future__ import annotations

import pytest

from otto import _engineer


def test_engineer_name_prefers_otto_engineer_name(monkeypatch):
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    monkeypatch.setenv("USER", "ignored")
    assert _engineer.engineer_name() == "bob"


def test_engineer_name_falls_back_to_user(monkeypatch):
    monkeypatch.delenv("OTTO_ENGINEER_NAME", raising=False)
    monkeypatch.setenv("USER", "peeyush")
    assert _engineer.engineer_name() == "peeyush"


def test_engineer_name_last_resort_default(monkeypatch):
    monkeypatch.delenv("OTTO_ENGINEER_NAME", raising=False)
    monkeypatch.delenv("USER", raising=False)
    assert _engineer.engineer_name() == "operator"


def test_engineer_name_treats_empty_env_as_unset(monkeypatch):
    """An empty value (e.g. ``OTTO_ENGINEER_NAME=``) should not win — falsy
    short-circuits to the next source. Provisioning doesn't render empty
    values, but defensive."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "")
    monkeypatch.setenv("USER", "fallback")
    assert _engineer.engineer_name() == "fallback"


def test_workspace_root_prefers_explicit(monkeypatch):
    monkeypatch.setenv("OTTO_WORKSPACE_ROOT", "/srv/project")
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "ignored")
    assert _engineer.workspace_root() == "/srv/project"


def test_workspace_root_derives_from_engineer_name(monkeypatch):
    monkeypatch.delenv("OTTO_WORKSPACE_ROOT", raising=False)
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    # The suite-wide test config (test-otto.yaml) does not set workspace_root,
    # so resolution falls through the ProjectConfig rung to the derived path.
    assert _engineer.workspace_root() == "/home/bob/workspace"


def test_workspace_root_uses_project_config_when_no_env(monkeypatch):
    """With no OTTO_WORKSPACE_ROOT env, a configured ProjectConfig.workspace_root
    wins over the derived ``/home/{name}/workspace`` default."""
    monkeypatch.delenv("OTTO_WORKSPACE_ROOT", raising=False)
    from otto import project_config as pc

    monkeypatch.setattr(
        pc,
        "load_project_config",
        lambda *a, **k: pc.replace(pc.DEFAULT_CONFIG, workspace_root="/opt/acme"),
    )
    assert _engineer.workspace_root() == "/opt/acme"


def test_workspace_root_treats_empty_explicit_as_unset(monkeypatch):
    """``OTTO_WORKSPACE_ROOT=`` (empty) shouldn't lock in an empty path —
    fall through to the engineer-derived path."""
    monkeypatch.setenv("OTTO_WORKSPACE_ROOT", "")
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    assert _engineer.workspace_root() == "/home/alice/workspace"


# Multi-VM dispatch scope (Plan A of multi-VM design).
# is_default_vm() reads OTTO_DEFAULT_VM; assignee_scope() composes engineer_name()
# + is_default_vm() to return the dispatch tuple the daemon filters backlog by.


def test_is_default_vm_unset_defaults_true(monkeypatch):
    """Backwards-compat: pre-multi-VM single-operator install has no
    OTTO_DEFAULT_VM set, and that VM resolves the team's ``any`` queue."""
    monkeypatch.delenv("OTTO_DEFAULT_VM", raising=False)
    assert _engineer.is_default_vm() is True


def test_is_default_vm_explicit_true(monkeypatch):
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    assert _engineer.is_default_vm() is True


@pytest.mark.parametrize("val", ["false", "0", "no", "off", "False", "FALSE"])
def test_is_default_vm_explicit_false(monkeypatch, val):
    monkeypatch.setenv("OTTO_DEFAULT_VM", val)
    assert _engineer.is_default_vm() is False


def test_is_default_vm_strips_whitespace(monkeypatch):
    monkeypatch.setenv("OTTO_DEFAULT_VM", "  false  ")
    assert _engineer.is_default_vm() is False


def test_assignee_scope_default_vm_includes_any(monkeypatch):
    """Default VM picks up otto:assignee:any in addition to its own operator."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    assert _engineer.assignee_scope() == ("alice", "any")


def test_assignee_scope_non_default_vm_excludes_any(monkeypatch):
    """Non-default VMs only dispatch their own operator's queue."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "bob")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "false")
    assert _engineer.assignee_scope() == ("bob",)


def test_assignee_scope_default_vm_unset_treats_as_default(monkeypatch):
    """Backwards-compat with the existing single-VM install."""
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.delenv("OTTO_DEFAULT_VM", raising=False)
    assert _engineer.assignee_scope() == ("alice", "any")
