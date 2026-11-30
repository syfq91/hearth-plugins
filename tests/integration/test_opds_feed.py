"""Integration tests for the OPDS catalog, PSE streaming and progression."""

from __future__ import annotations

import base64
import io
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import (
    Book,
    BookProgress,
    Library,
    LibraryPath,
    MediaFile,
    MediaItem,
)
from app.db.models import (
    Image as ImageModel,
)
from hearth_opds.auth import SESSION_COOKIE_NAME
from hearth_opds.constants import ATOM_NS, PROGRESSION_REL, PSE_NS, PSE_REL

PLUGIN_ID = "org.hearth.plugins.opds"
ADMIN = {"username": "admin", "password": "correct horse"}
AUTH = {
    "Authorization": "Basic "
    + base64.b64encode(b"admin:correct horse").decode("ascii")
}


def _jpeg(width: int = 12, height: int = 8) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "navy").save(buffer, format="JPEG")
    return buffer.getvalue()


async def _setup_admin(api_client: httpx.AsyncClient) -> None:
    response = await api_client.post("/api/v1/auth/setup", json=ADMIN)
    assert response.status_code == 201


@pytest.fixture
async def comic_library(
    db_settings: Any,
    db_sessionmaker: async_sessionmaker[Any],
    tmp_path: Path,
) -> dict[str, Any]:
    """Seed one book backed by a two-page CBZ plus a cover image."""
    media_root = tmp_path / "opds-media"
    media_root.mkdir()
    comic_path = media_root / "dune.cbz"
    page = _jpeg(120, 80)
    with zipfile.ZipFile(comic_path, "w") as archive:
        archive.writestr("001.jpg", page)
        archive.writestr("002.jpg", page)
        archive.writestr("ComicInfo.xml", "<ComicInfo />")
    cover_path = media_root / "cover.jpg"
    cover_path.write_bytes(_jpeg(160, 240))

    async with db_sessionmaker() as session:
        session.add(Library(id="lib-opds", name="OPDS Comics", type="book"))
        session.add(LibraryPath(id="path-opds", library_id="lib-opds", path=str(media_root)))
        session.add(
            MediaItem(
                id="book-opds",
                library_id="lib-opds",
                type="book",
                title="Dune: Part Two",
                sort_title="Dune: Part Two",
                year=2024,
                overview="A desert epic.",
                provider_ids={"isbn": "9780441013593"},
            )
        )
        session.add(Book(item_id="book-opds", page_count=2, language="en"))
        session.add(
            MediaFile(
                id="file-opds",
                item_id="book-opds",
                path=str(comic_path),
                size_bytes=comic_path.stat().st_size,
                mtime=comic_path.stat().st_mtime,
                partial_hash="opds-partial-hash",
                container="cbz",
            )
        )
        session.add(
            ImageModel(
                id="image-opds",
                item_id="book-opds",
                kind="poster",
                local_path=str(cover_path),
                width=160,
                height=240,
                is_primary=True,
            )
        )
        await session.commit()
    return {"root": media_root, "comic": comic_path, "cover": cover_path}


async def _entry(api_client: httpx.AsyncClient) -> Any:
    response = await api_client.get("/opds/books", headers=AUTH)
    assert response.status_code == 200
    root = ET.fromstring(response.text)
    entries = root.findall(f"{{{ATOM_NS}}}entry")
    assert len(entries) == 1
    return entries[0]


async def test_root_feed_requires_basic_auth_and_advertises_document(
    api_client: httpx.AsyncClient,
) -> None:
    await _setup_admin(api_client)
    response = await api_client.get("/opds")
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/opds-authentication+json")
    assert "Basic" in response.headers["www-authenticate"]

    authenticated = await api_client.get("/opds", headers=AUTH)
    assert authenticated.status_code == 200
    assert "<title>Hearth OPDS Catalog</title>" in authenticated.text
    assert "/opds/osd" in authenticated.text


