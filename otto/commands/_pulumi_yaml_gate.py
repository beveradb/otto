"""Pulumi.<stack>.yaml refusal gate for `otto complete` (workspace#625).

When a worker session has run `pulumi config set` and a matching
`Pulumi.<stack>.yaml` is uncommitted in the worktree that command ran
from, `otto complete` refuses with a clear error pointing at the dirty
file and showing paste-ready `git add`/`commit`/`push` commands.

Defence-in-depth against the caterer-sites footgun (2026-04-28→04-30):
worker mutates stack config on disk, calls `otto complete`, slot releases,
next CI deploy uses the un-mutated YAML from `main` and the stack
drifts.

Detection signals:

- The session JSONL on disk at
  ``<project_dir>/<claude_session_uuid>.jsonl`` carries a `cwd` field on
  every entry plus a nested ``message.content[*]`` of type ``tool_use``
  with ``name == "Bash"`` and ``input.command``. We scan for entries
  whose `command` contains ``pulumi config set`` (excluding ``--help`` /
  ``-h``) and collect their `cwd`s.
- For each such cwd, we resolve the git toplevel via ``git rev-parse
  --show-toplevel`` and run ``git status --porcelain`` to find dirty
  paths. We refuse if any dirty path's basename matches
  ``Pulumi.<stack>.yaml`` (i.e. ``Pulumi.dev.yaml``, ``Pulumi.prod.yaml``,
  etc.). Bare ``Pulumi.yaml`` (the project file) is excluded — `pulumi
  config set` never mutates it.

Best-effort: any internal failure (missing file, unparseable line, `git`
missing, etc.) is caught and turned into a silent pass. Refusing on
infra problems would be worse than the false-negative case.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from otto import state
from otto.config import CLAUDE_PROJECT_DIR
from otto.commands.complete import CompleteError


# Match a real `pulumi config set <arg>` invocation, not the literal substring
# inside a quoted argument to another command (e.g. `grep 'pulumi config set'`,
# `gh search issues "pulumi config set"`). The `\s+[^\s'"\x60]` tail requires
# whitespace plus a non-quote non-whitespace character — actual args have one
# (`pulumi config set k v`, `pulumi config set --secret k v`); quoted-substring
# matches don't (the next char is `"` or `'`).
_CONFIG_SET_RE = re.compile(r"\bpulumi\s+config\s+set\s+[^\s'\"`]")
_HELP_AFTER_CONFIG_SET_RE = re.compile(
    r"\bpulumi\s+config\s+set\s+(?:--help\b|-h\b)",
)
_STACK_YAML_RE = re.compile(r"^Pulumi\.[^.]+\.ya?ml$")


def _default_project_dir() -> Path:
    """Indirection so tests can monkey-patch the project dir without
    needing to thread `project_dir=` through every caller."""
    return CLAUDE_PROJECT_DIR


def check_pulumi_yaml_committed(
    *,
    num: int,
    state_snapshot: dict | None = None,
    project_dir: Path | None = None,
    session_filename: str | None = None,
) -> None:
    """Refuse `otto complete` if the active worker session ran `pulumi
    config set` and any `Pulumi.<stack>.yaml` is dirty in the worktree
    of that invocation's `cwd`.

    Parameters
    ----------
    num
        Issue number being completed. We look up the slot owning this
        issue via ``state.find_slot_by_issue_num``.
    state_snapshot
        Optional pre-loaded state dict (test convenience). Defaults to
        ``state.load()``.
    project_dir
        Optional override for the directory containing session JSONLs
        (test convenience). Defaults to ``CLAUDE_PROJECT_DIR``.
    session_filename
        Optional override for the session filename within ``project_dir``
        (test convenience). Defaults to
        ``f"{claude_session_uuid}.jsonl"``.

    Raises
    ------
    CompleteError
        With a multi-line message naming the dirty file(s) and showing
        suggested `git add`/`commit`/`push` commands.
    """
    if state_snapshot is None:
        state_snapshot = state.load()
    slot = state.find_slot_by_issue_num(state_snapshot, num)
    if slot is None:
        return  # No slot owns this issue → nothing to gate.

    active = state_snapshot["active_workers"][slot]
    sid = active.get("claude_session_uuid")
    if not sid:
        return  # No session UUID recorded → can't scan.

    base_dir = project_dir if project_dir is not None else _default_project_dir()
    name = session_filename if session_filename is not None else f"{sid}.jsonl"
    session_path = base_dir / name
    if not session_path.exists():
        return  # Worker re-spawn / pre-checkpoint → silent pass.

    cwds = _scan_config_set_cwds(session_path)
    if not cwds:
        return  # No `pulumi config set` invocation → nothing to gate.

    # Filter out false positives: a real `pulumi config set` invocation only
    # works inside a Pulumi project (a directory tree containing `Pulumi.yaml`).
    # Workers occasionally write the string `pulumi config set <args>` in
    # other contexts — Python `print()` strings, multi-line PR bodies, etc. —
    # whose cwd has no Pulumi project and so couldn't have mutated any
    # stack file. Drop those.
    cwds = {c for c in cwds if _has_pulumi_project(c)}
    if not cwds:
        return

    dirty: list[tuple[Path, list[str]]] = []
    seen_roots: set[Path] = set()
    for cwd in cwds:
        root = _git_toplevel(cwd)
        if root is None or root in seen_roots:
            continue
        seen_roots.add(root)
        rels = _dirty_stack_yamls(root)
        if rels:
            dirty.append((root, rels))

    if dirty:
        raise CompleteError(_format_refusal(dirty))


def _scan_config_set_cwds(session_path: Path) -> set[Path]:
    """Return the set of cwds where a Bash `pulumi config set` Bash
    tool_use ran in this session. Help-only invocations are excluded.

    Robust to malformed lines: a single bad JSON line is skipped.
    """
    cwds: set[Path] = set()
    try:
        with session_path.open() as f:
            lines = f.readlines()
    except OSError:
        return cwds
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            continue
        cwd = d.get("cwd")
        if not cwd:
            continue
        msg = d.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for c in content:
            if not isinstance(c, dict):
                continue
            if c.get("type") != "tool_use":
                continue
            if c.get("name") != "Bash":
                continue
            cmd = (c.get("input") or {}).get("command", "") or ""
            if not isinstance(cmd, str):
                continue
            if _CONFIG_SET_RE.search(cmd) and not _HELP_AFTER_CONFIG_SET_RE.search(cmd):
                cwds.add(Path(cwd))
    return cwds


def _has_pulumi_project(cwd: Path) -> bool:
    """True if `Pulumi.yaml` exists at `cwd` or any ancestor up to the
    filesystem root. `pulumi config set` walks up from cwd looking for
    this file; without it, the command would error before mutating
    anything. Used to filter out false-positive regex matches in
    cwds that aren't pulumi project directories."""
    if not cwd.exists():
        return False
    p = cwd.resolve()
    root = p.anchor or "/"
    while True:
        if (p / "Pulumi.yaml").exists() or (p / "Pulumi.yml").exists():
            return True
        if str(p) == root:
            return False
        parent = p.parent
        if parent == p:
            return False
        p = parent


