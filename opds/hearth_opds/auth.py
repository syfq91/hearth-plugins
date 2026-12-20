"""HTTP Basic and bearer authentication for the OPDS catalog.

OPDS readers authenticate with HTTP Basic credentials. Hearth access tokens are
accepted too, so the same catalog works with clients that already hold a token.
"""

from __future__ import annotations

import base64
import binascii
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache

import jwt
from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.deps import client_ip
from app.core.ids import uuid7
from app.core.passwords import hash_password, normalize_username, verify_password_async
from app.core.ratelimit import SlidingWindowLimiter
from app.core.secrets import Keys
from app.core.tokens import decode_access_token
from app.db.models import User
from hearth_opds.constants import AUTH_DOC_MEDIA_TYPE, AUTH_DOC_REL, BASIC_AUTH_TYPE

logger = logging.getLogger("hearth.plugins.opds.auth")

SESSION_COOKIE_NAME = "hearth_opds_session"
SESSION_TOKEN_TYPE = "opds_session"
_SESSION_ALGORITHM = "HS256"


@dataclass(frozen=True)
class SessionCookie:
    """A session token and the attributes needed to set it as a cookie."""

    token: str
    max_age: int
    secure: bool


@dataclass(frozen=True)
class SessionClaims:
    """Validated claims from an OPDS session cookie."""

    user_id: str
    token_version: int
    expires_at: datetime


def issue_session_token(
    user: User, *, settings: Settings, key: bytes, days: int
) -> str:
    """Mint a signed session token for an authenticated OPDS user."""
    issued_at = datetime.now(UTC).replace(microsecond=0)
    expires_at = issued_at + timedelta(days=days)
    payload = {
        "sub": user.id,
        "tv": user.token_version,
        "type": SESSION_TOKEN_TYPE,
        "iss": settings.jwt_issuer,
        "aud": settings.jwt_audience,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": uuid7(),
    }
    return jwt.encode(payload, key, algorithm=_SESSION_ALGORITHM)


def decode_session_token(token: str, *, settings: Settings, key: bytes) -> SessionClaims | None:
    """Validate a session cookie and return its claims, or ``None`` when invalid."""
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=[_SESSION_ALGORITHM],
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
            leeway=settings.jwt_leeway_seconds,
            options={"require": ["sub", "exp", "iat", "iss", "aud", "type"]},
        )
    except jwt.InvalidTokenError:
        return None
    if payload.get("type") != SESSION_TOKEN_TYPE:
        return None
    try:
        return SessionClaims(
            user_id=str(payload["sub"]),
            token_version=int(payload.get("tv", 0)),
            expires_at=datetime.fromtimestamp(int(payload["exp"]), tz=UTC),
        )
    except (KeyError, TypeError, ValueError):
        return None


@lru_cache(maxsize=1)
def _dummy_hash() -> str:
    return hash_password("opds-unknown-user-placeholder")


def authentication_document(base_url: str) -> dict[str, object]:
    """Build the OPDS Authentication Document advertised by this catalog."""
    return {
        "id": f"{base_url}/opds/authentication.json",
        "title": "Hearth OPDS Catalog",
        "description": "Sign in with your Hearth username and password.",
        "authentication": [
            {
                "type": BASIC_AUTH_TYPE,
                "labels": {"login": "Username", "password": "Password"},
            }
        ],
    }


def unauthorized_response(base_url: str) -> JSONResponse:
    """Return a 401 carrying the required OPDS Authentication Document."""
    document_url = f"{base_url}/opds/authentication.json"
    headers = {
        "WWW-Authenticate": 'Basic realm="Hearth OPDS", charset="UTF-8"',
        "Link": (
            f'<{document_url}>; rel="{AUTH_DOC_REL}"; '
            f'type="{AUTH_DOC_MEDIA_TYPE}"'
        ),
        "Cache-Control": "no-store",
    }
    return JSONResponse(
        status_code=401,
        content=authentication_document(base_url),
        media_type=AUTH_DOC_MEDIA_TYPE,
        headers=headers,
    )


