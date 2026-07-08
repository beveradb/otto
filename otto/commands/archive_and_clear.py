"""otto archive-and-clear — archive a worker session to GCS, then `/clear` the pane.

Issue #127. Sits between verify-completion `clean-done` and slot release in
the lifecycle:

    in-progress → cooling → pending-verify → [archive → /clear] → idle

The same call runs on `otto release --force` and `otto advance-cooling --force`
so no slot-release path skips archival.

Failure semantics (per issue #127 acceptance):

  * Archive upload: retry once with 2s backoff. On second failure, push to
    Alice via `otto push` and return ``archive_status="deferred"``. Slot
    release proceeds — transient GCS errors must not stall the system.
  * `/clear` send / probe timeout: log + minimal push to Alice, return
    ``clear_status="timeout"``. Slot release proceeds — pane state self-heals
    on next dispatch (which auto-`/clear`s per #69).

This module is a pure helper. Callers (verify-completion clean-done,
release --force, advance-cooling --force) are responsible for the state
mutation that releases the slot.
"""
from __future__ import annotations

import datetime
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from otto import clear as clear_mod
from otto import config, gh, log, state
from otto.backends.base import PaneBackend
from otto.commands import push as push_cmd
from otto.config import WORKSPACE_REPO

ARCHIVE_BUCKET_ENV = "OTTO_ARCHIVE_BUCKET"
ARCHIVE_BUCKET_DEFAULT = "otto-archive"
ARCHIVE_DISABLE_ENV = "OTTO_ARCHIVE_DISABLE"
ARCHIVE_RETRY_BACKOFF_S = 2.0
ARCHIVE_UPLOAD_TIMEOUT_S = 60.0
SCHEMA_VERSION = "1"

# Issue #211 — daemon-driven backstop retries for archives the inline path
# left in `archive_status: "deferred"`. Three attempts with widening waits;
# after the third failure the sidecar moves to terminal `archive_status:
# "abandoned"` and a single Pushbullet wakes Alice.
#
# 5min handles transient gcloud/network blips; 30min covers a typical short
# regional GCS incident; 2hr covers most extended ones. Total time from
# inline failure to abandonment ≈ 2h 35min — well within the window before
# Alice would notice an audit-log issue, and longer than the published P95
# for storage incidents.
ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT: tuple[int, ...] = (300, 1800, 7200)
ARCHIVE_BACKSTOP_SCHEDULE_ENV = "OTTO_ARCHIVE_BACKSTOP_SCHEDULE"

# Mapping from `verify_decision` (set by `state.record_verify_decision`) to
# the sidecar `release_path` when a slot finally releases via a force path
# (`otto release --force` or `otto advance-cooling --force`). Workspace#210:
# distinguishes "human had to clean up after needs-attention" from "human
# had to clean up after ambiguous" so the retro pattern-miner (#209) can
# filter forensic archives by verdict. Decisions not in this map fall
# through to the caller's `default` (e.g. `force-release`).
_VERIFY_DECISION_TO_RELEASE_PATH: dict[str, str] = {
    "needs-attention": "verify-needs-attention-resolved",
    "ambiguous": "verify-ambiguous-resolved",
}


class ArchiveAndClearError(RuntimeError):
    """Internal sentinel — never raised out of ``archive_and_clear`` (which
    swallows everything per the failure semantics) but used inside helpers
    so the main function's flow control reads naturally."""


def _now_iso() -> str:
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _ts_for_filename(iso_ts: str) -> str:
    """Convert an ISO-8601 UTC timestamp to a filesystem-safe form.

    Example: ``2026-04-27T13:22:45Z`` → ``2026-04-27T13-22-45Z``.
    Object names in GCS allow ``:`` but `gsutil` and shell pipelines are
    happier without them; keep the form filesystem-portable.
    """
    return iso_ts.replace(":", "-")


def _bucket_name() -> str:
    return os.environ.get(ARCHIVE_BUCKET_ENV, ARCHIVE_BUCKET_DEFAULT)


def _archive_disabled() -> bool:
    """Kill switch for tests / when GCS auth is broken on a host."""
    return os.environ.get(ARCHIVE_DISABLE_ENV, "0") == "1"


def backstop_schedule() -> tuple[int, ...]:
    """Issue #211 — backoff seconds before backstop attempts 1, 2, 3.

    Read at call time so an env override (``OTTO_ARCHIVE_BACKSTOP_SCHEDULE``,
    CSV of seconds) takes effect without restarting the daemon. Falls back
    to ``ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT`` on any parse failure so a
    malformed env doesn't disable the backstop entirely.
    """
    raw = os.environ.get(ARCHIVE_BACKSTOP_SCHEDULE_ENV)
    if not raw:
        return ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT
    try:
        parts = [int(p.strip()) for p in raw.split(",") if p.strip()]
    except ValueError:
        return ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT
    if not parts or any(p <= 0 for p in parts):
        return ARCHIVE_BACKSTOP_SCHEDULE_DEFAULT
    return tuple(parts)


