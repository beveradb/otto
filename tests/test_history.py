"""Tests for ``otto.commands.history`` (issue #206)."""
from __future__ import annotations

import datetime
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from otto.commands import history


# ---------------------------------------------------------------------------
# GCS primitives — gcloud shell-out wrapper
# ---------------------------------------------------------------------------


def _fake_run(returncode: int, stdout: str = "", stderr: str = ""):
    """Build a CompletedProcess-shaped result for monkeypatching subprocess.run."""
    return SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_gcloud_path_missing_raises_friendly_error(monkeypatch):
    def boom(*a, **kw):
        raise FileNotFoundError("gcloud")
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(history.GcsAccessError) as ei:
        history._run_gcloud(["storage", "ls", "gs://x/"])
    assert "gcloud CLI not found on PATH" in str(ei.value)


def test_gcloud_timeout_raises_friendly_error(monkeypatch):
    def boom(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="gcloud", timeout=30)
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(history.GcsAccessError) as ei:
        history._run_gcloud(["storage", "ls", "gs://x/"], timeout=30)
    assert "timed out" in str(ei.value)


def test_gcloud_403_translated_to_runbook_message(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: _fake_run(1, stderr=(
            "ERROR: (gcloud.storage.ls) HTTPError 403: "
            "wfm-alice@... does not have storage.objects.list access. "
            "Permission 'storage.objects.list' denied on resource."
        )),
    )
    with pytest.raises(history.GcsAccessError) as ei:
        history._run_gcloud(["storage", "ls", "gs://otto-archive/"])
    msg = str(ei.value)
    assert "Permission denied" in msg
    assert "gcloud auth login" in msg
    assert "wfm-archive-bucket-access.md" in msg


def test_gcloud_404_translated_to_friendly_404(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: _fake_run(1, stderr=(
            "ERROR: (gcloud.storage.ls) The following URLs matched no objects: "
            "[gs://otto-archive/2099/01/01/*]"
        )),
    )
    with pytest.raises(history.GcsAccessError) as ei:
        history._run_gcloud(["storage", "ls", "gs://otto-archive/2099/01/01/"])
    assert "not found" in str(ei.value).lower()


def test_gcs_ls_swallows_404_returns_empty(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: _fake_run(1, stderr="No such object: not found"),
    )
    # Empty prefix is normal — `_gcs_ls` translates "not found" into an empty list.
    assert history._gcs_ls("2099/01/01/") == []


def test_gcs_ls_surfaces_403(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run",
        lambda *a, **kw: _fake_run(1, stderr="Permission denied for storage.objects.list"),
    )
    with pytest.raises(history.GcsAccessError):
        history._gcs_ls("2026/04/27/")


def test_gcs_ls_returns_uri_list(monkeypatch):
    out = (
        "gs://otto-archive/2026/04/27/127-A-2026-04-27T03-44-39Z.jsonl\n"
        "gs://otto-archive/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json\n"
        "\n"
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: _fake_run(0, stdout=out))
    uris = history._gcs_ls("2026/04/27/")
    assert uris == [
        "gs://otto-archive/2026/04/27/127-A-2026-04-27T03-44-39Z.jsonl",
        "gs://otto-archive/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json",
    ]


# ---------------------------------------------------------------------------
# Filename parsing + per-day prefix walk
# ---------------------------------------------------------------------------


def test_parse_sidecar_uri_happy():
    res = history._parse_sidecar_uri(
        "gs://otto-archive/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json"
    )
    assert res == (127, "A", "2026-04-27T03-44-39Z")


def test_parse_sidecar_uri_rejects_jsonl():
    """Only metadata sidecars are recognised — jsonl URIs return None."""
    assert history._parse_sidecar_uri(
        "gs://x/2026/04/27/127-A-2026-04-27T03-44-39Z.jsonl"
    ) is None


def test_parse_sidecar_uri_rejects_smoke_files():
    """The ``_smoke/`` test files left from #127's bucket smoke don't match."""
    assert history._parse_sidecar_uri(
        "gs://otto-archive/_smoke/test.txt"
    ) is None


