"""Shared `/clear`-related helpers used by both dispatch (#69/#91) and
archive-and-clear (#127).

The canonical `/clear`-and-wait probe lives in ``otto.commands.dispatch``
(it's tested there, and existing tests monkeypatch the ``dispatch`` module
attributes). To avoid duplicating that logic here, this module re-exports
the dispatch helpers under stable names, so ``archive_and_clear.py`` can
import them without creating a hard module dependency on dispatch internals.

If a future refactor wants to make the probe a first-class home, the
right move is to invert the relationship — move the implementation here
and have dispatch.py keep its current attribute names as thin aliases.
For #127 we're keeping the change set minimal.
"""
from __future__ import annotations

from pathlib import Path

from otto import config


def jsonl_for_uuid(uuid: str | None) -> Path | None:
    """Resolve a Claude session UUID to its JSONL path under CLAUDE_PROJECT_DIR.

    Returns ``None`` for empty/None UUID. Does NOT check existence — callers
    that care should ``.exists()`` after. Reads ``config.CLAUDE_PROJECT_DIR``
    lazily so test monkey-patches of that attribute take effect.
    """
    if not uuid:
        return None
    return config.CLAUDE_PROJECT_DIR / f"{uuid}.jsonl"


def clear_pane_and_wait(*, backend, session_id, prev_session_uuid=None,
                        timeout=None, poll_interval=None) -> bool:
    """Thin wrapper that delegates to ``dispatch._clear_pane_and_wait`` so
    monkey-patching that attribute in tests still affects this call site.
    """
    from otto.commands import dispatch
    kwargs = {
        "backend": backend,
        "session_id": session_id,
        "prev_session_uuid": prev_session_uuid,
    }
    if timeout is not None:
        kwargs["timeout"] = timeout
    if poll_interval is not None:
        kwargs["poll_interval"] = poll_interval
    return dispatch._clear_pane_and_wait(**kwargs)


def clear_timeout_seconds() -> float:
    from otto.commands import dispatch
    return dispatch._CLEAR_TIMEOUT_SECONDS
