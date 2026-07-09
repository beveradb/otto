"""HTTP client for the otto control plane (workspace#213, Plan D PR-6).

Daemon → control plane:
  - POST /vms/{engineer}/heartbeat  (every tick, ~60s)
  - GET  /team/control              (every tick, top — for emergency stop)

Auth: GCP-issued ID token from the GCE metadata server, with
``audience`` set to the Cloud Run service URL. The control plane
validates the JWT against Google's JWKS in
``control_plane.auth.vm_engineer_from_id_token``.

Both functions are fail-soft. If ``OTTO_CONTROL_URL`` is unset (e.g.
local dev, or pre-PR-6 deploys), the heartbeat publish is a no-op
and the team-control read returns safe defaults. If the network
call fails, same fallback. Rationale: a control-plane outage must
not halt all dispatch on every VM — daemons need to keep working
on local backlog with safe defaults until the control plane recovers.
"""
from __future__ import annotations

import logging
import os
from typing import TYPE_CHECKING, Any

from otto import _engineer

if TYPE_CHECKING:  # pragma: no cover — annotations only; runtime import is lazy
    import requests


logger = logging.getLogger(__name__)


def _requests():
    """Lazily import ``requests`` (the control-plane HTTP dep, a Phase-6 extra).

    Returns the module, or logs a warning and returns ``None`` if it isn't
    installed — so control-plane calls degrade to the same safe-default
    fallback as an unreachable control plane (install
    ``otto-orchestrator[control-plane]`` to enable). The core stays
    ``pyyaml``-only.
    """
    try:
        import requests
    except ImportError:
        logger.warning(
            "control plane requires the `requests` package "
            '(pip install "otto-orchestrator[control-plane]"); using safe defaults.'
        )
        return None
    return requests

_CONTROL_URL_ENV = "OTTO_CONTROL_URL"
# `format=full` is REQUIRED — without it, the GCE metadata server returns
# ID tokens that omit the `email` and `email_verified` claims, and the
# control plane's `vm_engineer_from_id_token` rejects them with
# "ID token has no email claim" (workspace#798). See
# https://cloud.google.com/compute/docs/instances/verifying-instance-identity
_METADATA_URL = (
    "http://metadata.google.internal/computeMetadata/v1/"
    "instance/service-accounts/default/identity?audience={audience}&format=full"
)
_METADATA_HEADERS = {"Metadata-Flavor": "Google"}
_DEFAULT_TIMEOUT_S = 5.0


def _control_url() -> str:
    """Return the control-plane base URL, stripped of trailing slash."""
    return os.environ.get(_CONTROL_URL_ENV, "").rstrip("/")


def _id_token(audience: str) -> str | None:
    """Fetch a GCP-issued ID token via the metadata server.

    Audience must match the target Cloud Run service URL — Cloud Run
    rejects tokens minted with a different audience. Returns None on
    any failure (handlers fail-soft).
    """
    req = _requests()
    if req is None:
        return None
    try:
        resp = req.get(
            _METADATA_URL.format(audience=audience),
            headers=_METADATA_HEADERS,
            timeout=_DEFAULT_TIMEOUT_S,
        )
        resp.raise_for_status()
    except Exception as exc:
        logger.warning("ID-token fetch failed: %s", exc)
        return None
    token = resp.text.strip()
    return token or None


def _authed_request(
    method: str,
    url: str,
    *,
    json_body: Any | None = None,
    audience: str,
) -> requests.Response | None:
    """Issue a request with ``Authorization: Bearer <id-token>``.

    Returns None on any failure (network, auth, etc.). Callers
    interpret ``None`` as "unable to reach control plane — fall back
    to safe defaults". This is the single network seam tests stub
    via ``monkeypatch``.
    """
    token = _id_token(audience)
    if token is None:
        return None
    req = _requests()
    if req is None:
        return None
    try:
        return req.request(
            method,
            url,
            json=json_body,
            headers={"Authorization": f"Bearer {token}"},
            timeout=_DEFAULT_TIMEOUT_S,
        )
    except Exception as exc:
        logger.warning("control-plane request %s %s failed: %s", method, url, exc)
        return None


