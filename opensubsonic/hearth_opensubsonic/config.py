"""Configuration model for the OpenSubsonic compatibility plugin."""

from __future__ import annotations

from pydantic import BaseModel, Field


class OpenSubsonicConfig(BaseModel):
    """Runtime configuration for the OpenSubsonic compatibility plugin."""

    server_name: str = Field(
        default="Hearth",
        min_length=1,
        max_length=100,
        description="Display name advertised to OpenSubsonic clients",
    )
    ignored_articles: str = Field(
        default="The El La Los Las Le Les",
        max_length=256,
        description="Space-separated leading articles ignored in artist indexes",
    )
    allow_transcoding: bool = Field(
        default=True,
        description="Allow OpenSubsonic clients to request transcoded audio streams",
    )
    default_transcode_format: str = Field(
        default="mp3",
        min_length=2,
        max_length=16,
        description="Fallback audio format when maxBitRate is requested without format",
    )
    allow_unauthenticated_images: bool = Field(
        default=False,
        description="Allow getCoverArt requests without authentication",
    )
    max_cover_art_size: int = Field(
        default=2048,
        ge=64,
        le=4096,
        description="Maximum pixel dimension for cover art variants",
    )
    token_ttl_days: int = Field(
        default=365,
        ge=1,
        le=3650,
        description="Lifetime of OpenSubsonic API key tokens in days",
    )
