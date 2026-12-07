"""Integration tests for the OpenSubsonic compatibility plugin."""

from __future__ import annotations

import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest
from PIL import Image as PilImage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    Album,
    Artist,
    Genre,
    ItemGenre,
    Library,
    LibraryPath,
    MediaFile,
    MediaItem,
    Track,
)
from app.db.models import Image as ImageModel
from app.services.media.titles import sort_title

ADMIN = {"username": "admin", "password": "correct horse"}
VIEWER = {"username": "viewer", "password": "correct horse"}


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _setup_admin(client: httpx.AsyncClient) -> dict[str, str]:
    res = await client.post("/api/v1/auth/setup", json=ADMIN)
    assert res.status_code == 201, res.text
    return res.json()


async def _create_music_library(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    name: str,
) -> tuple[str, Path]:
    root = settings.media_dir / name
    root.mkdir(parents=True, exist_ok=True)
    async with sessionmaker() as session:
        lib = Library(name=f"{name}-{uuid.uuid4().hex[:6]}", type="music")
        lib.paths.append(LibraryPath(path=str(root)))
        session.add(lib)
        await session.commit()
        return lib.id, root


@pytest.mark.asyncio
async def test_opensubsonic_discovery_auth_browsing_streaming_and_playlists(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    admin = await _setup_admin(api_client)
    plugins_res = await api_client.get("/api/v1/plugins", headers=_bearer(admin))
    assert plugins_res.status_code == 200
    assert "org.hearth.plugins.opensubsonic" in {p["id"] for p in plugins_res.json()}

    music_lib_id, music_root = await _create_music_library(db_settings, db_sessionmaker, "music")
    secret_lib_id, _ = await _create_music_library(db_settings, db_sessionmaker, "secret_music")

    user_res = await api_client.post(
        "/api/v1/users",
        headers=_bearer(admin),
        json={
            "username": VIEWER["username"],
            "password": VIEWER["password"],
            "role": "user",
            "library_ids": [music_lib_id],
        },
    )
    assert user_res.status_code == 201

    audio_path = music_root / "01 - One More Time.mp3"
    audio_bytes = b"ID3-MP3-TEST-DATA-" * 16
    audio_path.write_bytes(audio_bytes)

    cover_path = db_settings.images_dir / "discovery.png"
    cover_path.parent.mkdir(parents=True, exist_ok=True)
    PilImage.new("RGB", (120, 120), color=(40, 80, 160)).save(cover_path)

    async with db_sessionmaker() as session:
        artist_id = uuid.uuid4().hex
        album_id = uuid.uuid4().hex
        track_id = uuid.uuid4().hex
        file_id = uuid.uuid4().hex
        genre_id = uuid.uuid4().hex
        secret_artist_id = uuid.uuid4().hex

        genre = Genre(id=genre_id, name="Electronic")
        artist_item = MediaItem(
            id=artist_id,
            library_id=music_lib_id,
            type="artist",
            title="Daft Punk",
            sort_title=sort_title("Daft Punk"),
            artist=Artist(item_id=artist_id, sort_name="Daft Punk"),
        )
        album_item = MediaItem(
            id=album_id,
            library_id=music_lib_id,
            type="album",
            title="Discovery",
            sort_title=sort_title("Discovery"),
            year=2001,
            album=Album(item_id=album_id, artist_id=artist_id, album_artist="Daft Punk"),
            images=[
                ImageModel(
                    id=uuid.uuid4().hex,
                    item_id=album_id,
                    kind="poster",
                    local_path=str(cover_path),
                    width=120,
                    height=120,
                    is_primary=True,
                )
            ],
        )
        file_row = MediaFile(
            id=file_id,
            item_id=track_id,
            path=str(audio_path),
            size_bytes=len(audio_bytes),
            mtime=1.0,
            partial_hash="os-track-1",
            container="mp3",
            duration_seconds=320.0,
            bit_rate=320_000,
        )
        track_item = MediaItem(
            id=track_id,
            library_id=music_lib_id,
            type="track",
            title="One More Time",
            sort_title=sort_title("One More Time"),
            year=2001,
            track=Track(
                item_id=track_id,
                album_id=album_id,
                artist_id=artist_id,
                file_id=file_id,
                disc_number=1,
                track_number=1,
                duration_seconds=320.0,
                bitrate=320_000,
            ),
            files=[file_row],
        )
        secret_artist = MediaItem(
            id=secret_artist_id,
            library_id=secret_lib_id,
            type="artist",
            title="Secret Band",
            sort_title=sort_title("Secret Band"),
            artist=Artist(item_id=secret_artist_id),
        )
        session.add_all([genre, artist_item, album_item, file_row, track_item, secret_artist])
        await session.flush()
        session.add_all(
            [
                ItemGenre(item_id=album_id, genre_id=genre_id),
                ItemGenre(item_id=track_id, genre_id=genre_id),
            ]
        )
        await session.commit()

    auth_params = {
        "u": VIEWER["username"],
        "p": "enc:" + VIEWER["password"].encode().hex(),
        "v": "1.16.1",
        "c": "pytest",
        "f": "json",
    }

    # Ping (JSON & XML), extensions, and legacy token rejection (41)
    ping_res = await api_client.get("/rest/ping.view", params=auth_params)
    assert ping_res.status_code == 200
    assert ping_res.json()["subsonic-response"]["status"] == "ok"
    assert ping_res.json()["subsonic-response"]["openSubsonic"] is True

    xml_res = await api_client.get("/rest/ping", params={**auth_params, "f": "xml"})
    assert xml_res.status_code == 200
    assert ET.fromstring(xml_res.content).attrib["status"] == "ok"

    token_err = await api_client.get(
        "/rest/ping.view",
        params={"u": VIEWER["username"], "t": "deadbeef", "s": "salt", "f": "json"},
    )
    assert token_err.json()["subsonic-response"]["error"]["code"] == 41

    ext_res = await api_client.get("/rest/getOpenSubsonicExtensions.view", params={"f": "json"})
    assert ext_res.status_code == 200
    assert any(
        e["name"] == "apiKeyAuthentication"
        for e in ext_res.json()["subsonic-response"]["openSubsonicExtensions"]
    )

    # Browsing & isolation
    folders_res = await api_client.get("/rest/getMusicFolders.view", params=auth_params)
    folder_ids = {
        f["id"] for f in folders_res.json()["subsonic-response"]["musicFolders"]["musicFolder"]
    }
    assert folder_ids == {music_lib_id}

    artists_res = await api_client.get("/rest/getArtists.view", params=auth_params)
    idx_artists = [
        a["name"]
        for idx in artists_res.json()["subsonic-response"]["artists"]["index"]
        for a in idx["artist"]
    ]
    assert idx_artists == ["Daft Punk"]

    album_res = await api_client.get("/rest/getAlbum.view", params={**auth_params, "id": album_id})
    album_data = album_res.json()["subsonic-response"]["album"]
    assert album_data["name"] == "Discovery"
    assert album_data["song"][0]["id"] == track_id

    search_res = await api_client.get(
        "/rest/search3.view", params={**auth_params, "query": "One More"}
    )
    assert search_res.json()["subsonic-response"]["searchResult3"]["song"][0]["id"] == track_id

    genres_res = await api_client.get("/rest/getGenres.view", params=auth_params)
    assert genres_res.json()["subsonic-response"]["genres"]["genre"][0]["value"] == "Electronic"

    # Streaming, download, and cover art
    stream_res = await api_client.get(
        "/rest/stream.view",
        params={**auth_params, "id": track_id, "format": "raw"},
        headers={"Range": "bytes=0-15"},
    )
    assert stream_res.status_code == 206
    assert stream_res.content == audio_bytes[:16]

    cover_res = await api_client.get(
        "/rest/getCoverArt.view", params={**auth_params, "id": track_id, "size": 100}
    )
    assert cover_res.status_code == 200
    assert cover_res.headers["content-type"] == "image/jpeg"

    # Star, rating, scrobble, play queue, bookmarks, and playlists (via formPost)
    assert (await api_client.post("/rest/star.view", data={**auth_params, "id": track_id})).json()[
        "subsonic-response"
    ]["status"] == "ok"
    starred_res = await api_client.get("/rest/getStarred2.view", params=auth_params)
    assert starred_res.json()["subsonic-response"]["starred2"]["song"][0]["id"] == track_id

    assert (
        await api_client.get("/rest/scrobble.view", params={**auth_params, "id": track_id})
    ).json()["subsonic-response"]["status"] == "ok"
    song_res = await api_client.get("/rest/getSong.view", params={**auth_params, "id": track_id})
    assert song_res.json()["subsonic-response"]["song"]["playCount"] == 1

    await api_client.post(
        "/rest/savePlayQueue.view",
        data={**auth_params, "id": track_id, "current": track_id, "position": 12000},
    )
    pq_res = await api_client.get("/rest/getPlayQueue.view", params=auth_params)
    assert pq_res.json()["subsonic-response"]["playQueue"]["position"] == 12000

    await api_client.post(
        "/rest/createBookmark.view",
        data={**auth_params, "id": track_id, "position": 4500, "comment": "drop"},
    )
    bm_res = await api_client.get("/rest/getBookmarks.view", params=auth_params)
    assert bm_res.json()["subsonic-response"]["bookmarks"]["bookmark"][0]["comment"] == "drop"

    pl_create = await api_client.post(
        "/rest/createPlaylist.view",
        data={**auth_params, "name": "Favorites", "songId": track_id},
    )
    pl_id = pl_create.json()["subsonic-response"]["playlist"]["id"]
    pl_get = await api_client.get("/rest/getPlaylist.view", params={**auth_params, "id": pl_id})
    assert pl_get.json()["subsonic-response"]["playlist"]["songCount"] == 1
    await api_client.get("/rest/deletePlaylist.view", params={**auth_params, "id": pl_id})
