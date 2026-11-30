"""Integration tests for the optimized OPDS catalog and EPUB downloads."""

from __future__ import annotations

import base64
import io
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.db.models import (
    Book,
    Genre,
    ItemGenre,
    Library,
    LibraryPath,
    MediaFile,
    MediaItem,
)

PLUGIN_ID = "org.hearth.plugins.opds"
AUTH = {
    "Authorization": "Basic "
    + base64.b64encode(b"admin:correct horse").decode("ascii")
}


def _jpeg(width: int, height: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "navy").save(buffer, format="JPEG")
    return buffer.getvalue()


def _epub() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "mimetype", b"application/epub+zip", compress_type=zipfile.ZIP_STORED
        )
        archive.writestr("OEBPS/content.opf", "<package><metadata/></package>")
        archive.writestr("OEBPS/page.jpg", _jpeg(400, 200))
    return buffer.getvalue()


async def _setup_admin(api_client: httpx.AsyncClient) -> None:
    response = await api_client.post(
        "/api/v1/auth/setup", json={"username": "admin", "password": "correct horse"}
    )
    assert response.status_code == 201


def _enable_optimized(api_client: httpx.AsyncClient, **overrides: Any) -> None:
    plugin = api_client._transport.app.state.plugin_manager.get_plugin(PLUGIN_ID)  # type: ignore[attr-defined]
    plugin.apply_configuration({"enable_optimized_epub": True, **overrides})


def _entries(response: httpx.Response) -> list[ET.Element]:
    assert response.status_code == 200
    root = ET.fromstring(response.text)
    return root.findall("{http://www.w3.org/2005/Atom}entry")


def _subsection_href(entry: ET.Element) -> str:
    link = entry.find("{http://www.w3.org/2005/Atom}link")
    assert link is not None
    return urlsplit(link.attrib["href"]).path


@pytest.fixture
async def epub_library(
    db_sessionmaker: async_sessionmaker[Any],
    tmp_path: Path,
) -> dict[str, Any]:
    media_root = tmp_path / "opds-optimized-media"
    nested = media_root / "nested"
    nested.mkdir(parents=True)
    epub_path = nested / "dune.epub"
    epub_path.write_bytes(_epub())

    async with db_sessionmaker() as session:
        session.add(Library(id="lib-optimized", name="Optimized Books", type="book"))
        session.add(
            LibraryPath(
                id="path-optimized", library_id="lib-optimized", path=str(media_root)
            )
        )
        session.add(
            MediaItem(
                id="book-optimized",
                library_id="lib-optimized",
                type="book",
                title="Dune: Part Two",
                sort_title="Dune: Part Two",
                year=2024,
            )
        )
        session.add(Book(item_id="book-optimized", language="en"))
        session.add(Genre(id="genre-optimized", name="Sci-Fi"))
        await session.flush()
        session.add(
            ItemGenre(item_id="book-optimized", genre_id="genre-optimized")
        )
        session.add(
            MediaFile(
                id="file-optimized",
                item_id="book-optimized",
                path=str(epub_path),
                size_bytes=epub_path.stat().st_size,
                mtime=epub_path.stat().st_mtime,
                partial_hash="optimized-partial-hash",
                container="epub",
            )
        )
        await session.commit()
    return {"root": media_root, "epub": epub_path}


