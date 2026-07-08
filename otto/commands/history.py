"""otto history — list and view archived worker sessions in GCS.

Issue #206. The archive-and-clear lifecycle (#127) writes every verified-
complete worker session to ``gs://otto-archive/<YYYY>/<MM>/<DD>/<issue>-<slot>-<dispatch-ts>.{jsonl,metadata.json}``.
This module is the operator-facing reader: list sessions with filters,
and render a session's transcript in a readable form.

Two subcommands, one shared module:

    otto history list  [--since YYYY-MM-DD] [--until YYYY-MM-DD]
                      [--slot A|B|C] [--issue N] [--limit N] [--json]

    otto history view  (<issue> | --uri gs://...)
                      [--full] [--show-reminders] [--max-lines N]

Reads via ``gcloud storage`` shell-outs (no new Python deps), per-day
prefix walk so ``--since 7d`` doesn't full-bucket-download.

Failure handling: GCS access errors raise a single ``GcsAccessError`` with
a friendly message — auth/PATH troubleshooting language from the runbook,
not a raw 403. The CLI catches that one error and exits non-zero.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Iterable

ARCHIVE_BUCKET_ENV = "OTTO_ARCHIVE_BUCKET"
ARCHIVE_BUCKET_DEFAULT = "otto-archive"

# Default time-window for ``otto history list`` when --since is omitted.
DEFAULT_LIST_DAYS_BACK = 7
# Default time-window for ``otto history view <issue>`` when no --uri given.
DEFAULT_VIEW_DAYS_BACK = 30
# Sidecars are tiny (<2 KB); fetch in parallel.
SIDECAR_FETCH_CONCURRENCY = 8
# Cap how long a single gcloud invocation can take. Per-call budget — list
# walks call this many times.
GCLOUD_TIMEOUT_S = 30.0
# Default --limit cap for ``list``.
DEFAULT_LIST_LIMIT = 50

# Filename pattern: ``<issue-num>-<slot>-<dispatch-ts>.<suffix>``.
# Slot is always one of A/B/C; we keep the regex tight so unrelated objects
# (e.g. the ``_smoke/`` test files from #127's bucket smoke) are filtered out.
_SIDECAR_NAME_RE = re.compile(
    r"(?P<issue>\d+)-(?P<slot>[A-C])-(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)"
    r"\.metadata\.json$"
)
_JSONL_NAME_RE = re.compile(
    r"(?P<issue>\d+)-(?P<slot>[A-C])-(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}Z)"
    r"\.jsonl$"
)


class GcsAccessError(RuntimeError):
    """Raised when the CLI cannot reach GCS — friendly message inside.

    Wraps every flavour of upstream failure into one error with a message
    the operator can act on (auth posture, PATH, bucket permissions). The
    CLI catches this and prints + exits 1 — never a raw subprocess error
    or stack trace.
    """


# ---------------------------------------------------------------------------
# GCS primitives — shell out to ``gcloud storage``
# ---------------------------------------------------------------------------


def _bucket_name() -> str:
    return os.environ.get(ARCHIVE_BUCKET_ENV, ARCHIVE_BUCKET_DEFAULT)


def _bucket_uri(prefix: str = "") -> str:
    bucket = _bucket_name()
    if prefix:
        prefix = prefix.lstrip("/")
        return f"gs://{bucket}/{prefix}"
    return f"gs://{bucket}/"


def _classify_gcloud_error(stderr: str, returncode: int) -> str:
    """Translate raw gcloud stderr into a friendly, runbook-style message."""
    s = stderr.lower()
    bucket = _bucket_name()
    if "permission" in s and "denied" in s:
        return (
            f"Permission denied reading gs://{bucket}. "
            "Run `gcloud auth login` (or `gcloud auth application-default "
            "login` on the otto VM) and retry. If the bucket IAM doesn't "
            "include your account, check "
            f"`gcloud storage buckets get-iam-policy gs://{bucket}` and "
            "see docs/archive/wfm-archive-bucket-access.md for the canonical "
            "IAM bindings."
        )
    if (
        "404" in s
        or "not found" in s
        or "no such" in s
        or "matched no objects" in s  # gcloud storage ls's "URLs matched no objects" form
    ):
        return (
            f"Object or prefix not found in gs://{bucket}. "
            "Widen the search window (`--since YYYY-MM-DD`) or pass an "
            "explicit `--uri gs://...` if you have one."
        )
    if "no credentials" in s or "reauth" in s or "authentication" in s:
        return (
            "gcloud authentication is missing or expired. Run "
            "`gcloud auth login` (or `gcloud auth application-default "
            "login` on the otto VM) and retry."
        )
    # Generic last-resort: surface the head of stderr so the operator still
    # has signal, but keep it bounded.
    head = stderr.strip().splitlines()[0:3]
    snippet = " | ".join(line.strip() for line in head if line.strip())[:300]
    return (
        f"gcloud storage failed (exit {returncode}): {snippet}\n"
        f"See docs/archive/wfm-archive-bucket-access.md for "
        f"troubleshooting."
    )


def _run_gcloud(args: list[str], *, timeout: float = GCLOUD_TIMEOUT_S) -> str:
    """Run ``gcloud <args>`` and return stdout. Raises GcsAccessError on failure.

    The whole point of this wrapper is that any non-zero exit becomes a
    GcsAccessError with a friendly message — the CLI never sees a raw
    subprocess error or stack trace.
    """
    cmd = ["gcloud", *args]
    try:
        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False,
        )
    except FileNotFoundError as e:
        raise GcsAccessError(
            "gcloud CLI not found on PATH. Install Google Cloud SDK or "
            "ensure `gcloud` is on PATH for this shell. See "
            "docs/archive/wfm-archive-bucket-access.md for setup."
        ) from e
    except subprocess.TimeoutExpired as e:
        raise GcsAccessError(
            f"gcloud {' '.join(args)} timed out after {timeout:.0f}s. "
            "Check network connectivity to GCS and retry."
        ) from e
    except OSError as e:
        raise GcsAccessError(
            f"gcloud subprocess failed to start: {e}"
        ) from e
    if result.returncode != 0:
        raise GcsAccessError(
            _classify_gcloud_error(result.stderr or result.stdout or "", result.returncode)
        )
    return result.stdout


def _gcs_ls(prefix: str) -> list[str]:
    """List object URIs under ``gs://bucket/<prefix>``.

    ``prefix`` is a path *inside* the bucket — the bucket itself is appended
    automatically. Returns absolute ``gs://bucket/...`` URIs (or an empty
    list on a 404 / empty prefix). Other errors raise GcsAccessError.
    """
    uri = _bucket_uri(prefix)
    try:
        out = _run_gcloud(["storage", "ls", uri])
    except GcsAccessError as e:
        # An empty / non-existent prefix returns 404 from `gcloud storage
        # ls`. That's not an error from our perspective — it just means no
        # archives that day. Distinguish by the friendly message we minted.
        if "not found" in str(e).lower():
            return []
        raise
    return [line.strip() for line in out.splitlines() if line.strip()]


def _gcs_cat_text(uri: str) -> str:
    """Read ``uri`` as UTF-8 text. Raises GcsAccessError on access failure."""
    return _run_gcloud(["storage", "cat", uri])


# ---------------------------------------------------------------------------
# Sidecar listing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ArchiveRow:
    """One archived session — denormalised view for the list command."""
    issue_num: int
    slot: str
    dispatch_at: str
    duration_s: int
    release_path: str
    issue_title: str
    prs_landed: tuple[str, ...]
    jsonl_uri: str
    metadata_uri: str
    raw_metadata: dict[str, Any]


def _date_range(since: datetime.date, until: datetime.date) -> Iterable[datetime.date]:
    """Inclusive range of UTC dates from ``since`` to ``until``."""
    cur = since
    while cur <= until:
        yield cur
        cur = cur + datetime.timedelta(days=1)


def _day_prefix(d: datetime.date) -> str:
    return f"{d:%Y/%m/%d}/"


def _parse_sidecar_uri(uri: str) -> tuple[int, str, str] | None:
    """Pull (issue_num, slot, dispatch_ts) out of a sidecar URI, or None."""
    name = uri.rsplit("/", 1)[-1]
    m = _SIDECAR_NAME_RE.match(name)
    if not m:
        return None
    return int(m.group("issue")), m.group("slot"), m.group("ts")


def _list_sidecars_for_day(d: datetime.date) -> list[str]:
    """Sidecar URIs for one UTC day; empty list if none."""
    prefix = _day_prefix(d)
    return [u for u in _gcs_ls(prefix) if _parse_sidecar_uri(u) is not None]


def _filter_uris(
    uris: list[str], *, slot: str | None, issue: int | None,
) -> list[str]:
    """Filter sidecar URIs by slot/issue using filename parts (no GCS round-trip)."""
    out: list[str] = []
    for uri in uris:
        parsed = _parse_sidecar_uri(uri)
        if parsed is None:
            continue
        ino, sl, _ = parsed
        if slot is not None and sl != slot:
            continue
        if issue is not None and ino != issue:
            continue
        out.append(uri)
    return out


def _fetch_sidecars(uris: list[str]) -> list[tuple[str, dict[str, Any] | None]]:
    """Fetch each sidecar URI in parallel; return ``[(uri, metadata|None)]``.

    Malformed JSON yields ``None`` for that uri rather than raising — the
    caller (e.g. the list view) skips bad rows so one bad sidecar doesn't
    sink the whole listing.
    """
    if not uris:
        return []
    results: list[tuple[str, dict[str, Any] | None]] = []
    with ThreadPoolExecutor(max_workers=SIDECAR_FETCH_CONCURRENCY) as ex:
        futures = {ex.submit(_gcs_cat_text, uri): uri for uri in uris}
        for fut, uri in futures.items():
            try:
                text = fut.result()
            except GcsAccessError:
                # Re-raise the first one so the CLI can show it; if any one
                # sidecar is unreadable due to perms, the listing's value is
                # questionable anyway.
                raise
            try:
                results.append((uri, json.loads(text)))
            except json.JSONDecodeError:
                results.append((uri, None))
    # Preserve URI order (ThreadPoolExecutor doesn't guarantee it).
    by_uri = dict(results)
    return [(uri, by_uri.get(uri)) for uri in uris]


def _row_from_sidecar(uri: str, meta: dict[str, Any]) -> ArchiveRow:
    prs_raw = meta.get("prs_landed") or []
    prs: list[str] = []
    for p in prs_raw:
        if not isinstance(p, dict):
            continue
        repo = p.get("repo")
        url = p.get("pr_url")
        if not repo:
            continue
        if url:
            prs.append(f"{repo}#{_pr_short(url)}")
        elif p.get("checked"):
            prs.append(f"{repo}=ok")
    # The sidecar's ``transcript_jsonl_uri`` is the canonical JSONL location.
    jsonl_uri = meta.get("transcript_jsonl_uri") or _derive_jsonl_uri(uri)
    return ArchiveRow(
        issue_num=int(meta.get("issue_num") or 0),
        slot=str(meta.get("slot") or "?"),
        dispatch_at=str(meta.get("dispatch_at") or ""),
        duration_s=int(meta.get("duration_s") or 0),
        release_path=str(meta.get("release_path") or "?"),
        issue_title=str(meta.get("issue_title") or ""),
        prs_landed=tuple(prs),
        jsonl_uri=jsonl_uri,
        metadata_uri=uri,
        raw_metadata=meta,
    )


def _pr_short(url: str) -> str:
    """Return a compact PR designator from a URL or raw number."""
    if "/" in url:
        return url.rsplit("/", 1)[-1]
    return url


def _derive_jsonl_uri(metadata_uri: str) -> str:
    if metadata_uri.endswith(".metadata.json"):
        return metadata_uri[: -len(".metadata.json")] + ".jsonl"
    return metadata_uri


def _format_duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


# ---------------------------------------------------------------------------
# list command
# ---------------------------------------------------------------------------


def _parse_date(s: str | None, *, default_offset_days: int | None = None) -> datetime.date:
    """Parse ``YYYY-MM-DD`` or fall back to ``today - default_offset_days``."""
    if s:
        try:
            return datetime.date.fromisoformat(s)
        except ValueError as e:
            raise ValueError(
                f"invalid date {s!r}, expected YYYY-MM-DD"
            ) from e
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if default_offset_days is None:
        return today
    return today - datetime.timedelta(days=default_offset_days)


def _collect_rows(
    *,
    since: datetime.date,
    until: datetime.date,
    slot: str | None,
    issue: int | None,
) -> list[ArchiveRow]:
    """Walk per-day prefixes, filter, fetch sidecars, return ArchiveRows."""
    if since > until:
        raise ValueError(
            f"--since ({since.isoformat()}) is after --until ({until.isoformat()})"
        )
    all_uris: list[str] = []
    for d in _date_range(since, until):
        try:
            all_uris.extend(_list_sidecars_for_day(d))
        except GcsAccessError:
            # Surface the first GCS error to the caller; partial listings
            # would mislead.
            raise
    filtered = _filter_uris(all_uris, slot=slot, issue=issue)
    fetched = _fetch_sidecars(filtered)
    rows: list[ArchiveRow] = []
    for uri, meta in fetched:
        if meta is None:
            print(
                f"warning: skipping malformed sidecar {uri}",
                file=sys.stderr,
            )
            continue
        rows.append(_row_from_sidecar(uri, meta))
    # Newest first by dispatch_at.
    rows.sort(key=lambda r: r.dispatch_at, reverse=True)
    return rows


def list_archives(
    *,
    since: str | None = None,
    until: str | None = None,
    slot: str | None = None,
    issue: int | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    json_output: bool = False,
) -> int:
    """List archived sessions, filtered + tabulated. Returns exit code."""
    if slot is not None and slot not in ("A", "B", "C"):
        print(f"--slot must be A, B, or C (got {slot!r})", file=sys.stderr)
        return 2
    if limit <= 0:
        print("--limit must be positive", file=sys.stderr)
        return 2
    try:
        since_d = _parse_date(since, default_offset_days=DEFAULT_LIST_DAYS_BACK)
        until_d = _parse_date(until, default_offset_days=0)
    except ValueError as e:
        print(f"otto history list: {e}", file=sys.stderr)
        return 2
    try:
        rows = _collect_rows(since=since_d, until=until_d, slot=slot, issue=issue)
    except GcsAccessError as e:
        print(f"otto history list: {e}", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"otto history list: {e}", file=sys.stderr)
        return 2
    rows = rows[:limit]

    if json_output:
        out = [
            {
                "issue_num": r.issue_num,
                "slot": r.slot,
                "dispatch_at": r.dispatch_at,
                "duration_s": r.duration_s,
                "release_path": r.release_path,
                "issue_title": r.issue_title,
                "prs_landed": list(r.prs_landed),
                "jsonl_uri": r.jsonl_uri,
                "metadata_uri": r.metadata_uri,
            }
            for r in rows
        ]
        json.dump(
            {
                "since": since_d.isoformat(),
                "until": until_d.isoformat(),
                "count": len(out),
                "archives": out,
            },
            sys.stdout, indent=2,
        )
        sys.stdout.write("\n")
        return 0

    if not rows:
        print(
            f"No archived sessions found in {since_d.isoformat()}..{until_d.isoformat()}"
            + (f" (slot={slot})" if slot else "")
            + (f" (issue=#{issue})" if issue else "")
            + ".",
            file=sys.stderr,
        )
        return 0

    header = f"{'DISPATCH (UTC)':<20} {'#':<5} {'S':<2} {'DUR':<6} {'RELEASE':<22} {'PRS':<22} TITLE"
    print(header)
    for r in rows:
        prs = ",".join(r.prs_landed)[:22]
        title = r.issue_title[:60]
        dt = r.dispatch_at.replace("T", " ").replace("Z", "")[:19]
        print(
            f"{dt:<20} {r.issue_num:<5} {r.slot:<2} "
            f"{_format_duration(r.duration_s):<6} {r.release_path[:22]:<22} "
            f"{prs:<22} {title}"
        )
    return 0


# ---------------------------------------------------------------------------
# view command
# ---------------------------------------------------------------------------


_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _resolve_view_target(
    *, issue: int | None, gcs_uri: str | None, days_back: int = DEFAULT_VIEW_DAYS_BACK,
) -> str:
    """Resolve the JSONL URI for a view request.

    Priority:
      1. Explicit ``--uri`` wins.
      2. Otherwise walk ~30 days of sidecars looking for the issue.

    Raises ValueError on unrecoverable input issues; GcsAccessError bubbles
    up unchanged.
    """
    if gcs_uri:
        if not gcs_uri.startswith("gs://"):
            raise ValueError(f"--uri must start with gs:// (got {gcs_uri!r})")
        return gcs_uri
    if issue is None:
        raise ValueError("provide either an issue number or --uri gs://...")
    today = datetime.datetime.now(datetime.timezone.utc).date()
    since = today - datetime.timedelta(days=days_back)
    rows = _collect_rows(since=since, until=today, slot=None, issue=issue)
    if not rows:
        raise ValueError(
            f"no archive found for issue #{issue} in last {days_back} days. "
            f"Pass an explicit --uri gs://... or widen with `otto history list "
            f"--since YYYY-MM-DD --issue {issue}`."
        )
    if len(rows) > 1:
        # Print the matches and ask for disambiguation. Returning early
        # via ValueError surfaces a clean message at the CLI boundary.
        lines = [
            f"multiple archives for issue #{issue}; pick one with --uri:",
        ]
        for r in rows:
            lines.append(
                f"  --uri {r.jsonl_uri}  ({r.dispatch_at}, slot {r.slot}, "
                f"{_format_duration(r.duration_s)}, {r.release_path})"
            )
        raise ValueError("\n".join(lines))
    return rows[0].jsonl_uri


def _summarize_tool_use(block: dict[str, Any], *, full: bool) -> str:
    """One-line tool_use summary, like ``otto.transcript._summarize_tool_use``
    but with an optional ``--full`` expansion that pretty-prints the input."""
    name = block.get("name", "?")
    inp = block.get("input", {}) or {}
    if full:
        try:
            body = json.dumps(inp, indent=2)
        except (TypeError, ValueError):
            body = repr(inp)
        return f"[tool_use {name}]\n{body}"
    if name == "Bash":
        cmd = (inp.get("command") or "")[:120]
        return f"[tool {name}: {cmd}]"
    if name in ("Read", "Edit", "Write", "NotebookEdit"):
        path = inp.get("file_path") or inp.get("path") or "?"
        return f"[tool {name} {path}]"
    if name in ("Grep", "Glob"):
        pat = inp.get("pattern") or inp.get("query") or "?"
        return f"[tool {name} {pat}]"
    if name == "TodoWrite":
        return "[tool TodoWrite]"
    one_liner = json.dumps(inp, separators=(",", ":"))
    return f"[tool {name} {one_liner[:120]}]"


def _format_tool_result(block: dict[str, Any], *, full: bool) -> str:
    content = block.get("content")
    if isinstance(content, list):
        text_parts = [
            c.get("text", "") for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        ]
        text = "\n".join(text_parts)
    elif isinstance(content, str):
        text = content
    else:
        text = json.dumps(content, default=str) if content is not None else ""
    if full:
        return f"[tool_result]\n{text}"
    size = len(text)
    return f"[tool_result, {size} bytes]"


def _strip_reminders(text: str, *, show_reminders: bool) -> str:
    if show_reminders:
        return text
    return _REMINDER_RE.sub("[system-reminder elided]", text).strip()


def _format_assistant(message: dict[str, Any], *, full: bool) -> list[str]:
    out: list[str] = []
    content = message.get("content") or []
    if isinstance(content, str):
        out.append(content.strip())
        return out
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = (block.get("text") or "").strip()
            if txt:
                out.append(txt)
        elif btype == "tool_use":
            out.append(_summarize_tool_use(block, full=full))
        elif btype == "thinking":
            if full:
                think = (block.get("thinking") or "").strip()
                if think:
                    out.append(f"[thinking]\n{think}")
            # Else elided silently — thinking is internal reasoning.
    return out


def _format_user(message: dict[str, Any], *, full: bool, show_reminders: bool) -> list[str]:
    out: list[str] = []
    content = message.get("content")
    if isinstance(content, str):
        cleaned = _strip_reminders(content, show_reminders=show_reminders)
        if cleaned:
            out.append(cleaned)
        return out
    if not isinstance(content, list):
        return out
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            txt = _strip_reminders(block.get("text") or "", show_reminders=show_reminders)
            if txt:
                out.append(txt)
        elif btype == "tool_result":
            out.append(_format_tool_result(block, full=full))
    return out


def _short_ts(iso_ts: str) -> str:
    """`2026-04-27T13:22:45.123Z` → `13:22:45`. Returns '?' on bad input."""
    if not iso_ts:
        return "?"
    try:
        dt = datetime.datetime.fromisoformat(iso_ts.replace("Z", "+00:00"))
    except ValueError:
        return iso_ts[:8]
    return dt.strftime("%H:%M:%S")


def render_transcript(
    *,
    jsonl_text: str,
    full: bool = False,
    show_reminders: bool = False,
    max_lines: int | None = None,
) -> str:
    """Pure formatter — JSONL text in, rendered transcript out.

    Pulled out for testability; the CLI wraps this with a `_gcs_cat_text` call.
    """
    out_lines: list[str] = []
    rendered_count = 0
    for raw in jsonl_text.splitlines():
        if not raw.strip():
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            out_lines.append(f"[skipped malformed line: {raw[:120]!r}]")
            continue
        etype = entry.get("type")
        ts = _short_ts(entry.get("timestamp") or "")
        if etype == "summary":
            summary_text = entry.get("summary") or entry.get("text") or ""
            out_lines.append(f"[summary] {summary_text}")
        elif etype == "system":
            sub = entry.get("subtype") or "init"
            cwd = entry.get("cwd")
            sid = (entry.get("session_id") or "")[:8]
            extras = []
            if sid:
                extras.append(f"session={sid}")
            if cwd:
                extras.append(f"cwd={cwd}")
            extra_str = (" " + " ".join(extras)) if extras else ""
            out_lines.append(f"[{ts} system:{sub}]{extra_str}")
        elif etype == "assistant":
            msg = entry.get("message") or {}
            blocks = _format_assistant(msg, full=full)
            for b in blocks:
                rendered_count += 1
                first, *rest = b.splitlines() or [""]
                out_lines.append(f"[{ts} assistant] {first}")
                for r in rest:
                    out_lines.append(f"  {r}")
        elif etype == "user":
            msg = entry.get("message") or {}
            blocks = _format_user(
                msg, full=full, show_reminders=show_reminders,
            )
            for b in blocks:
                rendered_count += 1
                first, *rest = b.splitlines() or [""]
                out_lines.append(f"[{ts} user] {first}")
                for r in rest:
                    out_lines.append(f"  {r}")
        # Other types (e.g. internal book-keeping) are silently skipped.
        if max_lines is not None and rendered_count >= max_lines:
            out_lines.append(
                f"[truncated at {max_lines} rendered messages — "
                f"pass --max-lines N to expand]"
            )
            break
    return "\n".join(out_lines)


def view_archive(
    *,
    issue: int | None = None,
    gcs_uri: str | None = None,
    full: bool = False,
    show_reminders: bool = False,
    max_lines: int | None = None,
) -> int:
    """Render an archived session's JSONL transcript. Returns exit code."""
    try:
        target = _resolve_view_target(issue=issue, gcs_uri=gcs_uri)
    except ValueError as e:
        print(f"otto history view: {e}", file=sys.stderr)
        return 2
    except GcsAccessError as e:
        print(f"otto history view: {e}", file=sys.stderr)
        return 1
    try:
        text = _gcs_cat_text(target)
    except GcsAccessError as e:
        print(f"otto history view: {e}", file=sys.stderr)
        return 1
    print(f"# Archive: {target}")
    print(
        render_transcript(
            jsonl_text=text,
            full=full,
            show_reminders=show_reminders,
            max_lines=max_lines,
        )
    )
    return 0


# ---------------------------------------------------------------------------
# CLI entry-points (called from otto/cli.py)
# ---------------------------------------------------------------------------


def cli_list(args) -> int:
    return list_archives(
        since=args.since,
        until=args.until,
        slot=args.slot,
        issue=args.issue,
        limit=args.limit,
        json_output=args.json_output,
    )


def cli_view(args) -> int:
    return view_archive(
        issue=args.issue,
        gcs_uri=args.uri,
        full=args.full,
        show_reminders=args.show_reminders,
        max_lines=args.max_lines,
    )
