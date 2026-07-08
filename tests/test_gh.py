import json
import subprocess

import pytest

from otto import gh


def fake_run_factory(stdout: str = "", returncode: int = 0, stderr: str = ""):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(args=cmd, returncode=returncode, stdout=stdout, stderr=stderr)
    return fake_run


def test_issue_view_returns_parsed_json(monkeypatch):
    payload = {"title": "Test", "body": "B", "labels": [{"name": "otto:state:backlog"}]}
    monkeypatch.setattr(subprocess, "run", fake_run_factory(json.dumps(payload)))
    result = gh.issue_view(712, repo="acme/workspace")
    assert result["title"] == "Test"
    assert result["labels"] == [{"name": "otto:state:backlog"}]


def test_issue_view_passes_correct_args(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="{}", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_view(712, repo="acme/workspace")
    assert captured["cmd"][:3] == ["gh", "issue", "view"]
    assert "712" in captured["cmd"]
    assert "acme/workspace" in " ".join(captured["cmd"])
    assert "--json" in captured["cmd"]


def test_issue_create_returns_url(monkeypatch):
    monkeypatch.setattr(subprocess, "run", fake_run_factory("https://github.com/x/y/issues/123\n"))
    url = gh.issue_create(
        repo="acme/workspace",
        title="T",
        body="B",
        labels=["otto:state:backlog"],
    )
    assert url == "https://github.com/x/y/issues/123"


def test_issue_create_includes_all_labels(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="https://x/y/issues/1\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_create(
        repo="acme/workspace",
        title="T",
        body="B",
        labels=["otto:state:backlog", "otto:assignee:alice", "otto:repo:backend"],
    )
    cmd = captured["cmd"]
    label_args = [c for i, c in enumerate(cmd) if cmd[i-1] == "--label"]
    assert "otto:state:backlog" in label_args
    assert "otto:assignee:alice" in label_args
    assert "otto:repo:backend" in label_args


def test_issue_search_returns_list(monkeypatch):
    payload = [
        {"number": 715, "title": "Foo"},
        {"number": 689, "title": "Bar"},
    ]
    monkeypatch.setattr(subprocess, "run", fake_run_factory(json.dumps(payload)))
    results = gh.issue_search(
        repo="acme/workspace",
        query="conversation history",
        labels=["otto:"],
    )
    assert len(results) == 2
    assert results[0]["number"] == 715


def test_issue_edit_calls_gh(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_edit(
        712,
        repo="acme/workspace",
        add_labels=["otto:state:in-progress"],
        remove_labels=["otto:state:backlog"],
        body="new body",
    )
    cmd = captured["cmd"]
    assert "--add-label" in cmd
    assert "otto:state:in-progress" in cmd
    assert "--remove-label" in cmd
    assert "otto:state:backlog" in cmd
    assert "--body-file" in cmd or "--body" in cmd


def test_issue_edit_no_op_when_nothing_to_change(monkeypatch):
    """issue_edit with no body and no labels must not invoke gh."""
    called = {"count": 0}
    def fake_run(cmd, **kwargs):
        called["count"] += 1
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_edit(712, repo="X")
    assert called["count"] == 0


def test_issue_close_calls_gh(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_close(712, repo="acme/workspace")
    assert captured["cmd"][:3] == ["gh", "issue", "close"]


def test_label_create_idempotent(monkeypatch):
    """If label already exists, gh returns nonzero — function should not raise."""
    monkeypatch.setattr(
        subprocess,
        "run",
        fake_run_factory(stderr="already exists", returncode=1),
    )
    # should not raise
    gh.label_create(repo="X", name="otto:state:backlog", color="ededed")


def test_gh_call_raises_on_unexpected_error(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        fake_run_factory(stderr="auth required", returncode=1),
    )
    with pytest.raises(gh.GhError):
        gh.issue_view(712, repo="X")


def test_issue_comment_returns_html_url_and_created_at(monkeypatch):
    """Workspace#308: issue_comment must return ``created_at`` so callers
    can bump ``last_triage_seen_comment`` and prevent re_triage flap."""
    payload = {
        "html_url": "https://github.com/x/y/issues/720#issuecomment-1234",
        "created_at": "2026-04-28T14:07:43Z",
        "id": 1234,
        "body": "ignored",
    }
    captured = {}

    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        captured["input"] = kwargs.get("input")
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout=json.dumps(payload), stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = gh.issue_comment(720, repo="acme/workspace", body="hello")

    assert result == {
        "html_url": "https://github.com/x/y/issues/720#issuecomment-1234",
        "created_at": "2026-04-28T14:07:43Z",
    }
    # Stdin payload to gh api carries the body verbatim — multi-line safe.
    assert json.loads(captured["input"]) == {"body": "hello"}
    # Routes through gh api on the comments endpoint.
    assert captured["cmd"][:2] == ["gh", "api"]
    assert "repos/acme/workspace/issues/720/comments" in captured["cmd"]


def test_issue_comment_raises_on_failure(monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        fake_run_factory(stderr="rate limited", returncode=1),
    )
    with pytest.raises(gh.GhError):
        gh.issue_comment(720, repo="X", body="hello")


# ---------------------------------------------------------------------------
# issue_cross_referenced_prs (workspace#1503) — cross-reference timeline scan
# ---------------------------------------------------------------------------


def _xref_payload(nodes):
    return json.dumps(
        {"data": {"repository": {"issue": {"timelineItems": {"nodes": nodes}}}}}
    )


def _pr_node(num, name_with_owner):
    return {"source": {"number": num, "repository": {"nameWithOwner": name_with_owner}}}


def test_xref_prs_returns_same_org_pr_refs(monkeypatch):
    nodes = [
        _pr_node(1497, "acme/workspace"),
        _pr_node(700, "acme/backend"),
    ]
    monkeypatch.setattr(subprocess, "run", fake_run_factory(_xref_payload(nodes)))
    refs = gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    assert refs == [("workspace", 1497), ("backend", 700)]


def test_xref_prs_filters_non_pr_sources(monkeypatch):
    """Issue→issue cross-refs arrive as empty {} source nodes → dropped."""
    nodes = [{"source": {}}, _pr_node(1497, "acme/workspace"), {"source": {}}]
    monkeypatch.setattr(subprocess, "run", fake_run_factory(_xref_payload(nodes)))
    refs = gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    assert refs == [("workspace", 1497)]


def test_xref_prs_drops_cross_org(monkeypatch):
    nodes = [
        _pr_node(5, "SomeoneElse/fork"),
        _pr_node(1497, "acme/workspace"),
    ]
    monkeypatch.setattr(subprocess, "run", fake_run_factory(_xref_payload(nodes)))
    refs = gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    assert refs == [("workspace", 1497)]


def test_xref_prs_dedupes(monkeypatch):
    nodes = [
        _pr_node(1497, "acme/workspace"),
        _pr_node(1497, "acme/workspace"),
    ]
    monkeypatch.setattr(subprocess, "run", fake_run_factory(_xref_payload(nodes)))
    refs = gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    assert refs == [("workspace", 1497)]


def test_xref_prs_empty_when_no_timeline(monkeypatch):
    monkeypatch.setattr(subprocess, "run", fake_run_factory(_xref_payload([])))
    refs = gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    assert refs == []


def test_xref_prs_passes_graphql_args(monkeypatch):
    captured = {}
    def fake_run(cmd, **kwargs):
        captured["cmd"] = cmd
        return subprocess.CompletedProcess(args=cmd, returncode=0,
                                           stdout=_xref_payload([]), stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
    cmd = captured["cmd"]
    assert cmd[:3] == ["gh", "api", "graphql"]
    joined = " ".join(cmd)
    assert "owner=acme" in joined
    assert "name=workspace" in joined
    assert "num=1494" in joined
    assert "CROSS_REFERENCED_EVENT" in joined


def test_xref_prs_raises_on_gh_failure(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", fake_run_factory(stderr="graphql error", returncode=1),
    )
    with pytest.raises(gh.GhError):
        gh.issue_cross_referenced_prs(1494, repo="acme/workspace")
