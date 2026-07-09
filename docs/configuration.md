# Configuration

Otto is configured by a single **`otto.yaml`** file, plus optional `OTTO_*` environment variables for runtime tuning.

## Where Otto looks for `otto.yaml`

In order:

1. An explicit path passed in code (`load_project_config(path)`).
2. The `OTTO_CONFIG` environment variable.
3. `./otto.yaml` in the current directory.
4. Walking up the parent directories until one contains `otto.yaml`.

If none is found, Otto falls back to a built‑in generic default (trunk‑based, `otto:` label prefix, empty `owner`/`repos`) — enough to import the package, but you must set at least `owner` and `repos` to do anything useful.

## `otto.yaml` reference

Only `owner` and `repos` are required; everything else has a sensible default. Unset keys inherit the default (partial configs are fine).

```yaml
# Otto project config.
owner: acme                 # (required) GitHub user/org — github.com/acme/*
repos: [web, api]           # (required) repos Otto dispatches work across

default_branch: main        # branch PRs target (default: main)
branch_model: trunk         # trunk = merge straight to default_branch (default)
                            #   ("dev-first" staged model is on the roadmap)

assignees: [any]            # otto:assignee:* queues this deployment claims (default: [any])
worker_slots: [A, B, C]     # one Claude Code worker per slot (default: A,B,C)
claimers: []                # external actors that can claim an issue off the queue
approve_authors: []         # GitHub logins whose `/approve` resumes gated work
label_prefix: "otto:"       # namespace for the labels Otto provisions (default: otto:)

workspace_root: null        # optional: absolute path to your repo checkout root
                            #   (else derived from OTTO_WORKSPACE_ROOT / the OS user)

profile: starter            # optional: base config on a named profile (see below)
vars:                       # project {{TOKEN}} values filled into worker prompts
  PROJECT_NAME: Acme
  APP_URL: https://acme.com
  DEV_URL: https://dev.acme.com
  TEST_COMMAND: make test
  DEPLOY_STEP: make deploy
  REPOS: web
```

| Field | Type | Default | Purpose |
|---|---|---|---|
| `owner` | string | `""` | GitHub user/org that owns the repos. **Required.** |
| `repos` | list | `[]` | Repos Otto dispatches work across. **Required.** |
| `default_branch` | string | `main` | Branch that PRs target and that "done" is measured against. |
| `branch_model` | `trunk` \| `dev-first` | `trunk` | Completion policy. `trunk` merges to `default_branch`; `dev-first` (roadmap) adds a staged `dev → main` gate. |
| `assignees` | list | `[any]` | Which `otto:assignee:*` queues this deployment picks up. |
| `worker_slots` | list | `[A, B, C]` | Pane slots; one Claude Code worker each. |
| `claimers` | list | `[]` | Canonical `otto:claimed-by:*` values (an issue claimed by an external actor is hidden from dispatch). |
| `approve_authors` | list | `[]` | GitHub logins whose `/approve` comment resumes a review‑gated worker. |
| `label_prefix` | string | `otto:` | Prefix for every label Otto provisions and reads. An org adopting Otto onto an existing label scheme can override this. |
| `workspace_root` | string \| null | `null` | Where your repo(s) are checked out. Falls back to `OTTO_WORKSPACE_ROOT`, then `/home/<user>/workspace`. |
| `profile` | string | — | Name of a profile to base this config on (see below). `OTTO_PROFILE` overrides it. |
| `vars` | map | `{}` | Project `{{TOKEN}}` values substituted into the worker/triage prompts (see below). |

## Project vars & profiles

The worker and triage prompts Otto dispatches are generic templates with
`{{TOKEN}}` placeholders. Runtime values (`{{issue_num}}`, `{{slot}}`, the issue
brief, …) are filled per dispatch. **Project** values — your app URL, test
command, project name — come from the **`vars:` map**.

### `vars:` — project token substitution

Any `{{UPPER_TOKEN}}` in a prompt is replaced by `vars[TOKEN]`. The prompt
skeleton ships with six recommended keys, but the map is free‑form — add any
token your own prompt overrides reference, with **zero code changes**:

