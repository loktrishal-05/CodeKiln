"""OpenID Connect authorization-code flow for the portal."""
import os
import sqlite3
from base64 import urlsafe_b64encode
from dataclasses import dataclass, field
from hashlib import sha256
from secrets import token_urlsafe
from typing import Any
from urllib.parse import SplitResult, parse_qsl, quote_plus, urlencode, urlsplit

from codekiln.users import User

ATTEMPT_SECONDS = 600


class OIDCError(ValueError):
    """An OIDC configuration or sign-in error safe to show to the user."""


def _url(value: str, *, https: bool = True) -> str:
    parts = urlsplit(value)
    schemes = {"https"} if https else {"http", "https"}
    if (parts.scheme not in schemes or not parts.hostname or parts.username is not None
            or "#" in value or not value.isprintable() or any(c.isspace() for c in value)):
        raise OIDCError("Invalid OIDC URL")
    return value


def _email_parts(email: str) -> tuple[str, str]:
    local, _, domain = email.rpartition("@")
    if not local or not domain or "@" in local or not email.isprintable() or any(c.isspace() for c in email):
        raise OIDCError("OIDC email is invalid")
    return local, domain.lower()


def _request(url: str, *, data: dict[str, str] | None = None,
             auth: tuple[str, str] | None = None) -> dict[str, Any]:
    import httpx

    try:
        response = httpx.get(url, timeout=10) if data is None else httpx.post(
            url, data=data, auth=auth, timeout=10)
        result = response.raise_for_status().json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise OIDCError("OIDC provider request failed") from None
    if not isinstance(result, dict):
        raise OIDCError("Invalid OIDC provider response")
    return result


