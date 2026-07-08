"""tmux implementation of PaneBackend.

We invoke the tmux CLI via subprocess. tmux's `pane_id` (e.g. `%5`) is what
we use as `session_id` — it's stable for the lifetime of the pane and unique
across all sessions on the tmux server.

This backend is the headless/VM counterpart to ``iterm2.py`` and ports the
same correctness invariants:

1. ``submit_return`` addresses the named pane via ``-t``, never via global
   client focus — there's no tmux equivalent of iTerm2's System Events bug,
   but we pin the property in tests so we never regress.
2. ``setup_layout`` uses the pane ids returned directly by ``tmux split-window
   -P -F '#{pane_id}'``. We never diff ``list_panes()`` before/after — other
   tmux sessions on the same server would appear as "new" panes and get
   registered as workers.
3. ``send_text`` uses ``load-buffer`` + ``paste-buffer -p`` (bracketed paste)
   rather than ``send-keys -l``. ``send-keys`` would translate embedded
   newlines into Enter presses, which Claude Code's TUI interprets as
   submission — multi-line prompts would submit at the first newline.
"""
from __future__ import annotations

import os
import subprocess
import time
from typing import ClassVar

from otto.backends.base import PaneBackend, PaneInfo


class TmuxError(RuntimeError):
    pass


