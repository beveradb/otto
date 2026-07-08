"""Tests for ``otto.commands.archive_and_clear`` (issue #127)."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from otto import config, state
from otto.commands import archive_and_clear as archive_mod
from otto.commands import dispatch as dispatch_mod
from otto.commands import release as release_mod
from otto.commands import verify_completion as vc_mod


def _seed_active(
    *,
    slot: str = "A",
    issue_num: int = 712,
    claude_uuid: str = "session-uuid-1",
    started_at: str = "2026-04-27T13:00:00Z",
    pending_verify: bool = False,
    cooling: bool = False,
) -> None:
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UB", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UC", name="wfm-worker-C")
    state.set_active_worker(
        s, slot,
        issue_num=issue_num,
        issue_title=f"issue {issue_num}",
        claude_session_uuid=claude_uuid,
    )
    s["active_workers"][slot]["started_at"] = started_at
    if pending_verify:
        s["active_workers"][slot]["pending_verify"] = True
        s["active_workers"][slot]["pending_verify_started_at"] = started_at
        s["active_workers"][slot]["verify_decision"] = "clean-done"
        s["active_workers"][slot]["verify_reasoning"] = "looks complete"
        s["active_workers"][slot]["verify_evidence_quote"] = "All shipped."
        s["active_workers"][slot]["verify_attempts"] = 1
    if cooling:
        s["active_workers"][slot]["cooling"] = True
    state.save(s)


@pytest.fixture
def transcript_dir(tmp_path: Path, monkeypatch) -> Path:
    """Redirect CLAUDE_PROJECT_DIR to a tmp dir with one fake JSONL inside."""
    d = tmp_path / "claude"
    d.mkdir()
    monkeypatch.setattr(config, "CLAUDE_PROJECT_DIR", d)
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", d)
    return d


@pytest.fixture
def fake_transcript(transcript_dir: Path) -> Path:
    p = transcript_dir / "session-uuid-1.jsonl"
    p.write_text(
        '{"type":"user","message":{"content":"hello"}}\n'
        '{"type":"assistant","message":{"content":[{"type":"text","text":"world"}]}}\n'
    )
    return p


@pytest.fixture
def fake_backend() -> MagicMock:
    b = MagicMock()
    b.send_text = MagicMock()
    b.submit_return = MagicMock()
    b.focus_pane = MagicMock()
    return b


# ---------------------------------------------------------------------------
# Object-name and metadata-shape unit tests
# ---------------------------------------------------------------------------


def test_object_path_uses_dispatch_at_for_replay_safety():
    p1 = archive_mod._object_path(
        dispatch_at_iso="2026-04-27T13:22:45Z",
        issue_num=127, slot="A", suffix="jsonl",
    )
    p2 = archive_mod._object_path(
        dispatch_at_iso="2026-04-27T13:22:45Z",
        issue_num=127, slot="A", suffix="jsonl",
    )
    assert p1 == p2 == "2026/04/27/127-A-2026-04-27T13-22-45Z.jsonl"


def test_object_path_metadata_suffix():
    p = archive_mod._object_path(
        dispatch_at_iso="2026-04-27T13:22:45Z",
        issue_num=127, slot="B", suffix="metadata.json",
    )
    assert p == "2026/04/27/127-B-2026-04-27T13-22-45Z.metadata.json"


def test_object_path_unparseable_dispatch_at_raises():
    with pytest.raises(archive_mod.ArchiveAndClearError):
        archive_mod._object_path(
            dispatch_at_iso="not-a-date",
            issue_num=127, slot="A", suffix="jsonl",
        )


def test_metadata_sidecar_has_required_keys(monkeypatch):
    _seed_active(pending_verify=True)
    s = state.load()
    active = s["active_workers"]["A"]
    md = archive_mod._build_metadata_sidecar(
        slot="A",
        active=active,
        issue_data={"body": "## Repos affected\n- [x] workspace — https://x/127\n"},
        release_path="verify-clean-done",
        transcript_path=Path("/tmp/fake.jsonl"),
        transcript_size_bytes=4321,
        completion_at_iso="2026-04-27T15:42:11Z",
        archive_attempt=1,
        transcript_jsonl_uri="gs://otto-archive/2026/04/27/712-A-2026-04-27T13-00-00Z.jsonl",
    )
    required = {
        "schema_version", "issue_num", "issue_title", "slot",
        "claude_session_uuid", "dispatch_at", "completion_at",
        "duration_s", "release_path", "prs_landed",
        "verify_completion", "transcript_jsonl_uri",
        "transcript_size_bytes", "host", "archive_attempt",
        "archive_uploaded_at",
    }
    assert required.issubset(md.keys())
    assert md["schema_version"] == archive_mod.SCHEMA_VERSION
    assert md["release_path"] == "verify-clean-done"
    assert md["verify_completion"]["decision"] == "clean-done"
    assert md["duration_s"] == (15 * 3600 + 42 * 60 + 11) - (13 * 3600)
    # 9731s = 2h 42m 11s
    assert md["duration_s"] == 9731
    assert md["prs_landed"] == [
        {"repo": "workspace", "checked": True, "pr_url": "https://x/127"}
    ]


def test_metadata_sidecar_no_verify_decision_yields_null():
    """Force-release path: no verify_decision in active → metadata.verify_completion=None."""
    _seed_active(pending_verify=False)
    s = state.load()
    md = archive_mod._build_metadata_sidecar(
        slot="A",
        active=s["active_workers"]["A"],
        issue_data=None,
        release_path="force-release",
        transcript_path=None,
        transcript_size_bytes=None,
        completion_at_iso="2026-04-27T15:00:00Z",
        archive_attempt=1,
        transcript_jsonl_uri="gs://x/y",
    )
    assert md["verify_completion"] is None
    assert md["release_path"] == "force-release"


# ---------------------------------------------------------------------------
# Upload retry / failure-defer tests
# ---------------------------------------------------------------------------


def test_upload_with_retry_succeeds_first_attempt(monkeypatch, tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("payload")
    calls = []

    def fake_cp(*, local_path, gcs_uri, timeout=archive_mod.ARCHIVE_UPLOAD_TIMEOUT_S):
        calls.append((local_path, gcs_uri))
        return True, None

    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", fake_cp)
    ok, err, attempts = archive_mod._upload_with_retry(
        local_path=f, gcs_uri="gs://x/y",
    )
    assert ok and err is None and attempts == 1
    assert len(calls) == 1


def test_upload_with_retry_succeeds_on_second_attempt(monkeypatch, tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("payload")
    rounds = {"n": 0}

    def fake_cp(**kwargs):
        rounds["n"] += 1
        if rounds["n"] == 1:
            return False, "transient 503"
        return True, None

    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", fake_cp)
    ok, err, attempts = archive_mod._upload_with_retry(
        local_path=f, gcs_uri="gs://x/y", retry_backoff_s=0.0,
    )
    assert ok and err is None and attempts == 2


def test_upload_with_retry_defers_after_two_failures(monkeypatch, tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("payload")
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kwargs: (False, "auth error"),
    )
    ok, err, attempts = archive_mod._upload_with_retry(
        local_path=f, gcs_uri="gs://x/y", retry_backoff_s=0.0,
    )
    assert not ok
    assert "first: auth error" in err and "second: auth error" in err
    assert attempts == 2


# ---------------------------------------------------------------------------
# archive_and_clear: full-flow happy path with mocked uploads + clear
# ---------------------------------------------------------------------------


def test_archive_and_clear_happy_path(
    monkeypatch, tmp_path, transcript_dir, fake_transcript, fake_backend,
):
    _seed_active(pending_verify=True)

    uploads: list[tuple[str, str]] = []

    def fake_cp(*, local_path, gcs_uri, timeout=archive_mod.ARCHIVE_UPLOAD_TIMEOUT_S):
        uploads.append((str(local_path), gcs_uri))
        return True, None

    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", fake_cp)
    monkeypatch.setattr(
        archive_mod, "_fetch_issue_data", lambda issue_num: None,
    )
    # Stub /clear so it returns True without calling real backend internals.
    monkeypatch.setattr(
        dispatch_mod, "_clear_pane_and_wait",
        lambda **kw: True,
    )

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )

    assert res["archive_status"] == "ok"
    assert res["clear_status"] == "ok"
    assert res["gcs_jsonl_uri"] == (
        "gs://otto-archive/2026/04/27/712-A-2026-04-27T13-00-00Z.jsonl"
    )
    assert res["gcs_metadata_uri"] == (
        "gs://otto-archive/2026/04/27/712-A-2026-04-27T13-00-00Z.metadata.json"
    )
    assert len(uploads) == 2  # JSONL + sidecar
    # Sidecar local file was written.
    sidecar_local = uploads[1][0]
    assert Path(sidecar_local).exists()
    sidecar = json.loads(Path(sidecar_local).read_text())
    assert sidecar["schema_version"] == "1"
    assert sidecar["slot"] == "A"
    assert sidecar["release_path"] == "verify-clean-done"


def test_archive_and_clear_replay_safety_same_object_name(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """Calling archive_and_clear twice with the same active worker yields
    identical GCS object names — re-upload is in-place overwrite, not a
    duplicate."""
    _seed_active(pending_verify=True)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)

    r1 = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    r2 = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert r1["gcs_jsonl_uri"] == r2["gcs_jsonl_uri"]
    assert r1["gcs_metadata_uri"] == r2["gcs_metadata_uri"]


def test_archive_and_clear_defers_when_uploads_fail(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """Archive failure → status=deferred, push fired, but result returned
    cleanly (no raise). Slot release would still proceed."""
    _seed_active(pending_verify=True)
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (False, "permission denied"),
    )
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, message, reason)),
    )
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert res["archive_status"] == "deferred"
    assert "permission denied" in res["archive_error"]
    # workspace#166: GCS upload exhausted retry budget → RESILIENT_FAILURE.
    from otto.commands import push as push_cmd
    assert any(
        "otto archive deferred" in t
        and r is push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES
        for t, _, r in pushes
    )
    # /clear still ran (deferral isn't blocking).
    assert res["clear_status"] == "ok"


def test_archive_and_clear_clear_timeout_pushes_but_does_not_raise(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    _seed_active(pending_verify=True)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, message, reason)),
    )
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: False)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert res["archive_status"] == "ok"
    assert res["clear_status"] == "timeout"
    # workspace#166: /clear timeout self-heals on next dispatch (#69) →
    # TRANSIENT_NO_PUSH so push.push lands in audit log without firing.
    from otto.commands import push as push_cmd
    assert any(
        "/clear timeout" in t and r is push_cmd.PushReason.TRANSIENT_NO_PUSH
        for t, _, r in pushes
    )


def test_archive_and_clear_clear_timeout_escalates_when_flag_set(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """Workspace#861: when ``escalate_on_clear_timeout=True`` is passed
    (set by ``otto release --force``), a /clear timeout escalates to
    HUMAN_INPUT_REQUIRED so the operator gets paged. Default behaviour
    (TRANSIENT_NO_PUSH for other callers) is unchanged.
    """
    _seed_active(pending_verify=True)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, message, reason)),
    )
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: False)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="force-release",
        escalate_on_clear_timeout=True,
    )
    assert res["clear_status"] == "timeout"
    from otto.commands import push as push_cmd
    matching = [
        (t, m, r) for (t, m, r) in pushes if "/clear timeout" in t
    ]
    assert len(matching) == 1, pushes
    title, message, reason = matching[0]
    assert reason is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    # Manual recovery hint is included so operator has a one-liner.
    assert "otto pane recover" in message


def test_archive_and_clear_clear_error_escalates_when_flag_set(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """Workspace#861: same escalation for the exception path (clear
    raises) — release --force callers should know."""
    _seed_active(pending_verify=True)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, message, reason)),
    )

    def boom(**kw):
        raise RuntimeError("simulated tmux send-keys failure")

    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", boom)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="force-release",
        escalate_on_clear_timeout=True,
    )
    assert res["clear_status"] == "error"
    from otto.commands import push as push_cmd
    matching = [
        (t, m, r) for (t, m, r) in pushes if "/clear failed" in t
    ]
    assert len(matching) == 1, pushes
    _, message, reason = matching[0]
    assert reason is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert "otto pane recover" in message


def test_archive_and_clear_no_active_returns_no_active(fake_backend, transcript_dir):
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="UA", name="wfm-worker-A")
    state.save(s)
    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="manual-cli",
    )
    assert res["archive_status"] == "no-active"


def test_archive_and_clear_skip_gcs_skips_upload(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    _seed_active(pending_verify=True)
    calls = []
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: calls.append(kw) or (True, None),
    )
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="manual-cli",
        skip_gcs=True,
    )
    assert res["archive_status"] == "skipped"
    assert calls == []
    # /clear still ran.
    assert res["clear_status"] == "ok"


def test_archive_and_clear_kill_switch_env(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    _seed_active(pending_verify=True)
    monkeypatch.setenv("OTTO_ARCHIVE_DISABLE", "1")
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (True, None),
    )
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="manual-cli",
    )
    assert res["archive_status"] == "skipped"


def test_archive_and_clear_missing_transcript_defers(
    monkeypatch, transcript_dir, fake_backend,
):
    """Active worker exists but no JSONL on disk → defer + push."""
    _seed_active(pending_verify=True)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, message, reason)),
    )
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert res["archive_status"] == "deferred"
    assert "transcript JSONL missing" in res["archive_error"]
    # workspace#166: missing JSONL is a worker-startup race; sidecar
    # records the deferral but no need to page Alice → TRANSIENT_NO_PUSH.
    from otto.commands import push as push_cmd
    assert any(
        "otto archive deferred" in t and r is push_cmd.PushReason.TRANSIENT_NO_PUSH
        for t, _, r in pushes
    )


# ---------------------------------------------------------------------------
# Wiring tests: verify-completion clean-done + release --force + advance-cooling
# ---------------------------------------------------------------------------


def test_verify_completion_clean_done_calls_archive_then_releases(
    monkeypatch, transcript_dir, fake_transcript,
):
    """The clean-done path archives BEFORE clearing pending_verify, and
    archive failures don't prevent slot release (#127)."""
    _seed_active(pending_verify=True)
    s_before = state.load()
    assert state.is_pending_verify(s_before, "A")

    archive_calls = []

    def fake_archive(**kwargs):
        archive_calls.append(kwargs)
        # Capture state inside the call — pending_verify must still be set
        # (we archive BEFORE clearing it).
        s_inside = state.load()
        assert state.is_pending_verify(s_inside, "A"), (
            "archive_and_clear must run BEFORE clear_pending_verify"
        )
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 2,
            "gcs_jsonl_uri": "gs://x/y.jsonl",
            "gcs_metadata_uri": "gs://x/y.metadata.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": "verify-clean-done",
            "slot": "A", "issue_num": 712,
        }

    monkeypatch.setattr(
        vc_mod.archive_mod, "archive_and_clear", fake_archive,
    )
    # Pretend backend detection fails so verify uses None backend.
    from otto.backends import base as backend_base
    monkeypatch.setattr(
        backend_base, "detect_backend",
        lambda: (_ for _ in ()).throw(backend_base.NoSupportedBackend("test")),
    )
    monkeypatch.setattr(
        vc_mod, "detect_backend",
        lambda: (_ for _ in ()).throw(vc_mod.NoSupportedBackend("test")),
    )

    from otto import verify
    verdict = verify.Verdict(
        decision="clean-done",
        reasoning="all done",
        evidence_quote="...",
        duration_ms=10,
    )
    label = vc_mod._apply_clean_done("A", verdict)
    assert label == "released-to-idle"
    assert len(archive_calls) == 1
    assert archive_calls[0]["release_path"] == "verify-clean-done"

    s_after = state.load()
    assert s_after["active_workers"]["A"] is None
    assert not state.is_pending_verify(s_after, "A")


