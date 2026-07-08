"""otto.commands.push — audit-log shim (workspace#298).

Pushbullet was ripped out 2026-04-28. The shim preserves the
``push.push()`` signature (kw-only ``reason``, default title, etc.) so
all call sites continue to work unchanged, but every call lands in the
audit log instead of firing an HTTP POST. These tests pin that contract:

- The shim never imports urllib (no network surface)
- Every non-transient call writes one ``cmd=push, result=audit-log-only``
  audit-log entry containing the title, full message body, and reason
- ``PushReason.TRANSIENT_NO_PUSH`` writes ``result=suppressed-transient``
  (workspace#166 classification preserved for the eventual web-push
  fan-out)
- ``reason`` remains keyword-only and required — forgetting it is a
  TypeError at import time, not silently delivered
- ``PushError`` is still importable for back-compat (call sites catch
  it) but the shim never raises it
"""

import json

import pytest

from otto.commands import push


# ---------------------------------------------------------------------------
# Shim is network-free
# ---------------------------------------------------------------------------


def test_push_module_does_not_import_urllib():
    """Regression guard: the shim has no HTTP surface.

    Re-introducing urllib here without intent would silently rebuild the
    Pushbullet integration; this test catches the foot-gun.
    """
    import sys

    # If push.py imports urllib.request at module level, it would appear
    # in the module's __dict__. Direct attribute access is the cheapest
    # way to assert absence without re-importing.
    assert not hasattr(push, "urllib"), (
        "push.py must not import urllib (workspace#298)"
    )
    # Belt-and-braces — ensure no submodule of urllib is reachable via push.
    assert "otto.commands.push" in sys.modules
    mod = sys.modules["otto.commands.push"]
    assert "urllib" not in vars(mod), (
        "push.py module dict must not expose urllib (workspace#298)"
    )


# ---------------------------------------------------------------------------
# Audit-log behaviour
# ---------------------------------------------------------------------------


