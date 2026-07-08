"""Lifecycle PATCH calls for error-monitor Discord alerts (workspace#1221).

When an external error-monitor service files a workspace issue for a new prod
error pattern, it stamps a hidden marker into the issue body:

    <!-- error-monitor-alert
    discord_message_id=1506729856870781018
    posted_at=2026-05-20T18:46:31.565Z
    -->

This module reads that marker and PATCHes the linked Discord webhook
message in place as the issue moves through its otto lifecycle:

    🚨 New              (initial post — set by error_monitor)
    🟡 In progress      (when worker claims the issue)
    ⚪ Closed (no fix)  (issue closed without a PR)
    🟢 Fixed in dev     (`otto complete --pr R=N`; auto-closes via Closes #N)
    🚀 Released to prod (set by the workspace release workflow, not here)

The webhook URL is fetched from GCP Secret Manager
(`discord-alerts-webhook`) via the `gcloud` CLI on the otto VM. No Discord
bot is required — webhook URLs are sufficient auth for PATCH against
messages the same webhook created (verified end-to-end 2026-05-20 against
DISCORD_NOISE_WEBHOOK).

Failure modes are benign and isolated:

- No marker in the issue body → not an error-monitor-filed issue, silent no-op.
- Webhook secret unreadable → log + return False, otto event path continues.
- Discord PATCH 404 (message deleted or token rotated) → fall back to a
  fresh POST tagged ``(was workspace#NNN)``.
- Any other exception → log + return False, otto event path continues.

Design doc: `docs/archive/2026-05-20-error-bot-discord-lifecycle-design.md`.
"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import urllib.error
import urllib.request
from typing import Literal

from otto import gh
from otto.config import WORKSPACE_REPO

logger = logging.getLogger(__name__)

State = Literal["in_progress", "fixed_in_dev", "closed_no_fix", "released_to_prod"]

# Pinned by contract with the external error-monitor that writes the alert
# marker; mirror any format change there in lockstep. That writer side owns
# the exact emitted format; this regex is the only consumer here.
_MARKER_RE = re.compile(
    r"<!--\s*error-monitor-alert\s*\n"
    r"discord_message_id=(?P<message_id>\S+)\s*\n"
    r"posted_at=(?P<posted_at>\S+)\s*\n"
    r"-->",
)

# Anchor line stamped by error_monitor in the initial Discord post. Lifecycle
# PATCH calls keep everything up to and including this line, then append the
# new state line — robust against repeat PATCHes overwriting prior state.
_ANCHOR_PREFIX = "Tracked as "

# The state emojis ARE the canonical identifiers. Matching the emoji at the
# start of a line on a fallback-POST recovery lets us locate "the latest
# state line" even if the message was edited externally.
_STATE_EMOJIS = ("\U0001f6a8", "\U0001f7e1", "⚪", "\U0001f7e2", "\U0001f680")

_SECRET_PROJECT = "your-gcp-project"
_SECRET_NAME = "discord-alerts-webhook"
_HTTP_TIMEOUT_S = 10


def parse_alert_marker(body: str) -> dict[str, str] | None:
    """Lift the discord_message_id + posted_at from a workspace issue body.

    Returns None if the marker isn't present (the issue wasn't filed by
    error_monitor — silent no-op for lifecycle edits).
    """
    m = _MARKER_RE.search(body or "")
    if not m:
        return None
    return {"message_id": m.group("message_id"), "posted_at": m.group("posted_at")}


def render_state_line(state: State, **kwargs) -> str:
    """Render the bottom-of-message state line for a given transition.

    Each state line stands alone — it replaces the prior state line (if any)
    when PATCHing. Required ``kwargs`` per state:

    - ``in_progress``: ``branch`` (str)
    - ``fixed_in_dev``: ``pr_lines`` (list[str], e.g. ``["backend#1086"]``)
    - ``closed_no_fix``: ``reason`` (str)
    - ``released_to_prod``: ``release_lines`` (list[str], e.g.
      ``["backend@v0.18.0 (abc1234)"]``)
    """
    if state == "in_progress":
        branch = kwargs.get("branch", "")
        suffix = f" · branch `{branch}`" if branch else ""
        return f"\U0001f7e1 **In progress**{suffix}"
    if state == "fixed_in_dev":
        prs = kwargs.get("pr_lines") or []
        prs_str = ", ".join(prs) if prs else "(no PR recorded)"
        return (
            f"\U0001f7e2 **Fixed in dev** — {prs_str} · merged to dev · "
            "awaiting prod release"
        )
    if state == "closed_no_fix":
        reason = (kwargs.get("reason") or "no reason given").strip()
        # Trim to one line so a long closing comment doesn't dominate the message.
        reason_first = reason.splitlines()[0][:200]
        return f"⚪ **Closed (no fix):** {reason_first}"
    if state == "released_to_prod":
        releases = kwargs.get("release_lines") or []
        rel_str = ", ".join(releases) if releases else "(unknown release)"
        return f"\U0001f680 **Released to prod** — {rel_str}"
    raise ValueError(f"unknown lifecycle state: {state!r}")


def replace_state_line(current_content: str, new_state_line: str) -> str:
    """Build the new Discord-message content by replacing the prior state line.

    Strategy: find the last line starting with "Tracked as " (stamped by
    error_monitor's initial post). Keep everything up to and including that
    line; append the new state line. If no anchor is present (the message
    has been mangled externally or this is a fallback POST), append the
    state line at the end as a graceful fallback.
    """
    lines = (current_content or "").split("\n")
    anchor_idx: int | None = None
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith(_ANCHOR_PREFIX):
            anchor_idx = i
            break
    if anchor_idx is None:
        head = (current_content or "").rstrip()
        return head + ("\n\n" if head else "") + new_state_line
    head = "\n".join(lines[: anchor_idx + 1])
    return head + "\n\n" + new_state_line


def fetch_webhook_url() -> str | None:
    """Read the Discord alerts webhook URL from GCP Secret Manager.

    Returns None on any failure — caller treats lifecycle PATCH as
    best-effort.
    """
    try:
        out = subprocess.run(
            [
                "gcloud", "secrets", "versions", "access", "latest",
                f"--secret={_SECRET_NAME}",
                f"--project={_SECRET_PROJECT}",
            ],
            capture_output=True, text=True, check=True, timeout=15,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        logger.exception("Failed to read %s from Secret Manager", _SECRET_NAME)
        return None
    url = (out.stdout or "").strip()
    return url or None


def edit_alert_for_issue(
    issue_number: int,
    new_state: State,
    *,
    webhook_url: str | None = None,
    _fetch_webhook: callable = fetch_webhook_url,
    _http_get: callable | None = None,
    _http_patch: callable | None = None,
    _http_post: callable | None = None,
    **render_kwargs,
) -> bool:
    """PATCH the Discord alert message for ``issue_number`` to ``new_state``.

    Returns True if the message was edited (or successfully fallback-posted),
    False if the issue has no error-monitor marker (silent no-op) or if all
    PATCH/POST attempts failed.

    Hook this from otto event paths:

    - ``apply_dispatch`` flips backlog → in-progress  →  ``new_state="in_progress"``
    - ``complete --pr R=N`` closes issue                →  ``new_state="fixed_in_dev"``
    - triage-outcome ``dedup`` / ``out-of-scope``       →  ``new_state="closed_no_fix"``
    - daemon detects close-without-complete             →  ``new_state="closed_no_fix"``
    """
    try:
        raw = gh.issue_view(issue_number, repo=WORKSPACE_REPO, fields=("body",))
        body = raw.get("body", "") or ""
    except Exception:  # noqa: BLE001 — defensive boundary; gh failures must not break otto events.
        logger.exception("discord_lifecycle: failed to fetch issue #%s body", issue_number)
        return False

    parsed = parse_alert_marker(body)
    if parsed is None:
        # Not an error-monitor-filed issue. Silent no-op — every otto event
        # passes through this function regardless of issue source.
        return False
    message_id = parsed["message_id"]

    url = webhook_url or _fetch_webhook()
    if not url:
        logger.warning(
            "discord_lifecycle: webhook URL unavailable, skipping PATCH for issue #%s",
            issue_number,
        )
        return False

    state_line = render_state_line(new_state, **render_kwargs)
    get = _http_get or _do_get
    patch = _http_patch or _do_patch
    post = _http_post or _do_post

    try:
        current = get(url, message_id)
    except _DiscordHTTPError as exc:
        if exc.status == 404:
            # Message gone — fall back to a fresh POST with full context.
            return _fallback_post(
                url, issue_number, state_line, post, message_body=body
            )
        logger.exception(
            "discord_lifecycle: GET message %s failed (status=%s)", message_id, exc.status
        )
        return False

    new_content = replace_state_line(current, state_line)
    try:
        patch(url, message_id, new_content)
        return True
    except _DiscordHTTPError as exc:
        if exc.status == 404:
            return _fallback_post(
                url, issue_number, state_line, post, message_body=body
            )
        logger.exception(
            "discord_lifecycle: PATCH message %s failed (status=%s)", message_id, exc.status
        )
        return False


def _fallback_post(
    url: str,
    issue_number: int,
    state_line: str,
    post_fn,
    *,
    message_body: str,
) -> bool:
    """When PATCH 404s (message deleted / token rotated), POST a fresh message.

    Annotates with ``(was workspace#NNN)`` so the user can correlate even
    though the original alert is gone.
    """
    content = (
        f"{state_line}\n"
        f"(workspace#{issue_number} — original alert is unreachable, "
        "posting fresh status)"
    )
    try:
        post_fn(url, content)
        logger.info(
            "discord_lifecycle: PATCH 404 for issue #%s, posted fallback message",
            issue_number,
        )
        return True
    except _DiscordHTTPError as exc:
        logger.exception(
            "discord_lifecycle: fallback POST for issue #%s failed (status=%s)",
            issue_number, exc.status,
        )
        return False


class _DiscordHTTPError(RuntimeError):
    def __init__(self, status: int, body: str = ""):
        super().__init__(f"Discord HTTP {status}: {body}")
        self.status = status
        self.body = body


def _do_get(webhook_url: str, message_id: str) -> str:
    """GET /webhooks/{id}/{token}/messages/{message_id} → content string."""
    req = urllib.request.Request(
        f"{webhook_url}/messages/{message_id}",
        headers={"User-Agent": "otto-discord-lifecycle/0.1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S) as r:
            data = json.loads(r.read())
            return data.get("content", "") or ""
    except urllib.error.HTTPError as exc:
        raise _DiscordHTTPError(exc.code, exc.read().decode("utf-8", errors="replace")) from exc


def _do_patch(webhook_url: str, message_id: str, content: str) -> None:
    """PATCH /webhooks/{id}/{token}/messages/{message_id}."""
    body = json.dumps({"content": content}).encode()
    req = urllib.request.Request(
        f"{webhook_url}/messages/{message_id}",
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "otto-discord-lifecycle/0.1",
        },
        method="PATCH",
    )
    try:
        urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        raise _DiscordHTTPError(exc.code, exc.read().decode("utf-8", errors="replace")) from exc


def _do_post(webhook_url: str, content: str) -> None:
    """POST a fresh message (fallback when PATCH 404s)."""
    body = json.dumps({"content": content}).encode()
    req = urllib.request.Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "otto-discord-lifecycle/0.1",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        raise _DiscordHTTPError(exc.code, exc.read().decode("utf-8", errors="replace")) from exc
