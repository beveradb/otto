"""GitHub issue body parsing/serialization + label introspection."""
from __future__ import annotations

import re
from typing import Any

from otto.config import AUTONOMY_PRECEDENCE, LABEL_PREFIX, WORKSPACE_REPO

REPO_LINE_RE = re.compile(r"^- \[(?P<box>[ x])\] (?P<repo>[\w-]+) — (?P<rest>.+)$")
PR_PLACEHOLDER = "_PR will go here once opened_"
# workspace#906: when a worker passes `--pr R=skip`, the box is ticked with
# this rest text. Lets the bundle close cleanly even if some listed repos
# never produced a PR (e.g. design landed in workspace alone, no backend
# change actually needed).
SKIP_PLACEHOLDER = "_not applicable (no work in this repo)_"

# workspace#1221: the error-monitor stamps a hidden lifecycle marker into the
# issue body (see otto.discord_lifecycle). _split_sections drops all HTML
# comments and render_body only re-emits the wfm-tracking block, so without
# explicit preservation a parse_body -> render_body round-trip (e.g. `otto
# complete` ticking the Repos-affected box) silently deletes this marker —
# freezing the Discord alert at 🟡 In progress. Captured verbatim so
# discord_lifecycle's strict _MARKER_RE still matches after the round-trip.
_ALERT_MARKER_RE = re.compile(r"<!--\s*error-monitor-alert\b.*?-->", re.DOTALL)


def parse_body(body: str) -> dict[str, Any]:
    """Parse a canonical otto issue body into structured fields."""
    sections = _split_sections(body)
    repos: list[dict] = []
    for line in sections.get("Repos affected", "").splitlines():
        m = REPO_LINE_RE.match(line.strip())
        if not m:
            continue
        repo = m.group("repo")
        checked = m.group("box") == "x"
        rest = m.group("rest").strip()
        pr_url = None if rest == PR_PLACEHOLDER else rest
        repos.append({"name": repo, "checked": checked, "pr_url": pr_url})

    ac_lines = [
        line.lstrip("- ").strip()
        for line in sections.get("Acceptance criteria", "").splitlines()
        if line.strip().startswith("-")
    ]

    metadata = _parse_metadata_comment(body)

    alert_match = _ALERT_MARKER_RE.search(body or "")

    return {
        "repos": repos,
        "brief": sections.get("Brief", "").strip(),
        "acceptance_criteria": ac_lines,
        "notes": sections.get("Notes / context", "").strip(),
        "metadata": metadata,
        # Verbatim error-monitor lifecycle marker (workspace#1221), or None.
        # Round-tripped untouched so the Discord 🟡 → 🟢 PATCH keeps working.
        "alert_marker": alert_match.group(0) if alert_match else None,
    }


def _split_sections(body: str) -> dict[str, str]:
    """Split markdown body by `## ` headings, excluding HTML comments.

    When a heading appears more than once (e.g. an issue created via
    ``otto escalate`` whose brief content also contains a ``## Repos
    affected`` block), the **first non-empty** content for that heading
    wins. An empty first occurrence can be filled in by a later
    non-empty one, but a non-empty first occurrence is sticky —
    subsequent occurrences are dropped. See workspace#191.
    """
    sections: dict[str, str] = {}
    current = None
    buf: list[str] = []
    in_comment = False

    def flush() -> None:
        if current is None:
            return
        content = "\n".join(buf).strip()
        existing = sections.get(current)
        if existing is None or (not existing and content):
            sections[current] = content

    for line in body.splitlines():
        # Track entry/exit of HTML comment blocks
        if "<!--" in line:
            in_comment = True
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if line.startswith("## "):
            flush()
            current = line[3:].strip()
            buf = []
        elif current is None:
            continue
        else:
            buf.append(line)
    flush()
    return sections


def _parse_metadata_comment(body: str) -> dict[str, str]:
    m = re.search(r"<!--\s*wfm-tracking\s*\n(.*?)\n\s*-->", body, re.DOTALL)
    if not m:
        return {}
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    return meta