@dataclass(frozen=True)
class OIDC:
    issuer: str
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    domains: frozenset[str]
    admins: frozenset[tuple[str, str]]

    @classmethod
    def from_env(cls) -> "OIDC | None":
        issuer, client_id, secret, redirect_uri, domains, admins = (
            os.getenv(f"CODEKILN_OIDC_{name}", "").strip() for name in
            ("ISSUER", "CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI", "ALLOWED_DOMAINS", "ADMINS"))
        if not any((issuer, client_id, secret, redirect_uri, domains, admins)):
            return None
        allowed = frozenset(domain for part in domains.split(",") if (domain := part.strip().lower()))
        if not all((issuer, client_id, secret, redirect_uri, allowed)):
            raise OIDCError("Set all required CODEKILN_OIDC variables, including ALLOWED_DOMAINS")
        if any("*" in domain or "@" in domain or any(c.isspace() for c in domain) for domain in allowed):
            raise OIDCError("CODEKILN_OIDC_ALLOWED_DOMAINS must contain exact domains")
        try:
            if urlsplit(issuer).query:
                raise OIDCError("Invalid OIDC issuer URL")
            return cls(_url(issuer), client_id, secret, _url(redirect_uri, https=False), allowed,
                       frozenset(_email_parts(email.strip()) for email in admins.split(",") if email.strip()))
        except ValueError:
            raise OIDCError("Check the OIDC issuer, redirect URI and admin emails") from None

    def _discover(self) -> dict[str, Any]:
        metadata = _request(f"{self.issuer.rstrip('/')}/.well-known/openid-configuration")
        if metadata.get("issuer") != self.issuer:
            raise OIDCError("OIDC discovery issuer mismatch")
        return metadata

    def start(self, con: sqlite3.Connection) -> tuple[str, str]:
        endpoint = _endpoint(self._discover(), "authorization_endpoint")
        state, nonce, verifier = (token_urlsafe(32) for _ in range(3))
        challenge = urlsafe_b64encode(sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = dict(parse_qsl(endpoint.query, keep_blank_values=True)) | {
            "response_type": "code", "scope": "openid email", "client_id": self.client_id,
            "redirect_uri": self.redirect_uri, "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256",
        }
        with con:
            con.execute("DELETE FROM portal_oidc_attempts WHERE expires_at <= CURRENT_TIMESTAMP")
            con.execute(
                "INSERT INTO portal_oidc_attempts (state, nonce, verifier, expires_at)"
                " VALUES (?, ?, ?, datetime('now', ?))",
                (state, nonce, verifier, f"+{ATTEMPT_SECONDS} seconds"))
        return endpoint._replace(query=urlencode(query)).geturl(), state

    def finish(self, con: sqlite3.Connection, state: str, code: str) -> User:
        import jwt

        with con:
            attempt = con.execute(
                "DELETE FROM portal_oidc_attempts WHERE state = ? AND expires_at > CURRENT_TIMESTAMP"
                " RETURNING nonce, verifier", (state,)).fetchone()
        if attempt is None:
            raise OIDCError("OIDC sign-in expired or already used")
        nonce, verifier = attempt
        metadata = self._discover()
        endpoint = _endpoint(metadata, "token_endpoint").geturl()
        jwks_uri = _endpoint(metadata, "jwks_uri").geturl()
        data = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": self.redirect_uri, "code_verifier": verifier}
        methods = metadata.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
        auth = None
        if isinstance(methods, list) and "client_secret_basic" in methods:
            auth = (quote_plus(self.client_id), quote_plus(self.client_secret))
        elif isinstance(methods, list) and "client_secret_post" in methods:
            data.update(client_id=self.client_id, client_secret=self.client_secret)
        else:
            raise OIDCError("OIDC provider does not support client secret authentication")
        token = _request(endpoint, data=data, auth=auth).get("id_token")
        if not isinstance(token, str):
            raise OIDCError("OIDC provider did not return an ID token")
        try:
            header = jwt.get_unverified_header(token)
            alg = header.get("alg")
            if alg not in ("RS256", "ES256"):
                raise OIDCError("Unsupported OIDC signing algorithm")
            kid = header.get("kid")
            keys = _request(jwks_uri).get("keys")
            if not isinstance(keys, list):
                raise OIDCError("Invalid OIDC key set")
            candidates = [key for key in keys if isinstance(key, dict)
                          and key.get("kty") == ("RSA" if alg == "RS256" else "EC")
                          and (alg != "ES256" or key.get("crv") == "P-256")
                          and key.get("alg", alg) == alg and key.get("use", "sig") == "sig"
                          and (kid is None or key.get("kid") == kid)]
            if len(candidates) != 1:
                raise OIDCError("OIDC signing key is missing or ambiguous")
            key = jwt.PyJWK.from_dict(candidates[0], algorithm=alg)
            claims = jwt.decode(token, key.key, algorithms=[alg], issuer=self.issuer, audience=self.client_id,
                                options={"require": ["exp", "iat", "nonce", "sub"]})
        except OIDCError:
            raise
        except (jwt.PyJWTError, TypeError, ValueError, OverflowError):
            raise OIDCError("Invalid OIDC ID token") from None
        if claims.get("iss") != self.issuer:
            raise OIDCError("Invalid OIDC token issuer")
        if (claims.get("aud") not in (self.client_id, [self.client_id])
                or claims.get("azp", self.client_id) != self.client_id):
            raise OIDCError("Invalid OIDC token audience")
        if not isinstance(claims["sub"], str) or not claims["sub"]:
            raise OIDCError("Invalid OIDC token subject")
        email = claims.get("email")
        if claims["nonce"] != nonce or claims.get("email_verified") is not True or not isinstance(email, str):
            raise OIDCError("OIDC nonce or verified email is invalid")
        local, domain = _email_parts(email)
        if domain not in self.domains:
            raise OIDCError("OIDC email domain is not allowed")
        return User(f"{local}@{domain}", "admin" if (local, domain) in self.admins else "user")


def _endpoint(metadata: dict[str, Any], name: str) -> SplitResult:
    value = metadata.get(name)
    if not isinstance(value, str):
        raise OIDCError("OIDC discovery is missing an endpoint")
    try:
        return urlsplit(_url(value))
    except ValueError:
        raise OIDCError("OIDC discovery contains an invalid endpoint") from None