async def test_optimized_catalog_is_disabled_by_default(
    api_client: httpx.AsyncClient, epub_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    root = await api_client.get("/opds", headers=AUTH)
    assert root.status_code == 200
    assert "/opds/optimized" not in root.text

    for path in (
        "/opds/optimized",
        "/opds/optimized/books",
        "/opds/optimized/download/book-optimized",
        "/opds/optimized/genres",
        "/opds/optimized/folders",
    ):
        assert (await api_client.get(path, headers=AUTH)).status_code == 404


async def test_optimized_root_keeps_links_under_its_prefix(
    api_client: httpx.AsyncClient, epub_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client)

    response = await api_client.get("/opds/optimized", headers=AUTH)
    assert response.status_code == 200
    root = ET.fromstring(response.text)
    links = [
        link.attrib["href"]
        for link in root.findall("{http://www.w3.org/2005/Atom}link")
    ]
    assert links
    assert all(href.startswith("http://testserver/opds/optimized") for href in links)
    titles = {
        entry.findtext("{http://www.w3.org/2005/Atom}title")
        for entry in _entries(response)
    }
    assert {"All Books", "Folders", "Genres"} <= titles
    for entry in _entries(response):
        assert _subsection_href(entry).startswith("/opds/optimized/")


async def test_optimized_feed_advertises_optimized_acquisition_link(
    api_client: httpx.AsyncClient, epub_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client)

    entry = _entries(await api_client.get("/opds/optimized/books", headers=AUTH))[0]
    links = entry.findall("{http://www.w3.org/2005/Atom}link")
    acquisition = [
        link.attrib
        for link in links
        if link.attrib.get("rel") == "http://opds-spec.org/acquisition"
    ]
    assert len(acquisition) == 1
    assert acquisition[0]["href"] == "http://testserver/opds/optimized/download/book-optimized"
    assert acquisition[0]["type"] == "application/epub+zip"
    assert acquisition[0]["title"] == "Optimized EPUB (downscaled images)"


async def test_optimized_download_downscales_images_and_caches_result(
    api_client: httpx.AsyncClient,
    db_settings: Any,
    epub_library: dict[str, Any],
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client, optimized_max_image_size=80)
    original = epub_library["epub"].read_bytes()

    response = await api_client.get(
        "/opds/optimized/download/book-optimized", headers=AUTH
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/epub+zip")
    assert response.headers["cache-control"] == "private, max-age=604800"

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        with Image.open(io.BytesIO(archive.read("OEBPS/page.jpg"))) as image:
            assert max(image.size) <= 80
        assert archive.namelist()[0] == "mimetype"
        assert archive.read("OEBPS/content.opf") == b"<package><metadata/></package>"

    assert epub_library["epub"].read_bytes() == original
    cache = db_settings.data_dir / "cache" / "opds-optimized"
    assert len(list(cache.glob("*.epub"))) == 1
    repeated = await api_client.get(
        "/opds/optimized/download/book-optimized", headers=AUTH
    )
    assert repeated.status_code == 200


async def test_optimized_download_serves_original_when_downscaling_is_unneeded(
    api_client: httpx.AsyncClient,
    db_settings: Any,
    epub_library: dict[str, Any],
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client, optimized_max_image_size=4096)
    original = epub_library["epub"].read_bytes()

    response = await api_client.get(
        "/opds/optimized/download/book-optimized", headers=AUTH
    )

    assert response.status_code == 200
    assert response.content == original
    cache = db_settings.data_dir / "cache" / "opds-optimized"
    assert not list(cache.glob("*.epub"))


async def test_letters_genres_and_folders_navigation(
    api_client: httpx.AsyncClient, epub_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client)

    letters = _entries(await api_client.get("/opds/books/letters", headers=AUTH))
    assert "D" in {
        entry.findtext("{http://www.w3.org/2005/Atom}title") for entry in letters
    }
    by_letter = _entries(await api_client.get("/opds/books/letter/D", headers=AUTH))
    assert by_letter[0].findtext("{http://www.w3.org/2005/Atom}title") == "Dune: Part Two"
    all_letters = _entries(await api_client.get("/opds/books/letter/00", headers=AUTH))
    assert all_letters[0].findtext("{http://www.w3.org/2005/Atom}title") == "Dune: Part Two"

    genres = _entries(await api_client.get("/opds/genres", headers=AUTH))
    genre_path = _subsection_href(genres[0])
    assert genre_path == "/opds/genres/genre-optimized"
    genre_books = _entries(await api_client.get(genre_path, headers=AUTH))
    assert genre_books[0].findtext("{http://www.w3.org/2005/Atom}title") == "Dune: Part Two"

    folders = _entries(await api_client.get("/opds/folders", headers=AUTH))
    folder_path = _subsection_href(folders[0])
    assert folder_path.startswith("/opds/folders/")
    contents = _entries(await api_client.get(folder_path, headers=AUTH))
    titles = {
        entry.findtext("{http://www.w3.org/2005/Atom}title") for entry in contents
    }
    assert "nested" in titles
    assert "Dune: Part Two" in titles

    optimized_genre = await api_client.get(
        "/opds/optimized/genres/genre-optimized", headers=AUTH
    )
    assert optimized_genre.status_code == 200
    folder_id = folder_path.rsplit("/", 1)[-1]
    optimized_folder = await api_client.get(
        f"/opds/optimized/folders/{folder_id}", headers=AUTH
    )
    assert optimized_folder.status_code == 200
    assert "/opds/optimized/folders/" in optimized_folder.text


async def test_optimized_progression_route_delegates(
    api_client: httpx.AsyncClient, epub_library: dict[str, Any]
) -> None:
    await _setup_admin(api_client)
    _enable_optimized(api_client)

    response = await api_client.get(
        "/opds/optimized/progression/book-optimized", headers=AUTH
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.content == b""
