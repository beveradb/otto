"""Mint GitHub App installation tokens for otto action attribution (workspace#1424).

Today every WFM-toolchain GitHub write (daemon auto-release comments, ``wfm`` CLI
comment/label writes — everything funnelling through ``otto.gh``) goes out under
Alice's PAT (``@alice``). That makes the system's posts indistinguishable
from Alice's own, which breaks author-based discrimination: the engagement-reset
clock in ``pr_review_auto_release`` and the ``/approve`` guard in
``redispatch_on_approve`` can't tell "the otto system acted" from "a human acted".

This module mints a short-lived **installation access token** for the org-owned
``otto-bot`` GitHub App (App ID ``<your App ID>``) so those writes can be
re-authored as ``otto-bot[bot]``. ``otto.gh`` calls
``token_for_repo(repo)`` for each write; the daemon rules call ``is_bot_author``
to exclude bot-authored activity from the human-engagement / human-/approve
computations.

Design (mirrors ``web_push``'s VAPID-PEM handling):

* Credentials come from the VM env rendered by ``bootstrap/refresh-env.sh``:
  ``OTTO_BOT_APP_ID`` (the App id) and ``OTTO_BOT_PRIVATE_KEY_PATH`` (a path to the
  ``.pem`` on disk, ``root:<engineer> 0640``). An inline ``OTTO_BOT_PRIVATE_KEY``
  env var is honoured as a dev/non-VM fallback.
* **Fail-soft everywhere.** Missing creds, a JWT error, a GitHub hiccup, or a repo
  the App is not installed on → ``token_for_repo`` returns ``None`` and the caller
  falls back to the ambient ``GH_TOKEN`` (the engineer PAT). A token-mint failure
  must never crash a daemon tick or block a ``wfm`` command.
* **Per-repo scoping.** The App is installed on workspace/backend/frontend/bot
  only. ``GET /repos/{owner}/{repo}/installation`` returns 404 for any other repo
  (protocol, e2e-sites), so those writes transparently fall back to the PAT.
* **Caching.** The ``repo→installation_id`` lookup (incl. negative results) and the
  ``installation_id→token`` mint are cached so steady-state posting doesn't
  round-trip to GitHub on every comment.

PyJWT (``jwt``) + ``cryptography`` provide RS256 signing; ``requests`` is already a
daemon dependency (``control_plane_client``). All three are imported lazily so a
non-bot install (no creds) never requires them.
"""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

logger = logging.getLogger(__name__)

# The bot's comment-author login on GitHub. App tokens post as
# ``<app-slug>[bot]``; the slug is ``otto-bot``.
BOT_LOGIN = "otto-bot[bot]"

_GITHUB_API = "https://api.github.com"
_API_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
}
_HTTP_TIMEOUT_S = 8.0

# JWT lifetime: GitHub allows up to 10 min. Use 9 min and backdate ``iat`` 60s to
# tolerate clock skew between the VM and GitHub (per GitHub's own guidance).
_JWT_TTL_S = 9 * 60
_JWT_BACKDATE_S = 60

# Installation-token cache refresh margin: re-mint when within this margin of
# expiry so an in-flight write never races a same-second expiry.
_TOKEN_REFRESH_MARGIN_S = 5 * 60
# Positive ``repo→installation_id`` results are stable (installs rarely change);
# negatives (repo not installed) are re-checked sooner in case an install lands.
_INSTALL_POS_TTL_S = 60 * 60
_INSTALL_NEG_TTL_S = 10 * 60

# Module-level caches. ``installation_id`` may be ``None`` (negative cache).
_install_id_cache: dict[str, tuple[int | None, float]] = {}
_token_cache: dict[int, tuple[str, float]] = {}
# The signed App JWT, memoized with its expiry so steady-state writes don't
# re-read the PEM off disk and RSA-sign on every call. ``(jwt, exp_epoch)``.
_jwt_cache: tuple[str, float] | None = None


