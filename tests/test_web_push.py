"""otto.web_push — VAPID + Web Push fan-out (workspace#332).

The test surface here is pure-Python: PEM derivation, subscription
persistence, fan-out with mocked pywebpush. The FastAPI routes that
expose these are tested in test_web_app_push.py.
"""

from __future__ import annotations

import json
import sys
import threading
import types

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from otto import web_push


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_vapid_pem(form: str = "sec1") -> str:
    """Generate a fresh ECDSA P-256 PEM for tests.

    ``form="sec1"`` returns the ``-----BEGIN EC PRIVATE KEY-----`` form
    that ``pulumi_tls.PrivateKey(algorithm="ECDSA").private_key_pem``
    actually emits in production. ``form="pkcs8"`` returns the
    ``-----BEGIN PRIVATE KEY-----`` form available via
    ``private_key_pem_pkcs8``. Default is SEC1 because that's what
    prod uses — workspace#493 was a regression that hid because the
    test fixture defaulted to PKCS#8 and never exercised the SEC1
    code path that pywebpush actually saw on the live VM.
    """
    private_key = ec.generate_private_key(ec.SECP256R1())
    if form == "sec1":
        fmt = serialization.PrivateFormat.TraditionalOpenSSL
    elif form == "pkcs8":
        fmt = serialization.PrivateFormat.PKCS8
    else:
        raise ValueError(f"unknown PEM form: {form!r}")
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=fmt,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


def _example_subscription_body(endpoint: str = "https://fcm.googleapis.com/fcm/send/abc") -> dict:
    """A W3C PushSubscription-shaped dict, suitable for from_json."""
    return {
        "endpoint": endpoint,
        "keys": {
            "p256dh": "BL3aZk7wKxBqHk3-fakeC0pX5Cv6m6kvzL3oqK9aWqY",
            "auth": "fakefakefakefake",
        },
    }


# ---------------------------------------------------------------------------
# Public-key derivation
# ---------------------------------------------------------------------------


def test_derive_public_key_b64url_round_trip(tmp_path):
    pem = _make_vapid_pem()
    derived = web_push.derive_public_key_b64url(pem)

    # Independently compute the expected uncompressed-point base64url and
    # compare. This catches a regression where derive_ ever switches
    # encoding (e.g. compressed point, base64-with-padding).
    private_key = serialization.load_pem_private_key(pem.encode(), password=None)
    expected_raw = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    import base64
    expected = base64.urlsafe_b64encode(expected_raw).rstrip(b"=").decode("ascii")
    assert derived == expected
    # Sanity: 65-byte uncompressed point → 87-char base64url unpadded.
    assert len(derived) == 87
    # Base64url alphabet: no '+', '/', '=' (we strip padding).
    assert "+" not in derived
    assert "/" not in derived
    assert "=" not in derived


def test_load_private_key_pem_missing_path(monkeypatch, tmp_path):
    monkeypatch.setenv(web_push.ENV_PRIVATE_KEY_PATH, str(tmp_path / "nope.pem"))
    with pytest.raises(web_push.WebPushConfigError):
        web_push.load_private_key_pem()


def test_load_private_key_pem_reads_file(monkeypatch, tmp_path):
    pem = _make_vapid_pem()
    pem_path = tmp_path / "vapid.pem"
    pem_path.write_text(pem)
    monkeypatch.setenv(web_push.ENV_PRIVATE_KEY_PATH, str(pem_path))
    assert web_push.load_private_key_pem() == pem


# ---------------------------------------------------------------------------
# Subscription persistence
# ---------------------------------------------------------------------------


def test_subscription_from_json_validates_shape():
    sub = web_push.Subscription.from_json(_example_subscription_body())
    assert sub.endpoint.startswith("https://")
    assert sub.p256dh
    assert sub.auth
    assert sub.subscribed_at  # auto-stamped

    with pytest.raises(ValueError):
        web_push.Subscription.from_json({})  # no endpoint
    with pytest.raises(ValueError):
        web_push.Subscription.from_json({"endpoint": ""})  # empty endpoint
    with pytest.raises(ValueError):
        web_push.Subscription.from_json({"endpoint": "x", "keys": {}})  # no keys


