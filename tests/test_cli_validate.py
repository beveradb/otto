"""Tests for ``otto validate`` — the dev-validation marker (workspace#1417).

A worker posts this AFTER verifying its change in dev and BEFORE the issue is
treated as terminal. The marker distinguishes "merged to dev" from "validated
in dev": the auto-close backstop keys off it and /wfm-review flags its absence.
"""
from __future__ import annotations

import pytest

from otto import gh, log
from otto.commands import validate as cmd


@pytest.fixture(autouse=True)
def _log_to_tmp(monkeypatch, tmp_path):
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")


def test_validate_posts_dev_validated_marker(monkeypatch):
    posted = {}

    def _comment(num, *, repo, body):
        posted.update(num=num, repo=repo, body=body)
        return {"html_url": "u", "created_at": "t"}

    monkeypatch.setattr(gh, "issue_comment", _comment)
    cmd.validate(num=1417, evidence="dev /health 200; llm_calls plan_expand present")

    assert posted["num"] == 1417
    assert posted["repo"].endswith("/workspace")
    assert posted["body"].startswith("✅ dev-validated:")
    assert cmd.DEV_VALIDATED_MARKER in posted["body"]
    assert "plan_expand" in posted["body"]


def test_validate_requires_nonempty_evidence(monkeypatch):
    monkeypatch.setattr(
        gh, "issue_comment", lambda *a, **k: pytest.fail("should not post a hollow marker")
    )
    with pytest.raises(cmd.ValidateError):
        cmd.validate(num=1417, evidence="   ")


def test_validate_noop_under_trunk(monkeypatch):
    """Phase 5: under a trunk policy `otto validate` is a no-op — merging to the
    default branch is terminal, so no dev-validated marker is posted (and empty
    evidence is not even an error, since validation is meaningless here)."""
    from otto import config
    from otto.completion_policy import make_policy

    monkeypatch.setattr(config, "COMPLETION_POLICY", make_policy("trunk"))
    monkeypatch.setattr(
        gh, "issue_comment",
        lambda *a, **k: pytest.fail("trunk policy must not post a dev-validated marker"),
    )
    resp = cmd.validate(num=42, evidence="")
    assert resp["status"] == "skipped-trunk"
    assert "no-op" in resp["message"]
