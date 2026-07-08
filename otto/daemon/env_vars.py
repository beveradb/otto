"""Env-var parsing + redaction for the multi-VM dashboard.

Pure functions — no IO. Callers (host_facts.collect) read the source
files and pass content into ``parse_envrc``; ``/etc/wfm/env.keys`` is
read separately and combined with ``os.environ`` lookups for values.
"""
from __future__ import annotations

import re

# Heuristic — keys matching these substrings are treated as secret. Errs
# toward false positives (more redaction) — the cost of an over-redacted
# CLOUDSDK value is "operator can't see it" while the cost of an
# under-redacted token is a leak. ``webhook`` is included because
# Discord/Slack webhook URLs are bearer-style credentials (the URL IS
# the secret). Structural credentials like proxy strings
# (``host:port:user:pass``) don't match a keyword pattern; we accept
# those as known false negatives — operators set them in .envrc anyway.
_SECRET_PATTERN = re.compile(
    r"(?i)(token|key|secret|password|private|credential|api|webhook)"
)

# Indented-or-not, ``export NAME=value``. Captures the value verbatim
# (no shell expansion). Caller strips matched outer quotes.
_EXPORT_LINE = re.compile(r"^\s*export\s+([A-Z_][A-Z_0-9]*)=(.*)$")

# Length below which boundary-preview (first 4 + last 4) leaks too much.
# Set at 16 (rather than 12) so 15-char human-set passwords like
# INBOUND_EMAIL_PASSWORD don't leak ~50% of their content via the
# boundary preview. Random API tokens are typically 32-128 chars and
# stay well above the floor.
_PREVIEW_FLOOR = 16


def is_secret_key(key: str) -> bool:
    """Return True if ``key`` matches the secret-keyword heuristic."""
    return bool(_SECRET_PATTERN.search(key))


def redact(value: str) -> str:
    """Return a previewed form of ``value`` safe to ship to the dashboard.

    For values < 16 chars, no boundary preview (``…… (N chars)``).
    For values >= 16 chars, ``<first 4>…<last 4> (N chars)``.
    """
    n = len(value)
    if n < _PREVIEW_FLOOR:
        return f"…… ({n} chars)"
    return f"{value[:4]}…{value[-4:]} ({n} chars)"


def parse_envrc(content: str) -> dict[str, str]:
    """Parse a `.envrc` file's content into a {key: value} map.

    Recognises ``export NAME=value`` lines (optionally indented). Strips
    matched outer single or double quotes. Lines that don't match are
    ignored — direnv-isms (``source``, ``if/fi``, comments) cause no
    error.
    """
    out: dict[str, str] = {}
    for line in content.splitlines():
        m = _EXPORT_LINE.match(line)
        if not m:
            continue
        key = m.group(1)
        raw = m.group(2)
        # Strip a matched outer quote pair. Anything else is taken verbatim.
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
            raw = raw[1:-1]
        out[key] = raw
    return out


def describe(key: str, value: str, source: str) -> dict:
    """Return the wire-shape dict for one env var.

    Shape:
        {"source": str, "key": str, "preview": str, "length": int,
         "secret": bool}

    For secret keys, ``preview`` is redacted; for non-secret keys, the
    raw value is sent through. Length is the unredacted length.
    """
    secret = is_secret_key(key)
    preview = redact(value) if secret else value
    return {
        "source": source,
        "key": key,
        "preview": preview,
        "length": len(value),
        "secret": secret,
    }