def test_filter_uris_by_slot_and_issue():
    uris = [
        "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json",
        "gs://b/2026/04/27/127-B-2026-04-27T05-44-39Z.metadata.json",
        "gs://b/2026/04/27/130-A-2026-04-27T07-44-39Z.metadata.json",
    ]
    assert history._filter_uris(uris, slot="A", issue=127) == [uris[0]]
    assert history._filter_uris(uris, slot="A", issue=None) == [uris[0], uris[2]]
    assert history._filter_uris(uris, slot=None, issue=130) == [uris[2]]
    assert history._filter_uris(uris, slot=None, issue=None) == uris


def test_date_range_inclusive():
    start = datetime.date(2026, 4, 25)
    end = datetime.date(2026, 4, 28)
    days = list(history._date_range(start, end))
    assert days == [
        datetime.date(2026, 4, 25),
        datetime.date(2026, 4, 26),
        datetime.date(2026, 4, 27),
        datetime.date(2026, 4, 28),
    ]


def test_collect_rows_walks_per_day_prefix(monkeypatch):
    """``_collect_rows`` must call _gcs_ls once per day in range — never a
    bucket-wide ``**`` glob (the brief calls this out explicitly)."""
    seen_prefixes: list[str] = []

    def fake_ls(prefix: str) -> list[str]:
        seen_prefixes.append(prefix)
        if prefix == "2026/04/27/":
            return [
                "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json",
                "gs://b/2026/04/27/130-B-2026-04-27T13-44-39Z.metadata.json",
            ]
        return []

    monkeypatch.setattr(history, "_gcs_ls", fake_ls)

    sidecars = {
        "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json": json.dumps({
            "schema_version": "1", "issue_num": 127, "slot": "A",
            "dispatch_at": "2026-04-27T03:44:39Z", "duration_s": 1961,
            "release_path": "verify-clean-done", "issue_title": "first",
            "prs_landed": [{"repo": "workspace", "checked": True, "pr_url": "130"}],
            "transcript_jsonl_uri": "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.jsonl",
        }),
        "gs://b/2026/04/27/130-B-2026-04-27T13-44-39Z.metadata.json": json.dumps({
            "schema_version": "1", "issue_num": 130, "slot": "B",
            "dispatch_at": "2026-04-27T13:44:39Z", "duration_s": 600,
            "release_path": "force-release", "issue_title": "second",
            "prs_landed": [],
            "transcript_jsonl_uri": "gs://b/2026/04/27/130-B-2026-04-27T13-44-39Z.jsonl",
        }),
    }
    monkeypatch.setattr(history, "_gcs_cat_text", lambda u: sidecars[u])

    rows = history._collect_rows(
        since=datetime.date(2026, 4, 25),
        until=datetime.date(2026, 4, 28),
        slot=None,
        issue=None,
    )

    # Each day in [25,26,27,28] gets its own ls call — 4 prefixes, never ``**``.
    assert seen_prefixes == [
        "2026/04/25/",
        "2026/04/26/",
        "2026/04/27/",
        "2026/04/28/",
    ]
    assert all("**" not in p for p in seen_prefixes)
    # Newest-first ordering by dispatch_at.
    assert [r.issue_num for r in rows] == [130, 127]


def test_collect_rows_filters_jsonl_uris_out(monkeypatch):
    """The ls output mixes .jsonl and .metadata.json — only sidecars are fetched."""
    monkeypatch.setattr(
        history, "_gcs_ls",
        lambda p: [
            "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.jsonl",
            "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json",
        ] if p == "2026/04/27/" else [],
    )
    fetched: list[str] = []

    def fake_cat(uri: str) -> str:
        fetched.append(uri)
        return json.dumps({
            "schema_version": "1", "issue_num": 127, "slot": "A",
            "dispatch_at": "2026-04-27T03:44:39Z", "duration_s": 1,
            "release_path": "x", "issue_title": "t",
            "prs_landed": [],
        })

    monkeypatch.setattr(history, "_gcs_cat_text", fake_cat)

    history._collect_rows(
        since=datetime.date(2026, 4, 27),
        until=datetime.date(2026, 4, 27),
        slot=None, issue=None,
    )
    # Only the sidecar URI was fetched; the .jsonl was filtered out client-side.
    assert fetched == ["gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json"]


