"""Web Push (VAPID) fan-out — workspace#332.

Bridges the audit-log push shim (workspace#298, ``otto.commands.push``) to
the W3C Web Push protocol, so notifications written as
``result="audit-log-only"`` actually reach Alice's phone via the otto web
UI's Service Worker.

Why this lives in ``wfm/`` and not ``wfm/commands/`` or ``web/``:

- The CLI (``otto push``) and the FastAPI web app both fan out notifications.
  Putting the logic in ``commands/`` would make the web app import the CLI
  (wrong direction). Putting it in ``web/`` would make the CLI depend on
  uvicorn (worse).
- The module is pure Python — no FastAPI imports — so unit tests don't
  need to spin up the app.
- ``pywebpush`` is the only third-party dependency added by this issue;
  it pulls in ``cryptography``, ``http_ece``, ``py-vapid``. Imported
  lazily inside ``fanout()`` so module import stays cheap and tests for
  the non-network paths (PEM derivation, subscription persistence) don't
  need pywebpush installed.

Storage layout: ``runtime/web-push-subscriptions.json`` is a JSON array
of W3C ``PushSubscription``-shaped dicts:

    [
      {
        "endpoint": "https://fcm.googleapis.com/fcm/send/...",
        "keys": {"p256dh": "...", "auth": "..."},
        "subscribed_at": "2026-04-28T22:34:00Z"
      },
      ...
    ]

Single-writer assumption: the FastAPI app on the VM is the only writer.
We still flock for crash-safety; concurrent writes in tests are exercised
by ``test_web_push.py``.

Rollback gate: setting ``OTTO_WEB_PUSH_DISABLED=1`` in /etc/wfm/env makes
``fanout()`` a no-op (after writing one ``rollback-disabled`` audit-log
entry). The plan's rollback section documents this — the env var is the
cheapest revert path.
"""
from __future__ import annotations

import base64
import dataclasses
import fcntl
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from otto.config import RUNTIME_DIR

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Paths and env vars
# ---------------------------------------------------------------------------

SUBSCRIPTIONS_FILENAME = "web-push-subscriptions.json"

ENV_PRIVATE_KEY_PATH = "OTTO_WEB_PUSH_VAPID_PRIVATE_KEY_PATH"
ENV_SUBJECT = "OTTO_WEB_PUSH_VAPID_SUBJECT"
ENV_DISABLED = "OTTO_WEB_PUSH_DISABLED"

DEFAULT_PRIVATE_KEY_PATH = "/etc/wfm/web-push-vapid-private.pem"
DEFAULT_SUBJECT = "mailto:alice@beveridge.uk"


def subscriptions_path() -> Path:
    """The runtime JSON file holding all persisted Web Push subscriptions."""
    return RUNTIME_DIR / SUBSCRIPTIONS_FILENAME


def vapid_private_key_path() -> Path:
    """Where the VAPID PEM lives on disk — env override → default path."""
    return Path(os.environ.get(ENV_PRIVATE_KEY_PATH) or DEFAULT_PRIVATE_KEY_PATH)


def vapid_subject() -> str:
    """RFC 8292 'sub' claim — mailto: or https: identifying the admin."""
    return os.environ.get(ENV_SUBJECT) or DEFAULT_SUBJECT


def is_disabled() -> bool:
    """Rollback gate (plan §Rollback). Truthy values disable fan-out."""
    return os.environ.get(ENV_DISABLED, "").lower() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class WebPushConfigError(RuntimeError):
    """Raised when VAPID material is missing or unreadable.

    Caller (``push.push()``) catches this and writes a ``fanout-failed``
    audit-log entry without raising further. The web app routes catch
    this and return 503 with a structured error body.
    """


# ---------------------------------------------------------------------------
# Key derivation
# ---------------------------------------------------------------------------


