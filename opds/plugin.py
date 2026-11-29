"""Hearth OPDS catalog plugin entrypoint."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from app.core.plugins.base import ApiAdapterPlugin, PluginContext
from app.core.plugins.manifest import PluginManifest
from hearth_opds.config import OpdsConfig
from hearth_opds.router import create_opds_router


class OpdsPlugin(ApiAdapterPlugin[OpdsConfig]):
    """Serve Hearth books as OPDS 1.2 feeds with PSE and progression support."""

    def __init__(self, context: PluginContext, manifest: PluginManifest) -> None:
        super().__init__(context, manifest)
        self.config = OpdsConfig()
        self._router: APIRouter | None = None

    def apply_configuration(self, config_data: dict[str, Any]) -> None:
        self.config = OpdsConfig(**config_data)
        self._router = None

    def get_router(self) -> APIRouter:
        if self._router is None:
            self._router = create_opds_router(self)
        return self._router