def test_collect_rows_skips_malformed_sidecar(monkeypatch, capsys):
    monkeypatch.setattr(
        history, "_gcs_ls",
        lambda p: [
            "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json",
            "gs://b/2026/04/27/130-B-2026-04-27T13-44-39Z.metadata.json",
        ] if p == "2026/04/27/" else [],
    )
    cats = {
        "gs://b/2026/04/27/127-A-2026-04-27T03-44-39Z.metadata.json": "not-json",
        "gs://b/2026/04/27/130-B-2026-04-27T13-44-39Z.metadata.json": json.dumps({
            "schema_version": "1", "issue_num": 130, "slot": "B",
            "dispatch_at": "2026-04-27T13:44:39Z", "duration_s": 1,
            "release_path": "x", "issue_title": "t", "prs_landed": [],
        }),
    }
    monkeypatch.setattr(history, "_gcs_cat_text", lambda u: cats[u])
    rows = history._collect_rows(
        since=datetime.date(2026, 4, 27), until=datetime.date(2026, 4, 27),
        slot=None, issue=None,
    )
    # Bad sidecar is skipped; warning printed to stderr; good row remains.
    assert [r.issue_num for r in rows] == [130]
    assert "warning" in capsys.readouterr().err.lower()


def test_collect_rows_rejects_inverted_range():
    with pytest.raises(ValueError):
        history._collect_rows(
            since=datetime.date(2026, 4, 28),
            until=datetime.date(2026, 4, 25),
            slot=None, issue=None,
        )


# ---------------------------------------------------------------------------
# list_archives end-to-end
# ---------------------------------------------------------------------------


def _stub_collect(monkeypatch, rows: list[history.ArchiveRow]) -> list[dict]:
    """Bypass _collect_rows for end-to-end tests of the formatter."""
    captured: list[dict] = []

    def fake(*, since, until, slot, issue):
        captured.append({"since": since, "until": until, "slot": slot, "issue": issue})
        return rows

    monkeypatch.setattr(history, "_collect_rows", fake)
    return captured


def _row(issue_num=127, slot="A", dispatch_at="2026-04-27T03:44:39Z",
         release="verify-clean-done", duration=1961,
         title="My issue", prs=("workspace#130",)) -> history.ArchiveRow:
    return history.ArchiveRow(
        issue_num=issue_num, slot=slot, dispatch_at=dispatch_at,
        duration_s=duration, release_path=release, issue_title=title,
        prs_landed=prs,
        jsonl_uri=f"gs://b/2026/04/27/{issue_num}-{slot}-x.jsonl",
        metadata_uri=f"gs://b/2026/04/27/{issue_num}-{slot}-x.metadata.json",
        raw_metadata={},
    )


def test_list_archives_human_output_has_required_columns(monkeypatch, capsys):
    _stub_collect(monkeypatch, [_row()])
    rc = history.list_archives(
        since="2026-04-25", until="2026-04-28",
        slot=None, issue=None, limit=50, json_output=False,
    )
    assert rc == 0
    out = capsys.readouterr().out
    # Header columns named in the AC.
    for col in ("DISPATCH", "#", "S", "DUR", "RELEASE", "PRS", "TITLE"):
        assert col in out
    # Row contents.
    assert "127" in out
    assert "A" in out
    assert "verify-clean-done" in out
    assert "workspace#130" in out
    assert "My issue" in out


