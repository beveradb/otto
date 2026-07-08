**Context-rotation checkpoint request** — your context is at {{ctx_pct}}% ({{ctx_used}} / {{ctx_max}} tokens), above the {{threshold_pct}}% rotation threshold.

Stop your current step at the next safe boundary and write a checkpoint file BEFORE doing anything else. Do NOT continue the previous task — Otto will `/clear` and re-dispatch you with the checkpoint as your kickoff.

**File to write:** `{{checkpoint_path}}`
**Token (echo this back in the file verbatim):** `{{checkpoint_token}}`

Use the schema below. Be concise — bullets, not paragraphs. The resumed session reads this as ground truth and continues from there.

```markdown
# Checkpoint: slot {{slot}}, issue #{{issue_num}}

<!-- wfm-checkpoint-version: 1 -->
<!-- wfm-checkpoint-token: {{checkpoint_token}} -->

## Done

- Bullet list of completed substeps. Concise.

## Left

- Bullet list of remaining work, ordered by what to do next. Concrete.

## Decisions + rationale

- Each non-trivial decision made so far, with one-line rationale. The resumed session can act on these without re-deriving them.

## Open files / branches / PRs

- Worktree path:
- Branch name:
- PRs opened: (numbers + URLs)
- Files actively edited (relative to worktree): file1, file2, ...

## Blockers / open questions

- Anything escalated, awaiting the operator, or genuinely undecided.

## What NOT to redo

- Things the resumed session might be tempted to redo from scratch. Rabbit holes already explored. Avoid wasted re-investigation.
```

After writing the file, reply in chat with the single line `CHECKPOINT WRITTEN: {{checkpoint_path}}` so the manager pane has a clean human-readable signal. Then stop.
