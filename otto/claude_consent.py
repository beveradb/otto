"""Pre-ack the Claude Code auto-mode opt-in dialog (workspace#797).

The Claude Code v2.x binary fires a one-time opt-in dialog the first time
the binary is launched with ``--permission-mode auto`` and the user has
not previously accepted auto mode. The dialog renders in the TUI as

::

  Enable auto mode?
  …
  ❯ 1. Yes, and make it my default mode
    2. Yes, enable auto mode
    3. No, exit

  Enter to confirm · Esc to cancel

In an otto worker pane this dialog blocks all input. Worse, it can re-appear
mid-session: when the ``claude`` binary auto-updates in-process and
restarts the TUI, the new TUI re-evaluates the opt-in gate and (if the
user-settings file doesn't carry the consent flag) presents the dialog
again. Reference incidents: 2026-05-02 ~22:55Z and ~00:55Z, both
captured in workspace#797.

The consent gate in the binary (extracted via strings on
``claude.exe``)::

    function vl(){
      if(v8("policySettings")?.permissions?.defaultMode==="auto")
        return /* implies consent */;
      let H=v8("userSettings")?.skipAutoPermissionPrompt,
          $=v8("localSettings")?.skipAutoPermissionPrompt,
          q=v8("flagSettings")?.skipAutoPermissionPrompt,
          K=v8("policySettings")?.skipAutoPermissionPrompt,
          _=!!(H||$||q||K);
      return _
    }

Any one of ``{user,local,flag,policy}.skipAutoPermissionPrompt = true``
satisfies the gate. The dialog's own "Yes" handlers write
``skipAutoPermissionPrompt: true`` to userSettings, so pre-writing that
key from otto is byte-identical to the user clicking "Yes" once. Tested
locally (2026-05-03 — see plan doc) — pane comes up at the standard
prompt with no dialog when the key is set.

The pre-ack happens in ``ensure_skip_auto_permission_prompt()`` which:

1. Reads the existing ``~/.claude/settings.json`` (creates if missing).
2. Sets ``skipAutoPermissionPrompt: true`` in the JSON object.
3. Writes the file back atomically.

Idempotent — running it on an already-configured file is a no-op.
Preserves all other keys (theme, permissions, enabledPlugins, etc.).
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class ClaudeConsentError(RuntimeError):
    """Raised when ``settings.json`` cannot be read/written cleanly."""


_DEFAULT_SCHEMA = "https://json.schemastore.org/claude-code-settings.json"


def settings_path(home: Path | None = None) -> Path:
    """Return the canonical path to ``~/.claude/settings.json``.

    ``home`` overrides ``$HOME`` for tests; production callers pass
    ``None`` and we resolve via ``os.path.expanduser``.
    """
    base = home if home is not None else Path(os.path.expanduser("~"))
    return base / ".claude" / "settings.json"


def _atomic_write_json(path: Path, data: dict) -> None:
    """Write ``data`` as JSON to ``path`` via a tmp-rename so a partial
    write never leaves the file truncated.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings.", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(data, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def ensure_skip_auto_permission_prompt(home: Path | None = None) -> bool:
    """Ensure ``~/.claude/settings.json`` carries ``skipAutoPermissionPrompt: true``.

    Returns ``True`` if the file was modified, ``False`` if it was already
    correctly configured.

    Raises ``ClaudeConsentError`` only if the existing file is present but
    is not parseable JSON or is not a JSON object — in either of those
    cases the operator must hand-fix to avoid silently clobbering custom
    edits. A missing file is *not* an error: we create one with the key
    set.
    """
    path = settings_path(home)
    data: dict = {}

    if path.exists():
        try:
            raw = path.read_text()
        except OSError as exc:
            raise ClaudeConsentError(f"failed to read {path}: {exc}") from exc
        if raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise ClaudeConsentError(
                    f"{path} is not valid JSON ({exc.msg} at line {exc.lineno}); "
                    "fix or remove the file before re-running otto setup."
                ) from exc
            if not isinstance(parsed, dict):
                raise ClaudeConsentError(
                    f"{path} top-level value is {type(parsed).__name__}, expected object",
                )
            data = parsed

    if data.get("skipAutoPermissionPrompt") is True:
        return False

    data["skipAutoPermissionPrompt"] = True
    # Preserve a $schema hint when we're creating the file from scratch
    # so the operator-facing experience matches what Claude Code itself
    # writes on accept.
    if not path.exists() and "$schema" not in data:
        data["$schema"] = _DEFAULT_SCHEMA

    _atomic_write_json(path, data)
    return True
