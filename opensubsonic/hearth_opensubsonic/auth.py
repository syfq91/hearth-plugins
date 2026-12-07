"""OpenSubsonic parameter extraction, authentication, and API key minting."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl

import jwt
from fastapi import Request
from jwt import InvalidTokenError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.deps import client_ip
from app.core.ids import uuid7
from app.core.passwords import verify_password_async
from app.core.ratelimit import SlidingWindowLimiter
from app.db.models import User
from hearth_opensubsonic.responses import SubsonicError

OPENSUBSONIC_TOKEN_AUDIENCE = "hearth-opensubsonic"
OPENSUBSONIC_TOKEN_TYPE = "opensubsonic"
_ALGORITHM = "HS256"


@dataclass
class SubsonicParams:
    """Merged query + form parameters from an OpenSubsonic request."""

    values: dict[str, list[str]] = field(default_factory=dict)
    bearer_token: str | None = None

    def get(self, name: str, default: str | None = None) -> str | None:
        vals = self.values.get(name)
        if not vals:
            return default
        return vals[0]

    def get_all(self, name: str) -> list[str]:
        return list(self.values.get(name, ()))

    def get_int(self, name: str, default: int | None = None) -> int | None:
        raw = self.get(name)
        if raw is None or raw == "":
            return default
        try:
            return int(raw)
        except ValueError as exc:
            raise SubsonicError(10, f"Invalid integer parameter: {name}") from exc

    def get_bool(self, name: str, default: bool = False) -> bool:
        raw = self.get(name)
        if raw is None or raw == "":
            return default
        return raw.strip().lower() in {"1", "true", "yes", "on"}

    @property
    def fmt(self) -> str:
        return (self.get("f") or "xml").strip().lower()

    @property
    def callback(self) -> str | None:
        return self.get("callback")

    @property
    def username(self) -> str | None:
        raw = self.get("u")
        return raw.strip().lower() if raw else None

    @property
    def password(self) -> str | None:
        return self.get("p")

    @property
    def token(self) -> str | None:
        return self.get("t")

    @property
    def salt(self) -> str | None:
        return self.get("s")

    @property
    def api_key(self) -> str | None:
        return self.get("apiKey") or self.bearer_token


async def extract_subsonic_params(request: Request) -> SubsonicParams:
    """Merge query parameters and form-urlencoded POST fields into SubsonicParams."""
    merged: dict[str, list[str]] = defaultdict(list)
    for k, v in request.query_params.multi_items():
        merged[k].append(v)

    if request.method in {"POST", "PUT"}:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/x-www-form-urlencoded" in ctype:
            raw_body = (await request.body()).decode("utf-8", errors="replace")
            for k, v in parse_qsl(raw_body, keep_blank_values=True):
                merged[k].append(v)

    auth_hdr = (
        request.headers.get("x-nd-authorization") or request.headers.get("authorization") or ""
    ).strip()
    bearer: str | None = None
    if auth_hdr.lower().startswith("bearer "):
        bearer = auth_hdr[7:].strip() or None

    return SubsonicParams(values=dict(merged), bearer_token=bearer)


def decode_subsonic_password(raw: str) -> str:
    """Decode a Subsonic password, supporting ``enc:<hex>`` obfuscation."""
    if raw.startswith("enc:"):
        hex_part = raw[4:]
        try:
            return bytes.fromhex(hex_part).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise SubsonicError(40, "Wrong username or password") from exc
    return raw


def create_opensubsonic_api_key(
    *,
    user_id: str,
    token_version: int,
    settings: Settings,
    key: bytes,
    ttl_days: int = 365,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """Mint a signed JWT for OpenSubsonic ``apiKey`` authentication."""
    issued_at = (now or datetime.now(UTC)).replace(microsecond=0)
    expires_at = issued_at + timedelta(days=max(1, ttl_days))
    payload = {
        "sub": user_id,
        "tv": token_version,
        "type": OPENSUBSONIC_TOKEN_TYPE,
        "iss": settings.jwt_issuer,
        "aud": OPENSUBSONIC_TOKEN_AUDIENCE,
        "iat": int(issued_at.timestamp()),
        "exp": int(expires_at.timestamp()),
        "jti": uuid7(),
    }
    token = jwt.encode(payload, key, algorithm=_ALGORITHM)
    return token, expires_at


def decode_opensubsonic_api_key(
    token: str,
    *,
    settings: Settings,
    key: bytes,
) -> tuple[str, int]:
    """Validate an OpenSubsonic ``apiKey`` token and return ``(user_id, token_version)``."""
    try:
        payload: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=[_ALGORITHM],
            issuer=settings.jwt_issuer,
            audience=OPENSUBSONIC_TOKEN_AUDIENCE,
            leeway=settings.jwt_leeway_seconds,
            options={"require": ["sub", "exp", "iat", "iss", "aud", "type"]},
        )
    except InvalidTokenError as exc:
        raise SubsonicError(44, "Invalid API key") from exc

    if payload.get("type") != OPENSUBSONIC_TOKEN_TYPE:
        raise SubsonicError(44, "Invalid API key")

    try:
        return str(payload["sub"]), int(payload.get("tv", 0))
    except (KeyError, TypeError, ValueError) as exc:
        raise SubsonicError(44, "Invalid API key") from exc


async def authenticate_subsonic_user(
    params: SubsonicParams,
    *,
    request: Request,
    settings: Settings,
    key: bytes,
    limiter: SlidingWindowLimiter,
    session: AsyncSession,
) -> User:
    """Authenticate an OpenSubsonic request via ``apiKey`` or ``u`` + ``p``."""
    if params.api_key:
        user_id, token_version = decode_opensubsonic_api_key(
            params.api_key, settings=settings, key=key
        )
        user = await session.get(User, user_id)
        if user is None or user.disabled or user.token_version != token_version:
            raise SubsonicError(44, "Invalid API key")
        return user

    username = params.username
    if not username:
        raise SubsonicError(10, "Required parameter 'u' is missing")

    if params.password is None:
        if params.token is not None and params.salt is not None:
            raise SubsonicError(
                41,
                "Token authentication not supported; use password, hex-encoded password, or apiKey",
            )
        raise SubsonicError(10, "Required authentication parameter is missing")

    ip = client_ip(request, settings)
    if limiter.retry_after(f"os:ip:{ip}") > 0 or limiter.retry_after(f"os:user:{username}") > 0:
        raise SubsonicError(40, "Too many failed login attempts")

    password = decode_subsonic_password(params.password)
    user = await session.scalar(select(User).where(User.username == username))
    if (
        user is None
        or user.disabled
        or not await verify_password_async(user.password_hash, password)
    ):
        limiter.hit(f"os:ip:{ip}")
        limiter.hit(f"os:user:{username}")
        raise SubsonicError(40, "Wrong username or password")

    limiter.reset(f"os:ip:{ip}")
    limiter.reset(f"os:user:{username}")
    return user