| Token | Fills |
|---|---|
| `PROJECT_NAME` | The project name in the worker's self‑description. |
| `APP_URL` | Your production app URL (smoke tests, evidence). |
| `DEV_URL` | Your dev/staging URL (dev‑first verification). |
| `TEST_COMMAND` | The command that runs your test suite. |
| `DEPLOY_STEP` | The command that deploys your change. |
| `REPOS` | A human‑readable hint of the repo(s) `/start` operates on. |

**Fail‑loud:** if a dispatched prompt still contains an unresolved `{{TOKEN}}`
after substitution, the dispatch is **aborted** (the slot is released) rather
than sending a corrupt kickoff. Set every token your templates use.

### Profiles

A **profile** is a reusable, named bundle of config + prompt overrides:

```
profiles/
  <name>/
    otto.yaml            # a config fragment (typically a vars: block)
    templates/           # optional prompt overrides
      worker-kickoff.md
```

- **Select** a profile with `profile: <name>` in your `otto.yaml`, or the
  `OTTO_PROFILE` environment variable (env wins).
- **Resolution:** a `profiles/<name>/` next to your `otto.yaml` wins over
  Otto's bundled profiles (e.g. `starter`).
- **Precedence** (low → high): built‑in defaults **<** the profile fragment
  **<** your `otto.yaml`. The `vars:` map is **deep‑merged per key**, so you can
  base on a profile and override a single value.
- **Template overrides:** if a profile provides `templates/worker-kickoff.md`
  (etc.), it replaces the shipped one. Keep the autonomy anchors
  (`{{plan_review_block}}`, `{{pr_review_block}}`,
  `{{plan_pr_merge_instruction}}`) if you override `worker-kickoff.md`, or a
  review‑gated worker loses its stop instructions.

### Adopting Otto in your project

1. Copy the bundled `starter` profile as a starting point, or add
   `profiles/<yourproject>/otto.yaml` with your `vars:`.
2. Set `profile: <yourproject>` (or `OTTO_PROFILE`) — or just put a `vars:`
   block straight in your `otto.yaml` if you don't need a reusable bundle.
3. Override individual values in your top‑level `otto.yaml` as needed.
4. Dispatch a task and confirm the worker kickoff reads with your URLs and
   commands (and no literal `{{…}}`).

Worked example — `OTTO_PROFILE=starter` supplies generic `example.com` values so
you can see a fully‑rendered kickoff before authoring your own.

## Completion policy (`branch_model`)

`branch_model` selects how a task reaches **done** — Otto ships two policies:

- **`trunk`** (default): merging a PR to the default branch **is** the terminal
  state. GitHub's native `Closes #N` auto-closes the tracking issue on merge.
  There is no separate validation or release step — `otto validate` is a no-op
  and the daemon's close-on-dev-merge backstop is off.
- **`dev-first`**: work merges to a staging/integration branch first, and that
  merge is **not** terminal. A worker runs `otto validate <issue> --evidence
  "…"` to mark the change verified-in-dev; the tracking issue then closes (the
  daemon's `close_on_dev_merge` backstop closes it once the dev-merged PRs land
  and the dev-validated marker is present). A production release (`dev → main`)
  is a **separate, human-gated step the daemon never triggers**.

```yaml
branch_model: dev-first   # or: trunk (the default)
```

Switching `branch_model` changes real behaviour: under `trunk` the
`close_on_dev_merge` daemon rule is skipped and `otto validate` no-ops; under
`dev-first` both are active.

## Optional features & extras

The core install is **`pyyaml`-only** — every heavy dependency is imported
lazily, so `pip install otto-orchestrator` gives you the CLI + daemon with no
other requirements. Opt into a feature by installing its extra; each feature
**fails soft** (logs and degrades) when its dependency or credentials are
absent, so a partial install never crashes the core.

```bash
pip install "otto-orchestrator[notify]"         # web-push notifications
pip install "otto-orchestrator[github-app]"     # GitHub App bot auth
pip install "otto-orchestrator[control-plane]"  # multi-VM control plane
pip install "otto-orchestrator[full]"           # everything
```