def _read_log(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_human_input_required_writes_audit_log_only(tmp_path, monkeypatch):
    from otto import log

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    push.push(
        message="Worker B is asking about #299",
        title="Slot B input needed",
        by_pane="A",
        reason=push.PushReason.HUMAN_INPUT_REQUIRED,
    )

    entries = _read_log(tmp_path / "log.jsonl")
    assert len(entries) == 1
    e = entries[0]
    assert e["cmd"] == "push"
    assert e["result"] == "audit-log-only"
    assert e["by_pane"] == "A"
    assert e["args"]["title"] == "Slot B input needed"
    assert e["args"]["message"] == "Worker B is asking about #299"
    assert e["args"]["reason"] == "human-input-required"


def test_resilient_failure_after_retries_writes_audit_log_only(tmp_path, monkeypatch):
    from otto import log

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    push.push(
        message="archive after 3 retries",
        title="Archive give-up",
        reason=push.PushReason.RESILIENT_FAILURE_AFTER_RETRIES,
    )

    entries = _read_log(tmp_path / "log.jsonl")
    assert len(entries) == 1
    assert entries[0]["result"] == "audit-log-only"
    assert entries[0]["args"]["reason"] == "resilient-failure-after-retries"
    assert entries[0]["args"]["message"] == "archive after 3 retries"


def test_transient_no_push_routes_to_suppressed_transient(tmp_path, monkeypatch):
    """Workspace#166 classification preserved across the rip-out.

    TRANSIENT_NO_PUSH still distinguishes itself in the audit log so the
    eventual web-push fan-out only fires for the non-transient cases.
    """
    from otto import log

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    push.push(
        message="self-heals next tick",
        title="should-be-suppressed",
        reason=push.PushReason.TRANSIENT_NO_PUSH,
    )

    entries = _read_log(tmp_path / "log.jsonl")
    assert len(entries) == 1
    e = entries[0]
    assert e["result"] == "suppressed-transient"
    assert e["args"]["reason"] == "transient-no-push"
    # Transient path logs msg_len, not the full body — historical behaviour
    # preserved to keep the audit log lean for the noisy self-heal sites.
    assert "msg_len" in e["args"]
    assert e["args"]["msg_len"] == len("self-heals next tick")
    assert "message" not in e["args"]


def test_default_title_lands_in_audit_log(tmp_path, monkeypatch):
    from otto import log

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    push.push(
        message="hi", reason=push.PushReason.HUMAN_INPUT_REQUIRED,
    )

    entries = _read_log(tmp_path / "log.jsonl")
    assert entries[0]["args"]["title"] == "Otto Input Needed"


def test_default_by_pane_is_manager(tmp_path, monkeypatch):
    from otto import log

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    push.push(
        message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED,
    )

    entries = _read_log(tmp_path / "log.jsonl")
    assert entries[0]["by_pane"] == "manager"


# ---------------------------------------------------------------------------
# Workspace#166 — PushReason gate stays mandatory
# ---------------------------------------------------------------------------


def test_push_requires_reason_keyword():
    """Every push call site must declare a PushReason — forgetting it is
    a TypeError at import time, not a silent audit-log entry."""
    with pytest.raises(TypeError):
        push.push(message="x")  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# Back-compat surface
# ---------------------------------------------------------------------------


def test_push_error_still_importable():
    """``PushError`` is kept for call-site compat (workers catch it).

    The shim never raises it, but removing the class would break import
    statements at every catch-site. Pin the symbol explicitly.
    """
    assert issubclass(push.PushError, RuntimeError)


def test_push_reason_enum_values_unchanged():
    """The enum string values are referenced in audit-log analytics and
    the workspace#166 audit table. Pin them so a rename doesn't silently
    break log filtering.
    """
    assert push.PushReason.HUMAN_INPUT_REQUIRED.value == "human-input-required"
    assert push.PushReason.RESILIENT_FAILURE_AFTER_RETRIES.value == (
        "resilient-failure-after-retries"
    )
    assert push.PushReason.TRANSIENT_NO_PUSH.value == "transient-no-push"


# ---------------------------------------------------------------------------
# Web Push fan-out integration (workspace#332)
# ---------------------------------------------------------------------------


def test_human_input_required_triggers_fanout(tmp_path, monkeypatch):
    """Non-transient pushes must call web_push.fanout exactly once."""
    from otto import web_push

    captured = []

    def fake_fanout(*, title, body, reason, by_pane, url=None):
        captured.append({"title": title, "body": body, "reason": reason, "by_pane": by_pane})
        return web_push.FanoutResult(attempted=0, delivered=0, pruned_410=0, failed=0)

    monkeypatch.setattr(web_push, "fanout", fake_fanout)

    push.push(
        message="hello",
        title="t",
        by_pane="A",
        reason=push.PushReason.HUMAN_INPUT_REQUIRED,
    )
    assert len(captured) == 1
    assert captured[0]["reason"] == "human-input-required"
    assert captured[0]["body"] == "hello"
    assert captured[0]["by_pane"] == "A"


def test_transient_skips_fanout(monkeypatch):
    """TRANSIENT_NO_PUSH must NOT call web_push.fanout — workspace#166 gate."""
    from otto import web_push

    captured = []

    def fake_fanout(**kwargs):
        captured.append(kwargs)
        return web_push.FanoutResult(attempted=0, delivered=0, pruned_410=0, failed=0)

    monkeypatch.setattr(web_push, "fanout", fake_fanout)

    push.push(
        message="self-heals",
        reason=push.PushReason.TRANSIENT_NO_PUSH,
    )
    assert captured == []


def test_fanout_failure_logged_but_not_raised(tmp_path, monkeypatch):
    """A fan-out exception must NOT propagate to the call site — every push
    site relies on the audit-log entry as its forensic record, and a daemon
    rule that raised here would skip the next stuck-detection tick."""
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    def boom(**kwargs):
        raise RuntimeError("network down")

    monkeypatch.setattr(web_push, "fanout", boom)

    # Must not raise.
    push.push(message="m", reason=push.PushReason.HUMAN_INPUT_REQUIRED)

    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    # Entry 0: the primary audit-log-only entry. Entry 1: fanout-failed.
    assert len(entries) == 2
    assert entries[0]["result"] == "audit-log-only"
    assert entries[1]["cmd"] == "push.fanout"
    assert entries[1]["result"] == "fanout-failed"
    assert entries[1]["args"]["err"] == "RuntimeError"
    assert "network down" in entries[1]["args"]["msg"]


def test_fanout_summary_logged_only_when_noteworthy(tmp_path, monkeypatch):
    """Happy-path delivery is implicit in the primary audit-log entry —
    we don't double-log a ``fanout-summary`` for it. Failures and
    pruned-410 events DO warrant a follow-up entry."""
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    # Case 1: clean delivery — no follow-up entry.
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=2, delivered=2, pruned_410=0, failed=0),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)
    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    assert len(entries) == 1
    assert entries[0]["result"] == "audit-log-only"

    # Case 2: 410 prune — follow-up entry written.
    (tmp_path / "log.jsonl").write_text("")
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=2, delivered=1, pruned_410=1, failed=0),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)
    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    assert len(entries) == 2
    assert entries[1]["cmd"] == "push.fanout"
    assert entries[1]["result"] == "fanout-summary"
    assert entries[1]["args"]["pruned_410"] == 1


