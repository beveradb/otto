"""Tests for the LLM triage runner (mocked claude --print)."""
import json
import subprocess
from types import SimpleNamespace

from otto.daemon import triage_runner


def test_run_commit_outcome(monkeypatch):
    fake_response = json.dumps({
        "outcome": "commit",
        "confidence": "high",
        "confidence_reason": "clear scope",
        "rationale": "ok",
        "title": "Fix X",
        "brief": "B",
        "acceptance_criteria": ["A1", "A2"],
        "repos": ["backend"],
        "priority": "p2",
        "notes": "",
    })
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: fake_response)

    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}, "triage_template": "tpl"},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "commit"
    assert decision["confidence"] == "high"


def test_run_low_confidence_forces_needs_input(monkeypatch):
    fake = json.dumps({
        "outcome": "commit",
        "confidence": "low",
        "confidence_reason": "ambiguous",
        "rationale": "...",
        "title": "X", "brief": "Y", "acceptance_criteria": ["A"],
        "repos": ["backend"], "priority": "p2", "notes": "",
    })
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: fake)

    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "needs-input"
    assert "questions" in decision


def test_run_low_confidence_preserves_llm_questions(monkeypatch):
    fake = json.dumps({
        "outcome": "commit",
        "confidence": "low",
        "confidence_reason": "ambiguous",
        "rationale": "...",
        "title": "X", "brief": "Y", "acceptance_criteria": ["A"],
        "repos": ["backend"], "priority": "p2", "notes": "",
        "questions": "Specifically: which repo?",
    })
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: fake)
    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "needs-input"
    assert decision["questions"] == "Specifically: which repo?"


def test_run_malformed_response_forces_needs_input(monkeypatch):
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: "not json at all")
    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "needs-input"
    reason = decision["confidence_reason"].lower()
    assert "malformed" in reason or "parse" in reason or "no json" in reason


def test_run_dedup_outcome(monkeypatch):
    fake = json.dumps({
        "outcome": "dedup-of",
        "confidence": "high",
        "confidence_reason": "clear duplicate",
        "rationale": "matched #99 exactly",
        "dup_of": 99,
        "note": "same root cause",
    })
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: fake)
    decision = triage_runner.run(
        context={"raw_issue": {"number": 100}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "dedup-of"
    assert decision["dup_of"] == 99


def test_run_claude_invocation_failure_forces_needs_input(monkeypatch):
    def raise_it(prompt):
        raise RuntimeError("claude not installed")

    monkeypatch.setattr(triage_runner, "_invoke_claude", raise_it)
    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "needs-input"
    assert "claude" in decision["confidence_reason"].lower()


def test_invoke_claude_pins_sonnet_model(monkeypatch):
    """Triage runs on Sonnet 4.6 (was Haiku 4.5 — workspace#148). Bumped because
    Haiku produced low-effort `needs-input` escalations on bug reports rather
    than running the autonomous investigation the prompt asks for. Daily volume
    is low enough that the cost delta is negligible.
    """
    captured: dict = {}

    def fake_run(argv, *, input, text, capture_output, timeout):
        captured["argv"] = argv
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    triage_runner._invoke_claude("hi")

    argv = captured["argv"]
    assert argv[0] == "claude"
    assert "--print" in argv
    assert "--dangerously-skip-permissions" in argv
    assert "--model" in argv
    model_idx = argv.index("--model")
    assert argv[model_idx + 1] == "claude-sonnet-4-6"


def test_run_extracts_json_from_prose(monkeypatch):
    """LLM may emit prose around the JSON object — extractor finds the balanced block."""
    fake = (
        "Sure, here's my analysis:\n\n"
        '{"outcome": "commit", "confidence": "high", "confidence_reason": "ok", '
        '"rationale": "yes", "title": "T", "brief": "B", '
        '"acceptance_criteria": ["A"], "repos": ["backend"], "priority": "p2", "notes": ""}'
        "\n\nLet me know if you want me to revise."
    )
    monkeypatch.setattr(triage_runner, "_invoke_claude", lambda prompt: fake)
    decision = triage_runner.run(
        context={"raw_issue": {"number": 1}},
        prompt_template="X {{context_json}}",
    )
    assert decision["outcome"] == "commit"
