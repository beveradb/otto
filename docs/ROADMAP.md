# Otto Roadmap

Otto v0.1 ships a sanitized, config‑driven **core**: the CLI, the autonomous daemon (a pure‑function rule engine), and the tmux/iTerm2 pane backends — runnable on a laptop with `tmux` + `gh` + `claude`, no cloud. This roadmap takes Otto from that core to two north‑star goals:

1. **Production‑grade parity** — enough functionality, configurability, and test confidence to trust Otto running a real project's backlog *unattended*. (Otto was extracted from a mature internal orchestrator; the goal is to reach — and generalise — that capability in the open.)
2. **One‑command self‑host** — stand up an Otto deployment on a fresh cloud VM for *any* project, driven from config, running the fleet 24/7 with remote access.

Each phase below is independently valuable and mergeable. A phase here is a **scope‑level plan** — the goal, what it covers, the approach, and the exit criteria. When a phase is picked up, its detailed implementation plan is written at that point (bite‑sized, test‑driven) and executed task‑by‑task.

## Phases at a glance

| # | Phase | Delivers | Depends on |
|---|---|---|---|
| 4 | **Configurable prompts & profiles** | Prompts render project‑specific values from config; a "profile" bundles config + prompt overrides | core |
| 5 | **Pluggable completion policies** | `branch_model` actually changes the lifecycle — `trunk` **and** a staged `dev-first` model | core |
| 6 | **Optional integrations & extras** | Heavy/optional features (web‑push, Discord, GitHub App, LLM verify/triage) install cleanly via extras and fail soft | core |
| 7 | **Web dashboard** | The FastAPI ops UI — live worker cards, browser terminal, push | 6 |
| 8 | **Cloud reference deployment** | One documented path to run Otto 24/7 on a fresh cloud VM from config | 4, 6, (7) |
| 9 | **Claude Code manager integration** | `otto-*` slash commands + a manager skill to drive a deployment | core |
| 10 | **Hardening, test confidence & release** | Coverage of the new surfaces, e2e loop test, `docs/` sanitization gate, PyPI release | 4–9 |

Two ordering notes:
- **Fastest path to a live cloud deployment:** 4 → 6 → 8 (with 7 and 9 close behind for a full experience).
- **Fastest path to full internal‑tool parity:** 4 → 5 → 6 → 9 → 10.

---

## Phase 4 — Configurable prompts & profiles

**Goal.** Make the worker/triage prompts genuinely project‑configurable. Today the generic prompt skeleton (`templates/`) uses explicit `{{PLACEHOLDER}}` tokens (`{{APP_URL}}`, `{{TEST_COMMAND}}`, `{{PROJECT_NAME}}`, `{{REPOS}}`, …) that render **literally** — a human must edit them. This phase wires them to config and introduces reusable **profiles**.

**Scope.**
- Substitute `{{PLACEHOLDER}}` tokens at kickoff/triage render time from `otto.yaml` (+ the active profile).
- A **profile** = a named bundle under `profiles/<name>/`: an `otto.yaml` fragment plus optional prompt overrides. Add `profile:` selection (config key + `OTTO_PROFILE` env), and profile‑over‑default merge.
- Ship a generic `starter` profile; document "authoring a profile for your project."
- Add config fields for the substituted values (app/dev URLs, test/deploy commands, project name) — or a free‑form `vars:` map.

**Approach.** Extend `project_config.py` to resolve + merge a profile; add a small renderer that fills tokens when the daemon/CLI builds a kickoff. Keep the shipped skeleton project‑neutral.

**Exit criteria.** A worker dispatched under profile X receives X's URLs/commands/mandate; unit tests for token substitution + profile merge; no unresolved `{{…}}` reaches a dispatched prompt; an "adopting Otto" doc exists.

---

## Phase 5 — Pluggable completion policies

**Goal.** Make `branch_model` change real behaviour. v0.1 defaults to `trunk` (merge to the default branch = done). Add a staged **`dev-first`** model (work merges to a staging branch first; a `dev → main` release is a separate gated step) as a selectable policy.

**Scope.**
- Extract "what does *done* mean and how does an issue close" into a **completion‑policy** abstraction.
- Implement `trunk` and `dev-first`. Under `dev-first`: the dev‑validation marker (`otto validate`), the "merged‑to‑dev vs validated‑in‑dev vs released" distinction, and the close‑on‑dev‑merge behaviour become policy‑driven rather than hardcoded.
- Config selects the policy; the terminal state is policy‑defined.

**Approach.** A `CompletionPolicy` interface consumed by the completion command + the relevant daemon rules (the close/validate/terminal‑state logic), with two implementations. Preserve the generic label mechanism.

**Exit criteria.** Switching `branch_model` in config demonstrably changes the lifecycle; tests for both policies; the completion rules read the policy, not a fixed branch name.

---

## Phase 6 — Optional integrations & dependency extras

**Goal.** Keep the core install `pyyaml`‑only while letting a full deployment opt into the heavier features cleanly.

