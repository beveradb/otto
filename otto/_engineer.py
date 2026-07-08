"""Single source of truth for the operator name + workspace path.

Per-operator multi-tenancy means a literal engineer name and a
single hardcoded home directory no longer fit as defaults across the
codebase. Provisioning exports ``OTTO_ENGINEER_NAME`` and
``OTTO_WORKSPACE_ROOT`` into the environment inherited by every worker
shell, the daemon service, the web service, etc. This module reads them
with sensible fallbacks so anywhere previously hardcoded to a specific
operator or ``/home/<operator>/workspace`` can call into this single
helper instead.

Resolution order — operator name:

1. ``OTTO_ENGINEER_NAME`` env var (preferred — set by provisioning).
2. ``USER`` env var (the username of the running process — usually the
   operator themselves on a VM or a laptop).
3. ``"operator"`` generic last-resort default — used only when neither
   env is set (e.g. unit tests that don't bother to monkeypatch).

Resolution order — workspace root:

1. ``OTTO_WORKSPACE_ROOT`` env var (preferred — set by provisioning).
2. ``ProjectConfig.workspace_root`` from ``otto.yaml`` (if configured).
3. Derived from ``engineer_name()`` as ``/home/{name}/workspace``.

The functions are tiny — they're called frequently enough (every web request,
every state load) that we don't memoize or cache. Reading two env vars per
call is cheap.
"""
from __future__ import annotations

import os


def engineer_name() -> str:
    """Return the operator name. OTTO_ENGINEER_NAME → USER → 'operator'."""
    return (
        os.environ.get("OTTO_ENGINEER_NAME")
        or os.environ.get("USER")
        or "operator"
    )


def workspace_root() -> str:
    """Return the workspace clone root.

    OTTO_WORKSPACE_ROOT → ProjectConfig.workspace_root → derived.
    """
    explicit = os.environ.get("OTTO_WORKSPACE_ROOT")
    if explicit:
        return explicit
    # Lazy import: project_config is a leaf module, but importing it at module
    # top would still needlessly load it for callers that only touch
    # engineer_name(). Import inside the function to keep this module light and
    # avoid any future import-order surprises.
    from otto.project_config import load_project_config

    configured = load_project_config().workspace_root
    if configured:
        return configured
    return f"/home/{engineer_name()}/workspace"


def is_default_vm() -> bool:
    """True if this VM resolves ``otto:assignee:any`` issues.

    Defaults to True when ``OTTO_DEFAULT_VM`` is unset to preserve the
    pre-multi-VM single-operator behaviour. Production deploys explicitly
    set ``OTTO_DEFAULT_VM=false`` on non-default VMs.
    """
    raw = os.environ.get("OTTO_DEFAULT_VM", "true").strip().lower()
    return raw in ("true", "1", "yes", "on")


def assignee_scope() -> tuple[str, ...]:
    """Dispatch scope: which ``otto:assignee:*`` values this VM picks up.

    The default VM picks up its own operator's queue plus the team's
    ``any`` queue. Non-default VMs pick up their own queue only — the
    default VM hands ``any`` items off via label edit when saturated.
    Plan A of multi-VM design.
    """
    if is_default_vm():
        return (engineer_name(), "any")
    return (engineer_name(),)