def _clock() -> float:
    """Indirection over ``time.time()`` so tests can pin the clock."""
    return time.time()


def reset_caches() -> None:
    """Clear the module caches. For tests (and after a credential rotation)."""
    global _jwt_cache
    _install_id_cache.clear()
    _token_cache.clear()
    _jwt_cache = None


def is_bot_author(login: str | None) -> bool:
    """True if ``login`` is the otto bot (or any GitHub App ``…[bot]`` actor).

    Used by the daemon rules to keep the otto system's own posts out of the
    human-engagement / human-``/approve`` computations. Errs toward treating any
    ``[bot]`` suffix as non-human — a real human login never ends in ``[bot]``.
    """
    if not login:
        return False
    return login == BOT_LOGIN or login.endswith("[bot]")


def _app_credentials() -> tuple[str, str] | None:
    """Return ``(app_id, pem)`` from the env, or ``None`` if unconfigured.

    ``OTTO_BOT_PRIVATE_KEY_PATH`` (a file) is preferred — that's what the VM
    renders. ``OTTO_BOT_PRIVATE_KEY`` (inline PEM) is a dev/non-VM fallback. A
    configured-but-unreadable key path is logged and treated as unconfigured
    (fail-soft → PAT).
    """
    app_id = (os.environ.get("OTTO_BOT_APP_ID") or "").strip()
    if not app_id:
        return None

    pem = ""
    key_path = (os.environ.get("OTTO_BOT_PRIVATE_KEY_PATH") or "").strip()
    if key_path:
        try:
            pem = Path(key_path).read_text(encoding="utf-8").strip()
        except OSError as exc:
            # Don't give up yet — fall through to the inline ``OTTO_BOT_PRIVATE_KEY``
            # fallback. This matters during first activation (env points at the PEM
            # path before refresh-env has written the file) and for a dev who sets
            # both. Still fail-soft → PAT if neither yields a key.
            logger.warning(
                "otto bot key path %s unreadable: %s — trying inline key", key_path, exc
            )
    if not pem:
        pem = (os.environ.get("OTTO_BOT_PRIVATE_KEY") or "").strip()
    if not pem:
        return None
    return app_id, pem


def _app_jwt(app_id: str, pem: str) -> str | None:
    """Sign a short-lived App JWT (RS256). ``None`` on any signing failure."""
    try:
        import jwt  # PyJWT — lazy so non-bot installs don't require it
    except ImportError:  # pragma: no cover — installed on the VM
        logger.warning("PyJWT not installed — cannot mint otto bot token")
        return None
    now = int(_clock())
    payload = {
        "iat": now - _JWT_BACKDATE_S,
        "exp": now + _JWT_TTL_S,
        "iss": app_id,
    }
    try:
        return jwt.encode(payload, pem, algorithm="RS256")
    except Exception as exc:  # bad key, etc. — fail-soft
        logger.warning("otto bot JWT signing failed: %s", exc)
        return None


def _current_app_jwt() -> str | None:
    """Return a valid signed App JWT, memoized until near expiry.

    Avoids re-reading the PEM off disk and RSA-signing on every write. Re-signs
    when the cached JWT is within 60s of its 9-min expiry (so an in-flight GitHub
    call never races the boundary). ``None`` (→ PAT) when the bot is unconfigured
    or signing fails. A key rotation is picked up within one JWT lifetime, or
    immediately via ``reset_caches()`` / a daemon restart.
    """
    global _jwt_cache
    if _jwt_cache is not None:
        jwt_str, exp = _jwt_cache
        if _clock() < exp - 60:
            return jwt_str
    creds = _app_credentials()
    if creds is None:
        return None
    jwt_str = _app_jwt(*creds)
    if jwt_str is None:
        return None
    _jwt_cache = (jwt_str, _clock() + _JWT_TTL_S)
    return jwt_str