def test_release_force_calls_archive_before_clearing(monkeypatch, transcript_dir):
    """`otto release --force` must call archive_and_clear before
    clear_active_worker so the metadata sidecar reads from active_workers[slot]."""
    _seed_active()
    archive_calls = []

    def fake_archive(**kwargs):
        archive_calls.append(kwargs)
        s_inside = state.load()
        assert s_inside["active_workers"]["A"] is not None, (
            "archive_and_clear must run BEFORE clear_active_worker"
        )
        return {
            "archive_status": "ok", "archive_error": None,
            "archive_attempts": 2,
            "gcs_jsonl_uri": "gs://x/y.jsonl",
            "gcs_metadata_uri": "gs://x/y.meta.json",
            "clear_status": "ok", "clear_error": None,
            "release_path": "force-release",
            "slot": "A", "issue_num": 712,
        }

    monkeypatch.setattr(
        release_mod.archive_mod, "archive_and_clear", fake_archive,
    )
    monkeypatch.setattr(
        release_mod, "detect_backend",
        lambda: (_ for _ in ()).throw(release_mod.NoSupportedBackend("test")),
    )

    release_mod.release(slot="A", force=True)

    assert len(archive_calls) == 1
    assert archive_calls[0]["release_path"] == "force-release"
    # Workspace#861: release --force must pass escalate_on_clear_timeout=True
    # so a /clear failure during the recovery flow pages the operator.
    assert archive_calls[0]["escalate_on_clear_timeout"] is True
    s_after = state.load()
    assert s_after["active_workers"]["A"] is None


