import pytest

from otto import issue


CANONICAL_BODY = """## Repos affected
- [ ] backend — _PR will go here once opened_
- [ ] frontend — _PR will go here once opened_

## Brief
Fix the chat thing.

## Acceptance criteria
- A
- B

## Notes / context
None.

<!-- wfm-tracking
priority: p2
source: user
created_by: otto task add
-->
"""


def test_parse_body():
    parsed = issue.parse_body(CANONICAL_BODY)
    assert parsed["repos"] == [
        {"name": "backend", "checked": False, "pr_url": None},
        {"name": "frontend", "checked": False, "pr_url": None},
    ]
    assert parsed["brief"].strip() == "Fix the chat thing."
    assert parsed["acceptance_criteria"] == ["A", "B"]
    assert parsed["notes"].strip() == "None."
    assert parsed["metadata"]["priority"] == "p2"
    assert parsed["metadata"]["source"] == "user"


def test_parse_body_with_pr_url():
    body = """## Repos affected
- [x] backend — acme/backend#647
- [ ] frontend — _PR will go here once opened_

## Brief
X

## Acceptance criteria
- C

## Notes / context
N
"""
    parsed = issue.parse_body(body)
    assert parsed["repos"][0]["checked"] is True
    assert parsed["repos"][0]["pr_url"] == "acme/backend#647"
    assert parsed["repos"][1]["checked"] is False


def test_render_body_round_trip():
    parsed = issue.parse_body(CANONICAL_BODY)
    rendered = issue.render_body(parsed)
    reparsed = issue.parse_body(rendered)
    assert reparsed == parsed


def test_render_body_from_scratch():
    rendered = issue.render_body(
        {
            "repos": [{"name": "backend", "checked": False, "pr_url": None}],
            "brief": "Hi",
            "acceptance_criteria": ["A1", "A2"],
            "notes": "",
            "metadata": {"priority": "p1", "source": "user", "created_by": "otto task add"},
        }
    )
    assert "- [ ] backend — _PR will go here once opened_" in rendered
    assert "- A1" in rendered
    assert "priority: p1" in rendered


def test_set_pr_in_repo():
    parsed = issue.parse_body(CANONICAL_BODY)
    issue.set_pr_for_repo(parsed, repo="backend", pr_url="acme/backend#999")
    assert parsed["repos"][0]["checked"] is True
    assert parsed["repos"][0]["pr_url"] == "acme/backend#999"


def test_all_repos_checked():
    parsed = issue.parse_body(CANONICAL_BODY)
    assert issue.all_repos_checked(parsed) is False
    issue.set_pr_for_repo(parsed, repo="backend", pr_url="X#1")
    issue.set_pr_for_repo(parsed, repo="frontend", pr_url="Y#2")
    assert issue.all_repos_checked(parsed) is True


def test_label_extractors():
    labels = [
        {"name": "otto:state:backlog"},
        {"name": "otto:assignee:alice"},
        {"name": "otto:repo:backend"},
        {"name": "otto:repo:frontend"},
        {"name": "otto:priority:p1"},
        {"name": "otto:source:user"},
        {"name": "bug"},  # non-wfm
    ]
    assert issue.get_state(labels) == "backlog"
    assert issue.get_assignee(labels) == "alice"
    assert sorted(issue.get_repos(labels)) == ["backend", "frontend"]
    assert issue.get_priority(labels) == "p1"
    assert issue.get_source(labels) == "user"


def test_label_extractor_handles_missing():
    assert issue.get_state([]) is None
    assert issue.get_assignee([]) is None
    assert issue.get_repos([]) == []


def test_get_autonomy_returns_level_value():
    """workspace#207: get_autonomy mirrors get_priority's shape."""
    labels = [
        {"name": "otto:state:backlog"},
        {"name": "otto:autonomy:pr-review-required"},
    ]
    assert issue.get_autonomy(labels) == "pr-review-required"


def test_get_autonomy_returns_none_when_unset():
    """workspace#207: missing autonomy label yields None — callers fall back
    to ``DEFAULT_AUTONOMY``. Returning None (not 'full') lets the UI / future
    logic distinguish "not yet set" from "explicitly set to full"."""
    labels = [
        {"name": "otto:state:backlog"},
        {"name": "otto:priority:p2"},
    ]
    assert issue.get_autonomy(labels) is None
    assert issue.get_autonomy([]) is None