def test_save_load_round_trip():
    body = _example_subscription_body("https://example.com/sub-1")
    sub = web_push.Subscription.from_json(body)
    assert web_push.save_subscription(sub) is True  # newly added

    loaded = web_push.load_subscriptions()
    assert len(loaded) == 1
    assert loaded[0].endpoint == sub.endpoint
    assert loaded[0].p256dh == sub.p256dh


def test_save_subscription_dedup_on_endpoint():
    body = _example_subscription_body("https://example.com/sub-dup")
    web_push.save_subscription(web_push.Subscription.from_json(body))
    # Re-saving with same endpoint replaces in place — no duplicates.
    assert web_push.save_subscription(web_push.Subscription.from_json(body)) is False
    assert len(web_push.load_subscriptions()) == 1


def test_save_multiple_distinct_endpoints():
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://a.example/sub"))
    )
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://b.example/sub"))
    )
    assert len(web_push.load_subscriptions()) == 2


def test_delete_subscription_removes_match_returns_idempotent():
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://to-delete.example"))
    )
    assert web_push.delete_subscription("https://to-delete.example") is True
    assert web_push.delete_subscription("https://to-delete.example") is False
    assert web_push.load_subscriptions() == []


def test_load_subscriptions_handles_empty_file():
    web_push.subscriptions_path().parent.mkdir(parents=True, exist_ok=True)
    web_push.subscriptions_path().write_text("")
    assert web_push.load_subscriptions() == []


def test_load_subscriptions_skips_malformed_entries():
    valid = _example_subscription_body("https://valid.example")
    invalid = {"endpoint": "https://bad.example"}  # no keys
    web_push.subscriptions_path().parent.mkdir(parents=True, exist_ok=True)
    web_push.subscriptions_path().write_text(json.dumps([valid, invalid]))
    loaded = web_push.load_subscriptions()
    assert len(loaded) == 1
    assert loaded[0].endpoint == "https://valid.example"


def test_atomic_write_under_concurrent_save():
    """Concurrent saves under flock must not corrupt the JSON file.

    The flock serializes writes; we don't deduplicate by content, so
    after N threads each save a distinct subscription, exactly N entries
    should be present and the file must parse as valid JSON.
    """
    n = 8
    threads = []
    for i in range(n):
        body = _example_subscription_body(f"https://thread-{i}.example/sub")
        t = threading.Thread(
            target=lambda b=body: web_push.save_subscription(web_push.Subscription.from_json(b))
        )
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # File parses as valid JSON list and includes all N endpoints.
    raw = web_push.subscriptions_path().read_text()
    parsed = json.loads(raw)
    assert isinstance(parsed, list)
    endpoints = {item["endpoint"] for item in parsed}
    assert endpoints == {f"https://thread-{i}.example/sub" for i in range(n)}


# ---------------------------------------------------------------------------
# Fan-out
# ---------------------------------------------------------------------------


@pytest.fixture
def vapid_pem_env(monkeypatch, tmp_path):
    """Place a real VAPID PEM on disk and point env at it."""
    pem = _make_vapid_pem()
    path = tmp_path / "vapid.pem"
    path.write_text(pem)
    monkeypatch.setenv(web_push.ENV_PRIVATE_KEY_PATH, str(path))
    return pem


class _FakePywebpush:
    """Pytest fixture handle: tracks calls + lets a test stamp HTTP status per endpoint.

    The fan-out path imports pywebpush lazily inside ``fanout()``; the
    fixture monkeypatches ``sys.modules['pywebpush']`` to a fake module
    that records calls and raises configurable WebPushException values
    for endpoints the test pre-stamps.
    """

    class WebPushException(Exception):
        def __init__(self, message: str = "", response=None):
            super().__init__(message)
            self.response = response

    class _Response:
        def __init__(self, status_code: int):
            self.status_code = status_code

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.endpoint_responses: dict[str, int] = {}

    def webpush(self, **kwargs):
        self.calls.append(kwargs)
        endpoint = kwargs["subscription_info"]["endpoint"]
        status = self.endpoint_responses.get(endpoint)
        if status is not None and status >= 400:
            raise self.WebPushException(f"HTTP {status}", self._Response(status))
        return None  # success