def _git_toplevel(path: Path) -> Path | None:
    """Resolve the git worktree root for a given path. Returns None if
    the path isn't inside a git repo or `git` itself isn't available."""
    if not path.exists():
        return None
    try:
        out = subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return None
    return Path(out.decode().strip())


def _dirty_stack_yamls(root: Path) -> list[str]:
    """Return relative paths of dirty `Pulumi.<stack>.yaml` files in the
    given worktree root. Excludes bare `Pulumi.yaml`. Sorted for stable
    refusal-message ordering."""
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
        )
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        return []
    dirty: list[str] = []
    for line in out.decode().splitlines():
        if len(line) < 4:
            continue
        path_str = line[3:]
        # Renamed: "R  old -> new" — take the new path.
        if " -> " in path_str:
            path_str = path_str.split(" -> ", 1)[1]
        path_str = path_str.strip().strip('"')
        name = Path(path_str).name
        if _STACK_YAML_RE.match(name):
            dirty.append(path_str)
    return sorted(dirty)


def _format_refusal(dirty: list[tuple[Path, list[str]]]) -> str:
    """Build the multi-line refusal message. Groups the suggested
    `git add` / `git commit` / `git push` commands by worktree so a
    multi-worktree session produces a paste-ready block per worktree."""
    lines = [
        "Refusing `otto complete`: this session ran `pulumi config set` "
        "but the following Pulumi.<stack>.yaml file(s) are uncommitted. "
        "If we close the issue now, the next CI deploy will use the "
        "un-mutated YAML from main and the stack will drift "
        "(see workspace#625).",
        "",
    ]
    for root, rels in dirty:
        for rel in rels:
            lines.append(f"  • {root}/{rel}")
    lines.append("")
    lines.append("Commit and push first:")
    lines.append("")
    for root, rels in dirty:
        files = " ".join(rels)
        lines.append(f"  cd {root}")
        lines.append(f"  git add {files}")
        lines.append("  git commit -m 'chore(infra): commit pulumi stack config changes'")
        lines.append("  git push")
        lines.append("")
    lines.append("Then re-run `otto complete`.")
    return "\n".join(lines)
