"""Unit tests for host_facts.collect and its helpers (multi-VM dashboard).

Each helper is tested independently with mocks. ``collect`` is tested
once end-to-end with all helpers mocked.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from otto.daemon import host_facts


def test_uptime_seconds_parses_proc_uptime(tmp_path):
    p = tmp_path / "uptime"
    p.write_text("12345.67 9876.54\n")
    assert host_facts._uptime_seconds(proc_uptime=str(p)) == 12345


def test_uptime_seconds_returns_zero_on_missing_file(tmp_path):
    p = tmp_path / "nope"
    assert host_facts._uptime_seconds(proc_uptime=str(p)) == 0


def test_disk_usage_returns_pct_rounded():
    # shutil.disk_usage returns (total, used, free) in bytes.
    fake = (49 * 1024**3, 22 * 1024**3, 27 * 1024**3)  # 22/49 GB ~= 45%
    with patch("otto.daemon.host_facts.shutil.disk_usage", return_value=fake):
        out = host_facts._disk_usage("/")
    assert out == {"used_gb": 22.0, "total_gb": 49.0, "pct": 45}


def test_disk_usage_returns_empty_on_missing_path():
    with patch(
        "otto.daemon.host_facts.shutil.disk_usage",
        side_effect=FileNotFoundError,
    ):
        assert host_facts._disk_usage("/nope") == {}


def test_git_head_extracts_sha_subject_dirty():
    fake_outputs = {
        ("git", "fetch", "origin", "main", "--quiet"): "",
        ("git", "log", "-1", "--format=%h\t%s"): "994cfd3\tfix(wfm-bootstrap): soft-timeout",
        ("git", "status", "--porcelain"): "?? screenshots/x.png\n M src/foo.py\nAM src/bar.py\n",
        ("git", "rev-list", "--count", "HEAD..origin/main"): "0",
    }

    def fake_run(args, **kwargs):
        key = tuple(args[args.index("git"):])
        # Strip the leading -C path arg pair from the lookup key.
        for prefix in (("git", "-C"),):
            if key[: len(prefix)] == prefix:
                key = (key[0],) + key[len(prefix) + 1 :]
        out = fake_outputs.get(key)
        if out is None:
            raise AssertionError(f"unexpected git call: {args}")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout=out, stderr="")

    # Reset the fetch cache so the fetch always fires in this test.
    host_facts._last_git_fetch_ts = 0.0

    with patch("otto.daemon.host_facts.subprocess.run", side_effect=fake_run):
        out = host_facts._git_head("/home/x/workspace")
    assert out == {
        "sha": "994cfd3",
        "subject": "fix(wfm-bootstrap): soft-timeout",
        "behind_origin": 0,
        "untracked_count": 1,
        "modified_count": 2,
    }


def test_git_head_returns_empty_on_failure():
    with patch(
        "otto.daemon.host_facts.subprocess.run",
        side_effect=FileNotFoundError,
    ):
        assert host_facts._git_head("/home/x/workspace") == {}


def test_systemctl_is_active_returns_active():
    cp = subprocess.CompletedProcess(args=[], returncode=0, stdout="active\n", stderr="")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._systemctl_is_active("wfm-bootstrap.service") == "active"


def test_systemctl_is_active_returns_failed():
    cp = subprocess.CompletedProcess(args=[], returncode=3, stdout="failed\n", stderr="")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._systemctl_is_active("wfm-bootstrap.service") == "failed"


def test_tmux_pane_count_zero_on_no_session():
    cp = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="no server")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._tmux_pane_count("wfm") == 0


def test_tmux_pane_count_counts_lines():
    cp = subprocess.CompletedProcess(args=[], returncode=0, stdout="%0\n%1\n%2\n%3\n", stderr="")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._tmux_pane_count("wfm") == 4


def test_claude_pids_count():
    cp = subprocess.CompletedProcess(args=[], returncode=0, stdout="3\n", stderr="")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._claude_pids() == 3


def test_claude_pids_zero_on_pgrep_no_match():
    # pgrep exits 1 with empty stdout when no procs match.
    cp = subprocess.CompletedProcess(args=[], returncode=1, stdout="", stderr="")
    with patch("otto.daemon.host_facts.subprocess.run", return_value=cp):
        assert host_facts._claude_pids() == 0


def test_collect_env_vars_combines_etc_and_envrc(tmp_path):
    keys_file = tmp_path / "env.keys"
    keys_file.write_text("GH_TOKEN\nGCP_PROJECT\n")
    envrc = tmp_path / ".envrc"
    envrc.write_text("export FIRECRAWL_API_KEY=fc-secret-1234567890\nexport DISPLAY=:99\n")

    fake_environ = {"GH_TOKEN": "ghp_abc1234567def890", "GCP_PROJECT": "your-gcp-project"}

    out = host_facts._collect_env_vars(
        env_keys_file=str(keys_file),
        envrc_file=str(envrc),
        environ=fake_environ,
    )
    sources = {(e["source"], e["key"]) for e in out}
    assert ("/etc/wfm/env", "GH_TOKEN") in sources
    assert ("/etc/wfm/env", "GCP_PROJECT") in sources
    assert ("~/workspace/.envrc", "FIRECRAWL_API_KEY") in sources
    assert ("~/workspace/.envrc", "DISPLAY") in sources


def test_collect_env_vars_handles_missing_files(tmp_path):
    # Both files absent → empty result, no exception.
    assert host_facts._collect_env_vars(
        env_keys_file=str(tmp_path / "nope1"),
        envrc_file=str(tmp_path / "nope2"),
        environ={},
    ) == []


def test_collect_env_vars_dedupes_across_sources(tmp_path):
    """A key present in both /etc/wfm/env (via env.keys + os.environ)
    and ~/workspace/.envrc should appear once, attributed to the first
    source (/etc/wfm/env)."""
    keys_file = tmp_path / "env.keys"
    keys_file.write_text("GH_TOKEN\n")
    envrc = tmp_path / ".envrc"
    envrc.write_text("export GH_TOKEN=from-envrc\nexport GCP_PROJECT=p\n")

    out = host_facts._collect_env_vars(
        env_keys_file=str(keys_file),
        envrc_file=str(envrc),
        environ={"GH_TOKEN": "from-etc-wfm-env"},
    )

    gh_rows = [e for e in out if e["key"] == "GH_TOKEN"]
    assert len(gh_rows) == 1
    assert gh_rows[0]["source"] == "/etc/wfm/env"
    # GCP_PROJECT (only in .envrc) still appears
    assert any(e["key"] == "GCP_PROJECT" for e in out)


def test_collect_returns_full_payload(tmp_path):
    """End-to-end: collect() returns a dict with every key the heartbeat
    schema expects, with each helper mocked to a stable value."""
    with patch.object(host_facts, "_uptime_seconds", return_value=678123), \
         patch.object(host_facts, "_disk_usage", side_effect=[
             {"used_gb": 22.0, "total_gb": 49.0, "pct": 45},
             {"used_gb": 0.05, "total_gb": 9.8, "pct": 1},
         ]), \
         patch.object(host_facts, "_git_head", return_value={
             "sha": "994cfd3", "subject": "fix(...)",
             "behind_origin": 0, "untracked_count": 0, "modified_count": 0,
         }), \
         patch.object(host_facts, "_systemctl_is_active", return_value="active"), \
         patch.object(host_facts, "_tmux_pane_count", return_value=4), \
         patch.object(host_facts, "_claude_pids", return_value=4), \
         patch.object(host_facts, "_collect_env_vars", return_value=[
             {"source": "/etc/wfm/env", "key": "GH_TOKEN",
              "preview": "ghp_…0def (20 chars)", "length": 20, "secret": True},
         ]), \
         patch("os.uname") as fake_uname:
        fake_uname.return_value.release = "6.1.0-44-cloud-amd64"
        out = host_facts.collect("/home/x/workspace")

    assert out["uptime_seconds"] == 678123
    assert out["kernel"] == "6.1.0-44-cloud-amd64"
    assert out["disk"]["root"]["pct"] == 45
    assert out["disk"]["runtime"]["pct"] == 1
    assert out["git_head"]["sha"] == "994cfd3"
    assert out["bootstrap_state"] == "active"
    assert out["tmux_pane_count"] == 4
    assert out["claude_pids"] == 4
    assert len(out["env_vars"]) == 1