@pytest.fixture
def fake_pywebpush(monkeypatch):
    fake = _FakePywebpush()
    fake_module = types.SimpleNamespace(
        webpush=fake.webpush,
        WebPushException=fake.WebPushException,
    )
    monkeypatch.setitem(sys.modules, "pywebpush", fake_module)
    return fake


def test_fanout_no_subscriptions_returns_zero(vapid_pem_env, fake_pywebpush):
    result = web_push.fanout(title="t", body="b", reason="test")
    assert result.attempted == 0
    assert result.delivered == 0
    assert fake_pywebpush.calls == []


def test_fanout_delivers_to_each_subscription(vapid_pem_env, fake_pywebpush):
    for i in range(3):
        web_push.save_subscription(
            web_push.Subscription.from_json(
                _example_subscription_body(f"https://endpoint-{i}.example/")
            )
        )
    result = web_push.fanout(title="t", body="b", reason="test")
    assert result.attempted == 3
    assert result.delivered == 3
    assert result.failed == 0
    assert result.pruned_410 == 0
    assert len(fake_pywebpush.calls) == 3
    # Each call carries a JSON body with the title/body/reason payload.
    for call in fake_pywebpush.calls:
        payload = json.loads(call["data"])
        assert payload["title"] == "t"
        assert payload["body"] == "b"
        assert payload["reason"] == "test"


def test_fanout_410_response_prunes_dead_subscription(vapid_pem_env, fake_pywebpush):
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://alive.example/"))
    )
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://dead.example/"))
    )
    fake_pywebpush.endpoint_responses["https://dead.example/"] = 410

    result = web_push.fanout(title="t", body="b", reason="test")
    assert result.attempted == 2
    assert result.delivered == 1
    assert result.pruned_410 == 1
    assert result.failed == 0
    remaining = {s.endpoint for s in web_push.load_subscriptions()}
    assert remaining == {"https://alive.example/"}


def test_fanout_other_4xx_does_not_prune(vapid_pem_env, fake_pywebpush):
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://flaky.example/"))
    )
    fake_pywebpush.endpoint_responses["https://flaky.example/"] = 429  # rate-limited

    result = web_push.fanout(title="t", body="b", reason="test")
    assert result.failed == 1
    assert result.pruned_410 == 0
    # Subscription stays — 429 is transient.
    assert len(web_push.load_subscriptions()) == 1


def test_fanout_missing_pem_raises_config_error(monkeypatch, fake_pywebpush, tmp_path):
    monkeypatch.setenv(web_push.ENV_PRIVATE_KEY_PATH, str(tmp_path / "absent.pem"))
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://x.example"))
    )
    with pytest.raises(web_push.WebPushConfigError):
        web_push.fanout(title="t", body="b", reason="test")


def test_fanout_disabled_env_skips(monkeypatch, vapid_pem_env, fake_pywebpush):
    monkeypatch.setenv(web_push.ENV_DISABLED, "1")
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://x.example"))
    )
    result = web_push.fanout(title="t", body="b", reason="test")
    assert result.skipped_disabled is True
    assert result.attempted == 0
    # The rollback gate must not POST anything when disabled.
    assert fake_pywebpush.calls == []


def test_is_disabled_truthy_values(monkeypatch):
    for truthy in ("1", "true", "TRUE", "yes"):
        monkeypatch.setenv(web_push.ENV_DISABLED, truthy)
        assert web_push.is_disabled()
    for falsy in ("", "0", "false", "no", "off"):
        monkeypatch.setenv(web_push.ENV_DISABLED, falsy)
        assert not web_push.is_disabled()


# ---------------------------------------------------------------------------
# Regression guards for workspace#493
#
# pywebpush.webpush() routes ``vapid_private_key`` differently depending on
# whether the value is a Vapid01 instance, a path (os.path.isfile==True),
# or "anything else". Anything else falls through to py_vapid.from_string,
# which only parses RAW/DER input — passing PEM contents there yields the
# infamous "ASN.1 parsing error: invalid length" failure that broke prod
# Web Push delivery from launch through 2026-04-29.
#
# These tests pin the contract: ``fanout()`` must hand pywebpush a value
# that pywebpush will route into the from_file → from_pem path (i.e. a
# real filesystem path string), not the file contents.
# ---------------------------------------------------------------------------