def _tmux(*args: str, input: str | None = None) -> str:
    """Run ``tmux <args>`` with shell=False. Raises TmuxError on non-zero exit."""
    proc = subprocess.run(
        ["tmux", *args],
        input=input,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise TmuxError(
            f"tmux {args[0]} failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout


class TmuxBackend(PaneBackend):
    kind = "tmux"

    def current_session_id(self) -> str | None:
        from_env = os.environ.get("TMUX_PANE")
        if from_env:
            return from_env
        # Fallback: ask the server. Useful when invoked from `tmux run-shell`
        # or other contexts where TMUX_PANE isn't propagated.
        proc = subprocess.run(
            ["tmux", "display-message", "-p", "#{pane_id}"],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout.strip() or None

    def list_panes(self) -> dict[str, PaneInfo]:
        out = _tmux(
            "list-panes", "-a",
            "-F", "#{pane_id}\t#{pane_title}\t#{pane_tty}",
        )
        panes: dict[str, PaneInfo] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            sid, name, tty = parts[0], parts[1], parts[2]
            panes[sid] = PaneInfo(session_id=sid, name=name, tty=tty)
        return panes

    def live_session_uuids(self) -> set[str]:
        # Override base default: we can fetch just pane ids in one tmux call,
        # avoiding the parse work in list_panes().
        out = _tmux("list-panes", "-a", "-F", "#{pane_id}")
        return {line.strip() for line in out.splitlines() if line.strip()}

    def send_text(self, session_id: str, text: str) -> None:
        """Send literal text to the pane WITHOUT submitting (no Enter).

        Uses ``load-buffer`` + ``paste-buffer -p`` so embedded newlines are
        delivered as a single bracketed paste rather than as N Enter presses.
        """
        buffer_name = f"wfm-send-{os.getpid()}"
        # Stage the text in a named buffer (read from stdin → no argv escaping).
        _tmux("load-buffer", "-b", buffer_name, "-", input=text)
        try:
            # -p: bracketed paste; -d: delete buffer after paste.
            _tmux("paste-buffer", "-b", buffer_name, "-t", session_id, "-p", "-d")
        except TmuxError:
            # Best-effort cleanup — paste-buffer with -d only deletes on success.
            subprocess.run(
                ["tmux", "delete-buffer", "-b", buffer_name],
                capture_output=True,
            )
            raise

    def submit_return(self, session_id: str) -> None:
        """Send Enter directly to the named pane.

        ``send-keys -t <pane_id>`` is target-addressed by construction in tmux —
        there's no analogue of iTerm2's System Events keystroke that would
        misroute Enter to whatever has global keyboard focus.
        """
        _tmux("send-keys", "-t", session_id, "Enter")

    # Workspace#436: allowlist of named keys we actually use. Constraining
    # the vocabulary protects against shell-escaping or accidental
    # command injection if a misclassified pattern's safe_keystroke ever
    # contained something unexpected. The catalog is operator-tunable;
    # this allowlist is defence-in-depth.
    _ALLOWED_KEYS: ClassVar[frozenset[str]] = frozenset({
        "Escape", "Enter", "Tab", "BSpace",
        "Up", "Down", "Left", "Right", "Space",
    })

    def send_key(self, session_id: str, key: str) -> None:
        """Send a single named tmux key (e.g. ``Escape``) to the pane.

        ``tmux send-keys -t <pane> <KeyName>`` already addresses the
        named pane and recognises tmux's named-key vocabulary
        (``Escape``, ``Up``, ``Down``, ``BSpace``, etc.). We additionally
        gate the key against ``_ALLOWED_KEYS`` so a future YAML mistake
        can't smuggle arbitrary tmux command syntax.
        """
        if key not in self._ALLOWED_KEYS:
            raise TmuxError(
                f"send_key: {key!r} not in allowlist "
                f"{sorted(self._ALLOWED_KEYS)}"
            )
        _tmux("send-keys", "-t", session_id, key)

    def focus_pane(self, session_id: str) -> None:
        # select-pane brings the pane to focus within its window. tmux clients
        # may be detached (this is fine on a VM); whoever attaches sees the
        # focused pane.
        _tmux("select-pane", "-t", session_id)

    def rename_pane(self, session_id: str, name: str) -> None:
        # -T sets the pane title — surfaces in #{pane_title} and the tmux UI.
        _tmux("select-pane", "-t", session_id, "-T", name)

    def setup_layout(self, n_workers: int) -> dict[str, PaneInfo]:
        """Split the current tmux pane into a 2x2 grid: manager + 3 workers.

        Layout::

            +------------+------------+
            | manager    | A          |
            +------------+------------+
            | B          | C          |
            +------------+------------+

        Returns ``{"manager", "A", "B", "C"}`` → PaneInfo. Caller is responsible
        for ``cd``-ing and starting Claude in each pane.
        """
        if n_workers != 3:
            raise TmuxError(
                f"setup_layout currently only supports n_workers=3 (got {n_workers})"
            )
        manager = self.current_session_id()
        if not manager:
            raise TmuxError(
                "must be run from inside a tmux pane (no $TMUX_PANE)"
            )

        # 1) Split manager horizontally → right column = A
        # 2) Split manager vertically → below manager = B
        # 3) Split A vertically → below A = C
        new_a = self._split_window(target=manager, direction="-h")
        if not new_a:
            raise TmuxError("split-window for pane A returned empty pane id")
        new_b = self._split_window(target=manager, direction="-v")
        if not new_b:
            raise TmuxError("split-window for pane B returned empty pane id")
        new_c = self._split_window(target=new_a, direction="-v")
        if not new_c:
            raise TmuxError("split-window for pane C returned empty pane id")

        if manager in (new_a, new_b, new_c):
            raise TmuxError(
                f"new pane id collided with manager id {manager!r} — "
                "tmux split-window may have returned the wrong pane"
            )

        # tmux serializes splits but the metadata refresh is racy on some hosts
        # (especially under heavy load); a brief sleep makes list_panes
        # consistent before we sanity-check.
        time.sleep(0.2)
        all_panes = self.list_panes()
        for label, sid in (
            ("manager", manager),
            ("A", new_a),
            ("B", new_b),
            ("C", new_c),
        ):
            if sid not in all_panes:
                raise TmuxError(
                    f"expected {label} pane {sid!r} not present in `tmux list-panes` "
                    f"after split — refusing to register potentially-wrong panes"
                )

        self.rename_pane(manager, "wfm-manager")
        for slot, sid in zip(["A", "B", "C"], (new_a, new_b, new_c)):
            self.rename_pane(sid, f"wfm-worker-{slot}")

        refreshed = self.list_panes()
        return {
            "manager": refreshed[manager],
            "A": refreshed[new_a],
            "B": refreshed[new_b],
            "C": refreshed[new_c],
        }

    def _split_window(self, *, target: str, direction: str) -> str:
        """Split a pane and return the new pane id printed by tmux.

        ``direction``: ``-h`` (split horizontally — new pane on the right) or
        ``-v`` (split vertically — new pane below).
        """
        out = _tmux(
            "split-window", direction, "-t", target,
            "-P", "-F", "#{pane_id}",
        )
        return out.strip()

    def read_contents(self, session_id: str) -> str:
        """Return current visible + scrollback contents of the pane.

        ``-S -3000`` requests up to 3000 lines of scrollback, matching the
        depth iTerm2's ``contents of session`` returns.
        """
        return _tmux("capture-pane", "-t", session_id, "-p", "-S", "-3000")

    def resize_window(
        self, *, width: int, height: int, target: str = "otto",
    ) -> None:
        """Resize the named tmux window (default: the ``wfm`` session).

        Two steps, in this order:

        1. ``tmux set-option -t <target> window-size manual`` — without this,
           tmux clamps the window to the smallest attached client, so an SSH
           ``tmux attach`` from a small terminal would shrink the window
           right back. ``manual`` pins it to whatever the operator sets.
        2. ``tmux resize-window -t <target> -x W -y H`` — the actual resize.

        Width/height are clamped to terminal-realistic bounds. The web UI's
        capture-pane reflects the new dimensions within one poll cycle.
        """
        if not (80 <= width <= 800):
            raise TmuxError(
                f"width {width} out of range [80, 800]"
            )
        if not (24 <= height <= 240):
            raise TmuxError(
                f"height {height} out of range [24, 240]"
            )
        _tmux("set-option", "-t", target, "window-size", "manual")
        _tmux(
            "resize-window", "-t", target, "-x", str(width), "-y", str(height),
        )
