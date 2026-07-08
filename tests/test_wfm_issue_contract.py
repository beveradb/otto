"""Contract test — `otto task add` and backend's `publish_to_wfm` produce
structurally-equivalent workspace issues.

Background: the backend's error monitor (`services/error_monitor/wfm_dispatch.py`
in the backend repo) replaced the old aquafix Pub/Sub lane by writing
directly to GitHub instead of going through this `otto task add` CLI. Both
sides now create workspace issues, and the otto daemon picks them up the
same way regardless of origin.

This test pins the shared shape so the two writers don't drift:
- The "WFM-issue shape validator" below codifies what every WFM-managed
  workspace issue must look like (body sections, label categories,
  wfm-tracking footer).
- ``otto task add`` output (captured here) is asserted to pass.
- A representative ``publish_to_wfm`` body string (verbatim from the
  backend's wfm_dispatch.py docstring/templates) is also asserted to
  pass.

If either side stops conforming, this test fails — surfacing the drift
before it causes the daemon to mis-parse a real issue.

Tracking: workspace#1075.
"""

from __future__ import annotations

import re

import pytest

from otto import issue
from otto.commands import task


REQUIRED_SECTIONS = ("## Repos affected", "## Brief", "## Acceptance criteria", "## Notes / context")
REQUIRED_TRACKING_KEYS = ("priority:", "source:", "created_by:")
REQUIRED_LABEL_CATEGORIES = ("otto:state:", "otto:assignee:", "otto:source:")
TRACKING_BLOCK = re.compile(r"<!--\s*wfm-tracking(.+?)-->", re.DOTALL)
REPOS_CHECKBOX_LINE = re.compile(r"^- \[[ x]\] ", re.MULTILINE)


def assert_wfm_issue_shape(*, title: str, body: str, labels: list[str]) -> None:
    """Validate that an issue conforms to the shared otto shape.

    Raises ``AssertionError`` with a specific failure message. Both
    ``otto task add`` and the backend's ``publish_to_wfm`` are expected
    to produce issues that satisfy every assertion here.
    """
    assert title and title.strip(), "title must be non-empty"

    for section in REQUIRED_SECTIONS:
        assert section in body, f"body missing required section: {section!r}"

    match = TRACKING_BLOCK.search(body)
    assert match, "body missing wfm-tracking HTML comment block"
    tracking_text = match.group(1)
    for key in REQUIRED_TRACKING_KEYS:
        assert key in tracking_text, f"wfm-tracking block missing key: {key!r}"

    for category in REQUIRED_LABEL_CATEGORIES:
        assert any(label.startswith(category) for label in labels), (
            f"labels missing required category: {category!r} (got {labels})"
        )

    # If the body carries any repo checkboxes at all, every one of them
    # MUST parse via the daemon's parser — that's what `otto complete`
    # walks to map `--pr <repo>=<N>` onto the body's checklist. A bare
    # `- [ ] backend` (missing the ` — <rest>` suffix) is the regression
    # mode that broke workspace#1093: `parse_body` silently dropped the
    # malformed line, `otto complete` saw an empty repos list, and the
    # CLI refused to mark the PR landed.
    assert_repos_section_parseable(body, labels=labels)


def assert_repos_section_parseable(body: str, *, labels: list[str]) -> None:
    """Every `- [ ]` / `- [x]` line under `## Repos affected` must parse.

    Pins the contract that the otto daemon's `otto.issue.parse_body`
    actually extracts each repo line — the same path `otto complete` and
    `otto task add-repo` walk. The original 1075/1076 fixture got away
    with a bare `- [ ] backend` because every other assertion was a
    substring check; this one runs the real parser.
    """
    repos_section = _extract_repos_section(body)
    checkbox_lines = REPOS_CHECKBOX_LINE.findall(repos_section)
    if not checkbox_lines:
        return  # `_pending triage_` form is valid; nothing to validate.
    parsed_repos = issue.parse_body(body).get("repos", [])
    assert len(parsed_repos) == len(checkbox_lines), (
        f"`## Repos affected` has {len(checkbox_lines)} checkbox line(s) "
        f"but otto.issue.parse_body extracted {len(parsed_repos)}. "
        f"Each line must match REPO_LINE_RE "
        f"({issue.REPO_LINE_RE.pattern!r}) — typically "
        f"`- [ ] <repo> — _PR will go here once opened_`."
    )
    labelled_repos = {
        label.removeprefix("otto:repo:")
        for label in labels
        if label.startswith("otto:repo:")
    }
    if labelled_repos:
        body_repo_names = {r["name"] for r in parsed_repos}
        assert labelled_repos.issubset(body_repo_names), (
            f"otto:repo:* labels {sorted(labelled_repos)} not all present "
            f"in body's parsed repos {sorted(body_repo_names)} — "
            f"`otto complete --pr R=N` cross-checks labels against body."
        )


