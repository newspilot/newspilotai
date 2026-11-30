# SPDX-License-Identifier: AGPL-3.0-only
"""Signing in to the admin panel: people with their own email and password, per site.

- Passwords are stored only as scrypt hashes, with a random salt per password, and are at least MIN_PASSWORD long.
- A session is a random token in a cookie (HttpOnly, SameSite=Strict, Secure over HTTPS, path /admin). Only its
  SHA-256 hash is stored, so a copy of the database cannot be used to sign in. Sessions last SESSION_DAYS.
- Every form carries a per-session CSRF token, checked on each change.
- Failed sign-ins are limited per email and per address (MAX_FAILURES in FAILURE_WINDOW), and the answer never says
  whether the email exists.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import hmac
import secrets
import threading
import time
import uuid
from dataclasses import dataclass

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from newspilot import audit
from newspilot.db.models import PanelSession, PanelUser
from newspilot.tenancy import TenantContext, current_context, tenant_session

MIN_PASSWORD = 12
SESSION_DAYS = 14
MAX_FAILURES = 10
FAILURE_WINDOW = 15 * 60
ROLES = ("admin", "editor")
_N, _R, _P = 2**14, 8, 1  # scrypt cost: about 16 MB and a few tens of milliseconds per check


class AuthError(ValueError):
    """A sign-in or account change was refused; the message is safe to show."""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    b64 = base64.b64encode
    return f"scrypt${_N}${_R}${_P}${b64(salt).decode()}${b64(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        expected = base64.b64decode(digest)
        got = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(expected))  # fmt: skip
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, expected)


_DUMMY = hash_password(secrets.token_hex(16))  # checked when the email is unknown, so timing gives nothing away


def _check_password(password: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"use a password of at least {MIN_PASSWORD} characters")


def normalize_email(email: str) -> str:
    email = (email or "").strip().lower()
    if "@" not in email or " " in email or len(email) > 254:
        raise AuthError("enter a valid email address")
    return email


# ── people ──────────────────────────────────────────────────────────────────────────────────────────────────


def add_user(session: Session, email: str, name: str, password: str, role: str) -> PanelUser:
    ctx = current_context(session)
    email = normalize_email(email)
    if role not in ROLES:
        raise AuthError("role must be admin or editor")
    if not name.strip():
        raise AuthError("enter the person's name")
    _check_password(password)
    if session.scalar(select(PanelUser.id).where(PanelUser.email == email)):
        raise AuthError("someone with this email already has an account")
    user = PanelUser(tenant_id=ctx.tenant_id, email=email, name=name.strip()[:200],
                     password_hash=hash_password(password), role=role)  # fmt: skip
    session.add(user)
    session.flush()
    audit.record(session, "panel.user_added", target_type="panel_user", target_id=str(user.id),
                 details={"email": email, "role": role})  # fmt: skip
    return user


def set_password(session: Session, user_id: uuid.UUID, password: str) -> None:
    _check_password(password)
    user = session.get(PanelUser, user_id)
    if user is None:
        raise AuthError("no such person")
    user.password_hash, user.updated_at = hash_password(password), func.now()
    session.execute(delete(PanelSession).where(PanelSession.user_id == user_id))  # signs out everywhere
    audit.record(session, "panel.password_changed", target_type="panel_user", target_id=str(user_id))


def set_active(session: Session, user_id: uuid.UUID, active: bool) -> None:
    user = session.get(PanelUser, user_id)
    if user is None:
        raise AuthError("no such person")
    if not active and user.role == "admin" and _admins(session) <= 1:
        raise AuthError("a site needs at least one admin")
    user.active, user.updated_at = active, func.now()
    if not active:
        session.execute(delete(PanelSession).where(PanelSession.user_id == user_id))
    audit.record(session, "panel.user_active", target_type="panel_user", target_id=str(user_id),
                 details={"active": active})  # fmt: skip


def set_role(session: Session, user_id: uuid.UUID, role: str) -> None:
    user = session.get(PanelUser, user_id)
    if user is None or role not in ROLES:
        raise AuthError("no such person or role")
    if user.role == "admin" and role != "admin" and _admins(session) <= 1:
        raise AuthError("a site needs at least one admin")
    user.role, user.updated_at = role, func.now()
    audit.record(session, "panel.user_role", target_type="panel_user", target_id=str(user_id), details={"role": role})


def _admins(session: Session) -> int:
    return session.scalar(
        select(func.count()).select_from(PanelUser).where(PanelUser.role == "admin", PanelUser.active.is_(True))
    )


# ── signing in ──────────────────────────────────────────────────────────────────────────────────────────────


class _Limiter:
    def __init__(self) -> None:
        self._fails: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def blocked(self, *keys: str) -> bool:
        now = time.monotonic()
        with self._lock:
            for k in keys:
                self._fails[k] = [t for t in self._fails.get(k, []) if now - t < FAILURE_WINDOW]
            return any(len(self._fails[k]) >= MAX_FAILURES for k in keys)

    def fail(self, *keys: str) -> None:
        with self._lock:
            for k in keys:
                self._fails.setdefault(k, []).append(time.monotonic())
            if len(self._fails) > 10000:
                self._fails.clear()

    def clear(self, key: str) -> None:
        with self._lock:
            self._fails.pop(key, None)


LIMITER = _Limiter()


@dataclass(frozen=True)
class Signed:
    user_id: uuid.UUID
    name: str
    email: str
    role: str
    csrf: str

    @property
    def actor(self) -> str:
        return f"user:panel:{self.user_id}"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def sign_in(sessions: sessionmaker[Session], tenant_id: uuid.UUID, email: str, password: str, address: str) -> str:
    """A new session token, or AuthError. The same message whatever was wrong."""
    try:
        email = normalize_email(email)
    except AuthError:
        email = "?"
    keys = (f"{tenant_id}:{email}", f"{tenant_id}@{address}")
    if LIMITER.blocked(*keys):
        raise AuthError("too many attempts; wait a few minutes and try again")
    ctx = TenantContext(tenant_id, actor="system:panel")
    with tenant_session(sessions, ctx) as s:
        user = s.scalars(select(PanelUser).where(PanelUser.email == email)).first()
        ok = verify_password(password, user.password_hash if user else _DUMMY) and user is not None and user.active
        if not ok:
            LIMITER.fail(*keys)
            raise AuthError("the email or password is not right")
        token = secrets.token_urlsafe(32)
        s.add(PanelSession(token_hash=_hash(token), tenant_id=tenant_id, user_id=user.id,
                           csrf=secrets.token_urlsafe(32),
                           expires_at=dt.datetime.now(dt.UTC) + dt.timedelta(days=SESSION_DAYS)))  # fmt: skip
        user.last_login_at = func.now()
        s.execute(delete(PanelSession).where(PanelSession.expires_at < func.now()))
        audit.record(s, "panel.signed_in", target_type="panel_user", target_id=str(user.id))
    LIMITER.clear(keys[0])
    return token


def signed_in(sessions: sessionmaker[Session], tenant_id: uuid.UUID, token: str | None) -> Signed | None:
    if not token or len(token) > 200:
        return None
    with tenant_session(sessions, TenantContext(tenant_id, actor="system:panel")) as s:
        row = s.execute(
            select(PanelSession, PanelUser)
            .join(PanelUser, PanelUser.id == PanelSession.user_id)
            .where(PanelSession.token_hash == _hash(token), PanelSession.expires_at > func.now(),
                   PanelUser.active.is_(True))
        ).first()  # fmt: skip
        if row is None:
            return None
        sess, user = row
        return Signed(user.id, user.name, user.email, user.role, sess.csrf)


def sign_out(sessions: sessionmaker[Session], tenant_id: uuid.UUID, token: str | None) -> None:
    if token:
        with tenant_session(sessions, TenantContext(tenant_id, actor="system:panel")) as s:
            s.execute(delete(PanelSession).where(PanelSession.token_hash == _hash(token)))


def csrf_ok(signed: Signed, submitted: str | None) -> bool:
    return bool(submitted) and hmac.compare_digest(signed.csrf, submitted)