def _installation_id_for_repo(repo: str, app_jwt: str) -> int | None:
    """Resolve ``repo`` (``owner/name``) to its App installation id.

    ``None`` if the App is not installed on the repo (404) or on any error —
    the caller then falls back to the PAT. Results are cached (positive +
    negative) to avoid a per-write round-trip.
    """
    cached = _install_id_cache.get(repo)
    if cached is not None:
        value, expiry = cached
        if _clock() < expiry:
            return value

    try:
        import requests  # already a daemon dep (control_plane_client)
    except ImportError:  # pragma: no cover
        return None
    try:
        resp = requests.get(
            f"{_GITHUB_API}/repos/{repo}/installation",
            headers={**_API_HEADERS, "Authorization": f"Bearer {app_jwt}"},
            timeout=_HTTP_TIMEOUT_S,
        )
    except Exception as exc:
        logger.warning("otto bot installation lookup for %s failed: %s", repo, exc)
        return None

    if resp.status_code == 404:
        # App not installed on this repo (protocol / e2e-sites) — cache the
        # negative briefly so we don't hammer GitHub on every write.
        _install_id_cache[repo] = (None, _clock() + _INSTALL_NEG_TTL_S)
        return None
    if resp.status_code >= 400:
        logger.warning(
            "otto bot installation lookup for %s returned %s: %s",
            repo, resp.status_code, resp.text[:200],
        )
        return None
    try:
        install_id = int(resp.json()["id"])
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("otto bot installation lookup for %s: bad body (%s)", repo, exc)
        return None
    _install_id_cache[repo] = (install_id, _clock() + _INSTALL_POS_TTL_S)
    return install_id


def _mint_installation_token(install_id: int, app_jwt: str) -> str | None:
    """Mint (and cache) an installation access token. ``None`` on any failure."""
    cached = _token_cache.get(install_id)
    if cached is not None:
        token, expiry = cached
        if _clock() < expiry - _TOKEN_REFRESH_MARGIN_S:
            return token

    try:
        import requests
    except ImportError:  # pragma: no cover
        return None
    try:
        resp = requests.post(
            f"{_GITHUB_API}/app/installations/{install_id}/access_tokens",
            headers={**_API_HEADERS, "Authorization": f"Bearer {app_jwt}"},
            timeout=_HTTP_TIMEOUT_S,
        )
    except Exception as exc:
        logger.warning("otto bot token mint for install %s failed: %s", install_id, exc)
        return None
    if resp.status_code >= 400:
        logger.warning(
            "otto bot token mint for install %s returned %s: %s",
            install_id, resp.status_code, resp.text[:200],
        )
        return None
    try:
        body = resp.json()
        token = body["token"]
        expiry = _parse_iso_to_epoch(body.get("expires_at", "")) or (
            _clock() + 3600  # GitHub default is 1h; fall back to that
        )
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("otto bot token mint for install %s: bad body (%s)", install_id, exc)
        return None
    _token_cache[install_id] = (token, expiry)
    return token


def token_for_repo(repo: str) -> str | None:
    """Return an installation token authorised for ``repo``, or ``None``.

    ``repo`` is ``owner/name`` (e.g. ``acme/workspace``). ``None``
    means "post as the ambient PAT" — returned whenever the bot is unconfigured,
    the App isn't installed on ``repo``, or any GitHub/JWT step fails. Callers
    (``otto.gh`` write fns) MUST treat ``None`` as "use the default ``gh`` auth".
    """
    app_jwt = _current_app_jwt()
    if app_jwt is None:
        return None
    install_id = _installation_id_for_repo(repo, app_jwt)
    if install_id is None:
        return None
    return _mint_installation_token(install_id, app_jwt)


def _parse_iso_to_epoch(ts: str) -> float | None:
    """Parse an ISO-8601 timestamp (``Z`` or ``+00:00``) to POSIX epoch."""
    if not ts:
        return None
    try:
        import datetime
        normalised = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (ValueError, TypeError):
        return None
