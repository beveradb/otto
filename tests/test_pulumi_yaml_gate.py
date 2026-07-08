"""Tests for `otto complete`'s Pulumi.<stack>.yaml refusal gate (workspace#625).

The gate refuses `otto complete` when a worker session ran `pulumi config
set` and a matching `Pulumi.<stack>.yaml` is uncommitted in the worktree
that command ran from. Defence-in-depth against the caterer-sites
footgun (mutation on disk → CI deploys un-mutated YAML from main →
stack drifts).

All tests use `tmp_path` for the session JSONL location and a tmp git
repo for the dirty-status check — no real network, no real session
files.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from otto import state
from otto.commands import _pulumi_yaml_gate as gate
from otto.commands.complete import CompleteError


# --- helpers ----------------------------------------------------------------


def _write_session(path: Path, *, commands: list[tuple[str, str]]) -> None:
    """Write a minimal session JSONL with `commands` as Bash tool_use entries.

    Each tuple is ``(cwd, command_string)``. We render one JSONL line per
    command with the schema Claude Code actually emits (top-level ``cwd``,
    nested ``message.content[0]`` of type ``tool_use`` with ``name=Bash``
    and ``input.command``).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w") as f:
        for i, (cwd, cmd) in enumerate(commands):
            entry = {
                "type": "assistant",
                "cwd": cwd,
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": f"toolu_{i}",
                            "name": "Bash",
                            "input": {"command": cmd},
                        }
                    ],
                },
            }
            f.write(json.dumps(entry) + "\n")


def _init_git_repo(root: Path) -> None:
    """Initialise a tmp git repo with one initial commit so subsequent
    edits show as ``M`` (modified-tracked) rather than ``??`` (untracked)
    in `git status --porcelain`."""
    root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", str(root)], check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.email", "test@example.com"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "user.name", "Test"], check=True,
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "commit.gpgsign", "false"],
        check=True,
    )


def _commit_initial(root: Path, files: dict[str, str]) -> None:
    """Write `files` (relative path → content) and commit them as the
    repo's initial state."""
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "-q", "-m", "initial"], check=True,
    )


def _modify(root: Path, rel: str, content: str) -> None:
    """Modify a tracked file (so it shows as dirty in porcelain)."""
    (root / rel).write_text(content)


def _seed_active_worker(slot: str, *, num: int, session_uuid: str) -> None:
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid="UA", name=f"wfm-worker-{slot}")
    state.set_active_worker(
        s, slot,
        issue_num=num,
        issue_title="X",
        claude_session_uuid=session_uuid,
        kickoff_prompt_path=f"/tmp/k-{num}.md",
    )
    state.save(s)


# --- the four acceptance-criteria cases -------------------------------------


def test_clean_passes(tmp_path):
    """Clean state — no dirty Pulumi.*.yaml — passes even with config-set."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"),
         "pulumi config set foo bar"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    # No raise.
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_dirty_yaml_with_config_set_refuses(tmp_path):
    """The protective case: dirty stack file + config-set in session →
    `CompleteError` with file path in the message."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  foo: bar\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"),
         "pulumi config set --secret foo bar"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    with pytest.raises(CompleteError, match="Pulumi.prod.yaml"):
        gate.check_pulumi_yaml_committed(
            num=625, project_dir=tmp_path, session_filename="sess.jsonl",
        )


def test_dirty_yaml_without_config_set_passes(tmp_path):
    """Dirty stack file but no `pulumi config set` in session → worker
    didn't cause it; nothing for this gate to enforce."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  foo: bar\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo), "git status"),
        (str(repo / "infrastructure"), "pulumi preview"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_dirty_unrelated_file_passes(tmp_path):
    """Dirty README + config-set → gate is scoped to Pulumi.<stack>.yaml only."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "README.md": "# repo\n",
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo, "README.md", "# repo (edited)\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


# --- edge cases -------------------------------------------------------------


