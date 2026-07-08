"""Shared Claude.ai usage helper for the daemon and CLI (workspace#849).

The web app's ``UsageFetcher`` is the production class with all the HTTP +
parsing + 5-min TTL caching. Both the daemon (``daemon/tick.py``) and the CLI
override path (``commands/dispatch.py``) need a one-liner: "what's the current
7-day utilization?" with fail-soft semantics.

Each consumer gets its own process-wide ``UsageFetcher`` instance — the cache
is per-process and the secrets come from env. The 5-min TTL means a daemon
hitting the helper every 60s does ~12 round-trips/hour, and a CLI invocation
does at most 1 round-trip per call (cached on subsequent calls inside the same
process, but each ``otto dispatch`` is a fresh Python process so the practical
cost is 1 fetch per command).

Fail-soft is non-negotiable: a network blip / expired session / cold-boot
returns ``(None, None)`` and the caller's gate/warning is disabled. The
underlying ``UsageFetcher`` already preserves the last-known snapshot through
transient failures, so a "stale snapshot from 4 minutes ago" path returns
useful values rather than ``(None, None)`` when the upstream is briefly down.
"""
from __future__ import annotations

from datetime import datetime
from typing import Tuple


# Module-level singleton built lazily on first read. Keep it `Any` typed so
# the import-failure fallback path doesn't pin us to a specific type.
_fetcher = None
_fetch_attempted = False


def _build_fetcher():
    """Build the ``UsageFetcher`` from env on first call.

    Returns ``None`` if the import fails (test environment without the web
    subpackage on path) or if the constructor raises. Production shells
    always have ``web.claude_usage`` on path.
    """
    try:
        from web.claude_usage import fetcher_from_env  # noqa: PLC0415
    except Exception:
        return None
    try:
        return fetcher_from_env()
    except Exception:
        return None


def _get_fetcher():
    global _fetcher, _fetch_attempted
    if _fetcher is not None or _fetch_attempted:
        return _fetcher
    _fetcher = _build_fetcher()
    _fetch_attempted = True
    return _fetcher


def get_seven_day_usage() -> Tuple[float | None, datetime | None]:
    """Fetch the current 7-day utilization + reset time. Always fail-soft.

    Returns ``(utilization_pct, resets_at)`` when a usable snapshot exists
    (fresh OR stale-but-preserved). Returns ``(None, None)`` when the
    fetcher isn't configured (cold boot / missing secrets) or when no
    seven_day row was ever parsed (claude.ai response shape changed, etc.).

    Stale snapshots ARE returned: if the last successful fetch was 4
    minutes ago and the most recent attempt failed with HTTP 503, we still
    return the stale ``utilization`` because weekly usage doesn't swing on
    second timescales — the 4-minute-old reading is more truthful than
    ``None``. The 5-min TTL inside the fetcher means the snapshot is
    refreshed often enough that "stale" rarely means more than 5 min old.
    """
    fetcher = _get_fetcher()
    if fetcher is None:
        return (None, None)
    try:
        status = fetcher.get()
    except Exception:
        return (None, None)
    snap = status.snapshot
    if snap is None or snap.seven_day is None:
        return (None, None)
    return (snap.seven_day.utilization, snap.seven_day.resets_at)


def reset_for_tests() -> None:
    """Test-only: clear the module singleton so the next call rebuilds.

    Production code never calls this. Tests that monkeypatch the underlying
    ``UsageFetcher`` constructor / class call this between tests to ensure
    each test starts from a clean fetcher state.
    """
    global _fetcher, _fetch_attempted
    _fetcher = None
    _fetch_attempted = False