def test_release_force_logs_archive_status(monkeypatch, transcript_dir):
    _seed_active()
    monkeypatch.setattr(
        release_mod.archive_mod, "archive_and_clear",
        lambda **kw: {
            "archive_status": "deferred",
            "archive_error": "auth fail",
            "archive_attempts": 2,
            "gcs_jsonl_uri": None,
            "gcs_metadata_uri": None,
            "clear_status": "ok",
            "clear_error": None,
            "release_path": "force-release",
            "slot": "A", "issue_num": 712,
        },
    )
    monkeypatch.setattr(
        release_mod, "detect_backend",
        lambda: (_ for _ in ()).throw(release_mod.NoSupportedBackend("test")),
    )
    from otto import log
    release_mod.release(slot="A", force=True)
    entries = log.tail(n=10)
    last = [e for e in entries if e["cmd"] == "release"][-1]
    assert last["result"]["archive_status"] == "deferred"


# ---------------------------------------------------------------------------
# Workspace#210: failed-verify forensics — release_path inference + projected URI
# ---------------------------------------------------------------------------


def test_infer_force_release_path_needs_attention():
    """When the slot's last verdict was needs-attention, force-release
    archives with the verify-needs-attention-resolved tag so the retro
    pattern-miner (#209) can filter for human-cleanup forensics."""
    active = {"verify_decision": "needs-attention"}
    assert (
        archive_mod.infer_force_release_path(
            active=active, default="force-release"
        )
        == "verify-needs-attention-resolved"
    )