def _extract_repos_section(body: str) -> str:
    """Return the lines between `## Repos affected` and the next `## `."""
    lines = body.splitlines()
    out: list[str] = []
    inside = False
    for line in lines:
        if line.strip() == "## Repos affected":
            inside = True
            continue
        if inside and line.startswith("## "):
            break
        if inside:
            out.append(line)
    return "\n".join(out)


@pytest.fixture
def captured_create(monkeypatch):
    """Capture the args to ``gh.issue_create`` instead of hitting GitHub."""
    from otto import gh

    captured: dict[str, object] = {}

    def fake_create(*, repo, title, body, labels):
        captured["repo"] = repo
        captured["title"] = title
        captured["body"] = body
        captured["labels"] = labels
        return "https://github.com/x/y/issues/1075"

    monkeypatch.setattr(gh, "issue_create", fake_create)
    return captured


class TestWfmTaskAddConforms:
    """`otto task add` must produce issues that satisfy the shared contract."""

    def test_user_sourced_task_passes_contract(self, monkeypatch, captured_create):
        monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
        task.add(raw_text="error monitor should file workspace issues instead of pub/sub", source="user")

        assert_wfm_issue_shape(
            title=captured_create["title"],
            body=captured_create["body"],
            labels=captured_create["labels"],
        )

    def test_any_assignee_task_passes_contract(self, monkeypatch, captured_create):
        monkeypatch.setenv("OTTO_ENGINEER_NAME", "alice")
        task.add(raw_text="picked-up-by-any-vm", source="user", assignee="any")

        assert_wfm_issue_shape(
            title=captured_create["title"],
            body=captured_create["body"],
            labels=captured_create["labels"],
        )


class TestPublishToWfmConforms:
    """The backend's `publish_to_wfm` produces issues with the same shape.

    The body fixture below mirrors what
    ``services/error_monitor/wfm_dispatch.py`` (in the backend repo)
    builds for a real error pattern. Keep it in sync with
    ``_build_body`` over there — that's the contract this test pins.
    """

    BODY_FROM_BACKEND = """## Repos affected
- [ ] backend — _PR will go here once opened_

## Brief
**LLM-inferred root cause:** feed_items list is None when scoring runs against empty cohort.

**LLM-suggested fix:** Guard scoring loop with `feed_items or []` before iteration.

**Severity:** high


**Patterns (1):**
- **Service:** `web-feeds-prod`
- **Pattern hash:** `a1b2c3d4e5f6a1b2`
- **Count (this window):** 7
- **First seen:** 2026-05-18T15:00:00Z
- **Last seen:** 2026-05-18T15:14:00Z
- **Sample message:**
  ```
  TypeError: 'NoneType' object is not iterable at feeds.score():12
  ```

## Acceptance criteria
- [ ] Root cause identified and documented in the PR description.
- [ ] Fix shipped behind appropriate safety (tests covering the failure path, feature flag if risky).
- [ ] After deploy, this pattern stops appearing in Cloud Logging.

## Notes / context
Filed by the error monitor (`services/error_monitor`) when a new pattern was detected.

Cloud Logging query for this pattern:
```
resource.type="cloud_run_revision" AND resource.labels.service_name="web-feeds-prod" AND severity>=ERROR
```

<!-- wfm-tracking
priority: p1
source: error-monitor
created_by: services.error_monitor.wfm_dispatch
-->
"""

    LABELS_FROM_BACKEND = [
        "otto:state:backlog",
        "otto:source:error-monitor",
        "otto:assignee:any",
        # workspace#1417 autonomy-posture redesign: routine root-caused,
        # CI-green prod-error fixes ship to dev → validate → close WITHOUT a
        # human approval gate. The error-monitor previously defaulted every
        # prod-error issue to ``pr-review-required`` — that inversion left ~94%
        # of active otto work waiting on Alice. The narrow human-review set
        # (auth-core, Firestore rules, destructive migrations, billing) is
        # applied per-issue, not as the error-monitor default. The matching
        # backend change lives in ``services/error_monitor/wfm_dispatch.py``.
        "otto:autonomy:full",
        "otto:priority:p1",
        "otto:repo:backend",
    ]

    def test_grouped_incident_body_passes_contract(self):
        assert_wfm_issue_shape(
            title="[prod-error] Feeds: NoneType not iterable",
            body=self.BODY_FROM_BACKEND,
            labels=self.LABELS_FROM_BACKEND,
        )

    def test_uses_skip_triage_state(self):
        """Error-monitor-sourced issues skip triage (the monitor has
        already done the categorisation work that triage exists to do)."""
        assert "otto:state:backlog" in self.LABELS_FROM_BACKEND
        assert "otto:state:needs-triage" not in self.LABELS_FROM_BACKEND

    def test_uses_full_autonomy(self):
        """workspace#1417: routine prod-error fixes are ``full`` autonomy —
        the worker ships to dev, validates, and closes without a human approval
        gate. ``pr-review-required`` is reserved for the narrow risky set
        (auth-core, Firestore rules, destructive migrations, billing) and is
        applied per-issue, not as the error-monitor default."""
        assert "otto:autonomy:full" in self.LABELS_FROM_BACKEND
        assert "otto:autonomy:pr-review-required" not in self.LABELS_FROM_BACKEND

    def test_source_label_is_error_monitor(self):
        assert "otto:source:error-monitor" in self.LABELS_FROM_BACKEND