def test_fanout_passes_pem_file_path_to_pywebpush(vapid_pem_env, fake_pywebpush):
    """``vapid_private_key`` must be a path string pywebpush can ``isfile`` on.

    Regression guard for workspace#493. If a future change reverts to
    passing PEM contents, ``os.path.isfile()`` returns False on the
    multi-line string and pywebpush silently falls through to
    ``Vapid.from_string``, which doesn't handle PEM → all fanouts fail.
    """
    import os
    web_push.save_subscription(
        web_push.Subscription.from_json(_example_subscription_body("https://endpoint.example/"))
    )
    web_push.fanout(title="t", body="b", reason="test")
    assert len(fake_pywebpush.calls) == 1
    arg = fake_pywebpush.calls[0]["vapid_private_key"]
    # Path-shaped: a single-line string that os.path.isfile() resolves true.
    assert isinstance(arg, str), f"expected str path, got {type(arg).__name__}"
    assert "\n" not in arg, "PEM contents leaked through (multi-line value)"
    assert "BEGIN" not in arg, "PEM headers leaked through into vapid_private_key"
    assert os.path.isfile(arg), f"value is not an existing file: {arg!r}"
    # And it points at the env-configured PEM file specifically.
    assert arg == os.environ[web_push.ENV_PRIVATE_KEY_PATH]


@pytest.mark.parametrize("pem_form", ["sec1", "pkcs8"])
def test_fanout_real_pywebpush_round_trip(monkeypatch, tmp_path, pem_form):
    """End-to-end fanout against the real pywebpush, with HTTP stubbed.

    Catches the workspace#493 regression at the integration layer: if
    ``fanout()`` ever feeds pywebpush something it can't route to the
    PEM-handling branch (e.g. raw PEM contents), pywebpush calls
    ``Vapid.from_string`` and dies with the documented ASN.1 error
    *before* reaching the HTTP stub. The other unit tests can't catch
    this because they monkeypatch sys.modules['pywebpush'] entirely.

    Parameterized over both PEM forms because pulumi-tls emits SEC1 in
    prod — running only PKCS#8 was how the original bug hid for months.
    """
    import requests

    pem = _make_vapid_pem(form=pem_form)
    pem_path = tmp_path / "vapid.pem"
    pem_path.write_text(pem)
    monkeypatch.setenv(web_push.ENV_PRIVATE_KEY_PATH, str(pem_path))

    # Real pywebpush p256dh + auth values for a synthetic browser. Generated
    # fresh per test so we don't depend on a fixture file. The endpoint
    # is the URL pywebpush will POST to; we intercept that POST below.
    receiver_priv = ec.generate_private_key(ec.SECP256R1())
    p256dh_raw = receiver_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    import base64
    import os as _os
    p256dh_b64 = base64.urlsafe_b64encode(p256dh_raw).rstrip(b"=").decode("ascii")
    auth_b64 = base64.urlsafe_b64encode(_os.urandom(16)).rstrip(b"=").decode("ascii")
    web_push.save_subscription(
        web_push.Subscription.from_json({
            "endpoint": "https://updates.push.services.mozilla.com/wpush/v2/test",
            "keys": {"p256dh": p256dh_b64, "auth": auth_b64},
        })
    )

    captured: list[dict] = []

    class _StubResponse:
        status_code = 201
        text = ""
        ok = True

        def json(self):
            return {}

    def _stub_post(*args, **kwargs):
        captured.append({"args": args, "kwargs": kwargs})
        return _StubResponse()

    monkeypatch.setattr(requests, "post", _stub_post)
    # pywebpush dispatches via ``self.requests_method.post`` where
    # ``requests_method = requests`` (the module). Patching the attribute
    # on the requests module propagates.

    result = web_push.fanout(title="t", body="b", reason="regression-test")

    # If the VAPID PEM parse failed (workspace#493), pywebpush would have
    # raised before reaching the HTTP layer and delivered would be 0.
    # This assertion is the actual regression guard — everything else
    # below is sanity verification.
    assert result.delivered == 1, (
        f"fanout failed end-to-end with {pem_form!r} PEM — "
        f"likely a VAPID key-parse regression (workspace#493). "
        f"result={result}"
    )
    assert result.failed == 0
    assert result.attempted == 1
    assert len(captured) == 1, "HTTP layer was not exercised"