def test_help_invocation_does_not_count(tmp_path):
    """`pulumi config set --help` is a read-only invocation; gate must
    not treat it as a mutation signal."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {"infrastructure/Pulumi.prod.yaml": "config: {}\n"})
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  x: y\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set --help"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_no_session_jsonl_passes(tmp_path):
    """If the session JSONL doesn't exist on disk (worker re-spawn,
    pre-checkpoint state, etc.) the gate must silently pass — refusing
    on infra problems would block legitimate completions."""
    _seed_active_worker("A", num=625, session_uuid="missing-uuid")
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="missing-uuid.jsonl",
    )


def test_no_active_worker_passes(tmp_path):
    """When no slot owns the issue (manager completing on a worker's
    behalf without state representation), the gate has no session to
    scan — silent pass."""
    state.save(state.empty_state())
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="any.jsonl",
    )


def test_bare_pulumi_yaml_excluded(tmp_path):
    """`Pulumi.yaml` (the project file, not stack-config) is excluded
    from the gate — `pulumi config set` never mutates it, so a dirty
    `Pulumi.yaml` in the same session reflects intentional editing."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {"infrastructure/Pulumi.yaml": "name: stack\n"})
    _modify(repo, "infrastructure/Pulumi.yaml", "name: stack-renamed\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_refusal_message_contains_path_and_git_commands(tmp_path):
    """The refusal must name the dirty file by absolute path and show
    paste-ready `git add` / `git commit` / `git push` commands."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.dev.yaml": "config: {}\n",
    })
    _modify(repo, "infrastructure/Pulumi.dev.yaml", "config:\n  k: v\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    with pytest.raises(CompleteError) as exc:
        gate.check_pulumi_yaml_committed(
            num=625, project_dir=tmp_path, session_filename="sess.jsonl",
        )
    msg = str(exc.value)
    assert "Pulumi.dev.yaml" in msg
    assert "git add" in msg
    assert "git commit" in msg
    assert "git push" in msg
    # Refusal must name the worktree root so `cd` block is paste-ready.
    assert str(repo) in msg


def test_config_set_in_unrelated_worktree_does_not_gate_other_worktrees(tmp_path):
    """If the worker ran `pulumi config set` in worktree A (clean) and
    happens to have an unrelated dirty `Pulumi.prod.yaml` in worktree B,
    the gate refuses on B only if the worker also ran config-set in B.
    Otherwise B is out of scope (worker didn't mutate it via this
    invocation)."""
    repo_a = tmp_path / "wt-a"
    repo_b = tmp_path / "wt-b"
    _init_git_repo(repo_a)
    _commit_initial(repo_a, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _init_git_repo(repo_b)
    _commit_initial(repo_b, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo_b, "infrastructure/Pulumi.prod.yaml", "config:\n  k: v\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo_a / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    # Repo A is clean and is where config-set ran → no refusal.
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_quoted_substring_does_not_count(tmp_path):
    """Workers grep / search for the literal string `pulumi config set` in
    log files, GH search queries, and PR-body prose. Those quoted-substring
    matches must NOT trigger the gate — they're searching for the string,
    not invoking the command."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  k: v\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "grep -rn 'pulumi config set' ."),
        (str(repo / "infrastructure"),
         'gh search issues "pulumi config set" --limit 5'),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    # Gate must NOT fire — those are search/grep invocations, not real ones.
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_pulumi_project_filter_drops_false_positive_cwds(tmp_path):
    """Even if the regex matches a string that looks like a real
    invocation, a cwd that isn't inside a Pulumi project (no `Pulumi.yaml`
    at or above the cwd) must be dropped. `pulumi config set` would
    error out before mutating anything in such a directory."""
    repo = tmp_path / "wt"
    _init_git_repo(repo)
    # Repo has dirty Pulumi.prod.yaml but NO Pulumi.yaml — so this is not a
    # valid Pulumi project tree. Even though the regex matches the command,
    # the cwd-filter must drop it.
    _commit_initial(repo, {"infrastructure/Pulumi.prod.yaml": "config: {}\n"})
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  k: v\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")
    # Gate must NOT fire — cwd has no Pulumi.yaml ancestor.
    gate.check_pulumi_yaml_committed(
        num=625, project_dir=tmp_path, session_filename="sess.jsonl",
    )


def test_complete_calls_gate_and_propagates_refusal(tmp_path, monkeypatch):
    """Integration: `otto complete` invokes the gate before any GH
    mutation and surfaces its `CompleteError`. Failure to wire the gate
    in at this layer means the four-case test set above passes in
    isolation but the production `otto complete` flow stays
    un-protected."""
    from otto.commands import complete
    from otto import gh

    repo = tmp_path / "wt"
    _init_git_repo(repo)
    _commit_initial(repo, {
        "infrastructure/Pulumi.yaml": "name: stack\n",
        "infrastructure/Pulumi.prod.yaml": "config: {}\n",
    })
    _modify(repo, "infrastructure/Pulumi.prod.yaml", "config:\n  k: v\n")

    session = tmp_path / "sess.jsonl"
    _write_session(session, commands=[
        (str(repo / "infrastructure"), "pulumi config set k v"),
    ])

    _seed_active_worker("A", num=625, session_uuid="sess")

    # gh stubs — these must NEVER be reached if the gate fires first.
    edits: list = []
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "X",
        "body": "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n",
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}],
    })
    monkeypatch.setattr(gh, "issue_edit", lambda *a, **kw: edits.append(kw))
    monkeypatch.setattr(gh, "issue_close", lambda *a, **kw: edits.append(("close", kw)))

    # Point the gate at our tmp project_dir + session filename.
    from otto.commands import _pulumi_yaml_gate
    monkeypatch.setattr(_pulumi_yaml_gate, "_default_project_dir", lambda: tmp_path)

    with pytest.raises(CompleteError, match="Pulumi.prod.yaml"):
        complete.complete(
            num=625, prs={"workspace": "acme/workspace#999"},
            by_pane="A",
        )

    # Critical post-condition: NO gh mutations happened.
    assert edits == []