class TestContractValidatorItself:
    """Sanity checks on the validator — make sure it catches drift."""

    def test_rejects_missing_section(self):
        bad_body = "## Brief\nthings\n\n## Acceptance criteria\nstuff\n\n## Notes / context\nnotes\n\n<!-- wfm-tracking\npriority: p2\nsource: user\ncreated_by: x\n-->\n"
        with pytest.raises(AssertionError, match="Repos affected"):
            assert_wfm_issue_shape(title="x", body=bad_body, labels=["otto:state:backlog", "otto:assignee:any", "otto:source:user"])

    def test_rejects_missing_tracking_block(self):
        bad_body = "## Repos affected\nx\n\n## Brief\ny\n\n## Acceptance criteria\nz\n\n## Notes / context\nw\n"
        with pytest.raises(AssertionError, match="wfm-tracking"):
            assert_wfm_issue_shape(title="x", body=bad_body, labels=["otto:state:backlog", "otto:assignee:any", "otto:source:user"])

    def test_rejects_missing_required_label_category(self):
        good_body = TestPublishToWfmConforms.BODY_FROM_BACKEND
        # Drop the otto:source: label
        bad_labels = ["otto:state:backlog", "otto:assignee:any"]
        with pytest.raises(AssertionError, match="otto:source:"):
            assert_wfm_issue_shape(title="x", body=good_body, labels=bad_labels)

    def test_rejects_malformed_repo_line_missing_em_dash(self):
        """The exact regression mode that broke workspace#1093.

        Bare ``- [ ] backend`` (no `` — <rest>``) passes every substring
        check the original validator did, but `otto.issue.parse_body`
        silently drops it — so `otto complete --pr backend=N` then fails
        with `repo 'backend' not listed in body's 'Repos affected'`.
        """
        bad_body = (
            "## Repos affected\n"
            "- [ ] backend\n"  # missing ` — _PR will go here once opened_`
            "\n"
            "## Brief\nx\n\n"
            "## Acceptance criteria\ny\n\n"
            "## Notes / context\nz\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: error-monitor\ncreated_by: x\n-->\n"
        )
        labels = [
            "otto:state:backlog",
            "otto:assignee:any",
            "otto:source:error-monitor",
            "otto:repo:backend",
        ]
        with pytest.raises(AssertionError, match="REPO_LINE_RE"):
            assert_wfm_issue_shape(title="x", body=bad_body, labels=labels)

    def test_rejects_repo_line_without_matching_label(self):
        """`otto complete --pr R=N` cross-checks `otto:repo:R` against the body.

        If a body lists `- [ ] backend — ...` but the issue has no
        `otto:repo:backend` label, the daemon's downstream lookups
        misalign. Catch that mismatch at contract time.
        """
        body = (
            "## Repos affected\n"
            "- [ ] backend — _PR will go here once opened_\n"
            "- [ ] frontend — _PR will go here once opened_\n"
            "\n"
            "## Brief\nx\n\n"
            "## Acceptance criteria\ny\n\n"
            "## Notes / context\nz\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: error-monitor\ncreated_by: x\n-->\n"
        )
        labels = [
            "otto:state:backlog",
            "otto:assignee:any",
            "otto:source:error-monitor",
            "otto:repo:backend",
            "otto:repo:bot",  # body says frontend, label says bot
        ]
        with pytest.raises(AssertionError, match="not all present"):
            assert_wfm_issue_shape(title="x", body=body, labels=labels)