def test_list_archives_json_output_shape(monkeypatch, capsys):
    _stub_collect(monkeypatch, [_row(issue_num=42)])
    rc = history.list_archives(
        since="2026-04-25", until="2026-04-28",
        slot=None, issue=None, limit=50, json_output=True,
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 1
    assert payload["archives"][0]["issue_num"] == 42
    assert payload["since"] == "2026-04-25"
    assert payload["until"] == "2026-04-28"


def test_list_archives_default_window_is_last_7_days(monkeypatch):
    captured = _stub_collect(monkeypatch, [])
    history.list_archives(
        since=None, until=None,
        slot=None, issue=None, limit=50, json_output=False,
    )
    today = datetime.datetime.now(datetime.timezone.utc).date()
    assert captured[0]["until"] == today
    assert captured[0]["since"] == today - datetime.timedelta(days=7)


def test_list_archives_invalid_date(monkeypatch, capsys):
    rc = history.list_archives(
        since="not-a-date", until=None,
        slot=None, issue=None, limit=50, json_output=False,
    )
    assert rc == 2
    err = capsys.readouterr().err
    assert "invalid date" in err.lower()


def test_list_archives_limit_caps_rows(monkeypatch, capsys):
    rows = [_row(issue_num=n, dispatch_at=f"2026-04-27T0{i}:44:39Z")
            for i, n in enumerate([1, 2, 3, 4, 5])]
    _stub_collect(monkeypatch, rows)
    history.list_archives(
        since=None, until=None,
        slot=None, issue=None, limit=2, json_output=True,
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["count"] == 2


def test_list_archives_friendly_gcs_error_propagates(monkeypatch, capsys):
    def boom(**kw):
        raise history.GcsAccessError(
            "Permission denied reading gs://otto-archive. "
            "Run `gcloud auth login`..."
        )
    monkeypatch.setattr(history, "_collect_rows", boom)
    rc = history.list_archives(
        since=None, until=None,
        slot=None, issue=None, limit=50, json_output=False,
    )
    assert rc == 1
    err = capsys.readouterr().err
    assert "Permission denied" in err
    assert "gcloud auth login" in err


def test_list_archives_empty_result_human_friendly(monkeypatch, capsys):
    _stub_collect(monkeypatch, [])
    rc = history.list_archives(
        since="2026-04-25", until="2026-04-28",
        slot="A", issue=42, limit=50, json_output=False,
    )
    assert rc == 0
    err = capsys.readouterr().err
    assert "No archived sessions" in err
    assert "slot=A" in err
    assert "issue=#42" in err


# ---------------------------------------------------------------------------
# view_archive — transcript renderer
# ---------------------------------------------------------------------------


def _jsonl(*entries: dict) -> str:
    return "\n".join(json.dumps(e) for e in entries)


def test_render_transcript_assistant_text_rendered():
    text = _jsonl({
        "type": "assistant",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [{"type": "text", "text": "Done."}]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "[13:22:45 assistant] Done." in out


def test_render_transcript_tool_use_collapsed_by_default():
    text = _jsonl({
        "type": "assistant",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "git status -s"}},
        ]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "[tool Bash: git status -s]" in out
    assert "command" not in out  # one-line summary only, no JSON dump


def test_render_transcript_tool_use_full_expands_input():
    text = _jsonl({
        "type": "assistant",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "tool_use", "name": "Bash",
             "input": {"command": "git status -s"}},
        ]},
    })
    out = history.render_transcript(jsonl_text=text, full=True)
    assert "[tool_use Bash]" in out
    assert "git status -s" in out
    assert "\"command\"" in out  # JSON-pretty input expanded under --full


def test_render_transcript_system_reminder_elided_by_default():
    text = _jsonl({
        "type": "user",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "text",
             "text": "Hello\n<system-reminder>budget warning</system-reminder>\nworld"},
        ]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "Hello" in out
    assert "world" in out
    assert "[system-reminder elided]" in out
    assert "budget warning" not in out


def test_render_transcript_system_reminder_shown_with_flag():
    text = _jsonl({
        "type": "user",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "text", "text": "<system-reminder>budget warning</system-reminder>"},
        ]},
    })
    out = history.render_transcript(jsonl_text=text, show_reminders=True)
    assert "budget warning" in out


def test_render_transcript_tool_result_size_summary():
    payload = "x" * 4231
    text = _jsonl({
        "type": "user",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "tool_result", "content": payload},
        ]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "[tool_result, 4231 bytes]" in out