| Feature | Extra | Enable via | Fails soft to |
|---|---|---|---|
| Web-push notifications | `notify` (`pywebpush`, `cryptography`) | `OTTO_WEB_PUSH_VAPID_PRIVATE_KEY_PATH`, `OTTO_WEB_PUSH_VAPID_SUBJECT`; kill-switch `OTTO_WEB_PUSH_DISABLED=1` | `otto push` records a `fanout-failed` audit entry and continues — the push action never raises. (Discord alerts use stdlib `urllib`, no extra.) |
| GitHub App bot auth | `github-app` (`pyjwt`, `cryptography`, `requests`) | `OTTO_BOT_APP_ID` + `OTTO_BOT_PRIVATE_KEY` (or `OTTO_BOT_PRIVATE_KEY_PATH`) | Personal-access-token (PAT) auth — when the App is unconfigured or the deps are absent, GitHub calls transparently fall back to your `GH_TOKEN`. |
| Multi-VM control plane | `control-plane` (`requests`) | `OTTO_CONTROL_URL` | A no-op / documented safe defaults — an unset URL or a missing `requests` behaves like an unreachable control plane. |
| LLM completion verify | — (uses the `claude` CLI) | on by default; kill-switch `OTTO_VERIFY_DISABLE=1` (+ `OTTO_VERIFY_*` tunables) | The Stop hook transitions the slot directly without the LLM check. |

## The label taxonomy

Otto provisions and drives a small set of namespaced GitHub labels (prefix from `label_prefix`, default `otto:`):

- **`otto:state:*`** — `needs-triage`, `triaging`, `triage-blocked`, `backlog`, `in-progress`, `awaiting-input`, `gated`, `done`.
- **`otto:priority:*`** — task priority, used to pick the top of the queue.
- **`otto:autonomy:*`** — `full` (default), `pr-review-required`, `plan-review-required`. Most‑restrictive wins if several are present.
- **`otto:assignee:*`** — which deployment/queue owns an issue (`any` is the shared queue).
- **`otto:claimed-by:*`** — an external actor has claimed the issue; hidden from dispatch.

`otto setup` creates these for you.

## Runtime tuning: `OTTO_*` environment variables

Behavioural knobs are read **each tick**, so you can change them without restarting the daemon. A representative set (see `otto/config.py` and `otto/context.py` for the full list):

| Variable | Default | Effect |
|---|---|---|
| `OTTO_CONFIG` | — | Explicit path to `otto.yaml`. |
| `OTTO_PROFILE` | (config) | Active profile name (overrides the `profile:` key). |
| `OTTO_RUNTIME_DIR` | `<pkg>/runtime` | Where state, logs, and transcripts live. |
| `OTTO_ENGINEER_NAME` | `$USER` → `operator` | Operator/engineer identity. |
| `OTTO_WORKSPACE_ROOT` | derived | Repo checkout root (overrides `workspace_root`). |
| `OTTO_DAEMON_TICK_SECONDS` | `60` | Loop cadence. |
| `OTTO_DAEMON_STUCK_MINUTES` | `30` | When a running worker is considered stuck. |
| `OTTO_DAEMON_DISPATCH_ENABLED` | `true` | Master switch for auto‑dispatch. |
| `OTTO_DAEMON_TRIAGE_ENABLED` | `true` | Master switch for auto‑triage. |
| `OTTO_APPROVE_AUTHORS` | (config) | Comma‑separated approver logins (overrides `approve_authors`). |
| `OTTO_VERIFY_DISABLE` | unset | Set `1` to skip the LLM completion‑verify judge. |
| `OTTO_WEB_PUSH_DISABLED` | unset | Set `1` to disable push notifications. |
| `OTTO_BOT_APP_ID` | — | Numeric ID of your GitHub App, if you use App‑based auth. |

## LLM and notification features (optional)

The core loop needs no LLM. A few daemon features do call a model or an external service, and each fails soft (skips) if unconfigured and has a kill‑switch:

- **Completion verification** — an LLM judge sanity‑checks a finished session (`OTTO_VERIFY_DISABLE=1` to skip).
- **Auto‑triage** — turns raw `needs-triage` issues into structured backlog items (`OTTO_DAEMON_TRIAGE_ENABLED=false` to skip).
- **Notifications** — Web Push / Discord for escalations (`OTTO_WEB_PUSH_DISABLED=1` to disable).

These require an Anthropic API key (for the LLM features) and the relevant service credentials, supplied via the environment — never committed.