def render_body(parsed: dict[str, Any]) -> str:
    lines: list[str] = ["## Repos affected"]
    for r in parsed.get("repos", []):
        box = "x" if r["checked"] else " "
        rest = r["pr_url"] if r["pr_url"] else PR_PLACEHOLDER
        if r["pr_url"]:
            rest = r["pr_url"]
        else:
            rest = PR_PLACEHOLDER
        lines.append(f"- [{box}] {r['name']} — {rest}")
    lines.append("")
    lines.append("## Brief")
    lines.append(parsed.get("brief", "").strip() or "(no brief)")
    lines.append("")
    lines.append("## Acceptance criteria")
    for ac in parsed.get("acceptance_criteria", []):
        lines.append(f"- {ac}")
    lines.append("")
    lines.append("## Notes / context")
    lines.append(parsed.get("notes", "").strip())
    lines.append("")
    md = parsed.get("metadata", {})
    if md:
        lines.append("<!-- wfm-tracking")
        for k, v in md.items():
            lines.append(f"{k}: {v}")
        lines.append("-->")
    # Re-emit the error-monitor lifecycle marker verbatim (workspace#1221) so a
    # body round-trip never strips it out from under discord_lifecycle.
    alert_marker = parsed.get("alert_marker")
    if alert_marker:
        lines.append(alert_marker)
    return "\n".join(lines).rstrip() + "\n"


REPOS_SECTION_HEADING = "## Repos affected"


def has_repos_section(body: str) -> bool:
    """True if `body` already contains a `## Repos affected` heading.

    Cheap presence check used by `otto complete` to choose between the
    structured-body path (parse + render) and the surgical-inject path
    that preserves arbitrary user content (workspace#178).
    """
    for line in body.splitlines():
        if line.strip() == REPOS_SECTION_HEADING:
            return True
    return False


def inject_repos_section(
    body: str, *, repos: list[str], prs: dict[str, str | None],
) -> str:
    """Prepend a freshly rendered `## Repos affected` section to `body`.

    `repos` is the canonical repo list (from the issue's `wfm:repo:*`
    labels). For each repo present in `prs`:

    - non-None value → `[x] <repo> — <url>` (PR landed)
    - None → `[x] <repo> — _not applicable…_` (workspace#906: `--pr R=skip`)

    Repos not in `prs` are rendered as `[ ] <repo> — _PR will go here once
    opened_`.

    The original `body` is preserved verbatim below the new section — no
    parse/render cycle, so user-written sections (`## Problem`, `## Refs`,
    etc.) are untouched. Used by `otto complete` for issues filed outside
    the `otto task commit` flow (workspace#178).
    """
    lines = [REPOS_SECTION_HEADING]
    for repo in repos:
        if repo in prs:
            url = prs[repo]
            rest = SKIP_PLACEHOLDER if url is None else url
            lines.append(f"- [x] {repo} — {rest}")
        else:
            lines.append(f"- [ ] {repo} — {PR_PLACEHOLDER}")
    lines.append("")
    section = "\n".join(lines) + "\n"
    if not body:
        return section
    return section + "\n" + body.lstrip("\n")


def set_pr_for_repo(parsed: dict[str, Any], *, repo: str, pr_url: str) -> None:
    for r in parsed.get("repos", []):
        if r["name"] == repo:
            r["checked"] = True
            r["pr_url"] = pr_url
            return
    raise ValueError(f"repo {repo!r} not present in issue body")


def set_pr_skip(parsed: dict[str, Any], *, repo: str) -> None:
    """workspace#906: tick `repo`'s box with the skip placeholder.

    Equivalent of `set_pr_for_repo` but for the `--pr R=skip` case where
    the worker is declaring 'no PR will come for this repo'. Ticks the box
    so the bundle's `all_repos_checked()` accounting reaches True.
    """
    for r in parsed.get("repos", []):
        if r["name"] == repo:
            r["checked"] = True
            r["pr_url"] = SKIP_PLACEHOLDER
            return
    raise ValueError(f"repo {repo!r} not present in issue body")


def all_repos_checked(parsed: dict[str, Any]) -> bool:
    return all(r["checked"] for r in parsed.get("repos", [])) if parsed.get("repos") else False


