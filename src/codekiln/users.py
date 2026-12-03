"""Portal accounts, revocable tokens and expiring sessions."""
import hmac
import re
import secrets
import sqlite3
from dataclasses import dataclass
from hashlib import sha256

SHARED_NAME = "shared"
SESSION_SECONDS = 12 * 60 * 60
_NAME = re.compile(r"^[A-Za-z0-9._-]{1,40}$")


class UserError(ValueError):
    """Rejected portal account input."""


@dataclass(frozen=True)
class User:
    name: str
    role: str


def create_user(con: sqlite3.Connection, name: str, role: str) -> str:
    if not _NAME.fullmatch(name):
        raise UserError("name must be 1–40 characters using letters, digits, dots, underscores or hyphens")
    if name == SHARED_NAME:
        raise UserError("shared is reserved for the shared portal token")
    if role not in {"admin", "user"}:
        raise UserError("role must be admin or user")
    token = secrets.token_urlsafe(32)
    with con:
        cur = con.execute(
            "INSERT INTO portal_users (name, role, token_sha256, created_at)"
            " VALUES (?, ?, ?, CURRENT_TIMESTAMP) ON CONFLICT(name) DO NOTHING",
            (name, role, sha256(token.encode()).hexdigest()))
        if not cur.rowcount:
            raise UserError("a portal user with that name already exists")
    return token


def list_users(con: sqlite3.Connection) -> list[tuple[str, str, str, str | None]]:
    return con.execute(
        "SELECT name, role, created_at, revoked_at FROM portal_users ORDER BY name").fetchall()


def revoke_user(con: sqlite3.Connection, name: str) -> bool:
    if not _NAME.fullmatch(name):
        raise UserError("invalid portal user name")
    with con:
        cur = con.execute(
            "UPDATE portal_users SET revoked_at = CURRENT_TIMESTAMP WHERE name = ? AND revoked_at IS NULL",
            (name,))
        con.execute("DELETE FROM portal_sessions WHERE name = ?", (name,))  # signed-in browsers lose access too
    return cur.rowcount > 0


def authenticate(con: sqlite3.Connection, token: str) -> User | None:
    digest = sha256(token.encode(errors="surrogatepass")).hexdigest()
    row = con.execute(
        "SELECT name, role, token_sha256 FROM portal_users WHERE token_sha256 = ? AND revoked_at IS NULL"
        " UNION ALL SELECT name, role, token_sha256 FROM portal_sessions"
        " WHERE token_sha256 = ? AND expires_at > CURRENT_TIMESTAMP",
        (digest, digest)).fetchone()
    if row is not None and hmac.compare_digest(digest, row[2]):
        return User(row[0], row[1])
    return None


def create_session(con: sqlite3.Connection, user: User) -> str:
    token = secrets.token_urlsafe(32)
    with con:
        con.execute("DELETE FROM portal_sessions WHERE expires_at <= CURRENT_TIMESTAMP")
        con.execute(
            "INSERT INTO portal_sessions (token_sha256, name, role, created_at, expires_at)"
            " VALUES (?, ?, ?, CURRENT_TIMESTAMP, datetime('now', ?))",
            (sha256(token.encode()).hexdigest(), user.name, user.role, f"+{SESSION_SECONDS} seconds"))
    return token


def delete_session(con: sqlite3.Connection, token: str) -> None:
    with con:
        con.execute("DELETE FROM portal_sessions WHERE token_sha256 = ?",
                    (sha256(token.encode(errors="surrogatepass")).hexdigest(),))