def _iso_plus_seconds(iso_ts: str, seconds: int) -> str:
    """Return ``iso_ts + seconds`` as a UTC ISO-8601 ``...Z`` string.

    Returns ``_now_iso() + seconds`` if ``iso_ts`` is unparseable so a corrupt
    timestamp can't sink the schedule arithmetic.
    """
    try:
        dt = datetime.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError):
        dt = datetime.datetime.now(datetime.timezone.utc)
    return (
        (dt + datetime.timedelta(seconds=seconds))
        .astimezone(datetime.timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _object_path(*, dispatch_at_iso: str, issue_num: int, slot: str, suffix: str) -> str:
    """Build the GCS object path for a given dispatch.

    Layout: ``<YYYY>/<MM>/<DD>/<issue>-<slot>-<ts>.<suffix>``.

    The date prefix uses ``dispatch_at`` (when the worker started) rather than
    archive time. Two consequences:
      1. Replay-safety: a re-archive of the same dispatch lands at the
         identical path — overwrite of an identical payload, no duplicates.
      2. Sessions that span midnight UTC stay grouped under the day they
         started, which is what humans tend to look up by.
    """
    try:
        dt = datetime.datetime.fromisoformat(dispatch_at_iso.replace("Z", "+00:00"))
    except ValueError as e:
        raise ArchiveAndClearError(
            f"unparseable dispatch_at {dispatch_at_iso!r}: {e}"
        ) from e
    yyyy = dt.strftime("%Y")
    mm = dt.strftime("%m")
    dd = dt.strftime("%d")
    ts = _ts_for_filename(dispatch_at_iso)
    return f"{yyyy}/{mm}/{dd}/{issue_num}-{slot}-{ts}.{suffix}"


def _gcs_uri(bucket: str, object_path: str) -> str:
    return f"gs://{bucket}/{object_path}"


def infer_force_release_path(
    *, active: dict[str, Any] | None, default: str,
) -> str:
    """Pick the sidecar ``release_path`` for a force-style slot release.

    Workspace#210: when ``otto release --force`` or ``otto advance-cooling
    --force`` finally clears a slot that the LLM judge previously flagged
    as ``needs-attention`` or ``ambiguous``, the archive should record a
    distinct release_path so the retro pattern-miner (#209) can filter
    forensic archives by verdict.

    The decision is read from ``active["verify_decision"]``, which
    ``state.record_verify_decision`` sets on every judge verdict. ``None``
    or a verdict outside the small mapping above (e.g. ``clean-done`` —
    which shouldn't ever reach a force-release path in practice but is
    handled defensively) returns ``default``.
    """
    if not active:
        return default
    decision = active.get("verify_decision")
    if not decision:
        return default
    return _VERIFY_DECISION_TO_RELEASE_PATH.get(decision, default)


def projected_gcs_jsonl_uri(
    *, slot: str, active: dict[str, Any] | None,
) -> str | None:
    """Compute the deterministic GCS URI a slot's transcript *would* land
    at if archived right now.

    Workspace#210: ``completion-verify.jsonl`` records this on every
    verdict so a session can be traced from verdict log → archived JSONL
    even on intermediate ``needs-attention`` / ``ambiguous`` verdicts
    (where no upload happens until force-release later runs).

    Returns ``None`` when the active record lacks the inputs needed to
    project a URI (missing ``started_at``, malformed timestamp, or no
    active record at all). Callers should write the field as ``None`` in
    that case rather than omitting it — keeps the schema stable for
    downstream readers.
    """
    if not active:
        return None
    issue_num = active.get("issue_num")
    started_at = active.get("started_at")
    if issue_num is None or not started_at:
        return None
    try:
        obj_path = _object_path(
            dispatch_at_iso=started_at,
            issue_num=int(issue_num),
            slot=slot,
            suffix="jsonl",
        )
    except ArchiveAndClearError:
        return None
    return _gcs_uri(_bucket_name(), obj_path)


def _resolve_transcript_jsonl(active: dict[str, Any] | None) -> Path | None:
    uuid = (active or {}).get("claude_session_uuid")
    return clear_mod.jsonl_for_uuid(uuid)


def _wfm_version() -> str:
    """Return the `wfm` package version, falling back if cli imports break."""
    try:
        from otto.cli import VERSION  # local import to avoid cycle at module load
        return VERSION
    except Exception:  # noqa: BLE001
        return "unknown"


def _build_metadata_sidecar(
    *,
    slot: str,
    active: dict[str, Any],
    issue_data: dict[str, Any] | None,
    release_path: str,
    transcript_path: Path | None,
    transcript_size_bytes: int | None,
    completion_at_iso: str,
    archive_attempt: int,
    transcript_jsonl_uri: str,
) -> dict[str, Any]:
    """Build the sidecar JSON paired with the transcript upload.

    Schema described in `docs/archive/2026-04-27-wfm-archive-and-clear.plan.md`.
    """
    dispatch_at = active.get("started_at") or completion_at_iso
    issue_num = int(active.get("issue_num") or 0)
    issue_title = active.get("issue_title", "") or ""
    duration_s = _duration_seconds(dispatch_at, completion_at_iso)

    parsed_body: dict[str, Any] = {}
    if issue_data:
        try:
            from otto import issue as issue_mod  # local to keep import surface tight
            parsed_body = issue_mod.parse_body(issue_data.get("body", ""))
        except Exception:  # noqa: BLE001 — sidecar is best-effort
            parsed_body = {}

    prs_landed = []
    for r in parsed_body.get("repos", []) or []:
        prs_landed.append({
            "repo": r.get("name"),
            "checked": bool(r.get("checked")),
            "pr_url": r.get("pr_url"),
        })

    verify_completion_block = None
    if active.get("verify_decision") is not None:
        verify_completion_block = {
            "decision": active.get("verify_decision"),
            "reasoning": active.get("verify_reasoning"),
            "evidence_quote": active.get("verify_evidence_quote"),
            "decision_attempt": int(active.get("verify_attempts") or 0),
            "last_at": active.get("verify_last_at"),
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "issue_num": issue_num,
        "issue_title": issue_title,
        "slot": slot,
        "claude_session_uuid": active.get("claude_session_uuid"),
        "dispatch_at": dispatch_at,
        "completion_at": completion_at_iso,
        "duration_s": duration_s,
        "release_path": release_path,
        "prs_landed": prs_landed,
        "verify_completion": verify_completion_block,
        "kickoff_prompt_path": active.get("kickoff_prompt_path"),
        "transcript_jsonl_uri": transcript_jsonl_uri,
        "transcript_size_bytes": transcript_size_bytes,
        "host": {
            "engineer": _engineer_label(),
            "hostname": socket.gethostname(),
            "wfm_version": _wfm_version(),
        },
        "archive_attempt": archive_attempt,
        "archive_uploaded_at": _now_iso(),
    }


def _engineer_label() -> str:
    """Best-effort identity for the host running the daemon.

    state.json's ``engineer`` key is authoritative when present (set by
    ``state.empty_state()`` from ``OTTO_ENGINEER_NAME`` env). Falls back to
    the env-derived default when state.json is missing the key — never to a
    literal ``"alice"`` (workspace#575).
    """
    from otto import _engineer as _eng
    s = state.load()
    return s.get("engineer") or _eng.engineer_name()


def _duration_seconds(dispatch_iso: str | None, completion_iso: str) -> int:
    if not dispatch_iso:
        return 0
    try:
        a = datetime.datetime.fromisoformat(dispatch_iso.replace("Z", "+00:00"))
        b = datetime.datetime.fromisoformat(completion_iso.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, int((b - a).total_seconds()))


def _gcloud_storage_cp(
    *, local_path: Path, gcs_uri: str, timeout: float = ARCHIVE_UPLOAD_TIMEOUT_S,
) -> tuple[bool, str | None]:
    """Run ``gcloud storage cp <local> <gcs_uri>``. Returns (ok, error)."""
    if not local_path.exists():
        return False, f"local file does not exist: {local_path}"
    cmd = ["gcloud", "storage", "cp", "--quiet", str(local_path), gcs_uri]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError:
        return False, "gcloud CLI not found on PATH"
    except subprocess.TimeoutExpired:
        return False, f"gcloud storage cp timed out after {timeout}s"
    except OSError as e:
        return False, f"gcloud subprocess failed to start: {e}"
    if result.returncode == 0:
        return True, None
    err = (result.stderr or result.stdout or "").strip()[:500]
    return False, f"gcloud storage cp returned {result.returncode}: {err}"


def _upload_with_retry(
    *, local_path: Path, gcs_uri: str, retry_backoff_s: float = ARCHIVE_RETRY_BACKOFF_S,
) -> tuple[bool, str | None, int]:
    """Upload ``local_path`` to ``gcs_uri``, retrying once on failure.

    Returns (ok, error, attempts).
    """
    ok, err = _gcloud_storage_cp(local_path=local_path, gcs_uri=gcs_uri)
    if ok:
        return True, None, 1
    time.sleep(retry_backoff_s)
    ok, err2 = _gcloud_storage_cp(local_path=local_path, gcs_uri=gcs_uri)
    if ok:
        return True, None, 2
    combined = f"first: {err} | second: {err2}"
    return False, combined, 2


def _safe_push(
    *,
    message: str,
    title: str,
    reason: "push_cmd.PushReason",
) -> None:
    """Best-effort ``otto push`` — never raise. Used for non-blocking alerts.

    Workspace#166: ``reason`` is required so each archive-and-clear alert
    declares its classification. ``TRANSIENT_NO_PUSH`` lands in the audit
    log without firing — useful for self-healing failures (`/clear` send
    raised, `/clear` timeout, transcript not yet flushed) where the next
    dispatch auto-`/clear`s the pane (#69).
    """
    try:
        push_cmd.push(message=message, title=title, by_pane="archive", reason=reason)
    except Exception as e:  # noqa: BLE001
        # Logging only — Pushbullet is itself a backstop, so a push failure
        # at this level is just an extra line in the audit log.
        log.append(
            cmd="archive-and-clear",
            args={"alert_title": title, "reason": reason.value},
            result={"push_error": f"{type(e).__name__}: {e}"},
            by_pane="archive",
        )


def _fetch_issue_data(issue_num: int) -> dict[str, Any] | None:
    if not issue_num:
        return None
    try:
        return gh.issue_view(
            issue_num,
            repo=WORKSPACE_REPO,
            # ``state`` is needed by ``_restore_state_label_on_release`` so a
            # closed issue isn't resurrected — see workspace#614.
            fields=("body", "title", "labels", "state"),
        )
    except Exception as e:  # noqa: BLE001 — GH read is non-critical
        log.append(
            cmd="archive-and-clear",
            args={"issue_num": issue_num},
            result={"gh_fetch_error": f"{type(e).__name__}: {e}"},
            by_pane="archive",
        )
        return None


def _restore_state_label_on_release(
    *,
    issue_num: int | None,
    issue_data: dict[str, Any] | None,
    by_pane: str,
) -> dict[str, Any] | None:
    """workspace#614 — restore ``wfm:state`` on the issue when a slot releases.

    ``archive_and_clear`` sits on every slot-release path (verify-clean-done,
    force-release, advance-cooling-force). Pre-fix, force-released or
    daemon-recycled workers left the issue stuck on ``triaging`` /
    ``in-progress`` and the dispatch loop (which queries only
    ``wfm:state:needs-triage``) never re-considered them — verified zombies
    on 2026-04-30 (#213, #587, #604, #606, #609, #613).

    Restoration is keyed off the issue's CURRENT label state (not the
    dispatch ``kind``), so a triage worker that already ran
    ``otto task commit`` (and reached ``backlog``) is not regressed to
    ``needs-triage``. Mapping:

      * ``in-progress`` → ``backlog``       (worker died mid-implementation)
      * ``triaging``    → ``needs-triage``  (worker died mid-triage)
      * else                                → no-op

    No-op also when the issue is closed/done — does not resurrect completed
    work. When both ``in-progress`` and ``triaging`` are present (legacy
    label leak from #614), strip both and land on ``backlog`` — past triage
    is the more advanced state.

    Never raises. A failed label edit lands in the audit log; the slot is
    released either way.

    Returns a dict for audit logging, or ``None`` when nothing was done.
    """
    if not issue_num or not issue_data:
        return None

    if (issue_data.get("state") or "OPEN").upper() != "OPEN":
        return None  # closed/done — leave alone

    label_names = {
        l.get("name")
        for l in (issue_data.get("labels") or [])
        if l.get("name")
    }
    in_progress = config.state_label("in-progress")
    triaging = config.state_label("triaging")
    backlog = config.state_label("backlog")
    needs_triage = config.state_label("needs-triage")

    if in_progress in label_names:
        target = backlog
        to_remove = [in_progress]
        if triaging in label_names:
            # Strip the leaked triaging in the same edit so the issue lands
            # in a single sane state.
            to_remove.append(triaging)
    elif triaging in label_names:
        target = needs_triage
        to_remove = [triaging]
    else:
        return None  # already in a clean (or unknown) state — no-op

    add_labels = [] if target in label_names else [target]

    try:
        gh.issue_edit(
            int(issue_num),
            repo=WORKSPACE_REPO,
            add_labels=add_labels or None,
            remove_labels=to_remove,
        )
    except Exception as e:  # noqa: BLE001 — best-effort backstop
        info_failed: dict[str, Any] = {
            "status": "failed",
            "error": f"{type(e).__name__}: {e}",
            "removed": to_remove,
            "added": add_labels,
        }
        log.append(
            cmd="archive-and-clear",
            args={"issue_num": issue_num, "label_restore": "failed"},
            result=info_failed,
            by_pane=by_pane,
        )
        return info_failed

    info: dict[str, Any] = {
        "status": "ok",
        "removed": to_remove,
        "added": add_labels,
    }
    log.append(
        cmd="archive-and-clear",
        args={"issue_num": issue_num, "label_restore": "ok"},
        result=info,
        by_pane=by_pane,
    )
    return info


def archive_and_clear(
    *,
    slot: str,
    backend: PaneBackend | None,
    release_path: str,
    by_pane: str = "manager",
    skip_gcs: bool = False,
    skip_clear: bool = False,
    escalate_on_clear_timeout: bool = False,
) -> dict[str, Any]:
    """Archive the worker session for ``slot`` to GCS and `/clear` the pane.

    Args:
        slot: ``A``, ``B``, or ``C``.
        backend: Pane backend (None when caller cannot resolve one — e.g.
            tests, or a daemon-context where the iTerm2 connection is
            unavailable. ``/clear`` is then skipped + recorded.)
        release_path: discriminator for the metadata sidecar — one of
            ``"verify-clean-done"``, ``"force-release"``,
            ``"advance-cooling-force"``.
        by_pane: audit-log attribution.
        skip_gcs: bypass upload (record skipped). Used by tests + when
            ``OTTO_ARCHIVE_DISABLE=1`` is set.
        skip_clear: bypass /clear (record skipped). Used when the caller has
            its own /clear semantics or backend is unavailable.
        escalate_on_clear_timeout: workspace#861 — when True, route the
            ``/clear`` timeout/error push through ``HUMAN_INPUT_REQUIRED``
            instead of the default ``TRANSIENT_NO_PUSH`` (audit-log-only).
            Set by ``otto release --force`` callers, where a /clear failure
            on top of an already-exceptional release is operator-relevant
            (the user is escape-hatching out of an inconsistent state, so
            silently degrading the recovery path is the wrong default).
            Normal completion flows leave the default — those have a
            ``self-heals on next dispatch`` story that genuinely works.

    Returns a dict (never raises):
        {
            "archive_status": "ok" | "deferred" | "skipped" | "no-active",
            "archive_error": str | None,
            "archive_attempts": int,
            "gcs_jsonl_uri": str | None,
            "gcs_metadata_uri": str | None,
            "clear_status": "ok" | "timeout" | "skipped" | "error",
            "clear_error": str | None,
            "release_path": <release_path>,
            "slot": <slot>,
            "issue_num": int | None,
        }

    Caller is responsible for the state mutation that frees the slot.
    """
    completion_at = _now_iso()
    s = state.load()
    active = (s.get("active_workers") or {}).get(slot)

    result: dict[str, Any] = {
        "archive_status": "skipped",
        "archive_error": None,
        "archive_attempts": 0,
        "gcs_jsonl_uri": None,
        "gcs_metadata_uri": None,
        "clear_status": "skipped",
        "clear_error": None,
        "release_path": release_path,
        "slot": slot,
        "issue_num": None,
        # workspace#614 — None when no restore was attempted (e.g. no active
        # worker, no issue_num); a status dict otherwise.
        "label_restore": None,
    }

    if active is None:
        result["archive_status"] = "no-active"
        log.append(
            cmd="archive-and-clear",
            args={"slot": slot, "release_path": release_path},
            result=result,
            by_pane=by_pane,
        )
        return result

    issue_num = active.get("issue_num")
    result["issue_num"] = issue_num
    transcript_path = _resolve_transcript_jsonl(active)
    transcript_exists = transcript_path is not None and transcript_path.exists()
    transcript_size = transcript_path.stat().st_size if transcript_exists else None

    issue_data = _fetch_issue_data(int(issue_num)) if issue_num else None

    # workspace#614 — restore wfm:state on the issue every time a slot
    # releases. Idempotent + keyed off the current label state, so
    # verify-clean-done (where the issue was already closed by `otto complete`)
    # is a no-op while force-release / advance-cooling-force (where the label
    # was orphaned) gets restored. Runs before the upload so it's effective
    # even when the upload defers.
    result["label_restore"] = _restore_state_label_on_release(
        issue_num=int(issue_num) if issue_num else None,
        issue_data=issue_data,
        by_pane=by_pane,
    )

    bucket = _bucket_name()
    dispatch_at = active.get("started_at") or completion_at
    jsonl_obj = _object_path(
        dispatch_at_iso=dispatch_at,
        issue_num=int(issue_num or 0),
        slot=slot,
        suffix="jsonl",
    )
    meta_obj = _object_path(
        dispatch_at_iso=dispatch_at,
        issue_num=int(issue_num or 0),
        slot=slot,
        suffix="metadata.json",
    )
    jsonl_uri = _gcs_uri(bucket, jsonl_obj)
    meta_uri = _gcs_uri(bucket, meta_obj)

    # Build the sidecar in memory now so it's available even when upload
    # is skipped (tests / kill-switch).
    metadata = _build_metadata_sidecar(
        slot=slot,
        active=active,
        issue_data=issue_data,
        release_path=release_path,
        transcript_path=transcript_path if transcript_exists else None,
        transcript_size_bytes=transcript_size,
        completion_at_iso=completion_at,
        archive_attempt=1,
        transcript_jsonl_uri=jsonl_uri,
    )

    # Upload step.
    if skip_gcs or _archive_disabled():
        result["archive_status"] = "skipped"
    elif not transcript_exists:
        result["archive_status"] = "deferred"
        result["archive_error"] = (
            f"transcript JSONL missing at {transcript_path} — "
            "active worker has no on-disk transcript yet"
        )
        # Transcript missing is usually a worker-startup race — JSONL
        # hadn't flushed when archive ran. Sidecar still records the
        # deferral; manual `otto archive-and-clear` re-attempts when fixed.
        # No need to page Alice — surface in `otto status` instead.
        _safe_push(
            title=f"otto archive deferred: pane {slot} on #{issue_num}",
            message=(
                f"Could not archive slot {slot} (issue #{issue_num}, "
                f"release_path={release_path}): {result['archive_error']}\n"
                f"The slot will still be released; investigate via "
                f"`otto tail {slot}` and `otto archive-and-clear {slot}` once "
                "the JSONL is restored."
            ),
            reason=push_cmd.PushReason.TRANSIENT_NO_PUSH,
        )
    else:
        # Write the metadata sidecar to a temp file, upload both.
        runtime_dir = config.RUNTIME_DIR
        runtime_dir.mkdir(parents=True, exist_ok=True)
        ts_for_local = _ts_for_filename(dispatch_at)
        local_meta = runtime_dir / f"archive-{issue_num}-{slot}-{ts_for_local}.metadata.json"
        local_meta.write_text(json.dumps(metadata, indent=2, default=str) + "\n")
        # Upload JSONL first — that's the bulk and the most likely failure
        # site. Sidecar upload only proceeds on JSONL success; otherwise we
        # don't litter GCS with orphan sidecars.
        ok_jsonl, err_jsonl, attempts_jsonl = _upload_with_retry(
            local_path=transcript_path, gcs_uri=jsonl_uri,
        )
        attempts_meta = 0
        ok_meta = False
        err_meta: str | None = None
        if ok_jsonl:
            ok_meta, err_meta, attempts_meta = _upload_with_retry(
                local_path=local_meta, gcs_uri=meta_uri,
            )
        result["archive_attempts"] = attempts_jsonl + attempts_meta
        if ok_jsonl and ok_meta:
            result["archive_status"] = "ok"
            result["gcs_jsonl_uri"] = jsonl_uri
            result["gcs_metadata_uri"] = meta_uri
        else:
            result["archive_status"] = "deferred"
            result["archive_error"] = err_jsonl or err_meta or "unknown upload failure"
            # Annotate the on-disk sidecar with daemon-retry state so the
            # backstop rule (issue #211, archive_deferred.decide) can find +
            # replay it. Without these fields the rule would skip the file
            # (legacy `archive_status` is absent on inline-OK files, so
            # presence of the field is the deferred signal).
            schedule = backstop_schedule()
            metadata.update({
                "archive_status": "deferred",
                "archive_attempts_backstop": 0,
                "archive_first_deferred_at": completion_at,
                "archive_next_attempt_at": _iso_plus_seconds(
                    completion_at, schedule[0],
                ),
                "archive_last_error": result["archive_error"],
                "archive_gcs_jsonl_uri": jsonl_uri,
                "archive_gcs_metadata_uri": meta_uri,
            })
            local_meta.write_text(
                json.dumps(metadata, indent=2, default=str) + "\n"
            )
            # GCS upload exhausted its inline retry budget (1 retry, 2s backoff).
            # The daemon will auto-retry from the persisted sidecar at the
            # configured backoff (default 5min/30min/2hr). One Pushbullet
            # here as the early warning; one more if the daemon gives up.
            first_due_min = max(1, schedule[0] // 60)
            _safe_push(
                title=f"otto archive deferred: pane {slot} on #{issue_num}",
                message=(
                    f"Archive of slot {slot} (issue #{issue_num}, "
                    f"release_path={release_path}) failed after retry. "
                    f"Slot will still be released. The daemon will auto-retry "
                    f"in ~{first_due_min}min and twice more on backoff. "
                    f"You'll get a single follow-up Pushbullet only if all "
                    f"three retries fail. "
                    f"Error: {result['archive_error'][:300]}"
                ),
                reason=push_cmd.PushReason.RESILIENT_FAILURE_AFTER_RETRIES,
            )
        # Best-effort: keep the local metadata file around. On deferral the
        # daemon backstop (issue #211) reads it next tick; on success it stays
        # as a local forensics cache. RUNTIME_DIR is gitignored.

    # /clear step.
    if skip_clear or backend is None:
        result["clear_status"] = "skipped"
    else:
        pane = (s.get("panes") or {}).get(slot) or {}
        session_id = pane.get("iterm_session_uuid")
        if not session_id:
            result["clear_status"] = "error"
            result["clear_error"] = f"slot {slot!r} has no registered pane"
            # Pane registry is wrong — needs `otto pane register`. That's
            # genuinely an Alice action; no daemon-tick can fix it.
            _safe_push(
                title=f"otto /clear skipped: pane {slot} on #{issue_num}",
                message=(
                    f"Slot {slot} has no registered pane — could not /clear "
                    "after archive. The slot will still be released; pane "
                    "state self-heals on next dispatch."
                ),
                reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
            )
        else:
            try:
                cleared = clear_mod.clear_pane_and_wait(
                    backend=backend,
                    session_id=session_id,
                    prev_session_uuid=active.get("claude_session_uuid"),
                )  # delegates to dispatch._clear_pane_and_wait — see wfm/clear.py
            except Exception as e:  # noqa: BLE001 — best-effort
                result["clear_status"] = "error"
                result["clear_error"] = f"{type(e).__name__}: {e}"
                # Default reason: TRANSIENT_NO_PUSH (audit-log-only). Self-
                # heals on next dispatch (#69 auto-/clear). For
                # release --force callers (workspace#861) escalate to
                # HUMAN_INPUT_REQUIRED — the operator is already in an
                # exceptional state and should know /clear failed.
                _clear_failure_reason = (
                    push_cmd.PushReason.HUMAN_INPUT_REQUIRED
                    if escalate_on_clear_timeout
                    else push_cmd.PushReason.TRANSIENT_NO_PUSH
                )
                _safe_push(
                    title=f"otto /clear failed: pane {slot} on #{issue_num}",
                    message=(
                        f"/clear send raised on slot {slot}: {result['clear_error']}\n"
                        "Slot will still be released; pane state self-heals "
                        "on next dispatch."
                        + (
                            f"\nManual recovery: `otto pane recover {slot}` "
                            f"or send Enter via tmux to flush queued input."
                            if escalate_on_clear_timeout else ""
                        )
                    ),
                    reason=_clear_failure_reason,
                )
            else:
                if cleared:
                    result["clear_status"] = "ok"
                else:
                    timeout_s = clear_mod.clear_timeout_seconds()
                    result["clear_status"] = "timeout"
                    result["clear_error"] = (
                        f"SessionStart:clear marker not seen within "
                        f"{timeout_s:.0f}s"
                    )
                    # See _clear_failure_reason rationale above (workspace#861).
                    _clear_timeout_reason = (
                        push_cmd.PushReason.HUMAN_INPUT_REQUIRED
                        if escalate_on_clear_timeout
                        else push_cmd.PushReason.TRANSIENT_NO_PUSH
                    )
                    _safe_push(
                        title=f"otto /clear timeout: pane {slot} on #{issue_num}",
                        message=(
                            f"/clear sent but SessionStart marker not detected "
                            f"within {timeout_s:.0f}s on slot {slot}. Slot "
                            "will still be released; pane state self-heals on "
                            "next dispatch (#69)."
                            + (
                                f"\nManual recovery: `otto pane recover {slot}` "
                                f"or send Enter via tmux to flush queued input."
                                if escalate_on_clear_timeout else ""
                            )
                        ),
                        reason=_clear_timeout_reason,
                    )

    log.append(
        cmd="archive-and-clear",
        args={
            "slot": slot,
            "release_path": release_path,
            "issue_num": issue_num,
        },
        result=result,
        by_pane=by_pane,
    )
    return result


def retry_deferred_archive(metadata_path: Path) -> dict[str, Any]:
    """Issue #211 — daemon backstop: retry the upload for a deferred sidecar.

    Reads the sidecar at ``metadata_path``, replays the upload to the
    ``archive_gcs_jsonl_uri`` / ``archive_gcs_metadata_uri`` recorded inside
    (so the GCS object name is byte-identical to what the inline path tried),
    and rewrites the on-disk sidecar to record the new state:

      * Success: ``archive_status`` → ``"ok"``, ``archive_recovered_at`` set.
        The GCS sidecar is also re-uploaded so the bucket-side analyst view
        sees the same final state.
      * Failure with retries left: ``archive_attempts_backstop`` += 1,
        ``archive_next_attempt_at`` advanced per ``backstop_schedule()``.
      * Failure at exhaustion: ``archive_status`` → ``"abandoned"``,
        ``archive_abandoned_at`` set, exactly one Pushbullet
        (``HUMAN_INPUT_REQUIRED``) emitted.

    Never raises — the daemon's apply loop already guards against exceptions,
    but defence in depth keeps the backstop from sinking the tick on a single
    sidecar's bad state.

    Returns a result dict with keys: ``archive_status``, ``slot``, ``issue_num``,
    ``archive_attempts_backstop``, plus optional diagnostics.
    """
    result: dict[str, Any] = {
        "archive_status": "skipped",
        "archive_error": None,
        "metadata_path": str(metadata_path),
        "slot": None,
        "issue_num": None,
        "archive_attempts_backstop": 0,
    }
    try:
        text = metadata_path.read_text()
        meta: dict[str, Any] = json.loads(text)
    except (OSError, json.JSONDecodeError) as e:
        result["archive_status"] = "skipped"
        result["archive_error"] = f"sidecar read failed: {type(e).__name__}: {e}"
        log.append(
            cmd="archive-and-clear-backstop",
            args={"metadata_path": str(metadata_path)},
            result=result, by_pane="daemon",
        )
        return result

    slot = str(meta.get("slot") or "?")
    issue_num = meta.get("issue_num")
    result["slot"] = slot
    result["issue_num"] = issue_num
    attempts_done = int(meta.get("archive_attempts_backstop") or 0)
    result["archive_attempts_backstop"] = attempts_done

    # Terminal states — should already be filtered by the rule, but be safe.
    if meta.get("archive_status") in ("ok", "abandoned"):
        result["archive_status"] = meta.get("archive_status")
        log.append(
            cmd="archive-and-clear-backstop",
            args={"metadata_path": str(metadata_path), "skip_reason": "terminal"},
            result=result, by_pane="daemon",
        )
        return result
    if meta.get("archive_status") != "deferred":
        result["archive_status"] = "skipped"
        result["archive_error"] = (
            f"unexpected archive_status {meta.get('archive_status')!r}"
        )
        log.append(
            cmd="archive-and-clear-backstop",
            args={"metadata_path": str(metadata_path)},
            result=result, by_pane="daemon",
        )
        return result

    # Honour the kill-switch the same way the inline path does. When set, we
    # treat a deferred file as "successfully archived" (a no-op marker) so
    # the rule stops re-proposing it. The on-disk sidecar still records the
    # real state for forensics.
    if _archive_disabled():
        meta.update({
            "archive_status": "ok",
            "archive_recovered_at": _now_iso(),
            "archive_attempts_backstop": attempts_done,
            "archive_recovery_reason": "OTTO_ARCHIVE_DISABLE=1",
        })
        metadata_path.write_text(json.dumps(meta, indent=2, default=str) + "\n")
        result["archive_status"] = "ok"
        result["archive_recovery_reason"] = "OTTO_ARCHIVE_DISABLE=1"
        log.append(
            cmd="archive-and-clear-backstop",
            args={"metadata_path": str(metadata_path)},
            result=result, by_pane="daemon",
        )
        return result

    jsonl_uri = meta.get("archive_gcs_jsonl_uri")
    meta_uri = meta.get("archive_gcs_metadata_uri")
    if not jsonl_uri or not meta_uri:
        # Sidecar predates the new fields. Reconstruct from dispatch_at +
        # issue_num + slot + bucket so the daemon can still help legacy files.
        try:
            bucket = _bucket_name()
            dispatch_at = str(meta.get("dispatch_at") or "")
            jsonl_uri = jsonl_uri or _gcs_uri(bucket, _object_path(
                dispatch_at_iso=dispatch_at, issue_num=int(issue_num or 0),
                slot=slot, suffix="jsonl",
            ))
            meta_uri = meta_uri or _gcs_uri(bucket, _object_path(
                dispatch_at_iso=dispatch_at, issue_num=int(issue_num or 0),
                slot=slot, suffix="metadata.json",
            ))
        except ArchiveAndClearError as e:
            result["archive_status"] = "skipped"
            result["archive_error"] = f"cannot derive GCS URIs: {e}"
            log.append(
                cmd="archive-and-clear-backstop",
                args={"metadata_path": str(metadata_path)},
                result=result, by_pane="daemon",
            )
            return result

    # Resolve the local transcript JSONL the same way the inline path would.
    transcript_path = clear_mod.jsonl_for_uuid(meta.get("claude_session_uuid"))
    transcript_exists = (
        transcript_path is not None and transcript_path.exists()
    )

    if not transcript_exists:
        upload_ok = False
        upload_err = (
            f"transcript JSONL missing at {transcript_path} — local "
            "Claude Code session file no longer on disk; cannot replay upload"
        )
        upload_attempts = 0
    else:
        # Reuse the existing inline-path retry helper (one retry @ 2s backoff)
        # for each backstop attempt. The widening backoff between attempts is
        # what the daemon adds — within an attempt we still do the small
        # inline retry to absorb micro-blips.
        ok_jsonl, err_jsonl, attempts_jsonl = _upload_with_retry(
            local_path=transcript_path, gcs_uri=jsonl_uri,
        )
        attempts_meta = 0
        ok_meta = False
        err_meta: str | None = None
        if ok_jsonl:
            # Update the in-memory sidecar to reflect "ok" before we upload it,
            # so the GCS-side sidecar matches the local-side final state.
            meta.update({
                "archive_status": "ok",
                "archive_recovered_at": _now_iso(),
                "archive_attempts_backstop": attempts_done + 1,
                "archive_uploaded_at": _now_iso(),
            })
            # Write the in-memory sidecar to the same on-disk path before
            # uploading so the upload payload matches the local file exactly.
            metadata_path.write_text(
                json.dumps(meta, indent=2, default=str) + "\n"
            )
            ok_meta, err_meta, attempts_meta = _upload_with_retry(
                local_path=metadata_path, gcs_uri=meta_uri,
            )
        upload_ok = bool(ok_jsonl and ok_meta)
        upload_err = err_jsonl or err_meta
        upload_attempts = attempts_jsonl + attempts_meta

    new_attempts = attempts_done + 1
    result["archive_attempts_backstop"] = new_attempts
    result["archive_attempts_inline"] = upload_attempts

    if upload_ok:
        # Success path — local sidecar was already rewritten in-line above so
        # the on-disk + GCS payloads match. Just record the final result.
        result["archive_status"] = "ok"
        result["gcs_jsonl_uri"] = jsonl_uri
        result["gcs_metadata_uri"] = meta_uri
        log.append(
            cmd="archive-and-clear-backstop",
            args={
                "metadata_path": str(metadata_path),
                "slot": slot, "issue_num": issue_num,
                "attempt": new_attempts,
            },
            result=result, by_pane="daemon",
        )
        return result

    # Failure path. If we had previously rewritten the sidecar to "ok" because
    # JSONL succeeded but the sidecar upload failed, that's confusing. Roll
    # the in-memory + on-disk sidecar back to a deferred or abandoned state.
    schedule = backstop_schedule()
    if new_attempts >= len(schedule):
        # Abandoned — mark terminal, fire exactly one Pushbullet, stop.
        meta.update({
            "archive_status": "abandoned",
            "archive_attempts_backstop": new_attempts,
            "archive_abandoned_at": _now_iso(),
            "archive_last_error": str(upload_err or "unknown upload failure"),
        })
        metadata_path.write_text(json.dumps(meta, indent=2, default=str) + "\n")
        result["archive_status"] = "abandoned"
        result["archive_error"] = str(upload_err or "unknown upload failure")
        # Single Pushbullet at give-up. Past this point the rule sees
        # archive_status: "abandoned" and skips, so this fires exactly once.
        _safe_push(
            title=f"otto archive abandoned: pane {slot} on #{issue_num}",
            message=(
                f"Archive of slot {slot} (issue #{issue_num}) failed all "
                f"{new_attempts} backstop retries (~"
                f"{sum(schedule) // 60}min total). The slot was already "
                f"released; the on-disk sidecar at {metadata_path} is in "
                f"terminal state archive_status=abandoned. Investigate via "
                f"`gcloud storage cp {metadata_path} {meta_uri}` after "
                f"fixing the underlying issue (GCS auth/quota OR a missing "
                f"transcript JSONL on this VM). "
                f"Error: {str(upload_err or 'unknown')[:300]}"
            ),
            reason=push_cmd.PushReason.HUMAN_INPUT_REQUIRED,
        )
        log.append(
            cmd="archive-and-clear-backstop",
            args={
                "metadata_path": str(metadata_path),
                "slot": slot, "issue_num": issue_num,
                "attempt": new_attempts,
            },
            result=result, by_pane="daemon",
        )
        return result

    # Still has retries — schedule the next attempt and stay deferred.
    next_wait = schedule[new_attempts]
    next_at = _iso_plus_seconds(_now_iso(), next_wait)
    meta.update({
        "archive_status": "deferred",
        "archive_attempts_backstop": new_attempts,
        "archive_next_attempt_at": next_at,
        "archive_last_error": str(upload_err or "unknown upload failure"),
        "archive_gcs_jsonl_uri": jsonl_uri,
        "archive_gcs_metadata_uri": meta_uri,
    })
    metadata_path.write_text(json.dumps(meta, indent=2, default=str) + "\n")
    result["archive_status"] = "deferred"
    result["archive_error"] = str(upload_err or "unknown upload failure")
    result["archive_next_attempt_at"] = next_at
    log.append(
        cmd="archive-and-clear-backstop",
        args={
            "metadata_path": str(metadata_path),
            "slot": slot, "issue_num": issue_num,
            "attempt": new_attempts,
        },
        result=result, by_pane="daemon",
    )
    return result


def cli(*, slot: str, release_path: str = "manual-cli", skip_gcs: bool = False) -> int:
    """CLI entry point. Returns 0 on success, 1 on no-active, 2 on bad args."""
    if slot not in ("A", "B", "C"):
        print(f"slot must be A/B/C, got {slot!r}", file=sys.stderr)
        return 2
    backend = None
    try:
        from otto.backends.base import detect_backend
        backend = detect_backend()
    except Exception as e:  # noqa: BLE001 — manual CLI is best-effort
        print(
            f"warning: backend unavailable ({type(e).__name__}: {e}); "
            "/clear will be skipped",
            file=sys.stderr,
        )
    res = archive_and_clear(
        slot=slot,
        backend=backend,
        release_path=release_path,
        skip_gcs=skip_gcs,
        skip_clear=backend is None,
    )
    print(json.dumps(res, indent=2, default=str))
    if res["archive_status"] == "no-active":
        return 1
    return 0