def _label_value(labels: list[dict], namespace: str) -> str | None:
    prefix = f"{LABEL_PREFIX}{namespace}:"
    for lbl in labels:
        name = lbl.get("name", "")
        if name.startswith(prefix):
            return name[len(prefix):]
    return None


def get_state(labels: list[dict]) -> str | None:
    return _label_value(labels, "state")


def get_assignee(labels: list[dict]) -> str | None:
    return _label_value(labels, "assignee")


def get_priority(labels: list[dict]) -> str | None:
    return _label_value(labels, "priority")


def get_source(labels: list[dict]) -> str | None:
    return _label_value(labels, "source")


def get_autonomy(labels: list[dict]) -> str | None:
    """Return the per-task autonomy level (workspace#207).

    ``None`` when no ``wfm:autonomy:*`` label is present — callers that
    need a usable level should fall back to ``config.DEFAULT_AUTONOMY``.
    We deliberately don't normalise to ``"full"`` here so call sites can
    distinguish "no label set" from "explicitly set to full" if they ever
    need to (e.g. for UI hints).

    workspace#1044 — most-restrictive-wins precedence. When multiple
    ``wfm:autonomy:*`` labels coexist (cross-account thrash mode), return
    the one with the lowest index in ``AUTONOMY_PRECEDENCE``. This is the
    cross-account safety net: even if one engineer's daemon has not yet
    picked up the preservation fix in ``task.commit()`` and continues
    adding ``full`` on top of an existing ``pr-review-required``, workers
    dispatched after this rule lands always honour ``pr-review-required``.

    Unknown autonomy values (e.g. introduced by a future revision before
    this list updates) sort last so legitimate known levels always win.
    """
    found: list[str] = []
    prefix = f"{LABEL_PREFIX}autonomy:"
    for lbl in labels:
        name = lbl.get("name", "")
        if name.startswith(prefix):
            found.append(name[len(prefix):])
    if not found:
        return None
    if len(found) == 1:
        return found[0]

    def _rank(level: str) -> int:
        try:
            return AUTONOMY_PRECEDENCE.index(level)
        except ValueError:
            return len(AUTONOMY_PRECEDENCE)

    return min(found, key=_rank)


def get_repos(labels: list[dict]) -> list[str]:
    prefix = f"{LABEL_PREFIX}repo:"
    out = []
    for lbl in labels:
        name = lbl.get("name", "")
        if name.startswith(prefix):
            out.append(name[len(prefix):])
    return out


def get_last_triage_seen_comment(parsed: dict[str, Any]) -> str:
    """Return the daemon's last-seen comment marker for an awaiting-input issue.

    Stored in the issue body's `<!-- wfm-tracking -->` block as
    `last_triage_seen_comment: <ISO-8601 createdAt>`. Returns ``""``
    (epoch) when missing.

    Legacy migration (workspace#217): pre-fix the marker held an integer
    comment id. If we read an all-digits value we treat it as ``""`` so
    the next ISO comparison correctly flags any new comment as newer.
    Without this guard a stored int like ``"4332342225"`` would sort
    *higher* than any ISO date (``'4' > '2'`` byte-wise) and silently
    block re-triage forever.
    """
    raw = parsed.get("metadata", {}).get("last_triage_seen_comment", "")
    if not raw or raw.isdigit():
        return ""
    return raw


def set_last_triage_seen_comment(parsed: dict[str, Any], comment_marker: str) -> None:
    """Update the daemon's last-seen comment marker in the parsed body's metadata block."""
    parsed.setdefault("metadata", {})["last_triage_seen_comment"] = comment_marker


# Workspace#1229 — approve-marker accessors. Mirror the
# last_triage_seen_comment pair: per-channel dedup so the new
# redispatch_on_approve rule advances its own marker independent of
# re_triage. ISO-8601 createdAt as the comment identity, same as the
# settlement of workspace#217 for the triage marker.

