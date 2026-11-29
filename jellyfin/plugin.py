"""Jellyfin compatibility API adapter plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.core.plugins.base import ApiAdapterPlugin, PluginContext
from app.core.plugins.manifest import PluginManifest
from hearth_jellyfin.config import JellyfinConfig
from hearth_jellyfin.router import create_jellyfin_router


class JellyfinPlugin(ApiAdapterPlugin[JellyfinConfig]):
    """Exposes Hearth libraries and media over a Jellyfin-compatible HTTP API."""

    def __init__(self, context: PluginContext, manifest: PluginManifest) -> None:
        super().__init__(context, manifest)
        self.config = JellyfinConfig()
        self._router: APIRouter | None = None

    def apply_configuration(self, config_data: dict[str, Any]) -> None:
        self.config = JellyfinConfig(**config_data)

    def get_router(self) -> APIRouter:
        if self._router is None:
            self._router = create_jellyfin_router()
        return self._router
