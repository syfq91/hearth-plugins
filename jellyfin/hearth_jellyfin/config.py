"""Configuration model for the Jellyfin compatibility plugin."""

from __future__ import annotations

from pydantic import BaseModel, Field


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
    expose_public_users: bool = Field(
        default=False,
        description="List user accounts on /Users/Public",
    )
