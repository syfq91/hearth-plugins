"""OpenSubsonic compatibility API adapter plugin."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.core.plugins.base import ApiAdapterPlugin, PluginContext
from app.core.plugins.manifest import PluginManifest
from hearth_opensubsonic.config import OpenSubsonicConfig
from hearth_opensubsonic.router import create_opensubsonic_router


class OpenSubsonicPlugin(ApiAdapterPlugin[OpenSubsonicConfig]):
    """Exposes Hearth music libraries over an OpenSubsonic-compatible HTTP API."""

    def __init__(self, context: PluginContext, manifest: PluginManifest) -> None:
        super().__init__(context, manifest)
        self.config = OpenSubsonicConfig()
        self._router: APIRouter | None = None

    def apply_configuration(self, config_data: dict[str, Any]) -> None:
        self.config = OpenSubsonicConfig(**config_data)

    def get_router(self) -> APIRouter:
        if self._router is None:
            self._router = create_opensubsonic_router()
        return self._router
