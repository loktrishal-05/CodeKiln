import hmac
import json
import logging
import time
from base64 import b64encode, urlsafe_b64encode
from contextlib import closing
from hashlib import sha256
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
import uvicorn
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from codekiln.cli import app
from codekiln.db import connect
from codekiln.portal import COOKIE, create_app

ISSUER = "https://idp.test/tenant"
ORIGIN = "https://portal.test"
REDIRECT = f"{ORIGIN}/sso/callback"
SHARED = "fake-portal-shared-token"
SECRET = "fake-oidc-secret"
CODE = "fake-sensitive-authorization-code"
STATE_COOKIE = "__Host-codekiln_oidc_state"


@pytest.fixture
def oidc_env(monkeypatch):
    for name, value in {
        "ISSUER": ISSUER, "CLIENT_ID": "kiln", "CLIENT_SECRET": SECRET,
        "REDIRECT_URI": REDIRECT, "ALLOWED_DOMAINS": " EXAMPLE.test, second.test ",
        "ADMINS": "operator@EXAMPLE.test, other@blocked.test",
    }.items():
        monkeypatch.setenv(f"CODEKILN_OIDC_{name}", value)


@pytest.fixture(scope="module")
def rsa_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def portal(tmp_path, monkeypatch, oidc_env, rsa_key):
    db = tmp_path / "portal.sqlite"
    with TestClient(create_app(db, SHARED), base_url=ORIGIN, follow_redirects=False) as browser:
        public_jwk = jwt.algorithms.RSAAlgorithm.to_jwk(rsa_key.public_key(), as_dict=True)
        provider = {
            "keys": [dict(public_jwk, kid="signing", use="sig")],
            "token": None, "requests": [], "auth_method": "client_secret_basic",
        }

        def send(request):
            provider["requests"].append(request)
            if request.url == f"{ISSUER}/.well-known/openid-configuration":
                return httpx.Response(200, json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize?provider_param=1",
                    "token_endpoint": f"{ISSUER}/token", "jwks_uri": f"{ISSUER}/keys",
                    "token_endpoint_auth_methods_supported": [provider["auth_method"]],
                })
            if request.url == f"{ISSUER}/keys":
                assert request.method == "GET"
                return httpx.Response(200, json={"keys": provider["keys"]})
            if request.url == f"{ISSUER}/token":
                assert request.method == "POST"
                form = parse_qs(request.content.decode())
                assert form["grant_type"] == ["authorization_code"]
                assert form["redirect_uri"] == [REDIRECT]
                assert form["code"] == [CODE]
                if provider["auth_method"] == "client_secret_basic":
                    expected = b64encode(f"kiln:{SECRET}".encode()).decode()
                    assert request.headers["authorization"] == f"Basic {expected}"
                    assert "client_secret" not in form
                else:
                    assert form["client_id"] == ["kiln"] and form["client_secret"] == [SECRET]
                verifier = form["code_verifier"][0]
                assert 43 <= len(verifier) <= 128
                challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
                assert provider["challenge"] == challenge
                return httpx.Response(200, json={"id_token": provider["token"]})
            pytest.fail(f"unexpected IdP endpoint {request.url.path}")

        with httpx.Client(transport=httpx.MockTransport(send)) as client:
            monkeypatch.setattr(httpx, "get", client.get)
            monkeypatch.setattr(httpx, "post", client.post)
            yield browser, provider, db


def _start(browser, provider):
    response = browser.get("/sso/login")
    location = urlsplit(response.headers["location"])
    assert response.status_code == 307
    assert location.netloc == "idp.test" and location.path == "/tenant/authorize"
    query = {key: value[0] for key, value in parse_qs(location.query).items()}
    assert query["client_id"] == "kiln" and query["redirect_uri"] == REDIRECT
    assert query["scope"] == "openid email" and query["response_type"] == "code"
    assert query["code_challenge_method"] == "S256" and query["provider_param"] == "1"
    cookie = response.headers["set-cookie"].lower()
    assert all(value in cookie for value in ("httponly", "secure", "samesite=lax", "max-age=600"))
    assert browser.cookies.get(STATE_COOKIE) == query["state"]
    provider["challenge"] = query["code_challenge"]
    return query["state"], query["nonce"]


