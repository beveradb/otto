"""Tests for otto.commands.retro (#209) — the weekly LLM retro pipeline.

These tests use a monkey-patched ``_call_anthropic`` so CI never hits the
real Anthropic API; same approach as ``tests/test_verify.py``. The GCS
layer is also patched at the module boundary (``history._collect_rows`` /
``history._gcs_cat_text``) — tests provide synthetic ArchiveRow lists +
JSONL strings so we exercise the full orchestrator deterministically.
"""
from __future__ import annotations

import datetime
from typing import Any

import pytest

from otto import gh
from otto.commands import history, retro


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _row(
    issue_num: int = 127,
    slot: str = "A",
    dispatch_at: str = "2026-04-27T13:00:00Z",
    duration_s: int = 120,
    release_path: str = "verify-clean-done",
    issue_title: str = "Test issue",
) -> history.ArchiveRow:
    """Build a synthetic ArchiveRow without touching GCS."""
    fs_ts = dispatch_at.replace(":", "-")
    yyyy_mm_dd = dispatch_at.split("T", 1)[0]
    yyyy, mm, dd = yyyy_mm_dd.split("-")
    jsonl_uri = (
        f"gs://otto-archive/{yyyy}/{mm}/{dd}/"
        f"{issue_num}-{slot}-{fs_ts}.jsonl"
    )
    return history.ArchiveRow(
        issue_num=issue_num,
        slot=slot,
        dispatch_at=dispatch_at,
        duration_s=duration_s,
        release_path=release_path,
        issue_title=issue_title,
        prs_landed=(),
        jsonl_uri=jsonl_uri,
        metadata_uri=jsonl_uri.replace(".jsonl", ".metadata.json"),
        raw_metadata={
            "issue_num": issue_num,
            "slot": slot,
            "dispatch_at": dispatch_at,
        },
    )


def _session_response(
    summary: str = "worker shipped a PR cleanly",
    failure_modes: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5-20251001",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_test",
                "name": "session_analysis",
                "input": {
                    "session_summary": summary,
                    "failure_modes": failure_modes or [],
                },
            }
        ],
        "stop_reason": "tool_use",
    }


def _synthesis_response(
    headline: str = "Loop-detection misses dominate this week",
    themes: list[dict[str, Any]] | None = None,
    no_themes_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "id": "msg_test_syn",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5-20251001",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_test_syn",
                "name": "retro_synthesis",
                "input": {
                    "headline": headline,
                    "themes": themes or [],
                    "no_themes_reason": no_themes_reason,
                },
            }
        ],
        "stop_reason": "tool_use",
    }


@pytest.fixture
def fake_api(monkeypatch):
    """Capture Haiku calls; let the test set the response per call."""
    calls: list[dict[str, Any]] = []
    responses: list[dict[str, Any] | Exception] = []

    def fake_call(**kwargs):
        calls.append(kwargs)
        if not responses:
            raise AssertionError(
                "fake_api: no response queued — test setup error"
            )
            # pragma: no cover
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    monkeypatch.setattr(retro, "_call_anthropic", fake_call)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return {"calls": calls, "responses": responses}


# ---------------------------------------------------------------------------
# Per-session prompt + tool schema
# ---------------------------------------------------------------------------


class TestSessionPrompt:
    def test_prompt_includes_issue_metadata(self):
        prompt = retro._build_session_user_prompt(
            issue_num=127,
            issue_title="Archive-and-clear lifecycle",
            slot="A",
            dispatch_at="2026-04-27T13:00:00Z",
            duration_s=9731,
            release_path="verify-clean-done",
            transcript_excerpt="[2026-04-27T13:00:00 user] hello",
        )
        assert "#127" in prompt
        assert "Archive-and-clear lifecycle" in prompt
        assert "Slot: A" in prompt
        assert "verify-clean-done" in prompt
        assert "9731" in prompt
        # Excerpt is included verbatim.
        assert "hello" in prompt

    def test_session_tool_has_correct_schema(self):
        tool = retro._SESSION_TOOL
        assert tool["name"] == "session_analysis"
        props = tool["input_schema"]["properties"]
        assert "session_summary" in props
        assert "failure_modes" in props
        # Failure modes is an array of objects with the right shape.
        items = props["failure_modes"]["items"]
        assert items["properties"]["category"]["enum"] == list(
            retro.FAILURE_CATEGORIES
        )


# ---------------------------------------------------------------------------
# analyse_session
# ---------------------------------------------------------------------------


