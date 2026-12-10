"""Configuration model for the Jellyfin compatibility plugin."""

from __future__ import annotations

from urllib.parse import urlsplit

from pydantic import BaseModel, Field, field_validator


def normalize_advertised_server_url(value: str) -> str:
    """Validate an optional absolute http(s) URL and return it without a trailing slash."""
    value = value.strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("must be an absolute http(s) URL, e.g. https://media.example.com")
    return value.rstrip("/")


class JellyfinConfig(BaseModel):
    """Runtime configuration for the Jellyfin compatibility plugin."""

    server_name: str = Field(
        default="Hearth",
        min_length=1,
        max_length=100,
        description="Display name advertised to Jellyfin clients",
    )
    advertised_version: str = Field(
        default="12.4.0",
        min_length=1,
        max_length=32,
        description="Jellyfin server version string advertised in /System/Info/Public",
    )
    advertised_server_url: str = Field(
        default="",
        max_length=255,
        description=(
            "Public base URL clients should use. Overrides the address derived from the request, "
            "which is wrong behind a reverse proxy. Leave empty to use the request URL."
        ),
    )
    token_ttl_days: int = Field(
        default=30,
        ge=1,
        le=365,
        description="How long Jellyfin client access tokens remain valid",
    )
    allow_transcoding: bool = Field(
        default=True,
        description="Allow Jellyfin clients to request HLS transcoded streams",
    )
    allow_unauthenticated_images: bool = Field(
        default=True,
        description="Allow artwork requests without an auth token",
    )
    allow_unauthenticated_streams: bool = Field(
        default=True,
        description=(
            "Allow direct-play stream requests without an auth token. Jellyfin Android TV "
            "sends no credentials on player requests, and a real Jellyfin server accepts "
            "direct streams without a token; disable to require a token on every stream"
        ),
    )
    expose_public_users: bool = Field(
        default=False,
        description="List user accounts on /Users/Public",
    )

    @field_validator("advertised_server_url")
    @classmethod
    def _validate_advertised_server_url(cls, value: str) -> str:
        return normalize_advertised_server_url(value)
