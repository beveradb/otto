"""Regression: ``_fetch_full_awaiting_input`` must include labels.

Workspace#1229 introduced ``redispatch_on_approve.decide`` which reads
the issue's autonomy label off ``raw.get("labels", [])``. Without
labels in the fetched payload, every issue's autonomy resolves to
``None`` and the rule skips all of them silently — defeating the
entire purpose.

Found during prod smoke: `re_triage` fired on the test issue but
`redispatch_on_approve` didn't, because tick.py's
``_fetch_full_awaiting_input`` was only fetching
``("body", "title", "comments")`` and dropping labels on the floor.
"""
from __future__ import annotations

from otto import gh
from otto.daemon import tick


def test_fetch_full_awaiting_input_includes_labels(monkeypatch):
    """The fetched payload must carry labels so the redispatch rule's
    autonomy filter actually sees the label set."""
    captured_fields: list[tuple[str, ...]] = []

    def fake_view(num, *, repo, fields):
        captured_fields.append(fields)
        # Simulate gh's response — labels should be requested AND returned
        return {
            "body": "## Brief\nb\n",
            "title": "test",
            "comments": [],
            "labels": [
                {"name": "otto:state:awaiting-input"},
                {"name": "otto:autonomy:plan-review-required"},
            ],
        }

    monkeypatch.setattr(gh, "issue_view", fake_view)

    summaries = [{"number": 1240}]
    out = tick._fetch_full_awaiting_input(summaries)

    assert len(out) == 1
    # The function must request labels from gh.issue_view
    assert "labels" in captured_fields[0], (
        "_fetch_full_awaiting_input must include 'labels' in the gh.issue_view "
        "fields tuple — otherwise redispatch_on_approve's autonomy filter "
        "always resolves to None and the rule never fires (workspace#1229)."
    )
    # The returned payload must contain labels
    assert "labels" in out[0]
    assert any(
        l.get("name") == "otto:autonomy:plan-review-required"
        for l in out[0]["labels"]
    )
