"""Abstract pane backend interface. Implementations: iterm2 (laptop) and tmux (VM)."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import ClassVar


@dataclass
class PaneInfo:
    session_id: str
    name: str
    tty: str = ""


class NoSupportedBackend(RuntimeError):
    """Raised when no terminal multiplexer is detected."""


class PaneBackend(ABC):
    # Subclass-set discriminator. Historically used to gate daemon rules
    # by host class (workspace#331's wfm-self routing — removed in
    # workspace#359). Still surfaced for diagnostics, debug logs, and
    # potential future host-aware rules. Values: "tmux" (VM/headless) and
    # "iterm2" (laptop).
    kind: ClassVar[str] = "unknown"

    @abstractmethod
    def list_panes(self) -> dict[str, PaneInfo]:
        """Return all panes the backend can see, keyed by session_id."""

    @abstractmethod
    def send_text(self, session_id: str, text: str) -> None:
        """Send literal text to the pane (no submit)."""

    @abstractmethod
    def submit_return(self, session_id: str) -> None:
        """Send Enter directly to the named session. MUST address the specific session
        (not whatever pane currently has global keyboard focus) — otherwise the Enter
        can land in an unrelated terminal and execute buffered input there."""

    @abstractmethod
    def focus_pane(self, session_id: str) -> None:
        """Bring the pane to keyboard focus (so submit_return targets it)."""

    @abstractmethod
    def current_session_id(self) -> str | None:
        """Resolve the pane this process is running in via env variables. None if unknown."""

    @abstractmethod
    def setup_layout(self, n_workers: int) -> dict[str, PaneInfo]:
        """Create the manager + N worker pane layout. Returns map of slot → PaneInfo."""

    @abstractmethod
    def rename_pane(self, session_id: str, name: str) -> None:
        """Rename the pane (used during setup to label panes wfm-manager / wfm-worker-A...)."""

    @abstractmethod
    def read_contents(self, session_id: str) -> str:
        """Return current visible/scrollback contents of the pane."""

    def send_key(self, session_id: str, key: str) -> None:
        """Send a single named key (e.g. ``"Escape"``) to the named session.

        Workspace#436: used by the daemon's content-block rule to dismiss
        TUI overlays (auto-update modal, survey, /btw tip) without
        injecting text. Distinct from ``submit_return`` (Enter only) and
        ``send_text`` + ``submit_return`` (text+Enter); this is the raw
        named-key path.

        ``key`` accepts tmux's named-key vocabulary (``Escape``, ``Up``,
        ``Down``, ``BSpace``, ``Tab`` etc.). The iTerm2 backend
        translates these to AppleScript key codes; tmux passes them
        through directly.

        Default implementation raises NotImplementedError so older
        backends fail loud rather than silently no-op. Subclasses must
        override to opt in.
        """
        raise NotImplementedError(
            f"{type(self).__name__}.send_key is not implemented"
        )

    def live_session_uuids(self) -> set[str]:
        """Return the set of currently-live session UUIDs.

        Default impl uses list_panes(). Subclasses may override for cheaper
        impl (e.g. tmux's `tmux list-panes -F` is cheaper than full list).
        """
        return set(self.list_panes().keys())

    def resize_window(self, *, width: int, height: int) -> None:
        """Resize the multiplexer window containing the worker layout.

        Used by the web UI to widen/narrow the captured pane content for
        different viewing contexts (phone vs desktop). Only meaningful on
        backends with a single-window session model — tmux implements it;
        iTerm2 does not (the laptop-fallback model uses an iTerm2 window
        whose size is controlled by the OS, not by us).

        Default: raise NotImplementedError so unsupported backends fail
        loudly at the route layer instead of silently no-opping.
        """
        raise NotImplementedError(
            f"{type(self).__name__}.resize_window is not implemented"
        )


# Indirection so tests can monkeypatch without importing iterm2 module
def _iterm2_backend_factory():
    from otto.backends.iterm2 import ITerm2Backend
    return ITerm2Backend()


def _tmux_backend_factory():
    from otto.backends.tmux import TmuxBackend
    return TmuxBackend()


def detect_backend() -> PaneBackend:
    # Explicit override — used by the systemd-run wfm-daemon, which has neither
    # ITERM_SESSION_ID nor TMUX in its env (no parent shell), but DOES need to
    # talk to the user's tmux server to detect ghost panes, send checkpoint
    # prompts, etc. Without this the daemon falls into NoSupportedBackend and
    # marks every registered pane as ghost.
    forced = os.environ.get("OTTO_BACKEND", "").lower()
    if forced == "iterm2":
        return _iterm2_backend_factory()
    if forced == "tmux":
        return _tmux_backend_factory()
    if os.environ.get("ITERM_SESSION_ID"):
        return _iterm2_backend_factory()
    if os.environ.get("TMUX"):
        return _tmux_backend_factory()
    raise NoSupportedBackend(
        "no supported terminal multiplexer detected "
        "(set ITERM_SESSION_ID, TMUX, or OTTO_BACKEND env var)"
    )