# workspace#1044 — most-restrictive-wins precedence across the
# ``otto:autonomy:*`` namespace. The motivating incident: cross-account
# triage thrash leaves issues #955 and #959 carrying BOTH
# ``otto:autonomy:full`` and ``otto:autonomy:pr-review-required``
# simultaneously. Before this rule, ``get_autonomy`` returned the first
# label seen in iteration order (alphabetically ``full`` < ``pr-review-required``),
# silently flipping the effective level to the most permissive. The
# precedence rule turns that into a safety net — workers always honour
# the safest interpretation even if one engineer's daemon writes the
# wrong label.
def test_get_autonomy_multiple_labels_returns_most_restrictive_pr_over_full():
    """``pr-review-required`` beats ``full`` (the actual #955/#959 mode)."""
    labels = [
        {"name": "otto:state:backlog"},
        {"name": "otto:autonomy:full"},
        {"name": "otto:autonomy:pr-review-required"},
    ]
    assert issue.get_autonomy(labels) == "pr-review-required"


def test_get_autonomy_multiple_labels_returns_most_restrictive_plan_over_pr():
    """``plan-review-required`` beats ``pr-review-required``."""
    labels = [
        {"name": "otto:autonomy:pr-review-required"},
        {"name": "otto:autonomy:plan-review-required"},
    ]
    assert issue.get_autonomy(labels) == "plan-review-required"


def test_get_autonomy_multiple_labels_plan_beats_everything():
    """All three coexisting: ``plan-review-required`` wins."""
    labels = [
        {"name": "otto:autonomy:full"},
        {"name": "otto:autonomy:pr-review-required"},
        {"name": "otto:autonomy:plan-review-required"},
    ]
    assert issue.get_autonomy(labels) == "plan-review-required"


def test_get_autonomy_label_order_does_not_affect_precedence():
    """Reverse the label list — same answer. Precedence is purely on level."""
    forward = [
        {"name": "otto:autonomy:full"},
        {"name": "otto:autonomy:pr-review-required"},
    ]
    reverse = [
        {"name": "otto:autonomy:pr-review-required"},
        {"name": "otto:autonomy:full"},
    ]
    assert issue.get_autonomy(forward) == issue.get_autonomy(reverse) == "pr-review-required"


def test_get_autonomy_unknown_level_sorts_after_known_levels():
    """A future revision could add an autonomy level before AUTONOMY_PRECEDENCE
    updates. Unknown level loses to any known level so legitimate values still win."""
    labels = [
        {"name": "otto:autonomy:full"},
        {"name": "otto:autonomy:some-future-level"},
    ]
    assert issue.get_autonomy(labels) == "full"


# workspace#191: when an issue body has duplicate `## Heading` blocks,
# `_split_sections` used to overwrite the first occurrence's content via dict
# assignment. The first canonical `## Repos affected` (auto-prepended by
# `otto escalate` or `inject_repos_section`) was silently lost when the brief
# content also contained a `## Repos affected` heading.
def test_parse_body_duplicate_repos_affected_first_canonical_wins():
    """First (canonical) `## Repos affected` survives a plain-bullet duplicate.

    Reproduces the workspace#185 failure: `otto escalate` prepended the
    canonical checkbox section, but the worker's brief body also contained a
    `## Repos affected` block with plain bullets (`- workspace`). Old behavior:
    second overwrites first, REPO_LINE_RE fails to match, repos list is `[]`.
    New behavior: first non-empty section wins.
    """
    body = """## Repos affected
- [ ] workspace — _PR will go here once opened_

## Brief
Some brief text that mentions repos affected as a heading too:

## Repos affected

- workspace
"""
    parsed = issue.parse_body(body)
    assert parsed["repos"] == [
        {"name": "workspace", "checked": False, "pr_url": None},
    ]