def get_last_approve_seen_comment(parsed: dict[str, Any]) -> str:
    """Return the daemon's last-seen ``/approve`` comment marker, or ``""``
    when missing.

    Legacy migration guard mirrors workspace#217's int-id reasoning: a
    stored all-digits value is treated as ``""`` so any ISO marker
    correctly compares as newer.
    """
    raw = parsed.get("metadata", {}).get("last_approve_seen_comment", "")
    if not raw or raw.isdigit():
        return ""
    return raw


def set_last_approve_seen_comment(parsed: dict[str, Any], comment_marker: str) -> None:
    """Update the daemon's last-seen approve marker in the parsed body's metadata block."""
    parsed.setdefault("metadata", {})["last_approve_seen_comment"] = comment_marker


# Workspace#1229 — PR URL extraction. Used by the redispatch_on_approve
# rule to find PRs to scan for /approve. Two sources combined,
# deduplicated by (repo, num):
#   1. parse_body()'s repos[].pr_url field (set by the canonical
#      ``Repos affected`` section after a worker fills in a PR URL).
#   2. Free-text comment scan for the canonical
#      ``https://github.com/<owner>/<repo>/pull/<num>`` form
#      (workers post this when opening PRs even if they haven't called
#      ``otto task add-repo`` yet). The owner is sourced from the configured
#      workspace repo (otto.yaml).

_OWNER = WORKSPACE_REPO.split("/", 1)[0] if WORKSPACE_REPO else ""
_PR_URL_RE = re.compile(
    r"https://github\.com/" + re.escape(_OWNER) + r"/([\w-]+)/pull/(\d+)"
)


def extract_pr_urls(
    parsed: dict[str, Any],
    *,
    comments: list[dict] | None = None,
) -> list[tuple[str, int]]:
    """Return ``[(repo, pr_num), ...]`` extracted from the parsed body plus
    an optional list of comment dicts (each with a ``body`` field).

    Order: parsed-body PRs first (in their checklist order), then any
    additional PRs discovered in comments. Deduplicated by ``(repo, num)``.

    Only ``acme/<repo>`` URLs match — stray cross-org URLs
    are ignored to keep the scan tight.
    """
    seen: set[tuple[str, int]] = set()
    out: list[tuple[str, int]] = []

    for repo in parsed.get("repos", []):
        url = repo.get("pr_url") or ""
        m = _PR_URL_RE.search(url)
        if not m:
            continue
        key = (m.group(1), int(m.group(2)))
        if key in seen:
            continue
        seen.add(key)
        out.append(key)

    for c in comments or []:
        for m in _PR_URL_RE.finditer(c.get("body", "") or ""):
            key = (m.group(1), int(m.group(2)))
            if key in seen:
                continue
            seen.add(key)
            out.append(key)

    return out


# Workspace#290 — gating-marker helpers. The marker lives in the canonical
# wfm-tracking namespace as ``gating: #N`` and signals to ``re_triage.decide``
# that the issue must not be re-triaged while issue #N is still open.

_GATING_NUM_RE = re.compile(r"\d+")


def get_gating(parsed: dict[str, Any]) -> int | None:
    """Return the gating issue number, or ``None`` when no valid marker is set.

    Accepts the canonical ``#N`` form, the bare ``N`` form, and tolerates
    annotations after the number (``#196 (web infra)`` → 196). A malformed
    value falls through to ``None``: the rule then behaves as if no gating
    marker existed, which is the conservative default — a typo in one issue
    body must not crash the daemon tick or silently defer everything.
    """
    raw = parsed.get("metadata", {}).get("gating", "")
    if not raw:
        return None
    m = _GATING_NUM_RE.search(raw)
    if not m:
        return None
    return int(m.group(0))


def set_gating(parsed: dict[str, Any], gating_num: int) -> None:
    """Stamp ``gating: #<gating_num>`` into the parsed body's metadata block.

    Always writes the canonical ``#N`` form so visual scans of issue bodies
    are consistent regardless of how the marker was originally created
    (manager pane vs. CLI vs. hand-edit).
    """
    parsed.setdefault("metadata", {})["gating"] = f"#{gating_num}"


def clear_gating(parsed: dict[str, Any]) -> None:
    """Remove the gating marker; no-op when absent or metadata missing."""
    md = parsed.get("metadata")
    if md and "gating" in md:
        del md["gating"]