class TestAnalyseSession:
    def test_extracts_summary_and_failure_modes(self, fake_api):
        fake_api["responses"].append(
            _session_response(
                summary="worker called otto complete OK",
                failure_modes=[
                    {
                        "category": "tool-misuse",
                        "description": "ran gh issue create without --label",
                        "evidence_quote": "[ran Bash: gh issue create ...]",
                    }
                ],
            )
        )
        result = retro.analyse_session(
            row=_row(),
            jsonl_text='{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}',
        )
        assert result.error is None
        assert result.session_summary == "worker called otto complete OK"
        assert len(result.failure_modes) == 1
        assert result.failure_modes[0].category == "tool-misuse"
        assert result.issue_num == 127
        assert result.slot == "A"

    def test_unknown_category_clamps_to_other(self, fake_api):
        fake_api["responses"].append(
            _session_response(
                failure_modes=[
                    {
                        "category": "totally-made-up",
                        "description": "x",
                        "evidence_quote": "y",
                    }
                ],
            )
        )
        result = retro.analyse_session(
            row=_row(),
            jsonl_text="",
        )
        assert result.failure_modes[0].category == "other"

    def test_api_error_recorded_not_raised(self, fake_api, monkeypatch):
        import urllib.error

        def boom(**kwargs):
            raise urllib.error.URLError("network down")

        monkeypatch.setattr(retro, "_call_anthropic", boom)
        result = retro.analyse_session(row=_row(), jsonl_text="")
        assert result.error is not None
        assert "URLError" in result.error
        assert result.session_summary == ""
        # Issue/slot/dispatch_at are still populated so synthesis can cite.
        assert result.issue_num == 127
        assert result.slot == "A"

    def test_missing_api_key(self, monkeypatch):
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        result = retro.analyse_session(row=_row(), jsonl_text="")
        assert result.error == "missing-api-key"

    def test_unparseable_response(self, fake_api):
        # Response without the expected tool_use block.
        fake_api["responses"].append({"content": [{"type": "text", "text": "x"}]})
        result = retro.analyse_session(row=_row(), jsonl_text="")
        assert result.error is not None
        assert "unparseable" in result.error


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------


