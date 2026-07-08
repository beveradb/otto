"""iTerm2 implementation of PaneBackend via osascript.

We use AppleScript exclusively. iTerm2's "unique id" is what we use as session_id.
"""
from __future__ import annotations

import base64
import os
import subprocess
import time
from typing import ClassVar

from otto.backends.base import PaneBackend, PaneInfo


class ITerm2Error(RuntimeError):
    pass


def _osascript(script: str) -> str:
    """Run AppleScript via osascript. Pass the script via stdin."""
    proc = subprocess.run(
        ["osascript", "-"],
        input=script,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise ITerm2Error(f"osascript failed: {proc.stderr.strip() or proc.stdout.strip()}")
    return proc.stdout


def _as_as_str(s: str) -> str:
    """Escape a Python string for safe interpolation inside an AppleScript double-quoted string."""
    return s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")


class ITerm2Backend(PaneBackend):
    kind = "iterm2"

    def current_session_id(self) -> str | None:
        raw = os.environ.get("ITERM_SESSION_ID")
        if not raw:
            return None
        # ITERM_SESSION_ID is `wXtYpZ:UUID`; AppleScript `unique id of session` returns
        # just the UUID. Strip the prefix so the value matches what `list_panes()` keys on.
        return raw.split(":", 1)[1] if ":" in raw else raw

    def list_panes(self) -> dict[str, PaneInfo]:
        # Emit one TSV-ish line per session: <unique_id>\t<name>\t<tty>
        script = """\
tell application "iTerm2"
  set out to ""
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        set out to out & (unique id of s) & "\\t" & (name of s) & "\\t" & (tty of s) & linefeed
      end repeat
    end repeat
  end repeat
  return out
end tell
"""
        out = _osascript(script)
        panes: dict[str, PaneInfo] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            session_id, name, tty = parts[0], parts[1], parts[2]
            panes[session_id] = PaneInfo(session_id=session_id, name=name, tty=tty)
        return panes

    def send_text(self, session_id: str, text: str) -> None:
        # AppleScript can't easily handle arbitrary text inside its own quoting, so
        # we pass the text via the script template using a heredoc-like approach.
        # We base64-encode to avoid AppleScript string escaping nightmares.
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        escaped_session_id = _as_as_str(session_id)
        script = f'''\
set encoded to "{encoded}"
set decoded to do shell script "echo " & quoted form of encoded & " | base64 -d"
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          tell s to write text decoded newline NO
          return
        end if
      end repeat
    end repeat
  end repeat
end tell
error "session_id {session_id} not found"
'''
        _osascript(script)

    def focus_pane(self, session_id: str) -> None:
        escaped_session_id = _as_as_str(session_id)
        script = f'''\
tell application "iTerm2"
  activate
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          select s
          return
        end if
      end repeat
    end repeat
  end repeat
end tell
error "session_id {session_id} not found"
'''
        _osascript(script)

    def submit_return(self, session_id: str) -> None:
        """Submit Enter directly to the target session via iTerm's write-text API.

        Earlier versions used `tell System Events to keystroke return`, which sends
        Enter to whatever has *global* keyboard focus — if focus drifted (e.g. user
        clicked another window between focus_pane and submit_return) the Enter could
        land in an unrelated pane and execute whatever buffered input was there. This
        addresses the session by unique id instead, so the keystroke is impossible
        to misroute.
        """
        escaped_session_id = _as_as_str(session_id)
        script = f'''\
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          tell s to write text "" newline YES
          return
        end if
      end repeat
    end repeat
  end repeat
end tell
error "session_id {session_id} not found"
'''
        _osascript(script)

    def rename_pane(self, session_id: str, name: str) -> None:
        escaped_session_id = _as_as_str(session_id)
        escaped_name = _as_as_str(name)
        script = f'''\
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          set name of s to "{escaped_name}"
          return
        end if
      end repeat
    end repeat
  end repeat
end tell
'''
        _osascript(script)

    def setup_layout(self, n_workers: int) -> dict[str, PaneInfo]:
        """Split the current iTerm2 pane into a 2x2 grid: manager + n_workers.

        Returns a mapping of slot label ("manager", "A", "B", "C") → PaneInfo.
        Caller is responsible for `cd`-ing and starting `claude` in each pane;
        this method only creates and labels the panes.

        We capture the new panes' unique ids directly from the AppleScript split
        return value rather than diffing `list_panes()` before/after. Diffing is
        unsafe: if the user has other iTerm windows/tabs open, the "newest" panes
        in iteration order may not be the splits we just created — leading to
        commands being sent to unrelated terminal sessions.
        """
        if n_workers != 3:
            raise ITerm2Error(f"setup_layout currently only supports n_workers=3 (got {n_workers})")
        current = self.current_session_id()
        if not current:
            raise ITerm2Error("must be run from inside an iTerm2 session")

        # Split into 2x2 and return the new panes' UUIDs (tab-separated) so we can
        # address them precisely without scanning the global pane list.
        script = '''\
tell application "iTerm2"
  tell current session of current window
    set newPaneA to (split vertically with default profile)
    set newPaneB to (split horizontally with default profile)
  end tell
  tell newPaneA
    set newPaneC to (split horizontally with default profile)
  end tell
  return ((unique id of newPaneA) as string) & "\t" & ((unique id of newPaneB) as string) & "\t" & ((unique id of newPaneC) as string)
end tell
'''
        out = _osascript(script).strip()
        parts = out.split("\t")
        if len(parts) != 3 or not all(parts):
            raise ITerm2Error(f"split AppleScript returned unexpected output: {out!r}")
        new_a, new_b, new_c = parts

        # Sanity check: none of the new UUIDs should collide with the manager.
        if current in (new_a, new_b, new_c):
            raise ITerm2Error(
                f"new pane UUID collided with manager UUID {current!r} — "
                "AppleScript may have returned the wrong session"
            )

        # Rename for human visibility. If the manager UUID isn't in list_panes() at
        # this point something is very wrong — fail loud rather than risk targeting
        # an unrelated pane downstream.
        time.sleep(0.3)
        all_panes = self.list_panes()
        for label, sid in (("manager", current), ("A", new_a), ("B", new_b), ("C", new_c)):
            if sid not in all_panes:
                raise ITerm2Error(
                    f"expected {label} pane {sid!r} not present in iTerm session list "
                    f"after split — refusing to register potentially-wrong panes"
                )

        self.rename_pane(current, "wfm-manager")
        for slot, wid in zip(["A", "B", "C"], (new_a, new_b, new_c)):
            self.rename_pane(wid, f"wfm-worker-{slot}")

        refreshed = self.list_panes()
        return {
            "manager": refreshed[current],
            "A": refreshed[new_a],
            "B": refreshed[new_b],
            "C": refreshed[new_c],
        }

    def read_contents(self, session_id: str) -> str:
        escaped_session_id = _as_as_str(session_id)
        script = f'''\
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          return contents of s
        end if
      end repeat
    end repeat
  end repeat
end tell
'''
        return _osascript(script)

    # Workspace#436: AppleScript key codes for the allowlist on macOS.
    # See https://eastmanreference.com/complete-list-of-applescript-key-codes
    # Restricted to the same allowlist as the tmux backend for parity.
    _KEY_CODES: ClassVar[dict[str, int]] = {
        "Escape": 53,
        "Enter": 36,
        "Tab": 48,
        "BSpace": 51,
        "Up": 126,
        "Down": 125,
        "Left": 123,
        "Right": 124,
        "Space": 49,
    }

    def send_key(self, session_id: str, key: str) -> None:
        """Send a single named key to the addressed iTerm2 session.

        We focus the pane first (``select s``) so the key code from
        System Events lands in this session's TTY rather than whichever
        pane currently holds global keyboard focus. Mirrors the
        defence-in-depth in ``submit_return``'s history (which used to
        send Enter via System Events and was migrated away from when
        focus drift caused misroute incidents). Used only for non-Enter
        named keys; ``submit_return`` remains the per-session Enter path.
        """
        if key not in self._KEY_CODES:
            raise ITerm2Error(
                f"send_key: {key!r} not in allowlist "
                f"{sorted(self._KEY_CODES.keys())}"
            )
        code = self._KEY_CODES[key]
        escaped_session_id = _as_as_str(session_id)
        script = f'''\
tell application "iTerm2"
  activate
  repeat with w in windows
    repeat with t in tabs of w
      repeat with s in sessions of t
        if (unique id of s as string) is equal to "{escaped_session_id}" then
          select s
          tell application "System Events" to key code {code}
          return
        end if
      end repeat
    end repeat
  end repeat
end tell
error "session_id {session_id} not found"
'''
        _osascript(script)