def _claims(expected_nonce, **updates):
    now = int(time.time())
    return {
        "iss": ISSUER, "aud": "kiln", "sub": "user-123", "iat": now, "exp": now + 60,
        "nonce": expected_nonce, "email": "member@EXAMPLE.test", "email_verified": True, **updates,
    }


def _callback(browser, state, **kwargs):
    return browser.get("/sso/callback", params={"state": state, "code": CODE}, **kwargs)


@pytest.fixture
def sso_logs(caplog):
    # Ignore only the in-process browser's own request log.
    caplog.set_level(logging.DEBUG)
    with caplog.filtering(lambda record: not (
        record.name in {"httpx", "httpx2"}
        and record.getMessage().startswith(f"HTTP Request: GET {REDIRECT}?")
    )):
        yield caplog


@pytest.mark.parametrize("algorithm,email,role", [
    ("RS256", "member@EXAMPLE.test", "user"),
    ("ES256", "operator@EXAMPLE.test", "admin"),
])
def test_sso_creates_hashed_session(algorithm, email, role, portal, rsa_key, sso_logs):
    browser, provider, db = portal
    assert "Sign in with SSO" in browser.get("/").text
    if algorithm == "ES256":
        key = ec.generate_private_key(ec.SECP256R1())
        jwk = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
        provider["keys"] = [dict(jwk, kid="signing")]
        provider["auth_method"] = "client_secret_post"
    else:
        key = rsa_key
    state, nonce = _start(browser, provider)
    provider["token"] = jwt.encode(_claims(nonce, email=email), key, algorithm,
                                   headers={"kid": "signing"})
    response = _callback(browser, state)
    assert response.status_code == 303 and response.headers["location"] == "/"
    assert response.headers["referrer-policy"] == "no-referrer"
    cookie = response.headers.get_list("set-cookie")[0].lower()
    assert cookie.startswith(f"{COOKIE}=")
    assert all(value in cookie for value in ("httponly", "secure", "samesite=lax", "max-age=43200"))
    assert browser.cookies.get(STATE_COOKIE) is None
    session = browser.cookies.get(COOKIE)
    assert session and browser.get("/api/runs").status_code == 200
    with closing(connect(str(db))) as con:
        assert con.execute(
            "SELECT token_sha256, name, role, unixepoch(expires_at) - unixepoch(created_at)"
            " FROM portal_sessions"
        ).fetchall() == [(sha256(session.encode()).hexdigest(), email.lower(), role, 43200)]
    assert all(value not in sso_logs.text for value in (CODE, SECRET, provider["token"], session))


def test_wrong_state_or_missing_browser_cookie_never_exchanges_code(portal):
    browser, provider, _ = portal
    state, _ = _start(browser, provider)
    assert _callback(browser, "wrong-state").status_code == 400
    browser.cookies.clear()
    assert _callback(browser, state).status_code == 400
    assert [request.method for request in provider["requests"]] == ["GET"]


def test_callback_replay_rejected_even_with_original_state_cookie(portal, rsa_key):
    browser, provider, db = portal
    state, nonce = _start(browser, provider)
    provider["token"] = jwt.encode(_claims(nonce), rsa_key, "RS256")
    assert _callback(browser, state).status_code == 303
    assert _callback(browser, state, headers={"Cookie": f"{STATE_COOKIE}={state}"}).status_code == 401
    assert sum(request.method == "POST" for request in provider["requests"]) == 1
    with closing(connect(str(db))) as con:
        assert con.execute("SELECT count(*) FROM portal_sessions").fetchone() == (1,)