def test_render_transcript_thinking_elided_by_default():
    text = _jsonl({
        "type": "assistant",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [
            {"type": "thinking", "thinking": "secret reasoning"},
            {"type": "text", "text": "ok"},
        ]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "secret reasoning" not in out
    assert "ok" in out


def test_render_transcript_skips_malformed_lines():
    text = "not-json\n" + json.dumps({
        "type": "assistant",
        "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [{"type": "text", "text": "good"}]},
    })
    out = history.render_transcript(jsonl_text=text)
    assert "[skipped malformed line:" in out
    assert "good" in out


def test_render_transcript_max_lines_truncates():
    entries = [
        {"type": "assistant", "timestamp": "2026-04-27T13:22:45.000Z",
         "message": {"content": [{"type": "text", "text": f"msg {i}"}]}}
        for i in range(5)
    ]
    out = history.render_transcript(jsonl_text=_jsonl(*entries), max_lines=2)
    assert "msg 0" in out
    assert "msg 1" in out
    assert "msg 4" not in out
    assert "truncated at 2" in out


def test_view_archive_invalid_uri(monkeypatch, capsys):
    rc = history.view_archive(gcs_uri="https://not-gcs/foo")
    assert rc == 2
    assert "must start with gs://" in capsys.readouterr().err


def test_view_archive_no_input(capsys):
    rc = history.view_archive()
    assert rc == 2
    assert "issue number or --uri" in capsys.readouterr().err


def test_view_archive_no_match_for_issue(monkeypatch, capsys):
    monkeypatch.setattr(history, "_collect_rows", lambda **kw: [])
    rc = history.view_archive(issue=999)
    assert rc == 2
    err = capsys.readouterr().err
    assert "no archive found for issue #999" in err


def test_view_archive_multiple_matches_disambiguates(monkeypatch, capsys):
    monkeypatch.setattr(
        history, "_collect_rows",
        lambda **kw: [
            _row(issue_num=127, slot="A", dispatch_at="2026-04-27T03:44:39Z"),
            _row(issue_num=127, slot="A", dispatch_at="2026-04-27T13:44:39Z"),
        ],
    )
    rc = history.view_archive(issue=127)
    assert rc == 2
    err = capsys.readouterr().err
    assert "multiple archives" in err
    assert "--uri" in err


def test_view_archive_renders_transcript_via_uri(monkeypatch, capsys):
    text = _jsonl({
        "type": "assistant", "timestamp": "2026-04-27T13:22:45.000Z",
        "message": {"content": [{"type": "text", "text": "shipped"}]},
    })
    monkeypatch.setattr(history, "_gcs_cat_text", lambda u: text)
    rc = history.view_archive(gcs_uri="gs://b/path/file.jsonl")
    assert rc == 0
    out = capsys.readouterr().out
    assert "# Archive: gs://b/path/file.jsonl" in out
    assert "shipped" in out


def test_view_archive_gcs_error_friendly(monkeypatch, capsys):
    def boom(uri):
        raise history.GcsAccessError("gcloud CLI not found on PATH. ...")
    monkeypatch.setattr(history, "_gcs_cat_text", boom)
    rc = history.view_archive(gcs_uri="gs://b/path/file.jsonl")
    assert rc == 1
    err = capsys.readouterr().err
    assert "gcloud CLI not found on PATH" in err


# ---------------------------------------------------------------------------
# CLI argparse adapter
# ---------------------------------------------------------------------------


def test_cli_list_routes_through_list_archives(monkeypatch):
    captured = {}

    def fake(**kw):
        captured.update(kw)
        return 0

    monkeypatch.setattr(history, "list_archives", fake)
    args = SimpleNamespace(
        since="2026-04-01", until="2026-04-28",
        slot="A", issue=42, limit=10, json_output=True,
    )
    rc = history.cli_list(args)
    assert rc == 0
    assert captured == {
        "since": "2026-04-01", "until": "2026-04-28",
        "slot": "A", "issue": 42, "limit": 10, "json_output": True,
    }


def test_cli_view_routes_through_view_archive(monkeypatch):
    captured = {}

    def fake(**kw):
        captured.update(kw)
        return 0

    monkeypatch.setattr(history, "view_archive", fake)
    args = SimpleNamespace(
        issue=127, uri=None, full=True, show_reminders=False, max_lines=20,
    )
    rc = history.cli_view(args)
    assert rc == 0
    assert captured == {
        "issue": 127, "gcs_uri": None, "full": True,
        "show_reminders": False, "max_lines": 20,
    }