def test_parse_body_duplicate_brief_first_empty_second_wins():
    """If first occurrence is empty, a later non-empty occurrence fills it in.

    `otto escalate` writes `## Brief\\n{body.strip()}\\n\\n` — if the worker's
    body itself starts with `## Brief`, the first occurrence has zero content
    lines before the second heading. We want the second's content, not an
    empty Brief.
    """
    body = """## Repos affected
- [ ] workspace — _PR will go here once opened_

## Brief
## Brief

The actual brief content goes here.
It explains what we are fixing.

## Notes / context
A note.
"""
    parsed = issue.parse_body(body)
    assert "actual brief content" in parsed["brief"]
    assert parsed["notes"].strip() == "A note."


def test_parse_body_duplicate_repos_both_checkbox_first_wins():
    """When both duplicates are non-empty checkbox blocks, the first wins.

    Documents the chosen rule: "first non-empty wins" is sticky. This prevents
    silent data loss in the (rare) case where a body already had a structured
    canonical section AND someone manually appended another one.
    """
    body = """## Repos affected
- [ ] workspace — _PR will go here once opened_

## Brief
B

## Repos affected
- [ ] backend — _PR will go here once opened_
- [ ] frontend — _PR will go here once opened_
"""
    parsed = issue.parse_body(body)
    assert parsed["repos"] == [
        {"name": "workspace", "checked": False, "pr_url": None},
    ]


def test_parse_body_no_duplicates_unchanged():
    """Sanity: bodies without duplicate headings are unchanged by the fix."""
    body = """## Repos affected
- [ ] backend — _PR will go here once opened_
- [ ] frontend — _PR will go here once opened_

## Brief
B

## Acceptance criteria
- ac1

## Notes / context
N
"""
    parsed = issue.parse_body(body)
    assert parsed["repos"] == [
        {"name": "backend", "checked": False, "pr_url": None},
        {"name": "frontend", "checked": False, "pr_url": None},
    ]
    assert parsed["brief"].strip() == "B"
    assert parsed["acceptance_criteria"] == ["ac1"]
    assert parsed["notes"].strip() == "N"


# --- last_triage_seen_comment helpers (workspace#217) ---

def test_last_triage_seen_comment_missing_returns_epoch():
    parsed = {"metadata": {}}
    assert issue.get_last_triage_seen_comment(parsed) == ""


def test_last_triage_seen_comment_round_trip():
    parsed = {"metadata": {}}
    issue.set_last_triage_seen_comment(parsed, "2026-04-28T05:30:00Z")
    assert parsed["metadata"]["last_triage_seen_comment"] == "2026-04-28T05:30:00Z"
    assert issue.get_last_triage_seen_comment(parsed) == "2026-04-28T05:30:00Z"


def test_last_triage_seen_comment_legacy_int_treated_as_epoch():
    """Pre-fix marker held an integer comment id. Without this guard a
    stored int like ``"4332342225"`` would lex-sort *higher* than any
    ISO-8601 ``2026-...`` (``'4' > '2'`` byte-wise) and silently block
    re-triage forever. The .isdigit() check migrates legacy values to
    epoch on read."""
    parsed = {"metadata": {"last_triage_seen_comment": "4332342225"}}
    assert issue.get_last_triage_seen_comment(parsed) == ""


def test_last_triage_seen_comment_iso_string_passes_through():
    parsed = {"metadata": {"last_triage_seen_comment": "2026-04-28T04:25:23Z"}}
    assert issue.get_last_triage_seen_comment(parsed) == "2026-04-28T04:25:23Z"


# Workspace#1229 — approve-marker accessors + PR URL extraction.


def test_last_approve_seen_comment_missing_returns_epoch():
    parsed = {"metadata": {}}
    assert issue.get_last_approve_seen_comment(parsed) == ""


def test_last_approve_seen_comment_round_trip_via_render():
    body = "## Brief\nb\n\n<!-- wfm-tracking\nlast_approve_seen_comment: 2026-05-21T05:00:00Z\n-->\n"
    parsed = issue.parse_body(body)
    assert issue.get_last_approve_seen_comment(parsed) == "2026-05-21T05:00:00Z"

    issue.set_last_approve_seen_comment(parsed, "2026-05-21T09:00:00Z")
    re_rendered = issue.render_body(parsed)
    assert "last_approve_seen_comment: 2026-05-21T09:00:00Z" in re_rendered


