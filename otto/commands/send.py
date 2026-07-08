"""otto send / clear / cleanup — pane I/O subcommands."""
from __future__ import annotations

from pathlib import Path

from otto import log, state
from otto.backends.base import PaneBackend


class SendError(RuntimeError):
    pass


def _resolve_session_id(slot: str, current_state: dict) -> str:
    if slot == "manager":
        if not current_state.get("manager_pane"):
            raise SendError("manager pane not registered (run `otto setup`)")
        return current_state["manager_pane"]["iterm_session_uuid"]
    if slot not in current_state.get("panes", {}):
        raise SendError(f"slot {slot!r} not registered (run `otto setup` or `otto pane register {slot}`)")
    return current_state["panes"][slot]["iterm_session_uuid"]


def send(*, slot: str, text: str | None, backend: PaneBackend, file: Path | None = None, by_pane: str = "manager") -> None:
    if file is not None and text is not None:
        raise SendError("provide either --file or text, not both")
    if file is not None:
        text = Path(file).read_text(encoding="utf-8")
    if text is None:
        raise SendError("no text provided")
    s = state.load()
    session_id = _resolve_session_id(slot, s)
    backend.send_text(session_id, text)
    backend.focus_pane(session_id)
    backend.submit_return(session_id)
    log.append(
        cmd="send",
        args={"slot": slot, "text_len": len(text)},
        result="ok",
        by_pane=by_pane,
    )


def clear(*, slot: str, backend: PaneBackend, by_pane: str = "manager") -> None:
    send(slot=slot, text="/clear", backend=backend, by_pane=by_pane)
    log.append(cmd="clear", args={"slot": slot}, result="ok", by_pane=by_pane)


def cleanup(*, slot: str, backend: PaneBackend, by_pane: str = "manager") -> None:
    send(slot=slot, text="/cleanup", backend=backend, by_pane=by_pane)
    log.append(cmd="cleanup", args={"slot": slot}, result="ok", by_pane=by_pane)