class TestSynthesise:
    def test_empty_analyses_short_circuit(self, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
        out = retro.synthesise(analyses=[])
        assert out.themes == []
        assert out.no_themes_reason == "empty corpus"
        # Did NOT call the API.
        assert "headline" in out.__dict__

    def test_extracts_themes(self, fake_api):
        fake_api["responses"].append(
            _synthesis_response(
                headline="Loop misses up this week",
                themes=[
                    {
                        "title": "Loop-detection misses on tool-call repetition",
                        "severity": "high",
                        "description": "many sessions repeated calls",
                        "representative_sessions": [
                            {
                                "issue_num": 127,
                                "slot": "A",
                                "dispatch_at": "2026-04-27T13:00:00Z",
                            }
                        ],
                        "suggested_action": "tighten daemon stuck rule",
                    }
                ],
            )
        )
        analyses = [
            retro.SessionAnalysis(
                issue_num=127, slot="A", dispatch_at="2026-04-27T13:00:00Z",
                issue_title="t", duration_s=10, release_path="verify-clean-done",
                jsonl_uri="gs://x", session_summary="x",
            ),
            retro.SessionAnalysis(
                issue_num=128, slot="B", dispatch_at="2026-04-27T14:00:00Z",
                issue_title="t", duration_s=10, release_path="verify-clean-done",
                jsonl_uri="gs://x", session_summary="x",
            ),
        ]
        out = retro.synthesise(analyses=analyses)
        assert out.error is None
        assert out.headline == "Loop misses up this week"
        assert len(out.themes) == 1
        assert out.themes[0].severity == "high"
        assert out.themes[0].representative_sessions[0].issue_num == 127

    def test_synthesis_prompt_includes_all_sessions(self):
        analyses = [
            retro.SessionAnalysis(
                issue_num=127, slot="A", dispatch_at="2026-04-27T13:00:00Z",
                issue_title="t1", duration_s=10, release_path="verify-clean-done",
                jsonl_uri="gs://x", session_summary="did A",
                failure_modes=[
                    retro.FailureMode("tool-misuse", "broke gh", "evidence")
                ],
            ),
            retro.SessionAnalysis(
                issue_num=128, slot="B", dispatch_at="2026-04-27T14:00:00Z",
                issue_title="t2", duration_s=10, release_path="verify-clean-done",
                jsonl_uri="gs://x", session_summary="did B",
            ),
            retro.SessionAnalysis(
                issue_num=129, slot="C", dispatch_at="2026-04-27T15:00:00Z",
                issue_title="t3", duration_s=10, release_path="verify-clean-done",
                jsonl_uri="gs://x", session_summary="",
                error="boom",
            ),
        ]
        prompt = retro._build_synthesis_user_prompt(analyses)
        assert "#127" in prompt and "did A" in prompt
        assert "#128" in prompt and "did B" in prompt
        # Errored session is still cited so the model knows about its existence.
        assert "#129" in prompt
        assert "ANALYSIS ERROR" in prompt
        # Tool-misuse failure mode appears as a sub-bullet.
        assert "tool-misuse" in prompt
        assert "broke gh" in prompt

    def test_severity_clamps_to_low(self, fake_api):
        fake_api["responses"].append(
            _synthesis_response(
                themes=[
                    {
                        "title": "x",
                        "severity": "totally-made-up",
                        "description": "y",
                        "representative_sessions": [
                            {
                                "issue_num": 1,
                                "slot": "A",
                                "dispatch_at": "2026-04-27T13:00:00Z",
                            }
                        ],
                        "suggested_action": "z",
                    }
                ]
            )
        )
        out = retro.synthesise(
            analyses=[
                retro.SessionAnalysis(
                    issue_num=1, slot="A", dispatch_at="2026-04-27T13:00:00Z",
                    issue_title="t", duration_s=10, release_path="x",
                    jsonl_uri="gs://x", session_summary="x",
                )
            ]
        )
        assert out.themes[0].severity == "low"


# ---------------------------------------------------------------------------
# Issue body rendering
# ---------------------------------------------------------------------------


class TestFormatIssueBody:
    def test_renders_window_and_counts(self):
        body = retro.format_issue_body(
            since="2026-04-21",
            until="2026-04-28",
            analyses=[
                retro.SessionAnalysis(
                    issue_num=1, slot="A", dispatch_at="2026-04-21T00:00:00Z",
                    issue_title="t", duration_s=10, release_path="x",
                    jsonl_uri="gs://x", session_summary="ok",
                ),
                retro.SessionAnalysis(
                    issue_num=2, slot="B", dispatch_at="2026-04-22T00:00:00Z",
                    issue_title="t", duration_s=10, release_path="x",
                    jsonl_uri="gs://x", session_summary="ok",
                    failure_modes=[
                        retro.FailureMode("tool-misuse", "x", "y")
                    ],
                ),
            ],
            synthesis=retro.RetroSynthesis(
                headline="A great week", themes=[],
            ),
        )
        assert "Since: 2026-04-21" in body
        assert "Until: 2026-04-28" in body
        assert "Sessions analysed: 2" in body
        assert "Sessions with at least one failure mode: 1" in body
        assert "A great week" in body
        # Empty themes path renders the no-themes message.
        assert "No recurring patterns" in body or "No themes" in body

    def test_renders_themes_with_citations(self):
        body = retro.format_issue_body(
            since="2026-04-21",
            until="2026-04-28",
            analyses=[],
            synthesis=retro.RetroSynthesis(
                headline="Loop misses",
                themes=[
                    retro.Theme(
                        title="Loop-detection misses",
                        severity="high",
                        description="A common pattern.",
                        representative_sessions=(
                            retro.SessionRef(
                                issue_num=127, slot="A",
                                dispatch_at="2026-04-27T13:00:00Z",
                            ),
                        ),
                        suggested_action="Tighten the daemon stuck rule.",
                    )
                ],
            ),
        )
        assert "### 1. Loop-detection misses (severity: high)" in body
        assert "A common pattern." in body
        assert "#127" in body and "slot A" in body
        # Citation includes a otto history view recipe.
        assert (
            "otto history view --uri "
            "gs://otto-archive/2026/04/27/127-A-2026-04-27T13-00-00Z.jsonl"
            in body
        )
        assert "Tighten the daemon stuck rule." in body

    def test_synthesis_error_is_surfaced(self):
        body = retro.format_issue_body(
            since="2026-04-21",
            until="2026-04-28",
            analyses=[],
            synthesis=retro.RetroSynthesis(
                headline="(error)", error="503 bad gateway",
            ),
        )
        assert "503 bad gateway" in body


class TestFormatIssueTitle:
    def test_includes_window_and_counts(self):
        title = retro.format_issue_title(
            since="2026-04-21",
            until="2026-04-28",
            analyses=[_dummy_analysis() for _ in range(5)],
            synthesis=retro.RetroSynthesis(
                headline="x",
                themes=[
                    retro.Theme(
                        title="t", severity="low", description="d",
                        representative_sessions=(),
                        suggested_action="a",
                    ),
                    retro.Theme(
                        title="t2", severity="low", description="d",
                        representative_sessions=(),
                        suggested_action="a",
                    ),
                ],
            ),
        )
        assert "2026-04-21..2026-04-28" in title
        assert "5 sessions" in title
        assert "2 themes" in title


def _dummy_analysis() -> retro.SessionAnalysis:
    return retro.SessionAnalysis(
        issue_num=1, slot="A", dispatch_at="2026-04-27T13:00:00Z",
        issue_title="t", duration_s=10, release_path="x",
        jsonl_uri="gs://x", session_summary="x",
    )


class TestFormatJsonlUri:
    def test_uses_dashes_in_filename_ts(self):
        ref = retro.SessionRef(
            issue_num=127, slot="A", dispatch_at="2026-04-27T13:22:45Z",
        )
        uri = retro._format_jsonl_uri(ref)
        assert uri == (
            "gs://otto-archive/2026/04/27/"
            "127-A-2026-04-27T13-22-45Z.jsonl"
        )

    def test_empty_dispatch_at_returns_empty(self):
        ref = retro.SessionRef(issue_num=1, slot="A", dispatch_at="")
        assert retro._format_jsonl_uri(ref) == ""


# ---------------------------------------------------------------------------
# run_retro orchestrator
# ---------------------------------------------------------------------------


@pytest.fixture
def patched_history(monkeypatch):
    """Stub out _collect_rows + _gcs_cat_text. Tests set the rows + jsonls."""
    state = {"rows": [], "jsonls": {}}

    def fake_collect_rows(*, since, until, slot, issue):
        state["last_window"] = (since, until)
        return state["rows"]

    def fake_cat(uri: str) -> str:
        if uri not in state["jsonls"]:
            raise history.GcsAccessError(f"no fixture for {uri}")
        return state["jsonls"][uri]

    monkeypatch.setattr(history, "_collect_rows", fake_collect_rows)
    monkeypatch.setattr(history, "_gcs_cat_text", fake_cat)
    return state


@pytest.fixture
def patched_gh(monkeypatch):
    """Capture gh.issue_create / issue_close calls; test asserts on them."""
    calls: dict[str, list] = {"create": [], "close": []}

    def fake_create(*, repo, title, body, labels):
        calls["create"].append(
            {"repo": repo, "title": title, "body": body, "labels": labels}
        )
        return "https://github.com/acme/workspace/issues/999"

    def fake_close(num, *, repo, comment=None):
        calls["close"].append({"num": num, "repo": repo})

    monkeypatch.setattr(gh, "issue_create", fake_create)
    monkeypatch.setattr(gh, "issue_close", fake_close)
    return calls


class TestRunRetro:
    def test_empty_corpus_silent_noop(
        self, fake_api, patched_history, patched_gh,
    ):
        # No rows in window → no API calls, no GH calls, exit 0.
        rc = retro.run_retro(
            since="2026-04-21", until="2026-04-28", dry_run=False,
        )
        assert rc == 0
        assert patched_gh["create"] == []
        assert patched_gh["close"] == []
        # Window resolution worked.
        assert patched_history["last_window"] == (
            datetime.date(2026, 4, 21), datetime.date(2026, 4, 28),
        )

    def test_happy_path_creates_and_closes_issue(
        self, fake_api, patched_history, patched_gh,
    ):
        row = _row()
        patched_history["rows"] = [row]
        patched_history["jsonls"][row.jsonl_uri] = (
            '{"type":"assistant","message":'
            '{"content":[{"type":"text","text":"hi"}]}}'
        )
        # One per-session call + one synthesis call.
        fake_api["responses"].append(
            _session_response(summary="worker shipped")
        )
        fake_api["responses"].append(
            _synthesis_response(headline="Quiet week")
        )
        rc = retro.run_retro(
            since="2026-04-27", until="2026-04-27", dry_run=False,
        )
        assert rc == 0
        assert len(patched_gh["create"]) == 1
        created = patched_gh["create"][0]
        assert "otto weekly retro" in created["title"]
        assert "Quiet week" in created["body"]
        # Required labels are set.
        assert "otto:source:auditor" in created["labels"]
        assert "otto:state:done" in created["labels"]
        assert "otto:assignee:alice" in created["labels"]
        assert "otto:repo:workspace" in created["labels"]
        # Issue is closed on creation.
        assert patched_gh["close"] == [
            {"num": 999, "repo": "acme/workspace"}
        ]

    def test_dry_run_skips_gh(
        self, fake_api, patched_history, patched_gh,
    ):
        row = _row()
        patched_history["rows"] = [row]
        patched_history["jsonls"][row.jsonl_uri] = (
            '{"type":"assistant","message":'
            '{"content":[{"type":"text","text":"hi"}]}}'
        )
        fake_api["responses"].append(_session_response())
        fake_api["responses"].append(_synthesis_response())
        rc = retro.run_retro(
            since="2026-04-27", until="2026-04-27", dry_run=True,
        )
        assert rc == 0
        assert patched_gh["create"] == []
        assert patched_gh["close"] == []

    def test_synthesis_failure_returns_nonzero_no_post(
        self, fake_api, patched_history, patched_gh,
    ):
        row = _row()
        patched_history["rows"] = [row]
        patched_history["jsonls"][row.jsonl_uri] = "{}"
        fake_api["responses"].append(_session_response())
        # Synthesis call fails (response shape lacks the tool_use block).
        fake_api["responses"].append(
            {"content": [{"type": "text", "text": "no tool use"}]}
        )
        rc = retro.run_retro(
            since="2026-04-27", until="2026-04-27", dry_run=False,
        )
        assert rc == 1
        assert patched_gh["create"] == []

    def test_per_session_error_does_not_block_synthesis(
        self, fake_api, patched_history, patched_gh, monkeypatch,
    ):
        # Session 1: API call errors. Session 2: succeeds. Synthesis
        # still runs, citing both sessions in the prompt.
        row1 = _row(issue_num=127)
        row2 = _row(issue_num=128, slot="B", dispatch_at="2026-04-27T14:00:00Z")
        patched_history["rows"] = [row1, row2]
        patched_history["jsonls"] = {
            row1.jsonl_uri: "{}",
            row2.jsonl_uri: "{}",
        }
        # First session API call raises; second succeeds; then synthesis.
        import urllib.error

        responses_iter = iter(
            [
                urllib.error.URLError("net down"),
                _session_response(summary="all good"),
                _synthesis_response(headline="Mostly fine"),
            ]
        )
        captured: list[Any] = []

        def fake_call(**kwargs):
            captured.append(kwargs)
            r = next(responses_iter)
            if isinstance(r, Exception):
                raise r
            return r

        monkeypatch.setattr(retro, "_call_anthropic", fake_call)
        rc = retro.run_retro(
            since="2026-04-27", until="2026-04-27", dry_run=False,
        )
        assert rc == 0
        assert len(patched_gh["create"]) == 1
        body = patched_gh["create"][0]["body"]
        assert "errored: 1" in body or "1\n" in body
        # Three Haiku invocations total: 2 per-session + 1 synthesis.
        assert len(captured) == 3

    def test_invalid_window_exit_2(self, patched_history, patched_gh):
        # since after until → exit 2 (input validation).
        rc = retro.run_retro(
            since="2026-04-29", until="2026-04-28",
        )
        assert rc == 2
        assert patched_gh["create"] == []

    def test_default_window_is_seven_days(
        self, fake_api, patched_history, patched_gh, monkeypatch,
    ):
        # With no --since/--until, window should be (today-6, today) for a
        # 7-day inclusive range.
        real_datetime = datetime.datetime
        fixed_now = real_datetime(2026, 4, 28, tzinfo=datetime.timezone.utc)

        class FakeDateTime(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return fixed_now if tz is None else fixed_now.astimezone(tz)

        monkeypatch.setattr(retro.datetime, "datetime", FakeDateTime)
        retro.run_retro(since=None, until=None)
        since_d, until_d = patched_history["last_window"]
        assert until_d == datetime.date(2026, 4, 28)
        assert since_d == datetime.date(2026, 4, 22)


# ---------------------------------------------------------------------------
# Tool extraction edge cases (mirrors verify.py's _extract_tool_input tests)
# ---------------------------------------------------------------------------


class TestExtractToolInput:
    def test_extracts_correct_tool_block(self):
        resp = {
            "content": [
                {"type": "text", "text": "thinking..."},
                {
                    "type": "tool_use",
                    "name": "session_analysis",
                    "input": {"session_summary": "hi", "failure_modes": []},
                },
            ]
        }
        got = retro._extract_tool_input(resp, "session_analysis")
        assert got == {"session_summary": "hi", "failure_modes": []}

    def test_missing_tool_block_raises(self):
        resp = {"content": [{"type": "text", "text": "no tool use"}]}
        with pytest.raises(ValueError):
            retro._extract_tool_input(resp, "session_analysis")
