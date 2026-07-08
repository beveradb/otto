"""Unit tests for env-var parsing + redaction (multi-VM dashboard)."""
from __future__ import annotations

from otto.daemon import env_vars


def test_redact_short_value_omits_boundary_preview():
    assert env_vars.redact("abc") == "…… (3 chars)"


def test_redact_short_value_at_threshold():
    # Length 15 → still short; 16 → preview kicks in.
    assert env_vars.redact("123456789012345") == "…… (15 chars)"
    assert env_vars.redact("1234567890123456") == "1234…3456 (16 chars)"


def test_redact_long_value_uses_boundary_preview():
    val = "ghp_supersecrettoken4cYCFhhmKp3uYf"
    out = env_vars.redact(val)
    assert out == f"ghp_…3uYf ({len(val)} chars)"


def test_is_secret_keyword_match():
    assert env_vars.is_secret_key("GH_TOKEN")
    assert env_vars.is_secret_key("AGENT_BRAVE_SEARCH_KEY")
    assert env_vars.is_secret_key("CF_ACCESS_CLIENT_SECRET")
    assert env_vars.is_secret_key("INBOUND_EMAIL_PASSWORD")
    assert env_vars.is_secret_key("OTTO_WEB_PUSH_VAPID_PRIVATE_KEY_PATH")
    assert env_vars.is_secret_key("CLOUDFLARE_API_TOKEN")
    assert env_vars.is_secret_key("ALICE_PUSHBULLET_API_KEY")
    assert env_vars.is_secret_key("DISCORD_NOISE_WEBHOOK")
    assert env_vars.is_secret_key("DISCORD_PROD_RELEASES_WEBHOOK")


def test_is_secret_keyword_no_match():
    assert not env_vars.is_secret_key("CLOUDSDK_COMPUTE_REGION")
    assert not env_vars.is_secret_key("GCP_PROJECT")
    assert not env_vars.is_secret_key("OTTO_WORKSPACE_ROOT")
    assert not env_vars.is_secret_key("DISPLAY")


def test_parse_envrc_basic_export():
    content = 'export GH_TOKEN=ghp_abc\nexport GCP_PROJECT="your-gcp-project"\n'
    assert env_vars.parse_envrc(content) == {
        "GH_TOKEN": "ghp_abc",
        "GCP_PROJECT": "your-gcp-project",
    }


def test_parse_envrc_strips_single_and_double_quotes():
    content = "export A='single'\nexport B=\"double\"\nexport C=bare\n"
    assert env_vars.parse_envrc(content) == {"A": "single", "B": "double", "C": "bare"}


def test_parse_envrc_ignores_comments_and_other_directives():
    content = (
        "# leading comment\n"
        "export A=1\n"
        "if [ -z \"$X\" ]; then\n"
        "  export B=2\n"
        "fi\n"
        "source ./other\n"
    )
    parsed = env_vars.parse_envrc(content)
    assert parsed["A"] == "1"
    assert parsed["B"] == "2"
    assert "source" not in parsed


def test_parse_envrc_handles_indented_export():
    content = "    export INDENTED=value\n"
    assert env_vars.parse_envrc(content) == {"INDENTED": "value"}


def test_describe_combines_classify_and_redact():
    out = env_vars.describe("GH_TOKEN", "ghp_supersecrettoken4cYCFhhmKp3uYf", "/etc/wfm/env")
    assert out == {
        "source": "/etc/wfm/env",
        "key": "GH_TOKEN",
        "preview": "ghp_…3uYf (34 chars)",
        "length": 34,
        "secret": True,
    }


def test_describe_non_secret_shows_full_value():
    out = env_vars.describe("GCP_PROJECT", "your-gcp-project", "~/workspace/.envrc")
    assert out == {
        "source": "~/workspace/.envrc",
        "key": "GCP_PROJECT",
        "preview": "your-gcp-project",
        "length": 16,
        "secret": False,
    }


def test_describe_secret_zero_length():
    out = env_vars.describe("EMPTY_TOKEN", "", "/etc/wfm/env")
    assert out["preview"] == "…… (0 chars)"
    assert out["secret"] is True
