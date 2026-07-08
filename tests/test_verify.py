"""Tests for otto.verify (#99) — judge module.

These tests use a monkeypatched ``_call_anthropic`` so CI never hits the
real API. The fixture transcripts under tests/fixtures/verify/ are real
input we'd want the judge to classify; here we assert the EXTRACTION +
DECISION-WIRING logic handles each verdict correctly. A live-call smoke
test (gated on OTTO_VERIFY_LIVE_SMOKE=1) is a separate manual suite that
validates the model+prompt actually produces the expected verdicts.
"""
from __future__ import annotations

import urllib.error
from pathlib import Path

import pytest

from otto import verify


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "verify"


def _mock_response(decision: str, reasoning: str, evidence: str) -> dict:
    """Build a Messages-API response shape that wraps a tool_use block."""
    return {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-4-5-20251001",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_test",
                "name": "completion_verdict",
                "input": {
                    "decision": decision,
                    "reasoning": reasoning,
                    "evidence_quote": evidence,
                },
            }
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 100, "output_tokens": 50},
    }


@pytest.fixture
def fake_api(monkeypatch):
    """Capture _call_anthropic calls; let the test set the response."""
    calls = []
    response_box = {"value": _mock_response("clean-done", "looks done", "all done")}

    def fake_call(**kwargs):
        calls.append(kwargs)
        if isinstance(response_box["value"], Exception):
            raise response_box["value"]
        return response_box["value"]

    monkeypatch.setattr(verify, "_call_anthropic", fake_call)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    return calls, response_box


# ---------------------------------------------------------------------------
# Verdict mapping per fixture (the "happy path" for each outcome class)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("fixture,expected_decision", [
    ("clean_done.jsonl", "clean-done"),
    ("awaiting_input.jsonl", "needs-attention"),
    ("error_stop.jsonl", "needs-attention"),
    ("mid_todo.jsonl", "needs-attention"),
    ("intentional_checkpoint.jsonl", "needs-attention"),
    ("ambiguous.jsonl", "ambiguous"),
])
def test_judge_returns_each_verdict_class(fixture, expected_decision, fake_api):
    """For each fixture, the judge wires through the mocked verdict correctly.

    This validates the EXTRACTION + WIRING. The model+prompt accuracy on
    real text is validated by the live-smoke suite, not unit tests.
    """
    calls, response_box = fake_api
    response_box["value"] = _mock_response(
        expected_decision, "test reasoning", "test quote"
    )
    v = verify.judge(
        transcript_path=FIXTURE_DIR / fixture,
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=10,
    )
    assert v.decision == expected_decision
    assert v.reasoning == "test reasoning"
    assert v.evidence_quote == "test quote"
    assert v.error is None
    assert v.duration_ms >= 0
    assert v.transcript_excerpt
    # The fixture content should appear in the user prompt sent to anthropic.
    [call] = calls
    assert "Slot: A" in call["user_prompt"]
    assert "#99" in call["user_prompt"]


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def test_judge_returns_error_on_api_failure(fake_api):
    _, response_box = fake_api
    response_box["value"] = urllib.error.URLError("connection refused")
    v = verify.judge(
        transcript_path=FIXTURE_DIR / "clean_done.jsonl",
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=5,
    )
    assert v.decision == "error"
    assert v.is_error
    assert "connection refused" in v.error


def test_judge_returns_error_on_unparseable_response(fake_api):
    _, response_box = fake_api
    response_box["value"] = {"content": [{"type": "text", "text": "no tool_use here"}]}
    v = verify.judge(
        transcript_path=FIXTURE_DIR / "clean_done.jsonl",
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=5,
    )
    assert v.decision == "error"
    assert "unparseable" in v.error


def test_judge_returns_error_on_invalid_decision(fake_api):
    _, response_box = fake_api
    response_box["value"] = _mock_response("not-a-real-decision", "x", "y")
    v = verify.judge(
        transcript_path=FIXTURE_DIR / "clean_done.jsonl",
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=5,
    )
    assert v.decision == "error"
    assert "invalid-decision" in v.error


def test_judge_returns_error_when_api_key_missing(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    v = verify.judge(
        transcript_path=FIXTURE_DIR / "clean_done.jsonl",
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=5,
    )
    assert v.decision == "error"
    assert v.error == "missing-api-key"


def test_judge_truncates_overlong_reasoning(fake_api):
    _, response_box = fake_api
    long = "x" * 600
    response_box["value"] = _mock_response("clean-done", long, long)
    v = verify.judge(
        transcript_path=FIXTURE_DIR / "clean_done.jsonl",
        slot="A",
        issue_num=99,
        issue_title="test",
        seconds_since_complete=5,
    )
    assert len(v.reasoning) <= 300
    assert len(v.evidence_quote) <= 300


# ---------------------------------------------------------------------------
# Env-var configuration
# ---------------------------------------------------------------------------


def test_verify_model_default():
    assert "haiku" in verify.verify_model().lower()


def test_verify_model_override(monkeypatch):
    monkeypatch.setenv("OTTO_VERIFY_MODEL", "claude-sonnet-4-6")
    assert verify.verify_model() == "claude-sonnet-4-6"


def test_verify_turns_default_and_override(monkeypatch):
    monkeypatch.delenv("OTTO_VERIFY_TURNS", raising=False)
    assert verify.verify_turns() == 3
    monkeypatch.setenv("OTTO_VERIFY_TURNS", "5")
    assert verify.verify_turns() == 5
    monkeypatch.setenv("OTTO_VERIFY_TURNS", "garbage")
    assert verify.verify_turns() == 3
    monkeypatch.setenv("OTTO_VERIFY_TURNS", "0")
    assert verify.verify_turns() == 3


def test_verify_failmode_validates(monkeypatch):
    monkeypatch.delenv("OTTO_VERIFY_FAILMODE", raising=False)
    assert verify.verify_failmode() == "closed"
    monkeypatch.setenv("OTTO_VERIFY_FAILMODE", "open")
    assert verify.verify_failmode() == "open"
    monkeypatch.setenv("OTTO_VERIFY_FAILMODE", "weird")
    assert verify.verify_failmode() == "closed"


def test_verify_disabled(monkeypatch):
    monkeypatch.delenv("OTTO_VERIFY_DISABLE", raising=False)
    assert verify.verify_disabled() is False
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "1")
    assert verify.verify_disabled() is True
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "0")
    assert verify.verify_disabled() is False