def post_heartbeat(
    *,
    free_panes: int,
    in_flight: list[dict],
    daemon_enabled: bool,
    dispatch_enabled: bool,
    rate_limit: dict,
    claude_code_version: str = "",
    host_state: str = "up",
    # Extended (multi-VM dashboard, 2026-05-09):
    uptime_seconds: int = 0,
    kernel: str = "",
    disk: dict | None = None,
    git_head: dict | None = None,
    bootstrap_state: str = "",
    tmux_pane_count: int = 0,
    claude_pids: int = 0,
    env_vars: list[dict] | None = None,
) -> None:
    """Publish this VM's heartbeat to the control plane.

    See heartbeat.py for the schema. New host_facts kwargs default to
    safe-empty so older daemons that don't compute them still publish
    valid heartbeats.

    ``scope`` is filled in from ``_engineer.assignee_scope()`` — daemon
    callers don't need to compute it. Same for ``engineer`` (URL path)
    derived from ``_engineer.engineer_name()``.

    Failures are logged at WARNING and swallowed; daemon ticks must
    not be derailed by control-plane unreachability.
    """
    base = _control_url()
    if not base:
        logger.debug("OTTO_CONTROL_URL unset — skipping heartbeat publish")
        return

    payload = {
        "free_panes": free_panes,
        "in_flight": in_flight,
        "daemon_enabled": daemon_enabled,
        "dispatch_enabled": dispatch_enabled,
        "scope": list(_engineer.assignee_scope()),
        "rate_limit": rate_limit,
        "claude_code_version": claude_code_version,
        "host_state": host_state,
        "uptime_seconds": uptime_seconds,
        "kernel": kernel,
        "disk": disk or {},
        "git_head": git_head or {},
        "bootstrap_state": bootstrap_state,
        "tmux_pane_count": tmux_pane_count,
        "claude_pids": claude_pids,
        "env_vars": env_vars or [],
    }
    url = f"{base}/vms/{_engineer.engineer_name()}/heartbeat"
    resp = _authed_request("POST", url, json_body=payload, audience=base)
    if resp is None:
        return  # already logged
    if resp.status_code >= 400:
        logger.warning(
            "heartbeat POST returned %s: %s",
            resp.status_code,
            resp.text[:200],
        )


def post_audit_ingest(
    *,
    action: str,
    who: str,
    result: str,
    stdout_tail: str,
    stderr_tail: str,
    duration_ms: int,
) -> None:
    """Send an audit entry to wfm-control. Fail-soft like post_heartbeat."""
    base = _control_url()
    if not base:
        logger.debug("OTTO_CONTROL_URL unset — skipping audit ingest")
        return
    payload = {
        "engineer": _engineer.engineer_name(),
        "action": action,
        "who": who,
        "result": result,
        "stdout_tail": stdout_tail[:4096],
        "stderr_tail": stderr_tail[:4096],
        "duration_ms": duration_ms,
    }
    url = f"{base}/audit/ingest"
    resp = _authed_request("POST", url, json_body=payload, audience=base)
    if resp is None:
        return
    if resp.status_code >= 400:
        logger.warning(
            "audit ingest POST returned %s: %s",
            resp.status_code,
            resp.text[:200],
        )


def get_team_control() -> dict[str, Any]:
    """Read team-control config. Returns safe defaults on any error.

    Safe defaults:
      ``{"emergency_stop": False, "default_vm": None,
         "dispatch_globally_enabled": True, "registered_engineers": []}``

    Non-default values come from the control plane's
    ``GET /team/control`` endpoint, populated by admin actions.

    ``registered_engineers`` (Plan D PR-7, workspace#722) feeds the
    daemon's saturation-handoff branch — empty list cleanly disables
    handoff, matching the fail-soft posture for every other field.
    """
    base = _control_url()
    fallback = {
        "emergency_stop": False,
        "default_vm": None,
        "dispatch_globally_enabled": True,
        "registered_engineers": [],
    }
    if not base:
        logger.debug("OTTO_CONTROL_URL unset — using safe defaults")
        return fallback

    url = f"{base}/team/control"
    resp = _authed_request("GET", url, audience=base)
    if resp is None or resp.status_code != 200:
        if resp is not None:
            logger.warning(
                "team-control GET returned %s: %s",
                resp.status_code,
                resp.text[:200],
            )
        return fallback
    try:
        return resp.json()
    except ValueError as exc:
        logger.warning("team-control GET returned non-JSON: %s", exc)
        return fallback
