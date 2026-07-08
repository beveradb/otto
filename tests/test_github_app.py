"""Tests for otto.github_app — otto bot installation-token minting (workspace#1424)."""
import pytest

from otto import github_app


@pytest.fixture(autouse=True)
def _clear_caches():
    github_app.reset_caches()
    yield
    github_app.reset_caches()


@pytest.fixture
def rsa_pem():
    """A throwaway RSA private key (PEM string) for JWT-signing tests."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")


# --- is_bot_author -------------------------------------------------------

@pytest.mark.parametrize(
    "login,expected",
    [
        ("otto-bot[bot]", True),
        ("otto-release-bot[bot]", True),
        ("dependabot[bot]", True),
        ("alice", False),
        ("bob", False),
        ("", False),
        (None, False),
    ],
)
def test_is_bot_author(login, expected):
    assert github_app.is_bot_author(login) is expected


# --- credential resolution ----------------------------------------------

def test_app_credentials_missing_when_no_app_id(monkeypatch):
    monkeypatch.delenv("OTTO_BOT_APP_ID", raising=False)
    monkeypatch.delenv("OTTO_BOT_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.delenv("OTTO_BOT_PRIVATE_KEY", raising=False)
    assert github_app._app_credentials() is None


def test_app_credentials_from_key_path(monkeypatch, tmp_path, rsa_pem):
    pem_file = tmp_path / "bot.pem"
    pem_file.write_text(rsa_pem)
    monkeypatch.setenv("OTTO_BOT_APP_ID", "123456")
    monkeypatch.setenv("OTTO_BOT_PRIVATE_KEY_PATH", str(pem_file))
    monkeypatch.delenv("OTTO_BOT_PRIVATE_KEY", raising=False)
    creds = github_app._app_credentials()
    assert creds is not None
    app_id, pem = creds
    assert app_id == "123456"
    assert "BEGIN PRIVATE KEY" in pem


def test_app_credentials_inline_fallback(monkeypatch, rsa_pem):
    monkeypatch.setenv("OTTO_BOT_APP_ID", "123456")
    monkeypatch.delenv("OTTO_BOT_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setenv("OTTO_BOT_PRIVATE_KEY", rsa_pem)
    creds = github_app._app_credentials()
    assert creds is not None and creds[0] == "123456"


def test_app_credentials_unreadable_path_is_failsoft(monkeypatch):
    monkeypatch.setenv("OTTO_BOT_APP_ID", "123456")
    monkeypatch.setenv("OTTO_BOT_PRIVATE_KEY_PATH", "/nonexistent/bot.pem")
    monkeypatch.delenv("OTTO_BOT_PRIVATE_KEY", raising=False)
    assert github_app._app_credentials() is None


def test_app_credentials_unreadable_path_falls_through_to_inline(monkeypatch, rsa_pem):
    # An unreadable PEM path (e.g. first activation before refresh-env writes it)
    # must still honour an inline OTTO_BOT_PRIVATE_KEY rather than dead-lettering it.
    monkeypatch.setenv("OTTO_BOT_APP_ID", "123456")
    monkeypatch.setenv("OTTO_BOT_PRIVATE_KEY_PATH", "/nonexistent/bot.pem")
    monkeypatch.setenv("OTTO_BOT_PRIVATE_KEY", rsa_pem)
    creds = github_app._app_credentials()
    assert creds is not None and creds[0] == "123456"
    assert "BEGIN PRIVATE KEY" in creds[1]


# --- JWT signing ---------------------------------------------------------

def test_app_jwt_round_trips(monkeypatch, rsa_pem):
    import jwt as pyjwt
    from cryptography.hazmat.primitives import serialization

    monkeypatch.setattr(github_app, "_clock", lambda: 1_000_000.0)
    token = github_app._app_jwt("123456", rsa_pem)
    assert token is not None

    public_key = serialization.load_pem_private_key(
        rsa_pem.encode(), password=None
    ).public_key()
    decoded = pyjwt.decode(
        token, public_key, algorithms=["RS256"],
        options={"verify_exp": False},
    )
    assert decoded["iss"] == "123456"
    assert decoded["iat"] == 1_000_000 - 60
    assert decoded["exp"] == 1_000_000 + 9 * 60


def test_app_jwt_bad_key_is_failsoft():
    assert github_app._app_jwt("123456", "not-a-pem") is None


def test_current_app_jwt_is_memoized(monkeypatch, rsa_pem):
    # Steady-state writes must not re-read the PEM + RSA-sign every call.
    monkeypatch.setattr(github_app, "_clock", lambda: 1_000_000.0)
    monkeypatch.setattr(github_app, "_app_credentials", lambda: ("123456", rsa_pem))
    sign_calls = {"n": 0}
    real_sign = github_app._app_jwt

    def counting_sign(app_id, pem):
        sign_calls["n"] += 1
        return real_sign(app_id, pem)

    monkeypatch.setattr(github_app, "_app_jwt", counting_sign)

    j1 = github_app._current_app_jwt()
    j2 = github_app._current_app_jwt()
    assert j1 is not None and j1 == j2
    assert sign_calls["n"] == 1  # second call served from cache


def test_current_app_jwt_resigns_after_expiry(monkeypatch, rsa_pem):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(github_app, "_clock", lambda: clock["t"])
    monkeypatch.setattr(github_app, "_app_credentials", lambda: ("123456", rsa_pem))
    sign_calls = {"n": 0}
    real_sign = github_app._app_jwt
    monkeypatch.setattr(
        github_app, "_app_jwt",
        lambda a, p: (sign_calls.__setitem__("n", sign_calls["n"] + 1) or real_sign(a, p)),
    )
    github_app._current_app_jwt()
    clock["t"] += github_app._JWT_TTL_S  # past expiry → re-sign
    github_app._current_app_jwt()
    assert sign_calls["n"] == 2


# --- token_for_repo (mocked HTTP) ---------------------------------------

class _FakeResp:
    def __init__(self, status_code, body=None, text=""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


def _stub_creds(monkeypatch, rsa_pem):
    monkeypatch.setattr(github_app, "_app_credentials", lambda: ("123456", rsa_pem))


def test_token_for_repo_happy_path(monkeypatch, rsa_pem):
    _stub_creds(monkeypatch, rsa_pem)
    monkeypatch.setattr(github_app, "_clock", lambda: 1_000_000.0)

    calls = {"get": 0, "post": 0}

    def fake_get(url, **kw):
        calls["get"] += 1
        assert "/repos/acme/workspace/installation" in url
        return _FakeResp(200, {"id": 42})

    def fake_post(url, **kw):
        calls["post"] += 1
        assert "/app/installations/42/access_tokens" in url
        return _FakeResp(201, {"token": "ghs_abc", "expires_at": "2099-01-01T00:00:00Z"})

    import requests
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "post", fake_post)

    token = github_app.token_for_repo("acme/workspace")
    assert token == "ghs_abc"
    # Second call is fully cached — no further HTTP.
    token2 = github_app.token_for_repo("acme/workspace")
    assert token2 == "ghs_abc"
    assert calls == {"get": 1, "post": 1}


def test_token_for_repo_not_installed_returns_none(monkeypatch, rsa_pem):
    _stub_creds(monkeypatch, rsa_pem)
    import requests
    monkeypatch.setattr(requests, "get", lambda url, **kw: _FakeResp(404, text="Not Found"))
    monkeypatch.setattr(requests, "post", lambda url, **kw: pytest.fail("should not mint"))
    assert github_app.token_for_repo("acme/protocol") is None
    # Negative result is cached — no repeated lookups.
    assert github_app._install_id_cache["acme/protocol"][0] is None


def test_token_for_repo_no_creds_returns_none(monkeypatch):
    monkeypatch.setattr(github_app, "_app_credentials", lambda: None)
    assert github_app.token_for_repo("acme/workspace") is None


def test_token_for_repo_network_error_is_failsoft(monkeypatch, rsa_pem):
    _stub_creds(monkeypatch, rsa_pem)
    import requests

    def boom(url, **kw):
        raise requests.exceptions.ConnectionError("down")

    monkeypatch.setattr(requests, "get", boom)
    assert github_app.token_for_repo("acme/workspace") is None


def test_token_refreshed_near_expiry(monkeypatch, rsa_pem):
    _stub_creds(monkeypatch, rsa_pem)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(github_app, "_clock", lambda: clock["t"])

    post_calls = {"n": 0}

    def fake_get(url, **kw):
        return _FakeResp(200, {"id": 42})

    def fake_post(url, **kw):
        post_calls["n"] += 1
        # expires 1h out from the current clock
        exp = clock["t"] + 3600
        import datetime
        iso = datetime.datetime.fromtimestamp(exp, tz=datetime.timezone.utc).isoformat()
        return _FakeResp(201, {"token": f"ghs_{post_calls['n']}", "expires_at": iso})

    import requests
    monkeypatch.setattr(requests, "get", fake_get)
    monkeypatch.setattr(requests, "post", fake_post)

    t1 = github_app.token_for_repo("acme/workspace")
    assert t1 == "ghs_1"
    # Advance to within the refresh margin of expiry → re-mint.
    clock["t"] += 3600 - 60  # 1 min before expiry, inside the 5-min margin
    t2 = github_app.token_for_repo("acme/workspace")
    assert t2 == "ghs_2"
    assert post_calls["n"] == 2
