"""Tests for the daemon's control plane HTTP client (workspace#213, PR-6)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from otto import control_plane_client


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch):
    """Make the client see no OTTO_CONTROL_URL by default; tests opt in."""
    monkeypatch.delenv("OTTO_CONTROL_URL", raising=False)
    monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "true")
    yield


class _StubResp:
    def __init__(self, status_code: int = 200, body: dict | None = None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def test_requests_helper_none_when_absent(monkeypatch):
    """Phase 6: `requests` is a lazy optional dep. `_requests()` returns None
    (not ImportError) when it isn't installed, so control-plane calls degrade
    to the same safe fallback as an unreachable control plane."""
    import sys
    monkeypatch.setitem(sys.modules, "requests", None)  # simulate absent dep
    assert control_plane_client._requests() is None


def test_fail_soft_without_requests(monkeypatch):
    """With `requests` absent AND OTTO_CONTROL_URL set, calls no-op / return the
    documented safe defaults rather than raising."""
    import sys
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://control.example.com")
    monkeypatch.setitem(sys.modules, "requests", None)
    assert control_plane_client.get_team_control() == {
        "emergency_stop": False,
        "default_vm": None,
        "dispatch_globally_enabled": True,
        "registered_engineers": [],
    }
    control_plane_client.post_heartbeat(
        free_panes=1, in_flight=[], daemon_enabled=True,
        dispatch_enabled=True, rate_limit={},
    )  # no raise


def test_post_heartbeat_no_control_url_is_noop(monkeypatch):
    """Empty OTTO_CONTROL_URL must not blow up — local dev case."""
    called = []
    monkeypatch.setattr(
        control_plane_client,
        "_authed_request",
        lambda *a, **kw: called.append((a, kw)) or _StubResp(),
    )
    control_plane_client.post_heartbeat(
        free_panes=1, in_flight=[],
        daemon_enabled=True, dispatch_enabled=True,
        rate_limit={},
    )
    assert called == []  # never even attempted the network call


def test_post_heartbeat_payload_shape(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    captured = {}

    def fake(method, url, *, json_body, audience):
        captured["method"] = method
        captured["url"] = url
        captured["body"] = json_body
        captured["audience"] = audience
        return _StubResp(status_code=204)

    monkeypatch.setattr(control_plane_client, "_authed_request", fake)

    control_plane_client.post_heartbeat(
        free_panes=2,
        in_flight=[{"slot": "A", "issue": 100, "since": "2026-05-01T18:00:00Z"}],
        daemon_enabled=True,
        dispatch_enabled=True,
        rate_limit={"paused": False},
        claude_code_version="0.10.5",
        host_state="up",
    )
    assert captured["method"] == "POST"
    assert captured["url"] == "https://x.run.app/vms/alice/heartbeat"
    assert captured["audience"] == "https://x.run.app"
    body = captured["body"]
    assert body["free_panes"] == 2
    assert body["scope"] == ["alice", "any"]  # default VM
    assert body["in_flight"][0]["slot"] == "A"
    assert body["claude_code_version"] == "0.10.5"


def test_post_heartbeat_non_default_vm_scope(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setenv("OTTO_DEFAULT_VM", "false")
    captured = {}
    monkeypatch.setattr(
        control_plane_client,
        "_authed_request",
        lambda method, url, *, json_body, audience: captured.update(body=json_body) or _StubResp(204),
    )
    control_plane_client.post_heartbeat(
        free_panes=0, in_flight=[],
        daemon_enabled=True, dispatch_enabled=True,
        rate_limit={},
    )
    assert captured["body"]["scope"] == ["alice"]  # no "any"


def test_post_heartbeat_swallows_network_failure(monkeypatch):
    """A 500 / unreachable control plane must not propagate exceptions."""
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: None,  # simulate network failure
    )
    # Just must not raise.
    control_plane_client.post_heartbeat(
        free_panes=0, in_flight=[],
        daemon_enabled=True, dispatch_enabled=True,
        rate_limit={},
    )


def test_post_heartbeat_logs_on_4xx_5xx(monkeypatch, caplog):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=500, text="oops"),
    )
    with caplog.at_level("WARNING"):
        control_plane_client.post_heartbeat(
            free_panes=0, in_flight=[],
            daemon_enabled=True, dispatch_enabled=True, rate_limit={},
        )
    assert any("500" in rec.message for rec in caplog.records)


def test_get_team_control_no_url_returns_defaults(monkeypatch):
    result = control_plane_client.get_team_control()
    assert result == {
        "emergency_stop": False,
        "default_vm": None,
        "dispatch_globally_enabled": True,
        # workspace#722 (Plan D PR-7) — empty list cleanly disables the
        # saturation-handoff branch in dispatch_to_idle.
        "registered_engineers": [],
    }


def test_get_team_control_fallback_includes_registered_engineers(monkeypatch):
    """Workspace#722 — every fallback path returns the same shape so the
    daemon's saturation-handoff branch can rely on the key existing."""
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: None,
    )
    result = control_plane_client.get_team_control()
    assert result["registered_engineers"] == []
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=503, text="unavailable"),
    )
    assert control_plane_client.get_team_control()["registered_engineers"] == []
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=200, body=None, text="not-json"),
    )
    assert control_plane_client.get_team_control()["registered_engineers"] == []


def test_get_team_control_returns_doc(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    body = {
        "emergency_stop": True,
        "default_vm": "alice",
        "dispatch_globally_enabled": False,
    }
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=200, body=body),
    )
    result = control_plane_client.get_team_control()
    assert result == body


