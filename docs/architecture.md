# Architecture

<p align="center">
  <img src="assets/architecture.svg" width="900" alt="Otto architecture">
</p>

Otto is a small, dependency‑light Python package. Its job is to keep a set of Claude Code workers busy against a GitHub backlog and to recover automatically when things go sideways. This doc explains the moving parts.

## The pieces

| Piece | Role |
|---|---|
| **CLI** (`otto/cli.py`) | ~30 subcommands (argparse). The operator and worker entry point, and the surface the daemon and Claude Code hooks call. |
| **Daemon** (`otto/daemon/`) | The autonomous loop: a pure‑function rule engine that ticks every 60 s. |
| **Backends** (`otto/backends/`) | Terminal‑pane abstraction — `tmux` (VM/server) and `iterm2` (macOS laptop). |
| **State** (`otto/state.py`) | The on‑disk registry of panes/slots and their status, plus concurrency control. |
| **Config** (`otto/project_config.py`, `otto/config.py`) | Loads `otto.yaml`; defines the label vocabulary and env‑var tunables. |
| **GitHub** (`otto/gh.py`, `otto/issue.py`, `otto/github_app.py`) | Issue/label/PR operations via the `gh` CLI (or a GitHub App). |
| **Prompts** (`templates/`) | The worker‑kickoff, resume, triage, and checkpoint prompt skeletons. |

## The daemon: a rule engine

The loop (`otto/daemon/tick.py`) is deliberately boring and deterministic. Each tick:

1. **Loads inputs** — the current `state.json` (which slots are idle/running/paused) and a snapshot of the GitHub issues (state, priority, autonomy, assignee labels).
2. **Asks every rule** — ~32 independent modules under `otto/daemon/rules/`, each a pure function with a `decide(...)` that returns actions (or nothing) given the inputs. Rules never mutate state directly; they *describe* what should happen.
3. **Applies the actions** — `otto/daemon/apply.py` executes the returned actions (send a kickoff to a pane, edit a label, post a comment, checkpoint a worker, …).

Because rules are pure functions of `(state, issues)`, each is trivially unit‑testable in isolation — which is why the suite has a test file per rule. A representative sample of what the rules cover:

- **`dispatch_to_idle`** — pick the top eligible issue and hand it to an idle slot.
- **`detect_stuck` / `detect_content_block` / `detect_pane_content_wedge`** — notice a worker that's hung, blocked on a modal, or wedged, and recover it.
- **`auto_checkpoint`** — a worker approaching its context‑window limit is checkpointed, `/clear`‑ed, and resumed from a summary (see [context rotation](#context-rotation)).
- **`close_on_dev_merge` / completion** — recognise a finished, validated task and close its issue.
- **`recover_stale_in_progress`** — reset an orphaned `in-progress` issue (worker died, no PR) back to the queue.
- **`pr_review_auto_release`** — auto‑park a review‑gated worker rather than wedging a slot indefinitely.

Master switches (`OTTO_DAEMON_DISPATCH_ENABLED`, `OTTO_DAEMON_TRIAGE_ENABLED`) and thresholds are read each tick, so behaviour is tunable live.

## Backends: panes without caring where

A worker is just a Claude Code session in a terminal pane. The daemon never talks to a terminal directly — it goes through the `PaneBackend` interface (`otto/backends/base.py`), which has two implementations:

- **`tmux`** — for a server or VM; drives panes via `tmux` commands.
- **`iterm2`** — for a macOS laptop; drives panes via AppleScript.

`detect_backend()` picks the right one automatically. Everything above the backend (dispatch, capture, checkpoint) is identical in both environments, so you can develop on a laptop and deploy on a VM unchanged.

## State and concurrency

Runtime state lives under `runtime/` (git‑ignored; relocatable via `OTTO_RUNTIME_DIR`):

- **`state.json`** — the slot/pane registry and status.
- **`log.jsonl`, `daemon.jsonl`** — structured activity logs.
- transcripts, checkpoints, and triage decisions.

`state.py` guards `state.json` with a file lock (`flock`) plus atomic write‑and‑rename, so the daemon, the CLI, and Claude Code hooks can all touch it concurrently without corruption. (There's a concurrent‑dispatch stress test for exactly this.)

## The task lifecycle

The backlog *is* the state — there's no separate database. An issue moves through `otto:state:*` labels (see [configuration](configuration.md#the-label-taxonomy)): `needs-triage → backlog → in-progress → done`, with side states `awaiting-input` (blocked on a human) and `gated` (blocked on another issue). A task's `otto:autonomy:*` label decides whether the worker merges on its own (`full`) or pauses for review (`pr-review-required` / `plan-review-required`).

**Terminal state** is *merged + validated + issue closed* — Otto never triggers a production release on its own; that stays a human decision.

## Context rotation

Long tasks fill a worker's context window. When a slot crosses a token threshold, the `auto_checkpoint` rule sends a checkpoint prompt (the worker writes a structured summary file), then `/clear`s the pane and re‑dispatches with a **resume kickoff** that reloads the checkpoint — so the task continues on a fresh context without losing its thread. Thresholds live in `otto/context.py` (`OTTO_CONTEXT_*`).

## Claude Code hook integration

Otto plugs into Claude Code's hooks to close the loop automatically:

- **Notification hook → `otto escalate-prompt`** — when a worker's Claude hits a permission/notification prompt, Otto captures the pane text, matches it against a **safe‑prompt catalog** (`templates/safe-prompts.yaml`), and either auto‑answers a known‑safe prompt in‑pane or escalates. Default is escalate; auto‑handling is opt‑in per pattern.
- **Stop hook → `otto worker-idle` → `otto verify-completion`** — when a worker's session ends, Otto transitions the slot to a cooling/pending‑verify state and runs the LLM judge to confirm the work is actually done before releasing the slot.

## What's not here (yet)

v0.1 is the orchestration core. The web dashboard, the cloud reference deployment (VM provisioning + systemd + tunnel), the `dev-first` completion policy, and the Claude Code manager slash‑commands/skill are on the [roadmap](../README.md#roadmap) and will land in this repo.