async def test_acquisition_feed_advertises_pse_and_progression(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    entry = await _entry(api_client)
    links = {link.attrib["rel"]: link.attrib for link in entry.findall(f"{{{ATOM_NS}}}link")}

    assert PSE_REL in links
    assert links[PSE_REL][f"{{{PSE_NS}}}count"] == "2"
    assert "{pageNumber}" in links[PSE_REL]["href"]
    assert "{maxWidth}" in links[PSE_REL]["href"]
    assert PROGRESSION_REL in links
    assert links[PROGRESSION_REL]["type"] == "application/opds-progression+json"
    assert "Dune: Part Two" in entry.findtext(f"{{{ATOM_NS}}}title")


async def test_pse_streams_pages_in_jpeg_and_rejects_out_of_range(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    response = await api_client.get("/opds/stream/book-opds?page=0", headers=AUTH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/jpeg")
    with Image.open(io.BytesIO(response.content)) as image:
        assert image.width == 120

    resized = await api_client.get("/opds/stream/book-opds?page=1&width=60", headers=AUTH)
    assert resized.status_code == 200
    with Image.open(io.BytesIO(resized.content)) as image:
        assert image.width == 60

    missing = await api_client.get("/opds/stream/book-opds?page=2", headers=AUTH)
    assert missing.status_code == 404


async def test_progression_round_trip_and_stale_update(
    api_client: httpx.AsyncClient,
    comic_library: dict[str, Any],
    db_sessionmaker: async_sessionmaker[Any],
) -> None:
    await _setup_admin(api_client)
    empty = await api_client.get("/opds/progression/book-opds", headers=AUTH)
    assert empty.status_code == 200
    assert empty.content == b""

    now = datetime.now(UTC).replace(microsecond=0)
    payload = {
        "modified": now.isoformat().replace("+00:00", "Z"),
        "device": {"id": "urn:uuid:reader-1", "name": "Panels"},
        "progression": 0.5,
        "references": ["#page=1"],
    }
    created = await api_client.put("/opds/progression/book-opds", json=payload, headers=AUTH)
    assert created.status_code == 201
    assert created.headers["content-type"].startswith("application/opds-progression+json")
    assert created.json()["progression"] == 0.5
    assert created.json()["device"]["name"] == "Panels"

    fetched = await api_client.get("/opds/progression/book-opds", headers=AUTH)
    assert fetched.status_code == 200
    assert fetched.json()["references"] == ["#page=1"]
    assert fetched.headers["cache-control"] == "no-store"

    feed = ET.fromstring((await api_client.get("/opds/books", headers=AUTH)).text)
    entry = feed.find(f"{{{ATOM_NS}}}entry")
    assert entry is not None
    pse_link = next(
        link for link in entry.findall(f"{{{ATOM_NS}}}link") if link.attrib["rel"] == PSE_REL
    )
    assert pse_link.attrib[f"{{{PSE_NS}}}lastRead"] == "1"

    stale = await api_client.put(
        "/opds/progression/book-opds",
        json={
            **payload,
            "modified": (now - timedelta(days=1)).isoformat().replace("+00:00", "Z"),
            "progression": 0.75,
        },
        headers=AUTH,
    )
    assert stale.status_code == 409
    assert stale.headers["content-type"].startswith("application/problem+json")
    assert stale.json()["type"].endswith("progression-date")

    async with db_sessionmaker() as session:
        from sqlalchemy import select

        from app.db.models import User

        admin_id = (await session.scalars(select(User.id).where(User.username == "admin"))).one()
        progress = await session.get(BookProgress, (admin_id, "book-opds"))
        assert progress is not None
        assert progress.percentage == 50.0
        assert progress.device_name == "Panels"


async def test_search_osd_download_and_cover(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    osd = await api_client.get("/opds/osd", headers=AUTH)
    assert osd.status_code == 200
    assert "searchTerms" in osd.text

    found = await api_client.get("/opds/search?q=Dune", headers=AUTH)
    assert found.status_code == 200
    assert len(ET.fromstring(found.text).findall(f"{{{ATOM_NS}}}entry")) == 1

    download = await api_client.get("/opds/download/book-opds?format=cbz", headers=AUTH)
    assert download.status_code == 200
    assert download.content == comic_library["comic"].read_bytes()

    cover = await api_client.get("/opds/thumbnail/book-opds", headers=AUTH)
    assert cover.status_code == 200
    assert cover.headers["content-type"].startswith("image/jpeg")


async def test_challenge_headers_and_rate_limit_hygiene(
    api_client: httpx.AsyncClient,
) -> None:
    await _setup_admin(api_client)
    challenge = await api_client.get("/opds")
    assert challenge.status_code == 401
    assert 'charset="UTF-8"' in challenge.headers["www-authenticate"]
    assert challenge.headers["cache-control"] == "no-store"
    assert "set-cookie" not in challenge.headers

    bad = {"Authorization": "Basic " + base64.b64encode(b"admin:wrong").decode("ascii")}
    for _ in range(5):
        assert (await api_client.get("/opds", headers=bad)).status_code == 401
    limited = await api_client.get("/opds", headers=bad)
    assert limited.status_code == 429
    assert limited.headers["cache-control"] == "no-store"
    assert "www-authenticate" not in limited.headers


async def test_session_cookie_authenticates_later_requests(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    first = await api_client.get("/opds/books", headers=AUTH)
    assert first.status_code == 200
    cookie = first.headers["set-cookie"].lower()
    assert SESSION_COOKIE_NAME in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/opds" in cookie
    assert first.headers["cache-control"] == "private, no-store"
    assert "Cookie" in first.headers["vary"]
    assert "Authorization" in first.headers["vary"]

    authenticated_by_cookie = await api_client.get("/opds/books")
    assert authenticated_by_cookie.status_code == 200

    api_client.cookies.set(SESSION_COOKIE_NAME, "not-a-session")
    tampered = await api_client.get("/opds/books")
    assert tampered.status_code == 401
    assert "set-cookie" not in tampered.headers

    api_client.cookies.clear()
    anonymous = await api_client.get("/opds/books")
    assert anonymous.status_code == 401


async def test_session_cookie_can_be_disabled(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    plugin = api_client._transport.app.state.plugin_manager.get_plugin(PLUGIN_ID)  # type: ignore[attr-defined]
    plugin.apply_configuration({"session_cookie_days": 0})
    response = await api_client.get("/opds/books", headers=AUTH)
    assert response.status_code == 200
    assert "set-cookie" not in response.headers


async def test_public_url_is_used_for_every_link(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    plugin = api_client._transport.app.state.plugin_manager.get_plugin(PLUGIN_ID)  # type: ignore[attr-defined]
    plugin.apply_configuration({"public_url": "https://books.example/"})

    response = await api_client.get("/opds/books?page=2&pageSize=1", headers=AUTH)
    assert response.status_code == 200
    feed = ET.fromstring(response.text)
    links = {link.attrib["rel"]: link.attrib["href"] for link in feed.findall(f"{{{ATOM_NS}}}link")}
    assert links["self"] == "https://books.example/opds/books?page=2&pageSize=1"
    assert links["start"] == "https://books.example/opds"
    assert links["previous"] == "https://books.example/opds/books?page=1&pageSize=1"

    entry = feed.find(f"{{{ATOM_NS}}}entry")
    if entry is not None:
        for link in entry.findall(f"{{{ATOM_NS}}}link"):
            assert link.attrib["href"].startswith("https://books.example/opds/")


async def test_disabled_features_are_not_advertised(
    api_client: httpx.AsyncClient, comic_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    plugin = api_client._transport.app.state.plugin_manager.get_plugin(PLUGIN_ID)  # type: ignore[attr-defined]
    plugin.apply_configuration(
        {"enable_page_streaming": False, "enable_progression": False}
    )
    entry = await _entry(api_client)
    links = {link.attrib["rel"] for link in entry.findall(f"{{{ATOM_NS}}}link")}
    assert PSE_REL not in links
    assert PROGRESSION_REL not in links
    assert (await api_client.get("/opds/stream/book-opds?page=0", headers=AUTH)).status_code == 404