def test_get_team_control_falls_back_on_failure(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: None,
    )
    result = control_plane_client.get_team_control()
    assert result["emergency_stop"] is False  # safe default


def test_get_team_control_falls_back_on_non_200(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=503, text="unavailable"),
    )
    result = control_plane_client.get_team_control()
    assert result["emergency_stop"] is False


def test_get_team_control_falls_back_on_non_json(monkeypatch):
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://x.run.app")
    monkeypatch.setattr(
        control_plane_client, "_authed_request",
        lambda *a, **kw: _StubResp(status_code=200, body=None, text="not-json"),
    )
    result = control_plane_client.get_team_control()
    assert result["emergency_stop"] is False


def test_post_heartbeat_includes_new_host_fact_fields(monkeypatch):
    """Multi-VM dashboard: client passes host_facts kwargs through to the wire."""
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://wfm.example.example")
    captured = {}

    def fake(method, url, *, json_body, audience):
        captured["body"] = json_body
        return _StubResp(status_code=204)

    monkeypatch.setattr(control_plane_client, "_authed_request", fake)

    control_plane_client.post_heartbeat(
        free_panes=2,
        in_flight=[],
        daemon_enabled=True,
        dispatch_enabled=True,
        rate_limit={},
        claude_code_version="2.1.123",
        host_state="up",
        uptime_seconds=678123,
        kernel="6.1.0-44-cloud-amd64",
        disk={"root": {"used_gb": 22, "total_gb": 49, "pct": 45}},
        git_head={"sha": "994cfd3", "subject": "fix(...)"},
        bootstrap_state="active",
        tmux_pane_count=4,
        claude_pids=4,
        env_vars=[{"source": "/etc/wfm/env", "key": "GH_TOKEN",
                   "preview": "ghp_…3uYf (40)", "length": 40, "secret": True}],
    )

    last = captured["body"]
    assert last["uptime_seconds"] == 678123
    assert last["kernel"] == "6.1.0-44-cloud-amd64"
    assert last["bootstrap_state"] == "active"
    assert last["env_vars"][0]["key"] == "GH_TOKEN"
    assert last["disk"] == {"root": {"used_gb": 22, "total_gb": 49, "pct": 45}}
    assert last["git_head"] == {"sha": "994cfd3", "subject": "fix(...)"}
    assert last["tmux_pane_count"] == 4
    assert last["claude_pids"] == 4


def test_post_heartbeat_host_facts_safe_empty_defaults(monkeypatch):
    """Older callers that omit host_facts kwargs still publish valid heartbeats."""
    monkeypatch.setenv("OTTO_CONTROL_URL", "https://wfm.example.example")
    captured = {}

    def fake(method, url, *, json_body, audience):
        captured["body"] = json_body
        return _StubResp(status_code=204)

    monkeypatch.setattr(control_plane_client, "_authed_request", fake)

    control_plane_client.post_heartbeat(
        free_panes=0, in_flight=[],
        daemon_enabled=True, dispatch_enabled=True, rate_limit={},
    )

    body = captured["body"]
    assert body["uptime_seconds"] == 0
    assert body["kernel"] == ""
    assert body["disk"] == {}
    assert body["git_head"] == {}
    assert body["bootstrap_state"] == ""
    assert body["tmux_pane_count"] == 0
    assert body["claude_pids"] == 0
    assert body["env_vars"] == []


def test_id_token_uses_metadata_server_with_audience(monkeypatch):
    """_id_token() must hit the GCE metadata server with the right audience.

    `format=full` is required — without it, the metadata server returns
    tokens missing the `email` claim and the control plane rejects them
    (workspace#798).
    """
    captured = {}

    def fake_get(url, headers, timeout):
        captured["url"] = url
        captured["headers"] = headers
        return MagicMock(text="fake-token", raise_for_status=lambda: None)

    # requests is now a lazy optional dep; patch the real module that
    # _requests() returns (Phase 6 — no module-scope import to patch).
    import requests
    monkeypatch.setattr(requests, "get", fake_get)
    token = control_plane_client._id_token("https://x.run.app")
    assert token == "fake-token"
    assert "audience=https://x.run.app" in captured["url"]
    assert "format=full" in captured["url"]
    assert captured["headers"]["Metadata-Flavor"] == "Google"


def test_post_audit_ingest_sends_payload(monkeypatch):
    """post_audit_ingest builds the payload and forwards via _authed_request."""
    captured = {}

    def fake_authed(method, url, *, json_body=None, audience=None):
        captured["method"] = method
        captured["url"] = url
        captured["body"] = json_body
        return type("R", (), {"status_code": 204, "text": ""})()

    monkeypatch.setenv("OTTO_CONTROL_URL", "https://wfm.example.example")
    monkeypatch.setattr(control_plane_client, "_authed_request", fake_authed)
    monkeypatch.setattr(control_plane_client._engineer, "engineer_name", lambda: "alice")

    control_plane_client.post_audit_ingest(
        action="update_wfm",
        who="alice@example.com",
        result="ok",
        stdout_tail="ok",
        stderr_tail="",
        duration_ms=1234,
    )
    assert captured["method"] == "POST"
    assert captured["url"] == "https://wfm.example.example/audit/ingest"
    body = captured["body"]
    assert body["engineer"] == "alice"
    assert body["action"] == "update_wfm"
    assert body["result"] == "ok"
    assert body["duration_ms"] == 1234