def test_infer_force_release_path_ambiguous():
    active = {"verify_decision": "ambiguous"}
    assert (
        archive_mod.infer_force_release_path(
            active=active, default="advance-cooling-force"
        )
        == "verify-ambiguous-resolved"
    )


def test_infer_force_release_path_no_decision_returns_default():
    """No verdict on the slot (e.g. worker killed before judge ran) → the
    caller's default is preserved (force-release / advance-cooling-force)."""
    active = {"issue_num": 1}  # no verify_decision key
    assert (
        archive_mod.infer_force_release_path(
            active=active, default="force-release"
        )
        == "force-release"
    )


def test_infer_force_release_path_clean_done_returns_default():
    """Defensive: clean-done shouldn't reach a force-release callsite, but
    if it does we treat it as an unknown-mapping and return default —
    keeps the verify-clean-done semantics owned solely by _apply_clean_done."""
    active = {"verify_decision": "clean-done"}
    assert (
        archive_mod.infer_force_release_path(
            active=active, default="force-release"
        )
        == "force-release"
    )


def test_infer_force_release_path_active_none_returns_default():
    """release.release() guards against active=None earlier, but the
    helper is defensive in case future callers pass it through."""
    assert (
        archive_mod.infer_force_release_path(
            active=None, default="force-release"
        )
        == "force-release"
    )