@pytest.mark.parametrize("changes", [
    {"nonce": "wrong-nonce"},
    {"aud": "another-client"},
    {"aud": ["kiln", "untrusted-client"]},
    {"iss": "https://idp.test"},
    {"exp": 1},
    {"email_verified": False},
    {"email_verified": "true"},
    {"email": "member@sub.example.test"},
    {"email": "other@blocked.test"},
], ids=[
    "wrong-nonce", "wrong-audience", "extra-audience", "wrong-issuer", "expired-token",
    "unverified-email", "string-email-verified", "unlisted-subdomain", "disallowed-admin-domain",
])
def test_invalid_id_token_claims(portal, rsa_key, changes, sso_logs):
    browser, provider, db = portal
    state, nonce = _start(browser, provider)
    provider["token"] = jwt.encode(_claims(nonce, **changes), rsa_key, "RS256")
    response = _callback(browser, state)
    assert response.status_code == 401 and browser.cookies.get(COOKIE) is None
    assert all(value not in response.text + sso_logs.text for value in (CODE, SECRET, provider["token"]))
    with closing(connect(str(db))) as con:
        assert con.execute("SELECT count(*) FROM portal_sessions").fetchone() == (0,)


@pytest.mark.parametrize("algorithm", ["none", "HS256", "RS256"])
def test_invalid_id_token_signatures(portal, rsa_key, algorithm):
    browser, provider, _ = portal
    state, nonce = _start(browser, provider)
    claims = _claims(nonce)
    header = {"kid": "signing", "alg": algorithm}
    if algorithm == "HS256":
        public_key = rsa_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        # PyJWT refuses to use asymmetric keys to construct this negative test token.
        signing_input = b".".join(urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=")
                                  for part in (header, claims))
        signature = hmac.digest(public_key, signing_input, "sha256")
        provider["token"] = (signing_input + b"." + urlsafe_b64encode(signature).rstrip(b"=")).decode()
    else:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if algorithm == "RS256" else None
        provider["token"] = jwt.encode(claims, key, algorithm, headers=header)
    assert _callback(browser, state).status_code == 401 and browser.cookies.get(COOKIE) is None


def test_expired_login_attempt_never_exchanges_code(portal):
    browser, provider, db = portal
    state, _ = _start(browser, provider)
    with closing(connect(str(db))) as con, con:
        con.execute("UPDATE portal_oidc_attempts SET expires_at = '2000-01-01 00:00:00'")
    assert _callback(browser, state).status_code == 401
    assert [request.method for request in provider["requests"]] == ["GET"]


@pytest.mark.parametrize("end_session", ["expiry", "logout"])
def test_sso_session_stops_authenticating(portal, rsa_key, end_session):
    browser, provider, db = portal
    state, nonce = _start(browser, provider)
    provider["token"] = jwt.encode(_claims(nonce), rsa_key, "RS256")
    assert _callback(browser, state).status_code == 303
    session = browser.cookies.get(COOKIE)
    headers = {"Authorization": f"Bearer {session}"}
    assert browser.get("/api/runs", headers=headers).status_code == 200
    if end_session == "expiry":
        with closing(connect(str(db))) as con, con:
            con.execute("UPDATE portal_sessions SET expires_at = '2000-01-01 00:00:00'")
    else:
        assert browser.get("/sso/logout").status_code == 303
        assert browser.cookies.get(COOKIE) is None
        with closing(connect(str(db))) as con:
            assert con.execute("SELECT count(*) FROM portal_sessions").fetchone() == (0,)
    assert browser.get("/api/runs", headers=headers).status_code == 401
    assert browser.get("/api/runs").status_code == 401


@pytest.mark.parametrize("domains", ["", "*", "*.example.test"])
def test_sso_requires_exact_domains(tmp_path, monkeypatch, oidc_env, domains):
    monkeypatch.setenv("CODEKILN_OIDC_ALLOWED_DOMAINS", domains)
    with pytest.raises(ValueError, match="ALLOWED_DOMAINS"):
        create_app(tmp_path / "portal.sqlite", SHARED)


def test_cli_disables_access_logging_with_sso(tmp_path, monkeypatch, oidc_env):
    options = {}
    monkeypatch.setenv("CODEKILN_PORTAL_TOKEN", SHARED)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: options.update(kwargs))
    result = CliRunner().invoke(app, ["portal", "--db", str(tmp_path / "portal.sqlite")])
    assert result.exit_code == 0 and options["access_log"] is False
