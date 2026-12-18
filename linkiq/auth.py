"""Accounts, sessions and personal access tokens.

Passwords: scrypt with a per-user salt. Sessions (`liq_ses_…`, 14 days) and personal access tokens (`liq_pat_…`,
read-only, for Claude/Cursor over MCP) are random secrets; only their SHA-256 is stored.

Roles are per workspace: `owner` (connect, invite, unlock, build datasets, save tools) and `analyst` (ask, export).
An invitation is a pending membership row with a one-time code (only its SHA-256 is stored). Access starts when someone
signed in *with the invited email* opens the invite link, so neither the email alone nor the link alone is enough.

Sign-in and sign-up attempts are rate limited per email and per client address.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field

from .store import Store

EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,190}\.[A-Za-z]{2,}$")
SESSION_DAYS = 14
ATTEMPTS, WINDOW_S = 10, 15 * 60  # failed sign-ins per email and per address in the window
SIGNUPS = int(os.environ.get("LINKIQ_SIGNUP_LIMIT", "30"))  # new accounts per address in the window


class Limiter:
    """Sliding-window counter of failed attempts, in memory (one process)."""

    def __init__(self, limit: int = ATTEMPTS, window: float = WINDOW_S):
        self.limit, self.window = limit, window
        self.hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def blocked(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                q = self.hits[k]
                while q and now - q[0] > self.window:
                    q.popleft()
                if len(q) >= self.limit:
                    return True
        return False

    def fail(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self.hits[k].append(time.monotonic())

    def clear(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self.hits.pop(k, None)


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
    scopes: dict[str, list] = field(default_factory=dict)  # workspace -> row rules (F20); analysts only
    org: str | None = None  # F25: the person's organization (one at most) and their role in it (admin | member)
    org_role: str | None = None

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
        self.limiter = Limiter()
        self.signups = Limiter(limit=SIGNUPS)

    def signup(self, name: str, email: str, password: str, ip: str = "") -> str:
        email = email.strip().lower()
        require(not self.signups.blocked(f"ip:{ip}"), 429, "slow_down", "Too many new accounts from here. Try again later.")
        self.signups.fail(f"ip:{ip}")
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

    def login(self, email: str, password: str, ip: str = "") -> str:
        email = email.strip().lower()
        keys = (f"email:{email}", f"ip:{ip}")
        require(not self.limiter.blocked(*keys), 429, "slow_down", "Too many sign-in attempts. Try again in a few minutes.")
        user = self.store.one("SELECT * FROM users WHERE email=?", (email,))
        if not (user and _check_password(password, user["password"])):
            self.limiter.fail(*keys)
            raise Denied(401, "bad_login", "Email or password is wrong.")
        self.limiter.clear(f"email:{email}")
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
        return self._who(row)

    def who_user(self, uid: str, via: str) -> Who | None:
        """A person reached by another channel (a linked WhatsApp number, F33; a Slack account, F39): read-only, like a token."""
        row = self.store.one("SELECT ? AS kind, id, email, name FROM users WHERE id=?", (via, uid))
        return self._who(row) if row else None

    def _who(self, row: dict) -> Who:
        rows = self.store.all("SELECT m.workspace, m.role, m.scope FROM members m JOIN workspaces w ON w.id=m.workspace "
                              "WHERE m.email=? AND m.status='active' AND w.removed=0", (row["email"],))
        roles = {r["workspace"]: r["role"] for r in rows}
        scopes = {r["workspace"]: json.loads(r["scope"]) for r in rows if r["scope"] and r["role"] != "owner"}
        if row["kind"] != "session":  # personal tokens (and linked WhatsApp numbers) are read-only everywhere
            roles = {ws: "analyst" for ws in roles}
        from .alliance import partner_access
        org, org_role, shared = partner_access(self.store, row["email"])
        for ws, policy in shared.items():  # F25: sources other orgs share with yours, under their agreement
            if ws not in roles:
                roles[ws], scopes[ws] = "partner", policy
        return Who(row["id"], row["email"], row["name"], row["kind"], roles, scopes, org, org_role)

    # --- invitations --------------------------------------------------------------------------------------------
    @staticmethod
    def new_invite_code() -> tuple[str, str]:
        """(code to put in the link, hash to store)."""
        code = "liq_inv_" + secrets.token_urlsafe(24)
        return code, _digest(code)

    def accept_invite(self, who: Who, code: str) -> dict:
        require(who.via == "session", 403, "session_only", "Accept invitations in the web app.")
        row = self.store.one("SELECT m.workspace, m.email, m.role, w.label FROM members m JOIN workspaces w ON w.id=m.workspace "
                             "WHERE m.code=? AND m.status='pending' AND w.removed=0", (_digest(code or ""),))
        require(row, 404, "no_invite", "That invitation isn't valid any more. Ask the owner for a new link.")
        require(row["email"] == who.email, 403, "wrong_account",
                "This invitation is for another email address. Sign in as that person to accept it.")
        with self.store.tx() as db:
            db.execute("UPDATE members SET status='active', code=NULL WHERE workspace=? AND email=?", (row["workspace"], row["email"]))
        self.store.audit(row["workspace"], who.id, "member.accept", role=row["role"])
        return {"workspace": row["workspace"], "label": row["label"], "role": row["role"]}