# ---------------------------------------------------------------------------
# Workspace#446 — push-system-degraded surfacing + dedup
# ---------------------------------------------------------------------------


def test_total_failure_logs_push_system_degraded(tmp_path, monkeypatch):
    """When every fanout attempt fails (delivered=0, failed>0) the result
    is ``push-system-degraded`` instead of the generic ``fanout-summary``
    — the manager check-in tail can spot it as a distinct signal.

    This is the workspace#446 fix for the bug where 51 identical
    ``fanout-summary`` lines (every one with delivered=0) buried the
    fact that the VAPID key was broken.
    """
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=2, delivered=0, pruned_410=0, failed=2),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)
    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    assert len(entries) == 2
    assert entries[1]["cmd"] == "push.fanout"
    assert entries[1]["result"] == "push-system-degraded"
    assert entries[1]["args"]["delivered"] == 0
    assert entries[1]["args"]["failed"] == 2


def test_repeated_total_failure_dedups_within_window(tmp_path, monkeypatch):
    """Two total-failure fanouts in a row with identical args must produce
    only one ``push-system-degraded`` journal entry — the dedup gate
    suppresses the repeat."""
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=2, delivered=0, pruned_410=0, failed=2),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)
    push.push(message="y", reason=push.PushReason.HUMAN_INPUT_REQUIRED)

    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    # Two ``audit-log-only`` (one per push.push call) + ONE
    # ``push-system-degraded`` (the second fanout is suppressed).
    audit_entries = [e for e in entries if e["result"] == "audit-log-only"]
    degraded_entries = [e for e in entries if e["result"] == "push-system-degraded"]
    assert len(audit_entries) == 2
    assert len(degraded_entries) == 1


def test_failure_fingerprint_change_re_surfaces(tmp_path, monkeypatch):
    """When the failure signature changes (e.g. one subscription got
    pruned, or a different mix of failed vs. attempted), the dedup
    fingerprint flips and a fresh ``push-system-degraded`` entry fires.
    Otherwise a flapping topology would be hidden until the dedup window
    expires."""
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")

    # First failure: 2 subs, both fail.
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=2, delivered=0, pruned_410=0, failed=2),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)

    # Second failure: 1 sub now (one was pruned), still failing.
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=1, delivered=0, pruned_410=0, failed=1),
    )
    push.push(message="y", reason=push.PushReason.HUMAN_INPUT_REQUIRED)

    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    degraded_entries = [e for e in entries if e["result"] == "push-system-degraded"]
    assert len(degraded_entries) == 2
    assert degraded_entries[0]["args"]["attempted"] == 2
    assert degraded_entries[1]["args"]["attempted"] == 1


def test_partial_failure_still_logs_fanout_summary(tmp_path, monkeypatch):
    """Workspace#446 only changes the label for *total* failures. A
    partial failure (some delivered, some failed) is still
    ``fanout-summary`` — that's signal that a specific subscription is
    flaky, not that the whole push system is broken."""
    from otto import log, web_push

    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(
        web_push, "fanout",
        lambda **_: web_push.FanoutResult(attempted=3, delivered=2, pruned_410=0, failed=1),
    )
    push.push(message="x", reason=push.PushReason.HUMAN_INPUT_REQUIRED)
    entries = [json.loads(line) for line in (tmp_path / "log.jsonl").read_text().splitlines()
               if line.strip()]
    assert entries[1]["result"] == "fanout-summary"
