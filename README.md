<p align="center">
  <img src="docs/assets/otto-logo.svg" width="640" alt="Otto — Coding Agent Orchestrator">
</p>

<p align="center">
  <em>Orchestrate a fleet of parallel <a href="https://claude.com/claude-code">Claude Code</a> workers to drain a GitHub&nbsp;backlog — autonomously.</em>
</p>

<p align="center">
  <a href="https://github.com/beveradb/otto/actions/workflows/ci.yml"><img src="https://github.com/beveradb/otto/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/deps-pyyaml-lightgrey" alt="Runtime deps: pyyaml only">
</p>

---

**Otto** is one coordinator with many arms. Point it at a GitHub repo whose issues are your backlog, and its daemon continuously picks the highest‑priority issue, hands it to an idle **worker pane** running Claude Code, and lets that worker take it end‑to‑end — plan, implement, test, open a PR, merge, and report done. A rules engine ticks every 60 seconds to dispatch new work, detect stuck or wedged panes, rotate workers that fill their context window, verify completions with an LLM judge, and escalate to a human **only** when a human is genuinely the only way forward.

The result is a self‑healing loop that drains your backlog while you're away — and asks for you only when it must.

> **Status: v0.1.** The config‑driven core (CLI + autonomous daemon + terminal‑pane backends) is here and runs on a laptop with nothing but `tmux`, `gh`, and `claude`. The web dashboard, cloud self‑host, and a few other pieces are on the [roadmap](#roadmap).

## How it works

<p align="center">
  <img src="docs/assets/architecture.svg" width="900" alt="Otto architecture">
</p>

Otto is a three‑layer system, designed so the cheapest layer that can handle a situation does:

1. **The daemon (mechanical).** A pure‑function rule engine. Each 60‑second tick loads the current state plus a snapshot of your GitHub issues and asks ~32 independent rules what to do: dispatch a backlog issue to an idle slot, detect a stuck/ghost/wedged pane, checkpoint‑and‑rotate a worker that's near its context limit, verify a finished session, close a validated issue, or surface a problem. No LLM required for the loop itself.
2. **The manager check‑in (LLM).** A periodic pass that reasons about the fleet the way a human lead would — is the backlog draining, is anything silently stalled — and nudges when the mechanical rules can't.
3. **The human (escalation only).** Otto contacts you when — and only when — your input is the single way forward (an ambiguous requirement, a risky change gated for review). Everything else it handles itself.

Workers themselves are just Claude Code sessions in terminal panes. Otto abstracts the pane behind a small backend interface with two implementations — **tmux** (for a server/VM) and **iTerm2** (for a laptop) — so the same orchestration runs in either place.

## Quickstart

On a machine with [`tmux`](https://github.com/tmux/tmux), the [`gh`](https://cli.github.com/) CLI (authenticated), and the [`claude`](https://claude.com/claude-code) CLI:

```bash
# 1. Install
pipx install git+https://github.com/beveradb/otto     # or: pip install git+https://github.com/beveradb/otto

# 2. Point Otto at your repo — drop an otto.yaml in your project root
cat > otto.yaml <<'YAML'
owner: your-github-user-or-org      # e.g. "acme" for github.com/acme/*
repos: [your-repo]                  # repos Otto dispatches work across
branch_model: trunk                 # merge straight to the default branch
worker_slots: [A, B, C]             # one Claude Code worker per slot
YAML

# 3. Provision the labels + pane layout, then start the loop
otto setup
otto daemon start

# Watch what it's doing
otto status
otto summary
```

Otto reads `otto.yaml` from the current directory (or wherever `$OTTO_CONFIG` points). Full reference: **[docs/configuration.md](docs/configuration.md)**.

## The issue lifecycle

Your GitHub issues *are* the state. Otto drives them through a small, legible label state‑machine (`otto:state:*`):

```mermaid
flowchart LR
  N["needs-triage"] -->|triage| B["backlog"]
  B -->|dispatch to a worker| P["in-progress"]
  P -->|PR merged + validated| D(["done → issue closed"])
  P -. blocked on a human .-> A["awaiting-input"]
  A -->|"/approve or answer"| P
  P -. blocked on another issue .-> G["gated"]
  G -->|dependency closes| B
  style D fill:#10231f,stroke:#1c8a7a,color:#7fe3d3
  style N fill:#1c2a49,stroke:#3a4a6f,color:#c7d0e2
```

Each task carries an **autonomy tier** that decides how far a worker may go on its own:

| Tier | Behaviour |
|---|---|
| `full` (default) | Worker merges its own green PR and closes the issue — no human gate. |
| `pr-review-required` | Worker pauses with the PR open until a human approves; auto‑parks if left waiting. |
| `plan-review-required` | Worker pauses after the plan PR, before implementing. |

## Configuration

Everything project‑specific lives in `otto.yaml` (only `owner` + `repos` are required):

| Field | Default | Purpose |
|---|---|---|
| `owner` | — | GitHub user/org that owns the repos |
| `repos` | — | Repos Otto dispatches work across |
| `default_branch` | `main` | The branch PRs target |
| `branch_model` | `trunk` | `trunk` (merge to default branch) — a staged `dev-first` model is on the roadmap |
| `assignees` | `[any]` | `otto:assignee:*` queues this deployment claims |
| `worker_slots` | `[A, B, C]` | One Claude Code worker per slot |
| `approve_authors` | `[]` | GitHub logins whose `/approve` resumes gated work |
| `label_prefix` | `otto:` | Namespace for the labels Otto provisions |

Timing, thresholds, and kill‑switches are tunable at runtime via `OTTO_*` environment variables (read each tick — no restart needed). See **[docs/configuration.md](docs/configuration.md)** and **[docs/architecture.md](docs/architecture.md)**.

## Command surface

`otto <command>` — the everyday ones:

| Command | Does |
|---|---|
| `otto setup` | Provision GitHub labels + build the pane layout |
| `otto daemon start` | Run the autonomous loop |
| `otto status` / `otto summary` | See worker + backlog state |
| `otto task add` | File a backlog item |
| `otto dispatch` | Hand a specific issue to an idle worker |
| `otto complete` | (worker) report PR(s) landed / triage applied |
| `otto checkpoint` | Rotate a worker near its context limit |
| `otto tail` | Read a worker's live Claude transcript |

Run `otto --help` for the full set (dispatch, verify, escalate, hygiene, and more).

## Requirements

- **Python 3.11+** · runtime dependency: `pyyaml` only (everything else is the standard library).
- **System tools:** [`gh`](https://cli.github.com/) (authenticated to your org) and [`claude`](https://claude.com/claude-code) on `PATH`.
- **A pane backend:** `tmux` (server/VM) or iTerm2 (macOS laptop).

No cloud, database, or web service is required for the core loop.

## Roadmap

v0.1 ships the sanitized, config‑driven core. The full phased plan — through production‑grade parity and one‑command cloud self‑host — is in **[docs/ROADMAP.md](docs/ROADMAP.md)**. In brief:

- **Web dashboard** — live worker cards, browser terminal, and push notifications.
- **`dev-first` completion policy** — a staged `dev → main` release model alongside trunk, selectable per project.
- **Cloud self‑host** — a reference deployment (VM provisioning + systemd + tunnel) for running the fleet 24/7.
- **Claude Code integration** — ready‑made slash commands and a skill for driving Otto as a manager.

## Design notes

Otto began life as an internal tool and was extracted into this generic, dependency‑light package. A few principles it holds to:

- **The backlog is the database.** State lives in GitHub issues + labels; there's no separate store to keep in sync.
- **Mechanical first, LLM only when needed.** The 60s loop is deterministic pure functions; the model is invoked for judgment (triage, completion verification), not bookkeeping.
- **Escalate only when a human is the sole way forward.** Notifications are a last resort, not a running commentary.
- **Small, testable units.** The daemon is ~32 independent rule functions, each with its own tests.

## License

[MIT](LICENSE) © Andrew Beveridge
