"""Configuration model for the OPDS plugin."""

from __future__ import annotations

from pydantic import BaseModel, Field


class OpdsConfig(BaseModel):
    """Administrator-owned OPDS feed settings."""

    feed_page_size: int = Field(default=50, ge=1, le=500)
    thumbnail_width: int = Field(default=240, ge=50, le=1000)
    enable_page_streaming: bool = True
    enable_progression: bool = True
    max_page_width: int = Field(default=2000, ge=50, le=4096)
    public_url: str = ""