def _b64url_no_pad(raw: bytes) -> str:
    """Base64url without padding — the form Web Push uses everywhere."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_private_key_pem() -> str:
    """Read the VAPID private-key PEM from disk.

    Raises ``WebPushConfigError`` if the path env var is unset or the
    file is unreadable. ``push.push()`` catches this.
    """
    path = vapid_private_key_path()
    if not path.exists():
        raise WebPushConfigError(
            f"VAPID private key not found at {path} — set "
            f"{ENV_PRIVATE_KEY_PATH} or run install-vm.sh / refresh-env.sh"
        )
    try:
        return path.read_text()
    except OSError as exc:
        raise WebPushConfigError(f"VAPID private key {path} unreadable: {exc}") from exc


def derive_public_key_b64url(pem: str) -> str:
    """Convert a PEM-encoded ECDSA P-256 private key into the base64url
    uncompressed-point form expected by the browser's
    ``pushManager.subscribe({applicationServerKey})``.

    The browser wants the raw 65-byte uncompressed EC point
    (``0x04 || X || Y``) base64url-encoded without padding — the X9.62
    UncompressedPoint serialization.
    """
    # Lazy import so non-network paths don't require cryptography to be
    # available at module import (it is at runtime — pywebpush depends
    # on it — but unit tests stub it out cleanly this way).
    from cryptography.hazmat.primitives import serialization

    private_key = serialization.load_pem_private_key(pem.encode("utf-8"), password=None)
    public_key = private_key.public_key()
    raw_uncompressed = public_key.public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_no_pad(raw_uncompressed)


# ---------------------------------------------------------------------------
# Subscription persistence
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class Subscription:
    """W3C ``PushSubscription``-shaped, plus our ``subscribed_at`` stamp."""

    endpoint: str
    p256dh: str
    auth: str
    subscribed_at: str

    @classmethod
    def from_json(cls, body: dict[str, Any]) -> "Subscription":
        endpoint = body.get("endpoint")
        keys = body.get("keys") or {}
        if not isinstance(endpoint, str) or not endpoint:
            raise ValueError("subscription.endpoint must be a non-empty string")
        p256dh = keys.get("p256dh")
        auth = keys.get("auth")
        if not isinstance(p256dh, str) or not isinstance(auth, str):
            raise ValueError("subscription.keys.{p256dh,auth} must be strings")
        return cls(
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            subscribed_at=body.get("subscribed_at") or _now_iso(),
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "endpoint": self.endpoint,
            "keys": {"p256dh": self.p256dh, "auth": self.auth},
            "subscribed_at": self.subscribed_at,
        }

    def to_pywebpush(self) -> dict[str, Any]:
        """The shape pywebpush.webpush() wants for ``subscription_info``."""
        return {"endpoint": self.endpoint, "keys": {"p256dh": self.p256dh, "auth": self.auth}}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


@contextmanager
def _locked_subscriptions_file() -> Iterator[Path]:
    """Hold an exclusive flock on the subscriptions file for the body.

    Ensures read-modify-write sequences (save/delete/prune) don't race
    each other — without this, two concurrent saves can each read the
    same starting list and clobber each other on write. ``state.json``
    uses the same pattern (see ``otto.state``).
    """
    path = subscriptions_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            yield path
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _read_subscriptions(path: Path) -> list[Subscription]:
    if not path.exists():
        return []
    try:
        raw = path.read_text()
    except OSError as exc:
        logger.warning("web_push: failed to read %s: %s", path, exc)
        return []
    if not raw.strip():
        return []
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        logger.warning("web_push: %s is not valid JSON: %s", path, exc)
        return []
    out: list[Subscription] = []
    for item in items if isinstance(items, list) else []:
        try:
            out.append(Subscription.from_json(item))
        except ValueError as exc:
            logger.warning("web_push: skipping malformed subscription: %s", exc)
    return out


def _write_subscriptions(path: Path, subs: list[Subscription]) -> None:
    """Atomic rename — assumes the caller holds the flock."""
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump([s.to_json() for s in subs], fh, indent=2)
            fh.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def load_subscriptions() -> list[Subscription]:
    """Read all persisted subscriptions. Empty list if file absent or empty.

    Read-only callers don't need the lock — readers see a consistent
    snapshot because writers replace the file via atomic ``os.replace``.
    Read-modify-write callers below acquire the lock once for both
    operations.
    """
    return _read_subscriptions(subscriptions_path())


def save_subscription(sub: Subscription) -> bool:
    """Persist ``sub``. Returns True if newly added, False if already present.

    Dedup is by ``endpoint`` — re-subscribing from the same browser
    session refreshes ``subscribed_at`` rather than creating duplicates
    (browsers may re-call ``pushManager.subscribe`` after permission
    changes / SW updates).
    """
    with _locked_subscriptions_file() as path:
        existing = _read_subscriptions(path)
        new_list = [s for s in existing if s.endpoint != sub.endpoint]
        is_new = len(new_list) == len(existing)
        new_list.append(sub)
        _write_subscriptions(path, new_list)
        return is_new


def delete_subscription(endpoint: str) -> bool:
    """Remove a subscription by endpoint URL. Returns True if one was removed."""
    with _locked_subscriptions_file() as path:
        existing = _read_subscriptions(path)
        remaining = [s for s in existing if s.endpoint != endpoint]
        if len(remaining) == len(existing):
            return False
        _write_subscriptions(path, remaining)
        return True


def _prune_endpoints(endpoints: set[str]) -> int:
    """Remove every subscription whose endpoint is in ``endpoints``."""
    if not endpoints:
        return 0
    with _locked_subscriptions_file() as path:
        existing = _read_subscriptions(path)
        remaining = [s for s in existing if s.endpoint not in endpoints]
        pruned = len(existing) - len(remaining)
        if pruned:
            _write_subscriptions(path, remaining)
        return pruned


# ---------------------------------------------------------------------------
# Fan-out
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class FanoutResult:
    """Per-call summary used by the audit log + admin endpoint."""

    attempted: int
    delivered: int
    pruned_410: int
    failed: int
    skipped_disabled: bool = False

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


def fanout(
    *,
    title: str,
    body: str,
    reason: str,
    by_pane: str = "manager",
    url: str | None = None,
) -> FanoutResult:
    """POST a Web Push to every persisted subscription.

    Caller (``push.push()``) wraps this in a try/except and writes a
    ``fanout-failed`` audit-log entry on any uncaught exception, so this
    function is allowed to raise on configuration errors
    (``WebPushConfigError``) without breaking the call site.

    410 Gone responses prune the dead subscription. Other 4xx/5xx
    increment ``failed`` but the subscription stays — push services
    occasionally rate-limit transiently and we don't want to lose a
    valid subscription on one blip.

    ``url`` is the destination opened on notification click. Defaults
    to the otto web UI root; the SW reads it from ``data.url``.
    """
    if is_disabled():
        return FanoutResult(attempted=0, delivered=0, pruned_410=0, failed=0,
                            skipped_disabled=True)

    subs = load_subscriptions()
    if not subs:
        return FanoutResult(attempted=0, delivered=0, pruned_410=0, failed=0)

    # Verify the PEM exists and is readable before iterating subscriptions —
    # raises WebPushConfigError on miss (caller catches and writes a
    # fanout-failed audit entry). We then hand pywebpush the *path*, not
    # the PEM contents: pywebpush dispatches on os.path.isfile, and only
    # the path branch routes through Vapid.from_file → Vapid.from_pem
    # (which handles SEC1 + PKCS#8). Passing PEM contents falls through
    # to Vapid.from_string, which only accepts RAW/DER and dies on PEM
    # with an ASN.1 parsing error — workspace#493.
    load_private_key_pem()
    key_path = str(vapid_private_key_path())
    sub_claims = {"sub": vapid_subject()}

    # Lazy-import pywebpush so the module is importable without the dependency
    # installed (covers the CLI on a fresh laptop before the notify extra is
    # installed). The caller (`otto push`) catches WebPushConfigError and logs a
    # `fanout-failed` audit entry rather than raising — web-push fails soft.
    try:
        from pywebpush import WebPushException, webpush
    except ImportError as exc:
        raise WebPushConfigError(
            'pywebpush not installed — run pip install "otto-orchestrator[notify]"'
        ) from exc

    payload = json.dumps({
        "title": title,
        "body": body,
        "reason": reason,
        "by_pane": by_pane,
        "url": url or "/",
    })

    delivered = 0
    failed = 0
    dead_endpoints: set[str] = set()

    for sub in subs:
        try:
            webpush(
                subscription_info=sub.to_pywebpush(),
                data=payload,
                vapid_private_key=key_path,
                vapid_claims=dict(sub_claims),
            )
            delivered += 1
        except WebPushException as exc:
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None) if response is not None else None
            if status == 410:
                dead_endpoints.add(sub.endpoint)
                logger.info("web_push: pruning gone subscription %s", sub.endpoint)
            else:
                failed += 1
                logger.warning(
                    "web_push: delivery to %s failed (status=%s): %s",
                    sub.endpoint, status, exc,
                )
        except Exception as exc:
            failed += 1
            logger.warning("web_push: delivery to %s raised: %s", sub.endpoint, exc)

    pruned_410 = _prune_endpoints(dead_endpoints)
    return FanoutResult(
        attempted=len(subs),
        delivered=delivered,
        pruned_410=pruned_410,
        failed=failed,
    )
