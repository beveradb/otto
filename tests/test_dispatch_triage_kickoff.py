"""Issue #149 PR 5 — `kind="triage"` dispatch picks the triage-kickoff template.

A `needs-triage` issue dispatched as a triage worker:
- reads from `triage-kickoff.md`, NOT `worker-kickoff.md`
- writes `session_kind: "triage"` onto `active_workers[slot]`
- flips the issue's state label `needs-triage` → `triaging`

Implementation dispatches (`kind="impl"`, the default) keep the prior
behaviour: `worker-kickoff.md`, `session_kind: "impl"`, `backlog` →
`in-progress`.
"""
from unittest.mock import MagicMock

import pytest

from otto.commands import dispatch


@pytest.fixture
def triage_env(monkeypatch, tmp_path):
    """Same plumbing as test_dispatch.fake_env but stubs *both* kickoff templates
    so we can assert the right one was picked by inspecting the kickoff text.
    """
    from otto import state, log
    from otto.commands import dispatch as dispatch_mod

    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    monkeypatch.setattr(dispatch_mod, "CLAUDE_PROJECT_DIR", claude_dir)
    monkeypatch.setattr(dispatch_mod, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(
        dispatch_mod, "_wait_for_clear_marker", lambda **kw: True,
    )
    monkeypatch.setattr(
        dispatch_mod, "_capture_claude_session_uuid",
        lambda *a, **kw: "fake-session",
    )

    # Two distinct stub templates whose body is unambiguously identifiable.
    templates_dir = tmp_path / "templates"
    templates_dir.mkdir()
    (templates_dir / "worker-kickoff.md").write_text(
        "IMPL-KICKOFF slot {{slot}} on #{{issue_num}}: {{title}}\n"
    )
    (templates_dir / "triage-kickoff.md").write_text(
        "TRIAGE-KICKOFF slot {{slot}} on #{{issue_num}}: {{title}}\n"
    )
    monkeypatch.setattr(
        dispatch_mod, "KICKOFF_TEMPLATE", templates_dir / "worker-kickoff.md",
    )
    monkeypatch.setattr(
        dispatch_mod,
        "TRIAGE_KICKOFF_TEMPLATE",
        templates_dir / "triage-kickoff.md",
    )

    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="UUID-M", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="UUID-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="UUID-B", name="wfm-worker-B")
    state.register_pane(s, "C", iterm_session_uuid="UUID-C", name="wfm-worker-C")
    state.save(s)

    return tmp_path


def _stub_gh(monkeypatch, *, state_label_value: str):
    """Stub gh.issue_view to return an issue in the given state."""
    from otto import gh
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {
        "title": "Vague request",
        "body": "## Brief\nfix the thing\n",
        "state": "OPEN",
        "labels": [
            {"name": f"otto:state:{state_label_value}"},
            {"name": "otto:assignee:alice"},
        ],
    })
    edit_calls: list[dict] = []
    monkeypatch.setattr(
        gh, "issue_edit",
        lambda num, **kw: edit_calls.append({"num": num, **kw}),
    )
    return edit_calls


def test_triage_dispatch_uses_triage_kickoff_template(triage_env, monkeypatch):
    """Triage dispatch must read from triage-kickoff.md, not worker-kickoff.md."""
    from otto import state
    edit_calls = _stub_gh(monkeypatch, state_label_value="needs-triage")

    backend = MagicMock()
    dispatch.dispatch(
        num=999, slot="B", backend=backend,
        kind=dispatch.DISPATCH_KIND_TRIAGE,
    )

    # Two send_text calls: /clear, then the kickoff.
    sent_kickoff = backend.send_text.call_args_list[1][0][1]
    assert "TRIAGE-KICKOFF" in sent_kickoff, (
        f"expected triage-kickoff template to be used; got {sent_kickoff!r}"
    )
    assert "IMPL-KICKOFF" not in sent_kickoff
    assert "slot B on #999" in sent_kickoff

    # session_kind must be recorded on the active worker entry.
    s = state.load()
    assert s["active_workers"]["B"]["session_kind"] == "triage"
    assert s["active_workers"]["B"]["issue_num"] == 999

    # GH state flip: needs-triage → triaging.
    assert any(
        "otto:state:triaging" in (call.get("add_labels") or [])
        and "otto:state:needs-triage" in (call.get("remove_labels") or [])
        for call in edit_calls
    ), f"expected needs-triage→triaging label flip; got {edit_calls!r}"


def test_impl_dispatch_uses_worker_kickoff_template(triage_env, monkeypatch):
    """Sanity: implementation dispatch (default kind) still uses worker-kickoff.md."""
    from otto import state
    edit_calls = _stub_gh(monkeypatch, state_label_value="backlog")

    backend = MagicMock()
    dispatch.dispatch(num=712, slot="A", backend=backend)

    sent_kickoff = backend.send_text.call_args_list[1][0][1]
    assert "IMPL-KICKOFF" in sent_kickoff
    assert "TRIAGE-KICKOFF" not in sent_kickoff

    s = state.load()
    assert s["active_workers"]["A"]["session_kind"] == "impl"

    assert any(
        "otto:state:in-progress" in (call.get("add_labels") or [])
        and "otto:state:backlog" in (call.get("remove_labels") or [])
        for call in edit_calls
    ), f"expected backlog→in-progress label flip; got {edit_calls!r}"


def test_triage_dispatch_refuses_non_needs_triage_state(triage_env, monkeypatch):
    """Triage dispatch must reject an issue that's not in `needs-triage`.

    The post-dispatch label flip would silently mis-state the issue if we
    let `kind="triage"` run against a `backlog` (or any other) issue. Refuse
    upfront with a clear error.
    """
    _stub_gh(monkeypatch, state_label_value="backlog")
    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="needs-triage"):
        dispatch.dispatch(
            num=999, slot="B", backend=backend,
            kind=dispatch.DISPATCH_KIND_TRIAGE,
        )


def test_impl_dispatch_refuses_needs_triage_state(triage_env, monkeypatch):
    """Symmetric guard: kind=impl on a needs-triage issue is refused.

    The legacy behaviour was "any state ≠ backlog → reject"; the new
    structured `kind` accessor preserves that for impl while letting triage
    pass through cleanly.
    """
    _stub_gh(monkeypatch, state_label_value="needs-triage")
    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="backlog"):
        dispatch.dispatch(num=999, slot="B", backend=backend)


def test_unknown_kind_rejected(triage_env, monkeypatch):
    """Defensive: reject typos / unknown kinds at dispatch time."""
    _stub_gh(monkeypatch, state_label_value="backlog")
    backend = MagicMock()
    with pytest.raises(dispatch.DispatchError, match="unknown dispatch kind"):
        dispatch.dispatch(num=999, slot="B", backend=backend, kind="bogus")
