"""HTTP Basic and bearer authentication for the OPDS catalog.

OPDS readers authenticate with HTTP Basic credentials. Hearth access tokens are
accepted too, so the same catalog works with clients that already hold a token.
"""

from __future__ import annotations

import base64
import binascii
import logging
from functools import lru_cache

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.deps import client_ip
from app.core.passwords import hash_password, normalize_username, verify_password_async
from app.core.ratelimit import SlidingWindowLimiter
from app.core.secrets import Keys
from app.core.tokens import decode_access_token
from app.db.models import User
from hearth_opds.constants import AUTH_DOC_MEDIA_TYPE, AUTH_DOC_REL, BASIC_AUTH_TYPE

logger = logging.getLogger("hearth.plugins.opds.auth")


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
        "WWW-Authenticate": 'Basic realm="Hearth OPDS"',
        "Link": (
            f'<{document_url}>; rel="{AUTH_DOC_REL}"; '
            f'type="{AUTH_DOC_MEDIA_TYPE}"'
        ),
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
) -> User | Response:
    """Resolve a request to a live Hearth user, or return an error response."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    scheme = scheme.lower()
    ip_key = f"opds-ip:{client_ip(request, settings)}"
    retry_after = limiter.retry_after(ip_key)
    if retry_after > 0:
        return _rate_limited(retry_after)

    if scheme == "basic":
        return await _resolve_basic(token, session, limiter, ip_key, base_url)
    if scheme == "bearer":
        return await _resolve_bearer(token, session, settings, keys, limiter, ip_key, base_url)
    return unauthorized_response(base_url)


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
        headers={"Retry-After": str(max(1, retry_after))},
    )
