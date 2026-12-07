"""Shared pytest fixtures for the external Simkl plugin.

Tests run against a Hearth checkout. Set ``HEARTH_PATH`` when Hearth is not a
sibling directory of this repository.
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from asgi_lifespan import LifespanManager
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIRS = (
    REPO_ROOT / "simkl",
    REPO_ROOT / "opds",
    REPO_ROOT / "jellyfin",
    REPO_ROOT / "opensubsonic",
)
HEARTH_ROOT = Path(os.environ.get("HEARTH_PATH", REPO_ROOT.parent / "hearth")).resolve()

for path in (str(HEARTH_ROOT), *(str(directory) for directory in PLUGIN_DIRS)):
    if path not in sys.path:
        sys.path.insert(0, path)

import app.api.v1.system as health_api  # noqa: E402
import app.services.transcode.session as session_mod  # noqa: E402
from app.core.config import Settings  # noqa: E402
from app.db.migrate import run_migrations_async  # noqa: E402
from app.db.session import build_engine, build_sessionmaker  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture
def db_settings(tmp_path: Path) -> Settings:
    """Isolated settings with a temp database and this repo as plugin source."""
    media_dir = tmp_path / "media"
    media_dir.mkdir()
    return Settings(
        env="testing",
        log_level="WARNING",
        data_dir=tmp_path,
        db_path=tmp_path / "hearth.db",
        transcode_dir=tmp_path / "transcode",
        media_dir=media_dir,
        render_device=tmp_path / "renderD128",
        secret_key="test-secret-key",
        job_poll_interval=0.05,
        embed_worker=False,
        plugins_dir=REPO_ROOT,
    )


@pytest.fixture
async def db_sessionmaker(db_settings: Settings) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """A migrated database and its session factory."""
    await run_migrations_async(db_settings)
    engine = build_engine(db_settings)
    yield build_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
async def db_session(
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    async with db_sessionmaker() as session:
        yield session


@pytest.fixture
async def api_client(db_settings: Settings) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client with a started application lifespan and fresh schema."""
    application = create_app(db_settings)
    async with LifespanManager(application, startup_timeout=30):
        transport = httpx.ASGITransport(app=application)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client


@pytest.fixture(autouse=True)
def _reset_singletons() -> Iterator[None]:
    health_api.reset_health_probe_cache()
    yield
    session_mod._session_manager = None
    health_api.reset_health_probe_cache()