def test_projected_gcs_jsonl_uri_matches_object_path():
    """The projected URI must equal the URI archive_and_clear would
    actually upload to, so verdict-log entries can be joined to archives."""
    active = {
        "issue_num": 210,
        "started_at": "2026-04-28T13:00:00Z",
        "claude_session_uuid": "uuid-A",
    }
    uri = archive_mod.projected_gcs_jsonl_uri(slot="A", active=active)
    expected_path = archive_mod._object_path(
        dispatch_at_iso="2026-04-28T13:00:00Z",
        issue_num=210, slot="A", suffix="jsonl",
    )
    assert uri == f"gs://{archive_mod._bucket_name()}/{expected_path}"
    assert uri == "gs://otto-archive/2026/04/28/210-A-2026-04-28T13-00-00Z.jsonl"


def test_projected_gcs_jsonl_uri_no_active_returns_none():
    assert archive_mod.projected_gcs_jsonl_uri(slot="A", active=None) is None
    assert archive_mod.projected_gcs_jsonl_uri(slot="A", active={}) is None


def test_projected_gcs_jsonl_uri_missing_started_at_returns_none():
    """Workers in a partial-init state shouldn't crash the verdict log;
    write None and let downstream readers handle it."""
    active = {"issue_num": 210}  # no started_at
    assert (
        archive_mod.projected_gcs_jsonl_uri(slot="A", active=active) is None
    )


def test_projected_gcs_jsonl_uri_malformed_started_at_returns_none():
    active = {"issue_num": 210, "started_at": "not-a-date"}
    assert (
        archive_mod.projected_gcs_jsonl_uri(slot="A", active=active) is None
    )


def test_projected_gcs_jsonl_uri_respects_bucket_env(monkeypatch):
    monkeypatch.setenv(archive_mod.ARCHIVE_BUCKET_ENV, "test-archive-bucket")
    active = {"issue_num": 210, "started_at": "2026-04-28T13:00:00Z"}
    uri = archive_mod.projected_gcs_jsonl_uri(slot="A", active=active)
    assert uri.startswith("gs://test-archive-bucket/")


# ---------------------------------------------------------------------------
# Issue #211 — daemon backstop retry helper
# ---------------------------------------------------------------------------


def _write_deferred_sidecar(
    runtime_dir: Path,
    *,
    issue_num: int = 712,
    slot: str = "A",
    attempts: int = 0,
    next_at: str = "2020-01-01T00:00:00Z",  # past → due
    claude_uuid: str = "session-uuid-1",
    jsonl_uri: str = "gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.jsonl",
    meta_uri: str = "gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.metadata.json",
) -> Path:
    runtime_dir.mkdir(parents=True, exist_ok=True)
    p = runtime_dir / f"archive-{issue_num}-{slot}-2026-04-28T10-00-00Z.metadata.json"
    p.write_text(json.dumps({
        "schema_version": "1",
        "issue_num": issue_num,
        "slot": slot,
        "claude_session_uuid": claude_uuid,
        "dispatch_at": "2026-04-28T10:00:00Z",
        "transcript_jsonl_uri": jsonl_uri,
        "archive_status": "deferred",
        "archive_attempts_backstop": attempts,
        "archive_first_deferred_at": "2026-04-28T10:00:00Z",
        "archive_next_attempt_at": next_at,
        "archive_last_error": "first: x | second: y",
        "archive_gcs_jsonl_uri": jsonl_uri,
        "archive_gcs_metadata_uri": meta_uri,
    }, indent=2) + "\n")
    return p


def test_backstop_schedule_default_when_env_missing(monkeypatch):
    monkeypatch.delenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, raising=False)
    assert archive_mod.backstop_schedule() == archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT


def test_backstop_schedule_env_override(monkeypatch):
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "5,10,15")
    assert archive_mod.backstop_schedule() == (5, 10, 15)


def test_backstop_schedule_invalid_env_falls_back(monkeypatch):
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "junk,xx")
    assert archive_mod.backstop_schedule() == archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT


def test_backstop_schedule_negative_values_fall_back(monkeypatch):
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "-1,30")
    assert archive_mod.backstop_schedule() == archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT


def test_iso_plus_seconds_basic():
    assert (
        archive_mod._iso_plus_seconds("2026-04-28T10:00:00Z", 300)
        == "2026-04-28T10:05:00Z"
    )


def test_iso_plus_seconds_unparseable_uses_now():
    out = archive_mod._iso_plus_seconds("garbage", 60)
    # Format check only — concrete value depends on wall clock.
    assert out.endswith("Z") and "T" in out


def test_retry_success_rewrites_to_ok(monkeypatch, tmp_path, transcript_dir, fake_transcript):
    """Mocked upload succeeds → sidecar rewritten to archive_status=ok."""
    sidecar = _write_deferred_sidecar(tmp_path, attempts=0)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, reason)),
    )
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "ok"
    assert res["slot"] == "A"
    assert res["issue_num"] == 712
    on_disk = json.loads(sidecar.read_text())
    assert on_disk["archive_status"] == "ok"
    assert on_disk["archive_attempts_backstop"] == 1
    assert "archive_recovered_at" in on_disk
    # No Pushbullet on success.
    assert pushes == []


def test_retry_failure_increments_and_schedules_next(monkeypatch, tmp_path, transcript_dir, fake_transcript):
    """First backstop attempt fails → attempts=1, status stays deferred,
    next_attempt_at advanced per schedule[1]."""
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "100,200,300")
    sidecar = _write_deferred_sidecar(tmp_path, attempts=0)
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (False, "permission denied"),
    )
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, reason)),
    )
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "deferred"
    assert res["archive_attempts_backstop"] == 1
    on_disk = json.loads(sidecar.read_text())
    assert on_disk["archive_status"] == "deferred"
    assert on_disk["archive_attempts_backstop"] == 1
    assert "archive_next_attempt_at" in on_disk
    assert "permission denied" in on_disk["archive_last_error"]
    # No give-up Pushbullet yet.
    assert pushes == []


def test_retry_exhaustion_marks_abandoned_and_pushes_once(monkeypatch, tmp_path, transcript_dir, fake_transcript):
    """3rd backstop failure (i.e. attempts_done=2 → new=3) → abandoned + 1 push."""
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "100,200,300")
    sidecar = _write_deferred_sidecar(tmp_path, attempts=2)  # already had 2 retries
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (False, "still broken"),
    )
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append((title, reason)),
    )
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "abandoned"
    assert res["archive_attempts_backstop"] == 3
    on_disk = json.loads(sidecar.read_text())
    assert on_disk["archive_status"] == "abandoned"
    assert on_disk["archive_attempts_backstop"] == 3
    assert "archive_abandoned_at" in on_disk
    # Exactly one push, with HUMAN_INPUT_REQUIRED.
    from otto.commands import push as push_cmd
    assert len(pushes) == 1
    assert pushes[0][1] is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert "otto archive abandoned" in pushes[0][0]


def test_retry_after_abandoned_is_no_op(monkeypatch, tmp_path, transcript_dir, fake_transcript):
    """A second call on an already-abandoned file should fire no push."""
    sidecar = _write_deferred_sidecar(tmp_path)
    # First, drive the file into abandoned state.
    monkeypatch.setenv(archive_mod.ARCHIVE_BACKSTOP_SCHEDULE_ENV, "1,1,1")
    # bump attempts to the brink so one more failure abandons it
    meta = json.loads(sidecar.read_text())
    meta["archive_attempts_backstop"] = 2
    sidecar.write_text(json.dumps(meta) + "\n")
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append(reason),
    )
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (False, "still broken"),
    )
    archive_mod.retry_deferred_archive(sidecar)  # → abandoned + 1 push
    assert len(pushes) == 1

    # Now call again — file is in terminal state, nothing should happen.
    pushes.clear()
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "abandoned"
    assert pushes == []


def test_retry_idempotent_with_same_object_path(monkeypatch, tmp_path, transcript_dir, fake_transcript):
    """The retry uploads to the URIs recorded in the sidecar — the same
    dispatch_at-keyed paths the inline path tried."""
    sidecar = _write_deferred_sidecar(
        tmp_path,
        jsonl_uri="gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.jsonl",
        meta_uri="gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.metadata.json",
    )
    seen_uris: list[str] = []

    def fake_cp(*, local_path, gcs_uri, timeout=archive_mod.ARCHIVE_UPLOAD_TIMEOUT_S):
        seen_uris.append(gcs_uri)
        return True, None

    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", fake_cp)
    monkeypatch.setattr(archive_mod, "_safe_push", lambda **kw: None)
    archive_mod.retry_deferred_archive(sidecar)
    assert seen_uris == [
        "gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.jsonl",
        "gs://otto-archive/2026/04/28/712-A-2026-04-28T10-00-00Z.metadata.json",
    ]