def test_last_approve_seen_comment_legacy_int_treated_as_epoch():
    parsed = {"metadata": {"last_approve_seen_comment": "4332342225"}}
    assert issue.get_last_approve_seen_comment(parsed) == ""


# Workspace#1221 — the error-monitor Discord lifecycle marker must survive the
# parse_body -> render_body round-trip that `otto complete` performs when it ticks
# the "Repos affected" checkbox. If it gets stripped, the 🟡 → 🟢 Discord PATCH
# silently no-ops (parse_alert_marker returns None) and the alert freezes at
# "In progress" forever even though the work shipped.

ERROR_MONITOR_BODY = """## Repos affected
- [ ] backend — _PR will go here once opened_

## Brief
**Patterns (1):**
- **Service:** `web-api-prod`

## Acceptance criteria
- A

## Notes / context
Filed by the error monitor (`services/error_monitor`).

<!-- wfm-tracking
priority: p2
source: error-monitor
-->
<!-- error-monitor-alert
discord_message_id=1506729856870781018
posted_at=2026-05-20T18:46:31.565Z
-->
"""


def test_error_monitor_alert_marker_survives_render_round_trip():
    from otto import discord_lifecycle

    # Sanity: the marker is readable before the round-trip.
    assert discord_lifecycle.parse_alert_marker(ERROR_MONITOR_BODY) is not None

    # `otto complete` ticks the Repos-affected box via parse -> mutate -> render.
    parsed = issue.parse_body(ERROR_MONITOR_BODY)
    parsed["repos"][0]["checked"] = True
    parsed["repos"][0]["pr_url"] = (
        "https://github.com/acme/backend/pull/1439"
    )
    rendered = issue.render_body(parsed)

    marker = discord_lifecycle.parse_alert_marker(rendered)
    assert marker is not None, "error-monitor-alert marker stripped by round-trip"
    assert marker["message_id"] == "1506729856870781018"
    assert marker["posted_at"] == "2026-05-20T18:46:31.565Z"


def test_extract_pr_urls_from_repos_affected():
    body = (
        "## Repos affected\n"
        "- [x] backend — https://github.com/acme/backend/pull/1089\n"
        "- [ ] frontend — _PR will go here once opened_\n"
        "\n## Brief\n(b)\n"
    )
    parsed = issue.parse_body(body)
    assert issue.extract_pr_urls(parsed) == [("backend", 1089)]


def test_extract_pr_urls_from_comments():
    body = (
        "## Repos affected\n"
        "- [ ] workspace — _PR will go here once opened_\n"
        "\n## Brief\n(b)\n"
    )
    parsed = issue.parse_body(body)
    comments = [
        {"body": "filed plan PR: https://github.com/acme/workspace/pull/1234 ; PTAL"},
        {"body": "no urls here"},
        {"body": "see https://github.com/acme/workspace/pull/1234 again"},
    ]
    assert issue.extract_pr_urls(parsed, comments=comments) == [("workspace", 1234)]


def test_extract_pr_urls_combines_body_and_comments_deduped():
    body = (
        "## Repos affected\n"
        "- [x] backend — https://github.com/acme/backend/pull/1089\n"
        "\n## Brief\n(b)\n"
    )
    parsed = issue.parse_body(body)
    comments = [
        {"body": "ref: https://github.com/acme/backend/pull/1089"},
        {"body": "also: https://github.com/acme/frontend/pull/77"},
    ]
    urls = issue.extract_pr_urls(parsed, comments=comments)
    assert urls[0] == ("backend", 1089)  # body-first ordering
    assert ("frontend", 77) in urls
    assert len(urls) == 2  # dedup of backend/1089


def test_extract_pr_urls_handles_no_repos_and_no_comments():
    parsed = issue.parse_body("## Brief\nb\n")
    assert issue.extract_pr_urls(parsed) == []
    assert issue.extract_pr_urls(parsed, comments=[]) == []


def test_extract_pr_urls_ignores_non_project_repos():
    """Stray PR URLs in unrelated comments must not match."""
    parsed = issue.parse_body("## Brief\nb\n")
    comments = [{"body": "see https://github.com/some-other-org/repo/pull/1"}]
    assert issue.extract_pr_urls(parsed, comments=comments) == []
