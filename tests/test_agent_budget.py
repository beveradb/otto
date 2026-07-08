"""Tests for the daily token-budget gate (workspace#208 PR 4).

The gate sums today's `cost_usd` from agent-usage.jsonl and compares
to OTTO_AGENT_DAILY_TOKEN_BUDGET (USD-cents). Boundary cases:

- under cap → tick proceeds (claude --print invoked)
- at cap → next tick refused with outcome=refused-budget
- above cap → still refused
- next UTC day → counter resets, ticks proceed again
- cap=0 → gate disabled, always proceed
- malformed env → fall back to default
- usage log missing → spend=0, gate passes
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from otto import config, state
from otto.commands import agent as agent_cmd


@pytest.fixture
def fake_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "AGENT_WAKE_FIFO", tmp_path / "agent-wake.fifo")
    monkeypatch.setattr(config, "AGENT_TICKS_LOG", tmp_path / "agent-ticks.jsonl")
    monkeypatch.setattr(config, "AGENT_USAGE_LOG", tmp_path / "agent-usage.jsonl")
    state.save_atomic(state.empty_state())
    return tmp_path


def _write_usage_lines(path, *, lines: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        for entry in lines:
            fh.write(json.dumps(entry, separators=(",", ":")) + "\n")


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _yesterday() -> str:
    return (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()


def test_default_budget_is_500_cents(fake_runtime, monkeypatch):
    monkeypatch.delenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", raising=False)
    assert agent_cmd._daily_budget_cents() == 500


def test_zero_budget_disables_gate(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "0")
    # Simulate a giant spend today.
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 100.0},
    ])
    check = agent_cmd._budget_check()
    assert check["ok"] is True
    assert check["cap_cents"] == 0


def test_malformed_env_falls_back_to_default(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "not-a-number")
    assert agent_cmd._daily_budget_cents() == 500
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "-50")
    assert agent_cmd._daily_budget_cents() == 500


def test_no_usage_log_passes(fake_runtime):
    """Fresh VM with no usage log: spent_cents=0, gate passes."""
    check = agent_cmd._budget_check()
    assert check["ok"] is True
    assert check["spent_cents"] == 0


def test_under_cap_passes(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "500")
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 0.30},
        {"ts": _today() + "T02:00:00Z", "cost_usd": 0.50},
    ])
    check = agent_cmd._budget_check()
    # 0.30 + 0.50 = $0.80 = 80 cents (rounded up could be 81).
    assert check["spent_cents"] in (80, 81)
    assert check["ok"] is True


def test_at_cap_refuses(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "100")  # $1.00
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 0.50},
        {"ts": _today() + "T02:00:00Z", "cost_usd": 0.50},
    ])
    check = agent_cmd._budget_check()
    # Spent == cap → refuse (we're already AT the budget).
    assert check["spent_cents"] == 100
    assert check["ok"] is False


def test_above_cap_refuses(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "100")
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 1.50},  # $1.50, above cap
    ])
    check = agent_cmd._budget_check()
    assert check["spent_cents"] >= 150
    assert check["ok"] is False


def test_yesterdays_spend_does_not_count(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "100")
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _yesterday() + "T01:00:00Z", "cost_usd": 5.00},  # huge spend yesterday
    ])
    check = agent_cmd._budget_check()
    assert check["spent_cents"] == 0
    assert check["ok"] is True


def test_run_one_tick_refuses_over_budget(fake_runtime, monkeypatch):
    """End-to-end: tick that would invoke claude → refuses + journals."""
    invoked = {"yes": False}

    def fake_invoke(prompt, **kw):
        invoked["yes"] = True
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(agent_cmd, "_invoke_claude_print", fake_invoke)
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "10")
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 0.20},  # 20 cents
    ])

    events = [{"reason": "heartbeat", "source": "manual"}]
    entry = agent_cmd._run_one_tick(events, dry=False)
    assert entry["outcome"] == "refused-budget"
    assert invoked["yes"] is False, "claude should NOT have been invoked"

    # Tick log got the refusal line.
    lines = config.AGENT_TICKS_LOG.read_text().strip().splitlines()
    assert len(lines) == 1
    logged = json.loads(lines[0])
    assert logged["outcome"] == "refused-budget"
    assert logged["spent_cents"] >= 20
    assert logged["cap_cents"] == 10


def test_run_one_tick_proceeds_under_budget(fake_runtime, monkeypatch):
    fake_stdout = (
        '{"type":"result","total_cost_usd":0.05,'
        '"usage":{"input_tokens":1000,"output_tokens":100}}\n'
    )
    monkeypatch.setattr(agent_cmd, "_invoke_claude_print", lambda prompt, **kw: {
        "exit_code": 0, "stdout": fake_stdout, "stderr": "",
    })
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "100")
    # No prior spend → gate passes.
    events = [{"reason": "heartbeat", "source": "manual"}]
    entry = agent_cmd._run_one_tick(events, dry=False)
    assert entry["outcome"] == "ok"
    assert entry["cost_usd"] == 0.05


def test_dry_tick_skips_budget_gate(fake_runtime, monkeypatch):
    """Dry runs must not be gated — they're for tests + smoke."""
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "1")
    _write_usage_lines(config.AGENT_USAGE_LOG, lines=[
        {"ts": _today() + "T01:00:00Z", "cost_usd": 5.00},  # massively over
    ])
    events = [{"reason": "heartbeat", "source": "manual"}]
    entry = agent_cmd._run_one_tick(events, dry=True)
    assert entry["outcome"] == "dry-skeleton"


def test_malformed_usage_lines_skipped_in_sum(fake_runtime, monkeypatch):
    monkeypatch.setenv("OTTO_AGENT_DAILY_TOKEN_BUDGET", "100")
    log = config.AGENT_USAGE_LOG
    log.parent.mkdir(parents=True, exist_ok=True)
    today = _today()
    log.write_text(
        "not json at all\n"
        + json.dumps({"ts": today + "T01:00:00Z", "cost_usd": 0.30}) + "\n"
        + "{\"unterminated\": \n"
        + json.dumps({"ts": today + "T02:00:00Z", "cost_usd": 0.20}) + "\n"
    )
    check = agent_cmd._budget_check()
    # Just the two valid lines: 0.30 + 0.20 = 0.50 → 50 cents.
    assert check["spent_cents"] in (50, 51)
    assert check["ok"] is True