def test_retry_handles_missing_transcript(monkeypatch, tmp_path, transcript_dir):
    """Local JSONL gone → counts as failed attempt, increments backstop."""
    # No fake_transcript fixture used → transcript_dir is empty.
    sidecar = _write_deferred_sidecar(tmp_path, attempts=0)
    pushes = []
    monkeypatch.setattr(
        archive_mod, "_safe_push",
        lambda *, message, title, reason: pushes.append(reason),
    )
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "deferred"
    assert res["archive_attempts_backstop"] == 1
    on_disk = json.loads(sidecar.read_text())
    assert "transcript JSONL missing" in on_disk["archive_last_error"]


def test_retry_corrupt_sidecar_is_skipped(monkeypatch, tmp_path):
    sidecar = tmp_path / "archive-1-A-2026-04-28T10-00-00Z.metadata.json"
    sidecar.write_text("{not json")
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "skipped"
    assert "sidecar read failed" in (res["archive_error"] or "")


def test_retry_kill_switch_marks_recovered(monkeypatch, tmp_path):
    """OTTO_ARCHIVE_DISABLE=1 → treat as recovered no-op."""
    sidecar = _write_deferred_sidecar(tmp_path)
    monkeypatch.setenv("OTTO_ARCHIVE_DISABLE", "1")
    monkeypatch.setattr(archive_mod, "_safe_push", lambda **kw: None)
    res = archive_mod.retry_deferred_archive(sidecar)
    assert res["archive_status"] == "ok"
    on_disk = json.loads(sidecar.read_text())
    assert on_disk["archive_status"] == "ok"
    assert on_disk["archive_recovery_reason"] == "OTTO_ARCHIVE_DISABLE=1"


def test_inline_defer_writes_backstop_state_to_sidecar(
    monkeypatch, transcript_dir, fake_transcript, fake_backend, tmp_path,
):
    """When archive_and_clear's inline upload fails, the on-disk sidecar
    must include the backstop-state fields the daemon rule reads."""
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    _seed_active(pending_verify=True)
    monkeypatch.setattr(
        archive_mod, "_gcloud_storage_cp",
        lambda **kw: (False, "transient 503"),
    )
    monkeypatch.setattr(archive_mod, "_fetch_issue_data", lambda issue_num: None)
    monkeypatch.setattr(archive_mod, "_safe_push", lambda **kw: None)
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)
    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert res["archive_status"] == "deferred"
    sidecars = list(tmp_path.glob("archive-*.metadata.json"))
    assert len(sidecars) == 1
    on_disk = json.loads(sidecars[0].read_text())
    # Daemon-rule contract: these fields MUST be present for the rule to
    # find + retry the file.
    assert on_disk["archive_status"] == "deferred"
    assert on_disk["archive_attempts_backstop"] == 0
    assert "archive_first_deferred_at" in on_disk
    assert "archive_next_attempt_at" in on_disk
    assert "archive_gcs_jsonl_uri" in on_disk
    assert "archive_gcs_metadata_uri" in on_disk
    assert "transient 503" in on_disk["archive_last_error"]


def test_action_to_log_dict_shape():
    from otto.daemon.actions import ArchiveAndClearAction
    a = ArchiveAndClearAction(
        metadata_path="/x/y.metadata.json",
        issue_num=712, slot="A", attempt=2,
    )
    assert a.to_log_dict() == {
        "type": "archive-retry",
        "metadata_path": "/x/y.metadata.json",
        "issue": 712,
        "slot": "A",
        "attempt": 2,
    }


# ---------------------------------------------------------------------------
# workspace#614 — otto:state label restoration on slot release
# ---------------------------------------------------------------------------


def _capture_issue_edit(monkeypatch) -> list[dict]:
    """Patch ``gh.issue_edit`` to record calls, return the captured list."""
    calls: list[dict] = []
    from otto import gh as gh_mod

    def fake_edit(num, *, repo, body=None, title=None,
                  add_labels=None, remove_labels=None):
        calls.append({
            "num": num, "repo": repo,
            "add_labels": list(add_labels or []),
            "remove_labels": list(remove_labels or []),
        })

    monkeypatch.setattr(gh_mod, "issue_edit", fake_edit)
    return calls


def _issue_data(*, state_label: str | None, repo_state: str = "OPEN",
                extra_labels: tuple[str, ...] = ()) -> dict:
    labels = list(extra_labels)
    if state_label is not None:
        labels.append(state_label)
    return {
        "state": repo_state,
        "labels": [{"name": n} for n in labels],
        "title": "x",
        "body": "",
    }


def test_restore_state_label_triaging_to_needs_triage(monkeypatch):
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(state_label=config.state_label("triaging")),
        by_pane="archive",
    )
    assert info == {
        "status": "ok",
        "removed": [config.state_label("triaging")],
        "added": [config.state_label("needs-triage")],
    }
    assert calls == [{
        "num": 614,
        "repo": archive_mod.WORKSPACE_REPO,
        "add_labels": [config.state_label("needs-triage")],
        "remove_labels": [config.state_label("triaging")],
    }]


