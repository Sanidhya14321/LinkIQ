"""Accounts, sessions and personal access tokens.

Passwords: scrypt with a per-user salt. Sessions (`liq_ses_…`, 14 days) and personal access tokens (`liq_pat_…`,
read-only, for Claude/Cursor over MCP) are random secrets; only their SHA-256 is stored.

Roles are per workspace: `owner` (connect, invite, unlock, build datasets, save tools) and `analyst` (ask, export).
An invitation is a membership row keyed by email, so access starts the moment that person signs up.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field

from .store import Store

EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$")
SESSION_DAYS = 14


class Denied(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def require(condition, status: int, code: str, message: str) -> None:
    if not condition:
        raise Denied(status, code, message)


@dataclass
class Who:
    id: str
    email: str
    name: str
    via: str  # "session" | "token"
    roles: dict[str, str] = field(default_factory=dict)  # workspace -> owner|analyst

    def role(self, workspace: str) -> str | None:
        return self.roles.get(workspace)

    def can_read(self, workspace: str) -> bool:
        return workspace in self.roles

    def owns(self, workspace: str) -> bool:
        return self.roles.get(workspace) == "owner" and self.via == "session"


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1, dklen=32)
    return f"scrypt${salt.hex()}${digest.hex()}"


def _check_password(password: str, stored: str) -> bool:
    _, salt, digest = stored.split("$")
    return hmac.compare_digest(_hash_password(password, bytes.fromhex(salt)).split("$")[2], digest)


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


class Auth:
    def __init__(self, store: Store):
        self.store = store

    def signup(self, name: str, email: str, password: str) -> str:
        email = email.strip().lower()
        require(EMAIL.match(email), 422, "invalid_email", "Use a valid work email.")
        require(1 <= len(name.strip()) <= 80, 422, "invalid_name", "Tell us your name.")
        require(len(password) >= 8, 422, "weak_password", "Use at least 8 characters.")
        require(not self.store.one("SELECT 1 FROM users WHERE email=?", (email,)), 409, "email_taken",
                "That email already has an account. Sign in instead.")
        uid = "u_" + uuid.uuid4().hex[:12]
        with self.store.tx() as db:
            db.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid, email, name.strip(), _hash_password(password), time.time()))
        self.store.audit(None, uid, "signup")
        return self._session(uid)

    def login(self, email: str, password: str) -> str:
        user = self.store.one("SELECT * FROM users WHERE email=?", (email.strip().lower(),))
        require(user and _check_password(password, user["password"]), 401, "bad_login", "Email or password is wrong.")
        return self._session(user["id"])

    def _session(self, uid: str) -> str:
        secret = "liq_ses_" + secrets.token_urlsafe(32)
        with self.store.tx() as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,0)",
                       (_digest(secret), uid, "session", None, time.time(), time.time() + SESSION_DAYS * 86400))
        return secret

    def logout(self, secret: str) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE sessions SET revoked=1 WHERE hash=?", (_digest(secret),))

    def create_token(self, who: Who, label: str) -> str:
        require(who.via == "session", 403, "session_only", "Create tokens from the web app.")
        secret = "liq_pat_" + secrets.token_urlsafe(32)
        with self.store.tx() as db:
            db.execute("INSERT INTO sessions VALUES (?,?,?,?,?,NULL,0)", (_digest(secret), who.id, "token", label[:60], time.time()))
        self.store.audit(None, who.id, "token.create", label=label[:60])
        return secret

    def tokens(self, who: Who) -> list[dict]:
        return self.store.all("SELECT substr(hash,1,12) AS id, label, created FROM sessions WHERE user_id=? AND kind='token'"
                              " AND revoked=0 ORDER BY created DESC", (who.id,))

    def revoke_token(self, who: Who, token_id: str) -> None:
        with self.store.tx() as db:
            db.execute("UPDATE sessions SET revoked=1 WHERE user_id=? AND kind='token' AND substr(hash,1,12)=?", (who.id, token_id))

    def who(self, secret: str | None) -> Who:
        require(secret, 401, "signed_out", "Sign in first.")
        row = self.store.one("SELECT s.kind, u.id, u.email, u.name FROM sessions s JOIN users u ON u.id=s.user_id "
                             "WHERE s.hash=? AND s.revoked=0 AND (s.expires IS NULL OR s.expires>?)", (_digest(secret), time.time()))
        require(row, 401, "signed_out", "Your session ended. Sign in again.")
        roles = {r["workspace"]: r["role"] for r in self.store.all(
            "SELECT m.workspace, m.role FROM members m JOIN workspaces w ON w.id=m.workspace WHERE m.email=? AND w.removed=0",
            (row["email"],))}
        if row["kind"] == "token":  # personal tokens are read-only everywhere
            roles = {ws: "analyst" for ws in roles}
        return Who(row["id"], row["email"], row["name"], row["kind"], roles)