async def resolve_user(
    request: Request,
    session: AsyncSession,
    settings: Settings,
    keys: Keys,
    limiter: SlidingWindowLimiter,
    base_url: str,
    *,
    session_days: int = 0,
) -> User | Response:
    """Resolve a request to a live Hearth user, or return an error response."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    scheme = scheme.lower()
    token = token.strip()
    ip_key = f"opds-ip:{client_ip(request, settings)}"
    retry_after = limiter.retry_after(ip_key)
    if retry_after > 0:
        return _rate_limited(retry_after)

    used_cookie: SessionClaims | None = None
    user: User | Response
    if scheme == "basic":
        user = await _resolve_basic(token, session, limiter, ip_key, base_url)
    elif scheme == "bearer":
        user = await _resolve_bearer(token, session, settings, keys, limiter, ip_key, base_url)
    else:
        used_cookie = _request_session(request, settings, keys)
        if used_cookie is None:
            return unauthorized_response(base_url)
        user = await session.get(User, used_cookie.user_id)
        if (
            user is None
            or user.disabled
            or user.token_version != used_cookie.token_version
        ):
            return unauthorized_response(base_url)

    if isinstance(user, Response):
        return user

    request.state.opds_authenticated = True
    existing = used_cookie or _matching_session(request, settings, keys, user)
    if session_days > 0 and _session_needs_refresh(existing, session_days):
        request.state.opds_session = SessionCookie(
            token=issue_session_token(user, settings=settings, key=keys.jwt, days=session_days),
            max_age=session_days * 86400,
            secure=base_url.startswith("https://") or request.url.scheme == "https",
        )
    return user


def _request_session(request: Request, settings: Settings, keys: Keys) -> SessionClaims | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    return decode_session_token(token, settings=settings, key=keys.jwt)


def _matching_session(
    request: Request, settings: Settings, keys: Keys, user: User
) -> SessionClaims | None:
    """Return a valid cookie for this user, so a Basic request does not reissue one."""
    claims = _request_session(request, settings, keys)
    if claims is None or claims.user_id != user.id:
        return None
    if claims.token_version != user.token_version:
        return None
    return claims


def _session_needs_refresh(claims: SessionClaims | None, days: int) -> bool:
    """Refresh a cookie that is absent or past half its lifetime."""
    if claims is None:
        return True
    half_life = timedelta(seconds=days * 86400 / 2)
    return claims.expires_at - datetime.now(UTC) < half_life


async def _resolve_basic(
    token: str,
    session: AsyncSession,
    limiter: SlidingWindowLimiter,
    ip_key: str,
    base_url: str,
) -> User | Response:
    try:
        decoded = base64.b64decode(token, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return _fail(limiter, ip_key, None, base_url)

    username, separator, password = decoded.partition(":")
    if not separator:
        return _fail(limiter, ip_key, None, base_url)
    username = normalize_username(username)
    user_key = f"opds-user:{username}"
    retry_after = max(limiter.retry_after(ip_key), limiter.retry_after(user_key))
    if retry_after > 0:
        return _rate_limited(retry_after)

    user = await session.scalar(select(User).where(User.username == username))
    if user is None:
        # Spend the same hashing effort as a real password check.
        await verify_password_async(_dummy_hash(), password)
        return _fail(limiter, ip_key, user_key, base_url)
    if not await verify_password_async(user.password_hash, password):
        return _fail(limiter, ip_key, user_key, base_url)
    if user.disabled:
        return _fail(limiter, ip_key, user_key, base_url)
    limiter.reset(user_key)
    return user


async def _resolve_bearer(
    token: str,
    session: AsyncSession,
    settings: Settings,
    keys: Keys,
    limiter: SlidingWindowLimiter,
    ip_key: str,
    base_url: str,
) -> User | Response:
    try:
        claims = decode_access_token(token, settings=settings, key=keys.jwt)
    except Exception:
        return _fail(limiter, ip_key, None, base_url)
    user = await session.get(User, claims.user_id)
    if user is None or user.disabled or user.token_version != claims.token_version:
        return _fail(limiter, ip_key, None, base_url)
    return user


def _fail(
    limiter: SlidingWindowLimiter, ip_key: str, user_key: str | None, base_url: str
) -> Response:
    limiter.hit(ip_key)
    if user_key:
        limiter.hit(user_key)
    return unauthorized_response(base_url)


def _rate_limited(retry_after: int) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": {"code": "rate_limited", "message": "Too many attempts"}},
        headers={
            "Retry-After": str(max(1, retry_after)),
            "Cache-Control": "no-store",
        },
    )
