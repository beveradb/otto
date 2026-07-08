"""Regression tests for workspace#319.

Issue titles can contain ``:`` (``"otto VM regression: ARM_USE_CLI=true"``)
or ``=`` (``"ARM_USE_CLI=true"``) — both characters are qualifier-syntax
markers in GitHub search. When such a title is passed verbatim as a free-
form query to ``gh search issues``, the qualifier path engages and the
search returns nothing useful (or fails outright, depending on the exact
shape). The audit-log entry at 2026-04-28T13:58:45Z captured one such
failure during ``daemon.apply.apply_triage`` on issue #312.

The fix sanitizes the query before passing to gh search.
"""
from __future__ import annotations

from otto import gh


class TestSanitizeSearchQuery:
    def test_strips_colons(self):
        assert gh.sanitize_search_query("otto VM regression: foo bar") == (
            "otto VM regression foo bar"
        )

    def test_strips_equals(self):
        assert gh.sanitize_search_query("ARM_USE_CLI=true broken") == (
            "ARM_USE_CLI true broken"
        )

    def test_strips_angle_brackets(self):
        assert gh.sanitize_search_query("count>100 issues") == "count 100 issues"

    def test_full_real_world_title(self):
        """The exact title that triggered the audit-log error on 2026-04-28."""
        title = (
            "otto VM regression: ARM_USE_CLI=true set but az CLI not installed; "
            "ARM_CLIENT_ID/SECRET missing — pulumi up blocked for backend stack workers"
        )
        result = gh.sanitize_search_query(title)
        # No qualifier-syntax characters remain.
        assert ":" not in result
        assert "=" not in result
        assert "<" not in result
        assert ">" not in result
        # Capped at max_words=8 — first ~8 word-tokens of the cleaned title.
        assert len(result.split()) <= 8

    def test_drops_leading_dash_tokens(self):
        """gh search treats ``-foo`` as exclusion — drop those rather than
        accidentally exclude legitimate matches."""
        assert gh.sanitize_search_query("-bug fix me") == "fix me"

    def test_caps_at_max_words(self):
        long_query = " ".join(f"word{i}" for i in range(20))
        result = gh.sanitize_search_query(long_query, max_words=5)
        assert len(result.split()) == 5
        assert result == "word0 word1 word2 word3 word4"

    def test_empty_query_returns_empty(self):
        assert gh.sanitize_search_query("") == ""

    def test_only_qualifier_chars_returns_empty(self):
        # All tokens stripped out — nothing left to search on.
        assert gh.sanitize_search_query(":::") == ""


class TestIssueSearchAppliesSanitization:
    """End-to-end: gh.issue_search() must apply sanitization to its query
    arg before invoking the gh CLI. This is the integration point that
    makes daemon.apply.apply_triage and commands.task.triage safe by
    construction — neither call site has to remember to sanitize."""

    def test_query_with_colons_does_not_appear_unsanitized_on_command_line(
        self, monkeypatch,
    ):
        captured = {"cmd": None}

        class FakeProc:
            stdout = "[]"
            stderr = ""
            returncode = 0

        def fake_subprocess_run(cmd, **_kw):
            captured["cmd"] = cmd
            return FakeProc()

        monkeypatch.setattr(gh.subprocess, "run", fake_subprocess_run)

        gh.issue_search(
            repo="x/y",
            query="otto VM regression: ARM_USE_CLI=true",
        )

        # The literal title (with ``:`` and ``=``) MUST NOT appear in the
        # command line — those chars would have been interpreted as gh
        # search qualifier syntax. Sanitization must have happened before
        # the cmd was built.
        joined = " ".join(captured["cmd"])
        assert "regression:" not in joined
        assert "ARM_USE_CLI=true" not in joined
        # The cleaned phrase IS in the command (the sanitized words).
        assert "regression" in joined
        assert "ARM_USE_CLI" in joined
        assert "true" in joined