**Scope.**
- Make the module‑scope heavy imports (`requests`, `cryptography`, `pywebpush`, `jwt` in the notification/GitHub‑App/control‑plane modules) **lazy**, so importing the core never requires them.
- Define `pip` extras: `otto[notify]` (web‑push/Discord), `otto[github-app]`, `otto[daemon]`/`otto[full]`.
- Every optional feature **fails soft** when unconfigured and has a kill‑switch (`OTTO_VERIFY_DISABLE`, `OTTO_WEB_PUSH_DISABLED`, …). Genericise any remaining service‑specific coupling (e.g. an external error‑monitor integration).

**Approach.** Lazy imports inside the functions that use them; guard on availability + config; document the extras matrix.

**Exit criteria.** `pip install otto-orchestrator` runs the core with `pyyaml` only; `[full]` enables everything; each feature degrades gracefully when its deps/creds are absent; tests cover the fail‑soft paths.

---

## Phase 7 — Web dashboard

**Goal.** A local ops dashboard for a running deployment.

**Scope.** Port the FastAPI UI: live worker cards with pane capture, SSE activity/transcript streams, an in‑browser terminal (xterm over a PTY bridge), an optional headed‑browser viewer (noVNC), system metrics, and Web Push / PWA notifications. Add an `otto web` command; ship behind the `[web]` extra. Genericise all bindings and branding.

**Approach.** Lift the existing FastAPI app, replace project‑specific bits with config, bind to localhost by default (remote access is Phase 8's tunnel).

**Exit criteria.** `otto web` serves a working dashboard for any deployment; generic theme; a route/smoke test; documented.

---

## Phase 8 — Cloud reference deployment

**Goal.** The self‑host north star: from a clean cloud project + an `otto.yaml` + a deploy config, stand up Otto running 24/7 on a VM, with remote access — via one documented path.

**Scope.**
- Genericise the VM provisioning (`install-vm.sh`) + the service units (systemd) into a **parameterised reference deployment**: every project‑ID / zone / domain / VM‑name / secret‑name literal becomes a `deploy.*` config value.
- Reintroduce the VM‑fleet commands excluded from v0.1 (`otto vm`, `vm-provision`, `remote-manager`), genericised.
- Provide the infrastructure as code (a reusable Pulumi/Terraform module) **or** a documented `gcloud` path, plus a per‑deployment config template.
- Remote access (a tunnel + SSO) and secrets management, documented with at least one concrete provider recipe (kept clearly separable so other clouds can be added).
- Self‑update on merge + a health/smoke check.

**Approach.** Treat the proven GCP + Cloudflare stack as the *reference* implementation, fully config‑driven — not a premature multi‑cloud abstraction. Everything the core needs must remain cloud‑agnostic; the cloud specifics live under `deploy/`.

**Exit criteria.** A documented run‑through provisions a fresh VM that boots, self‑recovers, and drains a configured backlog; a health check passes; the runbook is reproducible; no deployment secret is committed.

---

## Phase 9 — Claude Code manager integration

**Goal.** Drive an Otto deployment the way a human lead would, from Claude Code.

**Scope.** Genericise the manager‑facing slash commands (`otto-check-in` — the periodic manager loop, `otto-monitor`, `otto-review`, `otto-status`, `otto-add-task`, `otto-handoff`, `otto-setup`) and the manager **skill** (the three‑layer mental model). Ship them as installable `claude-code/` assets with docs on wiring them into `~/.claude/`.

**Exit criteria.** The documented manager workflow (periodic check‑in loop + monitoring) works against a deployment; commands are generic; installation is documented.

---

## Phase 10 — Hardening, test confidence & release

**Goal.** Enough confidence to trust Otto unattended on a real project, plus a proper public release.

**Scope.**
- Raise coverage on the genericised surfaces (config, profiles, completion policies, deploy).
- An **end‑to‑end loop test**: against a scratch GitHub repo, drive `file issue → dispatch → (stub) worker → complete → close` through the daemon.
- Extend the sanitization gate to scan `docs/` too; add lint + type‑checking to CI; widen the Python matrix.
- Cut a versioned release to **PyPI** as `otto-orchestrator` (CLI stays `otto`); add a CHANGELOG, semantic versioning, `CONTRIBUTING.md`, and issue/PR templates.

**Exit criteria.** A tagged `v1.0` on PyPI; CI green including the new suites; a documented contribution flow; the "run it on your own repo with confidence" bar met.

---

## Adopting Otto in an existing project

Once Phases 4–6 (and ideally 9) land, a project that has its *own* bespoke orchestration can migrate to consuming Otto as a dependency: install `otto-orchestrator`, express its specifics as a **private profile** (config + prompt overrides + any custom completion policy), migrate its labels/state, verify parity, and retire the bespoke copy. Upstream Otto improvements then flow downstream automatically. The "authoring a profile" docs (Phase 4) and the manager assets (Phase 9) are what make this a thin, maintainable adoption rather than a fork.