def test_restore_state_label_in_progress_to_backlog(monkeypatch):
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(state_label=config.state_label("in-progress")),
        by_pane="archive",
    )
    assert info == {
        "status": "ok",
        "removed": [config.state_label("in-progress")],
        "added": [config.state_label("backlog")],
    }
    assert calls == [{
        "num": 614,
        "repo": archive_mod.WORKSPACE_REPO,
        "add_labels": [config.state_label("backlog")],
        "remove_labels": [config.state_label("in-progress")],
    }]


def test_restore_state_label_strips_both_when_in_progress_and_triaging(monkeypatch):
    """Legacy zombies (#604) carry both labels — restore lands on backlog and
    strips both in a single edit."""
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=604,
        issue_data=_issue_data(
            state_label=config.state_label("in-progress"),
            extra_labels=(config.state_label("triaging"),),
        ),
        by_pane="archive",
    )
    assert info["status"] == "ok"
    assert config.state_label("in-progress") in info["removed"]
    assert config.state_label("triaging") in info["removed"]
    assert info["added"] == [config.state_label("backlog")]
    assert calls and len(calls) == 1
    assert set(calls[0]["remove_labels"]) == {
        config.state_label("in-progress"),
        config.state_label("triaging"),
    }


def test_restore_state_label_noop_when_already_backlog(monkeypatch):
    """Triage worker that already ran `otto task commit` reached `backlog`
    before release — must NOT be regressed to `needs-triage`."""
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(state_label=config.state_label("backlog")),
        by_pane="archive",
    )
    assert info is None
    assert calls == []


def test_restore_state_label_noop_when_already_needs_triage(monkeypatch):
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(state_label=config.state_label("needs-triage")),
        by_pane="archive",
    )
    assert info is None
    assert calls == []


def test_restore_state_label_noop_when_issue_closed(monkeypatch):
    """Closed/done issues must not be resurrected — even if a stale state
    label is present, leave them alone."""
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(
            state_label=config.state_label("in-progress"),
            repo_state="CLOSED",
        ),
        by_pane="archive",
    )
    assert info is None
    assert calls == []


def test_restore_state_label_noop_when_no_issue_data(monkeypatch):
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614, issue_data=None, by_pane="archive",
    )
    assert info is None
    assert calls == []


def test_restore_state_label_noop_when_no_issue_num(monkeypatch):
    calls = _capture_issue_edit(monkeypatch)
    info = archive_mod._restore_state_label_on_release(
        issue_num=None,
        issue_data=_issue_data(state_label=config.state_label("triaging")),
        by_pane="archive",
    )
    assert info is None
    assert calls == []


def test_restore_state_label_swallows_gh_failure(monkeypatch):
    """A flaky `gh issue edit` must not raise out of archive_and_clear — the
    slot is being released either way."""
    from otto import gh as gh_mod

    def boom(*a, **kw):
        raise RuntimeError("rate limited")

    monkeypatch.setattr(gh_mod, "issue_edit", boom)
    info = archive_mod._restore_state_label_on_release(
        issue_num=614,
        issue_data=_issue_data(state_label=config.state_label("triaging")),
        by_pane="archive",
    )
    assert info is not None
    assert info["status"] == "failed"
    assert "rate limited" in info["error"]


def test_archive_and_clear_restores_label_on_force_release(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """End-to-end: a force-released worker on an in-progress issue lands the
    issue back on `otto:state:backlog` so the dispatch loop can re-pick it."""
    _seed_active(pending_verify=False)  # mid-implementation
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(
        archive_mod, "_fetch_issue_data",
        lambda issue_num: _issue_data(state_label=config.state_label("in-progress")),
    )
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)
    edits = _capture_issue_edit(monkeypatch)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="force-release",
    )
    assert res["archive_status"] == "ok"
    assert res["label_restore"] == {
        "status": "ok",
        "removed": [config.state_label("in-progress")],
        "added": [config.state_label("backlog")],
    }
    assert len(edits) == 1
    assert edits[0]["add_labels"] == [config.state_label("backlog")]
    assert edits[0]["remove_labels"] == [config.state_label("in-progress")]


def test_archive_and_clear_label_restore_noop_on_clean_done(
    monkeypatch, transcript_dir, fake_transcript, fake_backend,
):
    """The clean-done path runs after `otto complete` already closed the issue
    — restoration must be a no-op (don't resurrect)."""
    _seed_active(pending_verify=True)
    monkeypatch.setattr(archive_mod, "_gcloud_storage_cp", lambda **kw: (True, None))
    monkeypatch.setattr(
        archive_mod, "_fetch_issue_data",
        lambda issue_num: _issue_data(
            state_label=config.state_label("in-progress"),
            repo_state="CLOSED",
        ),
    )
    monkeypatch.setattr(dispatch_mod, "_clear_pane_and_wait", lambda **kw: True)
    edits = _capture_issue_edit(monkeypatch)

    res = archive_mod.archive_and_clear(
        slot="A", backend=fake_backend, release_path="verify-clean-done",
    )
    assert res["archive_status"] == "ok"
    assert res["label_restore"] is None
    assert edits == []
