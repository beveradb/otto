import importlib
import os

import otto.config as config


def test_identifiers_have_no_aquarius_defaults():
    # With the generic test config (or the baked-in default), config carries
    # no Aquarius-branded identifiers. This guard is intentionally written
    # against the historical Aquarius org literal, so it must NOT be swept by
    # the generic-fixture find/replace.
    assert config.WORKSPACE_REPO.split("/")[0] != "Aquarius-Human-AI"
    assert "aquarius" not in config.WORKSPACE_REPO.lower()
    assert config.LABEL_PREFIX == "otto:"


def test_label_helpers_follow_prefix():
    assert config.state_label("backlog") == f"{config.LABEL_PREFIX}state:backlog"


def test_repos_reflect_loaded_config(tmp_path):
    cfg = tmp_path / "otto.yaml"
    cfg.write_text("owner: acme\nrepos: [web, api]\nlabel_prefix: 'x:'\n")
    # NOTE: the suite-wide config comes from OTTO_CONFIG (set in conftest.py
    # before any test module imports otto.config). We save/restore it around
    # the reload here rather than relying on monkeypatch.undo(), which would
    # also tear down the shared function-scoped autouse fixtures mid-test.
    prev = os.environ.get("OTTO_CONFIG")
    os.environ["OTTO_CONFIG"] = str(cfg)
    try:
        importlib.reload(config)
        assert config.REPOS == ("web", "api")
        assert config.WORKSPACE_REPO == "acme/web"
        assert config.LABEL_PREFIX == "x:"
    finally:
        if prev is None:
            os.environ.pop("OTTO_CONFIG", None)
        else:
            os.environ["OTTO_CONFIG"] = prev
        importlib.reload(config)
