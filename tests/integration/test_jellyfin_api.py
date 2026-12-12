"""Integration tests for the Jellyfin compatibility plugin."""

from __future__ import annotations

import uuid
from pathlib import Path

import httpx
import pytest
from PIL import Image as PilImage
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.db.models import (
    Episode,
    Library,
    LibraryPath,
    MediaFile,
    MediaItem,
    Movie,
    Season,
    Series,
    Track,
)
from app.db.models import (
    Image as ImageModel,
)
from app.services.media.titles import sort_title

ADMIN = {"username": "admin", "password": "correct horse"}
VIEWER = {"username": "viewer", "password": "correct horse"}


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _setup_admin(client: httpx.AsyncClient) -> dict[str, str]:
    res = await client.post("/api/v1/auth/setup", json=ADMIN)
    assert res.status_code == 201, res.text
    return res.json()


async def _create_library(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    name: str,
    lib_type: str = "movie",
) -> tuple[str, Path]:
    root = settings.media_dir / name
    root.mkdir(parents=True, exist_ok=True)
    async with sessionmaker() as session:
        lib = Library(name=f"{name}-{uuid.uuid4().hex[:6]}", type=lib_type)
        lib.paths.append(LibraryPath(path=str(root)))
        session.add(lib)
        await session.commit()
        return lib.id, root


@pytest.mark.asyncio
async def test_jellyfin_plugin_discovery_and_public_endpoints(
    api_client: httpx.AsyncClient,
) -> None:
    admin = await _setup_admin(api_client)
    plugins_res = await api_client.get("/api/v1/plugins", headers=_bearer(admin))
    assert plugins_res.status_code == 200
    ids = {p["id"] for p in plugins_res.json()}
    assert "org.hearth.plugins.jellyfin" in ids

    pub = await api_client.get("/System/Info/Public")
    assert pub.status_code == 200
    data = pub.json()
    assert data["ServerName"] == "Hearth"
    assert data["StartupWizardCompleted"] is True
    assert data["Id"]

    ping = await api_client.get("/System/Ping")
    assert ping.status_code == 200
    assert ping.json() == "Jellyfin Server"

    users_pub = await api_client.get("/Users/Public")
    assert users_pub.status_code == 200
    assert users_pub.json() == []


@pytest.mark.asyncio
async def test_jellyfin_auth_views_browsing_streaming_and_progress(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    admin = await _setup_admin(api_client)
    movies_lib_id, movies_root = await _create_library(
        db_settings, db_sessionmaker, "movies", "movie"
    )
    secret_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "secret", "movie")
    tv_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "tv", "tv")

    # Create a non-admin viewer with access only to movies_lib_id and tv_lib_id
    user_res = await api_client.post(
        "/api/v1/users",
        headers=_bearer(admin),
        json={
            "username": VIEWER["username"],
            "password": VIEWER["password"],
            "role": "user",
            "library_ids": [movies_lib_id, tv_lib_id],
        },
    )
    assert user_res.status_code == 201

    # Seed a movie with a real media file + poster image, a secret movie, and a TV show
    video_path = movies_root / "Inception (2010).mp4"
    video_bytes = b"0123456789ABCDEF" * 64
    video_path.write_bytes(video_bytes)

    poster_path = db_settings.images_dir / "poster.png"
    poster_path.parent.mkdir(parents=True, exist_ok=True)
    PilImage.new("RGB", (64, 96), color=(20, 40, 80)).save(poster_path)

    async with db_sessionmaker() as session:
        movie_id = uuid.uuid4().hex
        file_id = uuid.uuid4().hex
        movie_item = MediaItem(
            id=movie_id,
            library_id=movies_lib_id,
            type="movie",
            title="Inception",
            sort_title=sort_title("Inception"),
            year=2010,
            runtime_seconds=100,
            movie=Movie(item_id=movie_id),
            files=[
                MediaFile(
                    id=file_id,
                    item_id=movie_id,
                    path=str(video_path),
                    size_bytes=len(video_bytes),
                    mtime=1.0,
                    partial_hash="hash1",
                    container="mp4",
                    duration_seconds=100.0,
                )
            ],
            images=[
                ImageModel(
                    id=uuid.uuid4().hex,
                    item_id=movie_id,
                    kind="poster",
                    local_path=str(poster_path),
                    width=64,
                    height=96,
                    is_primary=True,
                )
            ],
        )
        secret_item = MediaItem(
            id=uuid.uuid4().hex,
            library_id=secret_lib_id,
            type="movie",
            title="Secret Movie",
            sort_title=sort_title("Secret Movie"),
        )
        series_id = uuid.uuid4().hex
        season_id = uuid.uuid4().hex
        ep_id = uuid.uuid4().hex
        series_item = MediaItem(
            id=series_id,
            library_id=tv_lib_id,
            type="series",
            title="Severance",
            sort_title=sort_title("Severance"),
            series=Series(item_id=series_id),
        )
        season_item = MediaItem(
            id=season_id,
            library_id=tv_lib_id,
            type="season",
            title="Season 1",
            sort_title=sort_title("Season 1"),
            season=Season(item_id=season_id, series_id=series_id, season_number=1),
        )
        ep_item = MediaItem(
            id=ep_id,
            library_id=tv_lib_id,
            type="episode",
            title="Pilot",
            sort_title=sort_title("Pilot"),
            episode=Episode(
                item_id=ep_id,
                series_id=series_id,
                season_id=season_id,
                season_number=1,
                episode_number=1,
            ),
        )
        session.add_all([movie_item, secret_item, series_item, season_item, ep_item])
        await session.commit()

    # Authenticate via Jellyfin endpoint
    auth_hdr = {
        "X-Emby-Authorization": (
            'MediaBrowser Client="Findroid", Device="Pixel", DeviceId="p-1", Version="1.0"'
        )
    }
    bad_login = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_hdr,
        json={"Username": VIEWER["username"], "Pw": "wrong"},
    )
    assert bad_login.status_code == 401

    login_res = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_hdr,
        json={"Username": VIEWER["username"], "Pw": VIEWER["password"]},
    )
    assert login_res.status_code == 200
    auth_data = login_res.json()
    jf_token = auth_data["AccessToken"]
    jf_user_id = auth_data["User"]["Id"]
    jf_headers = {"X-Emby-Token": jf_token}

    # Views only include granted libraries
    views_res = await api_client.get(f"/Users/{jf_user_id}/Views", headers=jf_headers)
    assert views_res.status_code == 200
    view_ids = {v["Id"] for v in views_res.json()["Items"]}
    assert view_ids == {movies_lib_id, tv_lib_id}
    assert secret_lib_id not in view_ids

    # Items list enforces library access
    items_res = await api_client.get(
        f"/Users/{jf_user_id}/Items",
        headers=jf_headers,
        params={"Recursive": "true"},
    )
    assert items_res.status_code == 200
    item_titles = {it["Name"] for it in items_res.json()["Items"]}
    assert "Inception" in item_titles
    assert "Secret Movie" not in item_titles

    # Direct access to secret item returns 404
    secret_res = await api_client.get(f"/Items/{secret_item.id}", headers=jf_headers)
    assert secret_res.status_code == 404

    # Shows: seasons, episodes, NextUp
    seasons_res = await api_client.get(f"/Shows/{series_id}/Seasons", headers=jf_headers)
    assert seasons_res.status_code == 200
    assert seasons_res.json()["TotalRecordCount"] == 1

    next_up_res = await api_client.get("/Shows/NextUp", headers=jf_headers)
    assert next_up_res.status_code == 200
    assert next_up_res.json()["Items"][0]["Id"] == ep_id

    # PlaybackInfo & Range streaming
    pb_res = await api_client.post(f"/Items/{movie_id}/PlaybackInfo", headers=jf_headers)
    assert pb_res.status_code == 200
    assert len(pb_res.json()["MediaSources"]) == 1

    stream_res = await api_client.get(
        f"/Videos/{movie_id}/stream",
        headers={**jf_headers, "Range": "bytes=0-15"},
    )
    assert stream_res.status_code == 206
    assert stream_res.content == video_bytes[:16]

    # Image endpoint
    img_res = await api_client.get(f"/Items/{movie_id}/Images/Primary", headers=jf_headers)
    assert img_res.status_code == 200
    assert img_res.headers["content-type"] == "image/jpeg"

    # Progress & Favorite reporting
    prog_res = await api_client.post(
        "/Sessions/Playing/Progress",
        headers=jf_headers,
        json={"ItemId": movie_id, "PositionTicks": 500_000_000},
    )
    assert prog_res.status_code == 204

    fav_res = await api_client.post(
        f"/Users/{jf_user_id}/FavoriteItems/{movie_id}",
        headers=jf_headers,
    )
    assert fav_res.status_code == 200
    assert fav_res.json()["IsFavorite"] is True

    detail_res = await api_client.get(f"/Users/{jf_user_id}/Items/{movie_id}", headers=jf_headers)
    assert detail_res.status_code == 200
    assert detail_res.json()["UserData"]["PlaybackPositionTicks"] == 500_000_000
    assert detail_res.json()["UserData"]["IsFavorite"] is True

    # Disabling plugin hides Jellyfin routes immediately
    disable_res = await api_client.post(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/disable",
        headers=_bearer(admin),
    )
    assert disable_res.status_code == 200
    assert (await api_client.get("/System/Info/Public")).status_code == 404

    enable_res = await api_client.post(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/enable",
        headers=_bearer(admin),
    )
    assert enable_res.status_code == 200
    assert (await api_client.get("/System/Info/Public")).status_code == 200


@pytest.mark.asyncio
async def test_jellyfin_plugin_config_reaches_public_info(
    api_client: httpx.AsyncClient,
) -> None:
    admin = await _setup_admin(api_client)
    configured = await api_client.put(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/config",
        headers=_bearer(admin),
        json={"config": {"server_name": "Configured Hearth", "advertised_version": "12.9.9"}},
    )
    assert configured.status_code == 200

    public = await api_client.get("/System/Info/Public")
    assert public.status_code == 200
    assert public.json()["ServerName"] == "Configured Hearth"
    assert public.json()["Version"] == "12.9.9"


@pytest.mark.asyncio
async def test_jellyfin_advertised_server_url_overrides_request_address(
    api_client: httpx.AsyncClient,
) -> None:
    admin = await _setup_admin(api_client)

    default_public = await api_client.get("/System/Info/Public")
    assert default_public.status_code == 200
    assert default_public.json()["LocalAddress"] == "http://testserver"

    configured = await api_client.put(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/config",
        headers=_bearer(admin),
        json={"config": {"advertised_server_url": "https://media.example.com/"}},
    )
    assert configured.status_code == 200

    public = await api_client.get("/System/Info/Public")
    assert public.status_code == 200
    assert public.json()["LocalAddress"] == "https://media.example.com"

    auth_header = {"X-Emby-Authorization": 'MediaBrowser Client="Findroid", Device="Pixel"'}
    login = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_header,
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    info = await api_client.get(
        "/System/Info", headers={"X-Emby-Token": login.json()["AccessToken"]}
    )
    assert info.status_code == 200
    assert info.json()["LocalAddress"] == "https://media.example.com"
    assert info.json()["WebSocketPortNumber"] == 443


@pytest.mark.asyncio
async def test_jellyfin_advertised_server_url_rejects_invalid_value(
    api_client: httpx.AsyncClient,
) -> None:
    admin = await _setup_admin(api_client)
    res = await api_client.put(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/config",
        headers=_bearer(admin),
        json={"config": {"advertised_server_url": "media.example.com"}},
    )
    assert res.status_code == 200
    detail = await api_client.get(
        "/api/v1/plugins/org.hearth.plugins.jellyfin", headers=_bearer(admin)
    )
    assert detail.json()["status"] == "failed"


@pytest.mark.asyncio
async def test_jellyfin_native_client_compat_endpoints(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    await _setup_admin(api_client)
    lib_id, lib_root = await _create_library(db_settings, db_sessionmaker, "movies", "movie")
    video_path = lib_root / "Inception (2010).mp4"
    video_path.write_bytes(b"0123456789ABCDEF")

    async with db_sessionmaker() as session:
        item_id = uuid.uuid4().hex
        session.add(
            MediaItem(
                id=item_id,
                library_id=lib_id,
                type="movie",
                title="Inception",
                sort_title=sort_title("Inception"),
                year=2010,
                movie=Movie(item_id=item_id),
                files=[
                    MediaFile(
                        id=uuid.uuid4().hex,
                        item_id=item_id,
                        path=str(video_path),
                        size_bytes=16,
                        mtime=1.0,
                        partial_hash="native-compat",
                        container="mp4",
                        streams_json={
                            "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264"}],
                            "chapters": [{"index": 0, "start_seconds": 0, "title": "Chapter 1"}],
                        },
                    )
                ],
            )
        )
        await session.commit()

    auth_header = {
        "X-Emby-Authorization": (
            'MediaBrowser Client="Findroid", Device="Pixel", DeviceId="native-1", Version="1.0"'
        )
    }
    login_res = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_header,
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login_res.status_code == 200
    user_id = login_res.json()["User"]["Id"]
    headers = {"X-Emby-Token": login_res.json()["AccessToken"]}

    # Native clients use /UserItems/Resume, not only /Items/Resume.
    resume_res = await api_client.get(
        "/UserItems/Resume",
        headers=headers,
        params={"userId": user_id, "limit": 6, "includeItemTypes": "Movie"},
    )
    assert resume_res.status_code == 200
    assert resume_res.headers["content-type"].startswith("application/json")
    assert "Items" in resume_res.json()
    for item in resume_res.json()["Items"]:
        assert item["UserData"]["ItemId"] == item["Id"]

    # Findroid's suggestions row calls /Suggestions with lowercase parameters.
    suggestions_res = await api_client.get(
        "/Suggestions",
        headers=headers,
        params={"userId": user_id, "limit": 6, "type": "Movie"},
    )
    assert suggestions_res.status_code == 200
    assert any(item["Name"] == "Inception" for item in suggestions_res.json()["Items"])

    # Native SDKs require these MediaStream booleans on every stream.
    playback_res = await api_client.post(f"/Items/{item_id}/PlaybackInfo", headers=headers, json={})
    assert playback_res.status_code == 200
    for source in playback_res.json()["MediaSources"]:
        assert {
            "ReadAtNativeFramerate",
            "IgnoreDts",
            "IgnoreIndex",
            "GenPtsInput",
            "HasSegments",
        }.issubset(source)

        for stream in source["MediaStreams"]:
            assert {
                "IsInterlaced",
                "IsHearingImpaired",
                "IsOriginal",
                "IsTextSubtitleStream",
                "SupportsExternalStream",
            }.issubset(stream)

    # A bare root item query must return collection folders, not media items.
    views_res = await api_client.get(f"/Users/{user_id}/Items", headers=headers)
    assert views_res.status_code == 200
    assert any(view.get("CollectionType") == "movies" for view in views_res.json()["Items"])
    for view in views_res.json()["Items"]:
        assert view["UserData"]["ItemId"] == view["Id"]


@pytest.mark.asyncio
async def test_jellyfin_12_4_routes_filters_subtitles_and_browsing(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    from app.db.models import Genre, ItemGenre, ItemPerson, Person, Playlist, PlaylistItem
    from app.services.subtitles import encode_subtitle_id

    await _setup_admin(api_client)
    movies_lib_id, movies_root = await _create_library(
        db_settings, db_sessionmaker, "movies12", "movie"
    )
    tv_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "tv12", "tv")

    video_path = movies_root / "Dune (2021).mp4"
    video_bytes = b"0123456789ABCDEF" * 4
    video_path.write_bytes(video_bytes)
    srt_path = movies_root / "Dune (2021).en.srt"
    srt_content = "1\n00:00:01,000 --> 00:00:03,000\nHello Arrakis\n"
    srt_path.write_text(srt_content, encoding="utf-8")

    poster_path = db_settings.images_dir / "dune_poster.png"
    poster_path.parent.mkdir(parents=True, exist_ok=True)
    PilImage.new("RGB", (64, 96), color=(10, 20, 30)).save(poster_path)

    async with db_sessionmaker() as session:
        movie_id = uuid.uuid4().hex
        file_id = uuid.uuid4().hex
        genre_id = uuid.uuid4().hex
        person_id = uuid.uuid4().hex
        series_id = uuid.uuid4().hex
        season_id = uuid.uuid4().hex
        ep_id = uuid.uuid4().hex
        playlist_id = uuid.uuid4().hex

        admin_user_id = (
            await session.execute(__import__("sqlalchemy").text("SELECT id FROM users LIMIT 1"))
        ).scalar_one()

        genre = Genre(id=genre_id, name="Sci-Fi")
        person = Person(id=person_id, name="Denis Villeneuve")
        movie_item = MediaItem(
            id=movie_id,
            library_id=movies_lib_id,
            type="movie",
            title="Dune",
            sort_title=sort_title("Dune"),
            year=2021,
            content_rating="PG-13",
            movie=Movie(item_id=movie_id),
            files=[
                MediaFile(
                    id=file_id,
                    item_id=movie_id,
                    path=str(video_path),
                    size_bytes=len(video_bytes),
                    mtime=1.0,
                    partial_hash="dune-hash",
                    container="mp4",
                    sidecar_subtitles=True,
                )
            ],
            images=[
                ImageModel(
                    id=uuid.uuid4().hex,
                    item_id=movie_id,
                    kind="poster",
                    local_path=str(poster_path),
                    width=64,
                    height=96,
                    is_primary=True,
                )
            ],
        )
        series_item = MediaItem(
            id=series_id,
            library_id=tv_lib_id,
            type="series",
            title="Foundation",
            sort_title=sort_title("Foundation"),
            series=Series(item_id=series_id, status="continuing"),
        )
        season_item = MediaItem(
            id=season_id,
            library_id=tv_lib_id,
            type="season",
            title="Season 1",
            sort_title=sort_title("Season 1"),
            season=Season(item_id=season_id, series_id=series_id, season_number=1),
        )
        ep_item = MediaItem(
            id=ep_id,
            library_id=tv_lib_id,
            type="episode",
            title="The Emperor's Peace",
            sort_title=sort_title("The Emperor's Peace"),
            episode=Episode(
                item_id=ep_id,
                series_id=series_id,
                season_id=season_id,
                season_number=1,
                episode_number=1,
            ),
        )
        playlist = Playlist(id=playlist_id, user_id=admin_user_id, name="Sci-Fi Picks")
        session.add_all(
            [
                genre,
                person,
                movie_item,
                series_item,
                season_item,
                ep_item,
                playlist,
            ]
        )
        await session.flush()
        session.add_all(
            [
                ItemGenre(item_id=movie_id, genre_id=genre_id),
                ItemPerson(item_id=movie_id, person_id=person_id, role="director", ordering=0),
                PlaylistItem(
                    id=uuid.uuid4().hex, playlist_id=playlist_id, item_id=movie_id, position=0
                ),
            ]
        )
        await session.commit()

    login_res = await api_client.post(
        "/Users/AuthenticateByName",
        headers={
            "X-Emby-Authorization": (
                'MediaBrowser Client="Swiftfin", Device="iPad", DeviceId="ipad-1", Version="1.0"'
            )
        },
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login_res.status_code == 200
    headers = {"X-Emby-Token": login_res.json()["AccessToken"]}

    # System & Time & Sessions
    utc_res = await api_client.get("/GetUtcTime")
    assert utc_res.status_code == 200
    assert "RequestReceptionTime" in utc_res.json()

    sys_info = await api_client.get("/System/Info", headers=headers)
    assert sys_info.status_code == 200
    assert sys_info.json()["IsShuttingDown"] is False
    assert isinstance(sys_info.json()["WebSocketPortNumber"], int)

    sessions_res = await api_client.get("/Sessions", headers=headers)
    assert sessions_res.status_code == 200
    assert {
        "LastActivityDate",
        "LastPlaybackCheckIn",
        "SupportsMediaControl",
        "SupportsRemoteControl",
        "HasCustomDeviceName",
    }.issubset(sessions_res.json()[0])

    # Modern 12.4.0 UserData, Suggestions, Extras
    fav_res = await api_client.post(f"/UserFavoriteItems/{movie_id}", headers=headers)
    assert fav_res.status_code == 200 and fav_res.json()["IsFavorite"] is True

    played_res = await api_client.post(f"/UserPlayedItems/{movie_id}", headers=headers)
    assert played_res.status_code == 200 and played_res.json()["Played"] is True

    ud_res = await api_client.get(f"/UserItems/{movie_id}/UserData", headers=headers)
    assert ud_res.status_code == 200
    assert ud_res.json()["Played"] is True and ud_res.json()["IsFavorite"] is True

    sugg_res = await api_client.get("/Items/Suggestions", headers=headers)
    assert sugg_res.status_code == 200
    assert any(it["Id"] == movie_id for it in sugg_res.json()["Items"])

    assert (
        await api_client.get(f"/Items/{movie_id}/SpecialFeatures", headers=headers)
    ).json() == []
    assert (await api_client.get(f"/Items/{movie_id}/LocalTrailers", headers=headers)).json() == []

    # Filters on /Items & /Shows/NextUp?seriesId=...
    by_person = await api_client.get(
        "/Items", headers=headers, params={"Recursive": "true", "personIds": person_id}
    )
    assert [it["Id"] for it in by_person.json()["Items"]] == [movie_id]

    by_played = await api_client.get(
        "/Items",
        headers=headers,
        params={"Recursive": "true", "isPlayed": "true", "mediaTypes": "Video"},
    )
    assert [it["Id"] for it in by_played.json()["Items"]] == [movie_id]

    next_up = await api_client.get("/Shows/NextUp", headers=headers, params={"seriesId": series_id})
    assert [it["Id"] for it in next_up.json()["Items"]] == [ep_id]

    # SearchHints non-nullable fields
    hints_res = await api_client.get(
        "/Search/Hints", headers=headers, params={"SearchTerm": "Foundation"}
    )
    assert hints_res.status_code == 200
    hint = hints_res.json()["SearchHints"][0]
    assert hint["Artists"] == []
    assert hint["MediaType"] == "Unknown"

    # PlaybackInfo body options
    pb_res = await api_client.post(
        f"/Items/{movie_id}/PlaybackInfo",
        headers=headers,
        json={"EnableTranscoding": False, "EnableDirectPlay": False, "AudioStreamIndex": 2},
    )
    assert pb_res.status_code == 200
    src = pb_res.json()["MediaSources"][0]
    assert src["SupportsTranscoding"] is False
    assert src["SupportsDirectPlay"] is False
    assert src["DefaultAudioStreamIndex"] == 2

    # Subtitle Stream.srt (actual SRT) and Stream.vtt without start_ticks
    sub_id = encode_subtitle_id(file_id, srt_path.name)
    srt_res = await api_client.get(
        f"/Videos/{movie_id}/{file_id}/Subtitles/0/Stream.srt",
        headers=headers,
        params={"subId": sub_id},
    )
    assert srt_res.status_code == 200
    assert "application/x-subrip" in srt_res.headers["content-type"]
    assert "Hello Arrakis" in srt_res.text

    vtt_res = await api_client.get(
        f"/Videos/{movie_id}/{file_id}/Subtitles/0/Stream.vtt",
        headers=headers,
        params={"subId": sub_id},
    )
    assert vtt_res.status_code == 200
    assert vtt_res.text.startswith("WEBVTT")

    # HEAD on Audio & Images
    assert (
        await api_client.head(f"/Audio/{movie_id}/stream.mp3", headers=headers)
    ).status_code == 200
    assert (
        await api_client.head(f"/Audio/{movie_id}/universal", headers=headers)
    ).status_code == 200
    assert (
        await api_client.head(f"/Items/{movie_id}/Images/Primary", headers=headers)
    ).status_code == 200

    # Counts, Filters2, Root, MediaFolders, Ancestors, Download, Persons, Years, Playlists
    counts_res = await api_client.get("/Items/Counts", headers=headers)
    assert counts_res.status_code == 200 and counts_res.json()["MovieCount"] == 1

    filters_res = await api_client.get("/Items/Filters2", headers=headers)
    assert filters_res.status_code == 200
    assert "Sci-Fi" in filters_res.json()["Genres"]
    assert 2021 in filters_res.json()["Years"]

    assert (await api_client.get("/Items/Root", headers=headers)).json()["Type"] == "UserRootFolder"
    assert (
        len((await api_client.get("/Library/MediaFolders", headers=headers)).json()["Items"]) == 2
    )

    anc_res = await api_client.get(f"/Items/{ep_id}/Ancestors", headers=headers)
    assert [a["Id"] for a in anc_res.json()] == [season_id, series_id, tv_lib_id]

    dl_res = await api_client.get(f"/Items/{movie_id}/Download", headers=headers)
    assert dl_res.status_code == 200
    assert "attachment" in dl_res.headers["content-disposition"]
    assert dl_res.content == video_bytes

    assert (await api_client.get("/Persons", headers=headers)).json()["TotalRecordCount"] == 1
    assert (await api_client.get("/Years", headers=headers)).json()["Items"][0][
        "ProductionYear"
    ] == 2021
    assert (await api_client.get("/Genres/Sci-Fi", headers=headers)).json()["Name"] == "Sci-Fi"

    pl_res = await api_client.get(f"/Playlists/{playlist_id}/Items", headers=headers)
    assert pl_res.status_code == 200 and pl_res.json()["Items"][0]["Id"] == movie_id
    assert (await api_client.post("/Sessions/Playing/Ping", headers=headers)).status_code == 204


@pytest.mark.asyncio
async def test_jellyfin_genres_use_music_type_for_music_library(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    from app.db.models import Genre, ItemGenre

    await _setup_admin(api_client)
    music_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "music", "music")
    movies_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "movies", "movie")

    async with db_sessionmaker() as session:
        music_genre_id = uuid.uuid4().hex
        movie_genre_id = uuid.uuid4().hex
        track_id = str(uuid.uuid4())
        movie_id = uuid.uuid4().hex
        session.add(Genre(id=music_genre_id, name="Music Genre"))
        session.add(Genre(id=movie_genre_id, name="Movie Genre"))
        session.add(
            MediaItem(
                id=track_id,
                library_id=music_lib_id,
                type="track",
                title="Shared Track",
                sort_title=sort_title("Shared Track"),
            )
        )
        session.add(
            MediaItem(
                id=movie_id,
                library_id=movies_lib_id,
                type="movie",
                title="Shared Movie",
                sort_title=sort_title("Shared Movie"),
                movie=Movie(item_id=movie_id),
            )
        )
        await session.flush()
        session.add_all(
            [
                ItemGenre(item_id=track_id, genre_id=music_genre_id),
                ItemGenre(item_id=movie_id, genre_id=movie_genre_id),
            ]
        )
        await session.commit()

    login_res = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login_res.status_code == 200
    headers = {"X-Emby-Token": login_res.json()["AccessToken"]}

    tracks_res = await api_client.get(
        "/Items",
        headers=headers,
        params={"ParentId": music_lib_id, "IncludeItemTypes": "Audio"},
    )
    assert tracks_res.status_code == 200
    track = tracks_res.json()["Items"][0]
    assert "-" not in track["Id"]
    assert (await api_client.get(f"/Items/{track['Id']}", headers=headers)).status_code == 200

    music_res = await api_client.get("/Genres", headers=headers, params={"ParentId": music_lib_id})
    assert music_res.status_code == 200
    music_genre = music_res.json()["Items"][0]
    assert music_genre["Type"] == "MusicGenre"

    music_detail = await api_client.get(f"/Items/{music_genre['Id']}", headers=headers)
    assert music_detail.status_code == 200
    assert music_detail.json()["Type"] == "MusicGenre"

    movie_res = await api_client.get("/Genres", headers=headers, params={"ParentId": movies_lib_id})
    assert movie_res.status_code == 200
    movie_genre = movie_res.json()["Items"][0]
    assert movie_genre["Type"] == "Genre"

    movie_detail = await api_client.get(f"/Items/{movie_genre['Id']}", headers=headers)
    assert movie_detail.status_code == 200
    assert movie_detail.json()["Type"] == "Genre"


@pytest.mark.asyncio
async def test_jellyfin_androidtv_compat_regressions(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Regression tests for crashes seen in Jellyfin Android TV 0.20.1.

    - CollectionFolder without DisplayPreferencesId crashed library clicks.
    - Series Studios without a NameGuidPair Id failed DTO deserialization.
    - PlaybackInfo with no media sources crashed the player (null source).
    - Missing /MediaSegments route returned dashboard HTML and crashed audio.
    - The TV player sends no credentials on direct-stream requests (401).
    """
    from app.db.models import Album, Artist, Track

    admin = await _setup_admin(api_client)
    tv_lib_id, tv_root = await _create_library(db_settings, db_sessionmaker, "tvcompat", "tv")
    movies_lib_id, movies_root = await _create_library(
        db_settings, db_sessionmaker, "moviecompat", "movie"
    )
    music_lib_id, music_root = await _create_library(
        db_settings, db_sessionmaker, "musiccompat", "music"
    )

    def nid() -> str:
        return str(uuid.uuid4())

    ep_path = tv_root / "Show S01E10.mkv"
    ep_path.write_bytes(b"e" * 2048)
    movie_path = movies_root / "Film.mkv"
    movie_path.write_bytes(b"m" * 2048)
    track_path = music_root / "song.m4a"
    track_path.write_bytes(b"t" * 2048)

    probe_streams = {
        "streams": [
            {
                "index": 0,
                "codec_type": "video",
                "codec_name": "hevc",
                "width": 1920,
                "height": 1080,
            },
            {"index": 1, "codec_type": "audio", "codec_name": "aac", "channels": 2},
        ]
    }
    series_id, season_id, ep_id, ep_file_id = nid(), nid(), nid(), nid()
    missing_ep_id = nid()
    movie_id, movie_file_id = nid(), nid()
    artist_id, album_id, track_id, track_file_id = nid(), nid(), nid(), nid()

    async with db_sessionmaker() as session:
        session.add_all(
            [
                MediaItem(
                    id=series_id,
                    library_id=tv_lib_id,
                    type="series",
                    title="Compat Show",
                    sort_title="Compat Show",
                    series=Series(item_id=series_id, network="Compat Network"),
                ),
                MediaItem(
                    id=season_id,
                    library_id=tv_lib_id,
                    type="season",
                    title="Season 1",
                    sort_title="Season 1",
                    season=Season(item_id=season_id, series_id=series_id, season_number=1),
                ),
                MediaItem(
                    id=ep_id,
                    library_id=tv_lib_id,
                    type="episode",
                    title="Ep10",
                    sort_title="Ep10",
                    episode=Episode(
                        item_id=ep_id,
                        series_id=series_id,
                        season_id=season_id,
                        season_number=1,
                        episode_number=10,
                        file_id=ep_file_id,
                    ),
                ),
                MediaItem(
                    id=missing_ep_id,
                    library_id=tv_lib_id,
                    type="episode",
                    title="Ep11",
                    sort_title="Ep11",
                    episode=Episode(
                        item_id=missing_ep_id,
                        series_id=series_id,
                        season_id=season_id,
                        season_number=1,
                        episode_number=11,
                    ),
                ),
                MediaFile(
                    id=ep_file_id,
                    item_id=ep_id,
                    path=str(ep_path),
                    size_bytes=2048,
                    mtime=1.0,
                    partial_hash="ep-compat",
                    container="matroska,webm",
                    duration_seconds=1400.0,
                    streams_json=probe_streams,
                ),
                MediaItem(
                    id=movie_id,
                    library_id=movies_lib_id,
                    type="movie",
                    title="Compat Film",
                    sort_title="Compat Film",
                    movie=Movie(item_id=movie_id),
                    files=[
                        MediaFile(
                            id=movie_file_id,
                            item_id=movie_id,
                            path=str(movie_path),
                            size_bytes=2048,
                            mtime=1.0,
                            partial_hash="mov-compat",
                            container="matroska,webm",
                            duration_seconds=5400.0,
                            streams_json=probe_streams,
                        )
                    ],
                ),
                MediaItem(
                    id=artist_id,
                    library_id=music_lib_id,
                    type="artist",
                    title="Compat Artist",
                    sort_title="Compat Artist",
                    artist=Artist(item_id=artist_id),
                ),
                MediaItem(
                    id=album_id,
                    library_id=music_lib_id,
                    type="album",
                    title="Compat Album",
                    sort_title="Compat Album",
                    album=Album(item_id=album_id, artist_id=artist_id),
                ),
                MediaItem(
                    id=track_id,
                    library_id=music_lib_id,
                    type="track",
                    title="Compat Song",
                    sort_title="Compat Song",
                    track=Track(
                        item_id=track_id,
                        album_id=album_id,
                        artist_id=artist_id,
                        file_id=track_file_id,
                        duration_seconds=200.0,
                    ),
                ),
                # Scanner music rows store codec info at the top level, with
                # no ffprobe "streams" list.
                MediaFile(
                    id=track_file_id,
                    item_id=track_id,
                    path=str(track_path),
                    size_bytes=2048,
                    mtime=1.0,
                    partial_hash="trk-compat",
                    container="m4a",
                    duration_seconds=200.0,
                    streams_json={"sample_rate": 44100, "channels": 2, "codec_name": "m4a"},
                ),
            ]
        )
        await session.commit()

    login_res = await api_client.post(
        "/Users/AuthenticateByName",
        headers={
            "X-Emby-Authorization": (
                'MediaBrowser Client="Jellyfin AndroidTV", Device="SM-X115", '
                'DeviceId="tv-compat", Version="0.20.1"'
            )
        },
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login_res.status_code == 200, login_res.text
    headers = {"X-Emby-Token": login_res.json()["AccessToken"]}

    # Library views carry DisplayPreferencesId (compact library ID).
    views_res = await api_client.get("/UserViews", headers=headers)
    assert views_res.status_code == 200
    for view in views_res.json()["Items"]:
        assert view["DisplayPreferencesId"] == view["Id"].replace("-", "")

    # Series studios carry the SDK-required NameGuidPair Id.
    series_detail = await api_client.get(f"/Items/{series_id}", headers=headers)
    assert series_detail.status_code == 200
    studios = series_detail.json()["Studios"]
    assert studios == [{"Name": "Compat Network", "Id": studios[0]["Id"]}]
    uuid.UUID(studios[0]["Id"])  # parses as a UUID

    # File-less playable items are Virtual so clients prompt instead of playing.
    missing_detail = await api_client.get(f"/Items/{missing_ep_id}", headers=headers)
    assert missing_detail.status_code == 200
    assert missing_detail.json()["LocationType"] == "Virtual"

    # PlaybackInfo for a file-less item reports NoCompatibleStream.
    pb_missing = await api_client.post(f"/Items/{missing_ep_id}/PlaybackInfo", headers=headers)
    assert pb_missing.status_code == 200
    assert pb_missing.json()["MediaSources"] == []
    assert pb_missing.json()["ErrorCode"] == "NoCompatibleStream"

    # Container names are normalized to the file extension.
    pb_ep = await api_client.post(f"/Items/{ep_id}/PlaybackInfo", headers=headers, json={})
    assert pb_ep.status_code == 200, pb_ep.text
    ep_source = pb_ep.json()["MediaSources"][0]
    assert ep_source["Container"] == "mkv"

    # Scanner-shaped music rows still expose one audio stream.
    pb_track = await api_client.post(f"/Items/{track_id}/PlaybackInfo", headers=headers, json={})
    assert pb_track.status_code == 200, pb_track.text
    track_source = pb_track.json()["MediaSources"][0]
    audio_streams = [s for s in track_source["MediaStreams"] if s["Type"] == "Audio"]
    assert len(audio_streams) == 1
    assert track_source["DefaultAudioStreamIndex"] == audio_streams[0]["Index"]

    # MediaSegments returns an empty JSON result, never dashboard HTML.
    seg_res = await api_client.get(f"/MediaSegments/{ep_id}", headers=headers)
    assert seg_res.status_code == 200
    assert seg_res.headers["content-type"].startswith("application/json")
    assert seg_res.json() == {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}

    # Direct streams work without credentials (TV player parity), with ranges.
    stream_res = await api_client.get(
        f"/Videos/{movie_id}/stream",
        headers={"Range": "bytes=0-15"},
        params={"container": "matroska,webm", "static": "true", "mediaSourceId": movie_file_id},
    )
    assert stream_res.status_code == 206
    assert stream_res.content == b"m" * 16

    head_res = await api_client.head(f"/Videos/{movie_id}/stream", params={"static": "true"})
    assert head_res.status_code == 200
    assert head_res.headers["content-length"] == "2048"

    # An invalid token is still rejected rather than downgraded to anonymous.
    bad_res = await api_client.get(
        f"/Videos/{movie_id}/stream", headers={"X-Emby-Token": "not-a-token"}
    )
    assert bad_res.status_code == 401

    # Disabling the option restores authenticated-only streams.
    configured = await api_client.put(
        "/api/v1/plugins/org.hearth.plugins.jellyfin/config",
        headers=_bearer(admin),
        json={"config": {"allow_unauthenticated_streams": False}},
    )
    assert configured.status_code == 200, configured.text
    denied_res = await api_client.get(f"/Videos/{movie_id}/stream")
    assert denied_res.status_code == 401
    allowed_res = await api_client.get(
        f"/Videos/{movie_id}/stream",
        headers={**headers, "Range": "bytes=0-15"},
    )
    assert allowed_res.status_code == 206


@pytest.mark.asyncio
async def test_jellyfin_universal_transcodes_alac_for_hls_clients(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import hearth_jellyfin.router as jellyfin_router

    await _setup_admin(api_client)
    music_lib_id, music_root = await _create_library(db_settings, db_sessionmaker, "music", "music")
    audio_path = music_root / "track.m4a"
    audio_bytes = b"fake-m4a-bytes" * 32
    audio_path.write_bytes(audio_bytes)

    track_id = str(uuid.uuid4())
    file_id = str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=track_id,
                library_id=music_lib_id,
                type="track",
                title="Lossless Song",
                sort_title=sort_title("Lossless Song"),
                runtime_seconds=254,
                track=Track(item_id=track_id, file_id=file_id, duration_seconds=254.0),
                files=[
                    MediaFile(
                        id=file_id,
                        item_id=track_id,
                        path=str(audio_path),
                        size_bytes=len(audio_bytes),
                        mtime=1.0,
                        partial_hash="hash-alac",
                        container="m4a",
                        duration_seconds=254.0,
                        bit_rate=4_608_000,
                        streams_json={
                            "codec_name": "m4a",
                            "sample_rate": 96000,
                            "channels": 2,
                        },
                    )
                ],
            )
        )
        await session.commit()

    auth_header = {"X-Emby-Authorization": 'MediaBrowser Client="Jamfish", Device="Pixel"'}
    login = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_header,
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    token = login.json()["AccessToken"]
    headers = {"X-Emby-Token": token}

    # DTO must report the real codec, not the scanner's container label.
    detail = await api_client.get(
        f"/Items/{track_id}", headers=headers, params={"Fields": "MediaSources"}
    )
    assert detail.status_code == 200
    source = detail.json()["MediaSources"][0]
    assert source["SupportsTranscoding"] is True
    audio_streams = [s for s in source["MediaStreams"] if s["Type"] == "Audio"]
    assert audio_streams and audio_streams[0]["Codec"] == "alac"

    hls_dir = tmp_path / "jf-audio-fake"
    hls_dir.mkdir()
    (hls_dir / "stream.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n#EXTINF:4.0,\nseg_000.ts\n#EXT-X-ENDLIST\n"
    )
    (hls_dir / "seg_000.ts").write_bytes(b"segment-bytes")

    async def _fake_start(settings, item, media_file, *, start_ticks=0):  # noqa: ANN001, ANN202
        jellyfin_router._AUDIO_HLS_SESSIONS["fakesession"] = {
            "proc": None,
            "dir": hls_dir,
            "item_id": item.id,
            "last_seen": time.monotonic(),
        }
        return "fakesession"

    monkeypatch.setattr(jellyfin_router, "_start_audio_hls_session", _fake_start)

    jamfish_params = {
        "UserId": login.json()["User"]["Id"],
        "Container": "flac|flac,mp3|mp3,opus|opus,m4a|aac,ogg|vorbis,ogg|opus,mka|opus",
        "TranscodingContainer": "ts",
        "TranscodingProtocol": "hls",
        "AudioCodec": "aac",
        "MaxStreamingBitrate": "10000000",
        "api_key": token,
    }
    universal = await api_client.get(
        f"/Audio/{track_id}/universal",
        headers=headers,
        params=jamfish_params,
        follow_redirects=False,
    )
    assert universal.status_code == 302, universal.text
    assert f"/Audio/{track_id}/hls/fakesession/stream.m3u8" in universal.headers["location"]

    playlist = await api_client.get(
        f"/Audio/{track_id}/hls/fakesession/stream.m3u8", headers=headers
    )
    assert playlist.status_code == 200
    assert "#EXTM3U" in playlist.text

    segment = await api_client.get(f"/Audio/{track_id}/hls/fakesession/seg_000.ts", headers=headers)
    assert segment.status_code == 200
    assert segment.content == b"segment-bytes"

    bad = await api_client.get(f"/Audio/{track_id}/hls/fakesession/evil.txt", headers=headers)
    assert bad.status_code == 404

    # A client that declares ALAC direct-playable gets the raw file.
    direct = await api_client.get(
        f"/Audio/{track_id}/universal",
        headers={**headers, "Range": "bytes=0-3"},
        params={"Container": "m4a|alac", "api_key": token},
    )
    assert direct.status_code == 206
    assert direct.content == audio_bytes[:4]


@pytest.mark.asyncio
async def test_jellyfin_track_cover_art_tag_and_compact_image_id(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    from app.db.models import Album as AlbumModel

    await _setup_admin(api_client)
    music_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "music", "music")

    poster_path = db_settings.images_dir / "album-cover.png"
    poster_path.parent.mkdir(parents=True, exist_ok=True)
    PilImage.new("RGB", (64, 64), color=(200, 40, 40)).save(poster_path)

    album_id = str(uuid.uuid4())
    image_id = "abc123def4567890abcd1234"
    track_id = str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=album_id,
                library_id=music_lib_id,
                type="album",
                title="Queendom",
                sort_title=sort_title("Queendom"),
                album=AlbumModel(item_id=album_id),
                images=[
                    ImageModel(
                        id=image_id,
                        item_id=album_id,
                        kind="poster",
                        is_primary=True,
                        local_path=str(poster_path),
                        width=64,
                        height=64,
                    )
                ],
            )
        )
        await session.commit()
        session.add(
            MediaItem(
                id=track_id,
                library_id=music_lib_id,
                type="track",
                title="PTT (Paint The Town)",
                sort_title=sort_title("PTT (Paint The Town)"),
                track=Track(item_id=track_id, album_id=album_id),
            )
        )
        await session.commit()

    auth_header = {"X-Emby-Authorization": 'MediaBrowser Client="Jamfish", Device="Pixel"'}
    login = await api_client.post(
        "/Users/AuthenticateByName",
        headers=auth_header,
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    detail = await api_client.get(f"/Items/{track_id.replace('-', '')}", headers=headers)
    assert detail.status_code == 200
    # Jamfish only requests album art when this tag is present.
    assert detail.json()["AlbumPrimaryImageTag"] == image_id[:16]

    dashed = await api_client.get(f"/Items/{album_id}/Images/Primary", headers=headers)
    assert dashed.status_code == 200
    assert dashed.headers["content-type"] == "image/jpeg"

    compact = await api_client.get(
        f"/Items/{album_id.replace('-', '')}/Images/Primary", headers=headers
    )
    assert compact.status_code == 200

    sized = await api_client.get(
        f"/Items/{album_id}/Images/Primary",
        headers=headers,
        params={"maxHeight": 800},
    )
    assert sized.status_code == 200


@pytest.mark.asyncio
async def test_jellyfin_display_preferences_round_trip(
    api_client: httpx.AsyncClient,
) -> None:
    """Wholphin fetches DisplayPreferences on startup and fails to deserialize
    Hearth's HTML fallback; the plugin must answer with a JSON DTO instead."""
    await _setup_admin(api_client)
    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}
    prefs_id = login.json()["User"]["Id"].replace("-", "")

    res = await api_client.get(
        f"/DisplayPreferences/{prefs_id}",
        headers=headers,
        params={"client": "Wholphin"},
    )
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("application/json")
    data = res.json()
    assert data["Id"] == prefs_id
    assert data["Client"] == "Wholphin"
    assert data["CustomPrefs"] == {}
    assert {"ScrollDirection", "SortOrder", "PrimaryImageWidth"}.issubset(data)

    # POST is persisted as a no-op; clients expect 204 and stop retrying.
    saved = await api_client.post(
        f"/DisplayPreferences/{prefs_id}", headers=headers, json=data
    )
    assert saved.status_code == 204

    # Unauthenticated requests are still rejected.
    assert (await api_client.get(f"/DisplayPreferences/{prefs_id}")).status_code == 401


@pytest.mark.asyncio
async def test_jellyfin_wholphin_companion_endpoints(
    api_client: httpx.AsyncClient,
) -> None:
    """Wholphin probes its companion plugin routes; Hearth must answer with JSON
    (or 404) instead of the SPA HTML that breaks the client's deserializer."""
    # The install probe is anonymous and only needs to succeed.
    assert (await api_client.get("/wholphin/public")).status_code == 200

    await _setup_admin(api_client)
    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    home = await api_client.get("/wholphin/homesettings", headers=headers)
    assert home.status_code == 200
    assert home.headers["content-type"].startswith("application/json")
    # Empty rows make Wholphin fall back to its default home layout.
    assert home.json() == {"version": 1, "rows": []}

    seerr = await api_client.get("/wholphin/seerrsettings", headers=headers)
    assert seerr.status_code == 404

    # Authenticated routes still reject anonymous callers.
    assert (await api_client.get("/wholphin/homesettings")).status_code == 401


@pytest.mark.asyncio
async def test_jellyfin_wholphin_compat_endpoints_and_playlists(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Endpoints Wholphin calls that must not fall through to Hearth's HTML SPA,
    plus the playlist create/add/move/remove flow."""
    await _setup_admin(api_client)
    movie_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "playlistmovies", "movie")
    tv_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "playlisttv", "tv")

    movie_a, movie_b, series_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add_all(
            [
                MediaItem(
                    id=movie_a,
                    library_id=movie_lib_id,
                    type="movie",
                    title="Alpha",
                    sort_title="alpha",
                    movie=Movie(item_id=movie_a),
                ),
                MediaItem(
                    id=movie_b,
                    library_id=movie_lib_id,
                    type="movie",
                    title="Beta",
                    sort_title="beta",
                    movie=Movie(item_id=movie_b),
                ),
                MediaItem(
                    id=series_id,
                    library_id=tv_lib_id,
                    type="series",
                    title="Gamma Show",
                    sort_title="gamma show",
                    series=Series(item_id=series_id, network="Test Network"),
                ),
            ]
        )
        await session.commit()

    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}
    user_id = login.json()["User"]["Id"]

    # Empty-result shims must be JSON, never the SPA's text/html.
    for path in (
        f"/Items/{movie_a}/Intros",
        f"/Items/{movie_a}/InstantMix",
        f"/Videos/{movie_a}/AdditionalParts",
    ):
        res = await api_client.get(path, headers=headers)
        assert res.status_code == 200, res.text
        assert res.headers["content-type"].startswith("application/json")
        assert res.json() == {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}

    theme = await api_client.get(f"/Items/{movie_a}/ThemeSongs", headers=headers)
    assert theme.status_code == 200
    assert theme.json()["OwnerId"] == movie_a

    assert (await api_client.get("/Localization/Cultures", headers=headers)).json() == []
    assert (await api_client.get("/Localization/ParentalRatings", headers=headers)).json() == []

    studios = await api_client.get("/Studios", headers=headers)
    assert studios.status_code == 200
    assert any(studio["Name"] == "Test Network" for studio in studios.json()["Items"])

    assert (await api_client.get("/UserImage", headers=headers)).status_code == 404
    assert (await api_client.get(f"/Audio/{movie_a}/Lyrics", headers=headers)).status_code == 404
    assert (
        await api_client.get(f"/Items/{movie_a}/RemoteSearch/Subtitles/eng", headers=headers)
    ).json() == []
    assert (
        await api_client.post(f"/Items/{movie_a}/RemoteSearch/Subtitles/abc", headers=headers)
    ).status_code == 404

    log_res = await api_client.post("/ClientLog/Document", headers=headers, json="log text")
    assert log_res.status_code == 200
    assert log_res.json()["FileName"]

    # The playlist picker queries /Items?IncludeItemTypes=Playlist.
    created = await api_client.post(
        "/Playlists", headers=headers, json={"Name": "My List", "Ids": [movie_a]}
    )
    assert created.status_code == 200, created.text
    playlist_id = created.json()["Id"]

    listing = await api_client.get(
        "/Items", headers=headers, params={"IncludeItemTypes": "Playlist"}
    )
    assert listing.status_code == 200
    entry = next(item for item in listing.json()["Items"] if item["Id"] == playlist_id)
    assert entry["Type"] == "Playlist"
    assert entry["MediaType"] == "Video"
    assert entry["ChildCount"] == 1

    permission = await api_client.get(
        f"/Playlists/{playlist_id}/Users/{user_id}", headers=headers
    )
    assert permission.status_code == 200
    assert permission.json() == {"UserId": user_id, "CanEdit": True}

    added = await api_client.post(
        f"/Playlists/{playlist_id}/Items", headers=headers, params={"ids": movie_b}
    )
    assert added.status_code == 204

    items = await api_client.get(f"/Playlists/{playlist_id}/Items", headers=headers)
    assert [item["Id"] for item in items.json()["Items"]] == [movie_a, movie_b]

    moved = await api_client.post(
        f"/Playlists/{playlist_id}/Items/{movie_a}/Move/1", headers=headers
    )
    assert moved.status_code == 204
    items = await api_client.get(f"/Playlists/{playlist_id}/Items", headers=headers)
    assert [item["Id"] for item in items.json()["Items"]] == [movie_b, movie_a]

    removed = await api_client.delete(
        f"/Playlists/{playlist_id}/Items", headers=headers, params={"entryIds": movie_b}
    )
    assert removed.status_code == 204
    items = await api_client.get(f"/Playlists/{playlist_id}/Items", headers=headers)
    assert [item["Id"] for item in items.json()["Items"]] == [movie_a]


@pytest.mark.asyncio
async def test_jellyfin_androidtv_compat_endpoints(
    api_client: httpx.AsyncClient,
) -> None:
    """Jellyfin Android TV calls these; they must answer without falling back to
    Hearth's SPA (a 200 text/html response crashes the client's deserializer)."""
    # Quick Connect is anonymous and must fail with a status the SDK maps to
    # ApiClientException so the app falls back to password login.
    for method, path in (
        ("POST", "/QuickConnect/Initiate"),
        ("GET", "/QuickConnect/Connect?secret=x"),
        ("POST", "/QuickConnect/Authorize?code=123"),
        ("POST", "/Users/AuthenticateWithQuickConnect"),
    ):
        res = await api_client.request(method, path)
        assert res.status_code in (401, 404), f"{method} {path} -> {res.status_code}"
        assert res.headers["content-type"].startswith("application/json")

    await _setup_admin(api_client)
    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    upcoming = await api_client.get("/Shows/Upcoming", headers=headers)
    assert upcoming.status_code == 200
    assert upcoming.json() == {"Items": [], "TotalRecordCount": 0, "StartIndex": 0}

    stopped = await api_client.delete(
        "/Videos/ActiveEncodings",
        headers=headers,
        params={"deviceId": "d1", "playSessionId": "s1"},
    )
    assert stopped.status_code == 204

    assert (await api_client.get("/Branding/Splashscreen")).status_code == 404

    fonts = await api_client.get("/FallbackFont/Fonts", headers=headers)
    assert fonts.status_code == 200
    assert fonts.json() == []
    assert (await api_client.get("/FallbackFont/Fonts/x.ttf", headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_jellyfin_series_child_count_and_episode_images(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Android TV shows a series' ChildCount as its season count and renders
    episode cards from series/parent image tags."""
    await _setup_admin(api_client)
    tv_lib_id, _ = await _create_library(db_settings, db_sessionmaker, "seriesimg", "tv")

    poster_path = db_settings.images_dir / "series-poster.png"
    backdrop_path = db_settings.images_dir / "series-backdrop.png"
    poster_path.parent.mkdir(parents=True, exist_ok=True)
    PilImage.new("RGB", (64, 96), color=(30, 60, 90)).save(poster_path)
    PilImage.new("RGB", (160, 90), color=(90, 60, 30)).save(backdrop_path)

    series_id, season_id, episode_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add_all(
            [
                MediaItem(
                    id=series_id,
                    library_id=tv_lib_id,
                    type="series",
                    title="Series X",
                    sort_title="series x",
                    series=Series(item_id=series_id),
                    images=[
                        ImageModel(
                            id=uuid.uuid4().hex,
                            item_id=series_id,
                            kind="poster",
                            local_path=str(poster_path),
                            width=64,
                            height=96,
                            is_primary=True,
                        ),
                        ImageModel(
                            id=uuid.uuid4().hex,
                            item_id=series_id,
                            kind="backdrop",
                            local_path=str(backdrop_path),
                            width=160,
                            height=90,
                            is_primary=True,
                        ),
                    ],
                ),
                MediaItem(
                    id=season_id,
                    library_id=tv_lib_id,
                    type="season",
                    title="Season 1",
                    sort_title="season 1",
                    season=Season(item_id=season_id, series_id=series_id, season_number=1),
                ),
                MediaItem(
                    id=episode_id,
                    library_id=tv_lib_id,
                    type="episode",
                    title="Ep1",
                    sort_title="ep1",
                    episode=Episode(
                        item_id=episode_id,
                        series_id=series_id,
                        season_id=season_id,
                        season_number=1,
                        episode_number=1,
                    ),
                ),
            ]
        )
        await session.commit()

    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    series = (await api_client.get(f"/Items/{series_id}", headers=headers)).json()
    assert series["ChildCount"] == 1
    assert series["ImageTags"]["Primary"]
    assert series["BackdropImageTags"]

    episode = (await api_client.get(f"/Items/{episode_id}", headers=headers)).json()
    assert episode["SeriesPrimaryImageTag"] == series["ImageTags"]["Primary"]
    assert episode["ParentBackdropImageTags"] == series["BackdropImageTags"]
    # No season thumb exists, so the episode falls back to the series backdrop.
    assert episode["ParentThumbImageTag"] == series["BackdropImageTags"][0]
    # The episode advertises a Primary image served from the series artwork.
    assert episode["ImageTags"]["Primary"] == series["BackdropImageTags"][0]
    episode_image = await api_client.get(f"/Items/{episode_id}/Images/Primary", headers=headers)
    assert episode_image.status_code == 200
    assert episode_image.headers["content-type"].startswith("image/")

    next_up = await api_client.get(
        "/Shows/NextUp", headers=headers, params={"seriesId": series_id}
    )
    assert next_up.status_code == 200
    ep_item = next_up.json()["Items"][0]
    assert ep_item["SeriesPrimaryImageTag"] == series["ImageTags"]["Primary"]

    # A Thumb request falls back to the backdrop image.
    thumb = await api_client.get(f"/Items/{series_id}/Images/Thumb", headers=headers)
    assert thumb.status_code == 200
    assert thumb.headers["content-type"].startswith("image/")


@pytest.mark.asyncio
async def test_jellyfin_ass_subtitles_stay_styled_for_libass_clients(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """A client that declares external ASS support must get the raw ASS (with
    styles) instead of the flattening WebVTT conversion."""
    await _setup_admin(api_client)
    lib_id, root = await _create_library(db_settings, db_sessionmaker, "asslib", "movie")

    video_path = root / "Styled (2024).mkv"
    video_path.write_bytes(b"0" * 64)
    ass_path = root / "Styled (2024).en.ass"
    ass_content = (
        "[Script Info]\nScriptType: v4.00+\n\n"
        "[V4+ Styles]\nFormat: Name, Fontname, Fontsize\nStyle: Default,Arial,20\n\n"
        "[Events]\nFormat: Layer, Start, End, Style, Text\n"
        "Dialogue: 0,0:00:01.00,0:00:03.00,Default,{\\b1}Styled{\\b0} line\n"
    )
    ass_path.write_text(ass_content, encoding="utf-8")

    item_id, file_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=item_id,
                library_id=lib_id,
                type="movie",
                title="Styled",
                sort_title="styled",
                movie=Movie(item_id=item_id),
                files=[
                    MediaFile(
                        id=file_id,
                        item_id=item_id,
                        path=str(video_path),
                        size_bytes=64,
                        mtime=1.0,
                        partial_hash="ass-hash",
                        container="matroska",
                        sidecar_subtitles=True,
                    )
                ],
            )
        )
        await session.commit()

    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    def subtitle_stream(info: dict) -> dict:
        return next(
            s
            for s in info["MediaSources"][0]["MediaStreams"]
            if s["Type"] == "Subtitle"
        )

    # Default client: flattened WebVTT.
    plain_info = (
        await api_client.post(f"/Items/{item_id}/PlaybackInfo", headers=headers, json={})
    ).json()
    plain = subtitle_stream(plain_info)
    assert "Stream.vtt" in plain["DeliveryUrl"]
    plain_body = await api_client.get(plain["DeliveryUrl"])
    assert plain_body.status_code == 200
    assert "Dialogue:" not in plain_body.text

    # libass-capable client: raw ASS with styles preserved.
    styled_info = (
        await api_client.post(
            f"/Items/{item_id}/PlaybackInfo",
            headers=headers,
            json={"DeviceProfile": {"SubtitleProfiles": [{"Format": "ass", "Method": "External"}]}},
        )
    ).json()
    styled = subtitle_stream(styled_info)
    assert "Stream.ass" in styled["DeliveryUrl"]
    styled_body = await api_client.get(styled["DeliveryUrl"])
    assert styled_body.status_code == 200
    assert styled_body.headers["content-type"].startswith("text/x-ssa")
    assert "Dialogue:" in styled_body.text
    assert "{\\b1}" in styled_body.text


@pytest.mark.asyncio
async def test_jellyfin_media_attachments_expose_embedded_fonts(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Embedded MKV fonts (used by ASS styles) are exposed as MediaAttachments
    with a DeliveryUrl so clients can fetch the original typeface."""
    await _setup_admin(api_client)
    lib_id, root = await _create_library(db_settings, db_sessionmaker, "fontlib", "movie")
    video_path = root / "With Font.mkv"
    video_path.write_bytes(b"0" * 64)

    item_id, file_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=item_id,
                library_id=lib_id,
                type="movie",
                title="With Font",
                sort_title="with font",
                movie=Movie(item_id=item_id),
                files=[
                    MediaFile(
                        id=file_id,
                        item_id=item_id,
                        path=str(video_path),
                        size_bytes=64,
                        mtime=1.0,
                        partial_hash="font-hash",
                        container="matroska",
                        streams_json={
                            "attachments": [
                                {
                                    "index": 3,
                                    "filename": "Roboto-Medium.ttf",
                                    "mime_type": "application/x-truetype-font",
                                }
                            ]
                        },
                    )
                ],
            )
        )
        await session.commit()

    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    info = (
        await api_client.post(f"/Items/{item_id}/PlaybackInfo", headers=headers, json={})
    ).json()
    attachments = info["MediaSources"][0]["MediaAttachments"]
    assert attachments[0]["Index"] == 3
    assert attachments[0]["FileName"] == "Roboto-Medium.ttf"
    assert f"/Videos/{item_id}/{file_id}/Attachments/3" in attachments[0]["DeliveryUrl"]


@pytest.mark.asyncio
async def test_jellyfin_ass_burn_in_when_client_has_no_libass(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """A client without external ASS support must get the subtitle burned in,
    forcing transcoding, so fonts/styles are preserved."""
    await _setup_admin(api_client)
    lib_id, root = await _create_library(db_settings, db_sessionmaker, "burnin", "movie")
    video_path = root / "Burn In.mkv"
    video_path.write_bytes(b"0" * 64)

    item_id, file_id = str(uuid.uuid4()), str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=item_id,
                library_id=lib_id,
                type="movie",
                title="Burn In",
                sort_title="burn in",
                movie=Movie(item_id=item_id),
                files=[
                    MediaFile(
                        id=file_id,
                        item_id=item_id,
                        path=str(video_path),
                        size_bytes=64,
                        mtime=1.0,
                        partial_hash="burn-hash",
                        container="matroska",
                        streams_json={
                            "streams": [
                                {
                                    "index": 0,
                                    "codec_type": "video",
                                    "codec_name": "h264",
                                    "width": 1920,
                                    "height": 1080,
                                },
                                {
                                    "index": 1,
                                    "codec_type": "audio",
                                    "codec_name": "aac",
                                    "channels": 2,
                                },
                                {
                                    "index": 2,
                                    "codec_type": "subtitle",
                                    "codec_name": "ass",
                                    "language": "eng",
                                },
                            ]
                        },
                    )
                ],
            )
        )
        await session.commit()

    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}

    async def playback_info(payload: dict) -> dict:
        response = await api_client.post(
            f"/Items/{item_id}/PlaybackInfo", headers=headers, json=payload
        )
        assert response.status_code == 200, response.text
        return response.json()["MediaSources"][0]

    encode_source = await playback_info(
        {
            "SubtitleStreamIndex": 2,
            "DeviceProfile": {"SubtitleProfiles": [{"Format": "ass", "Method": "Encode"}]},
        }
    )
    encode_subtitle = next(
        s for s in encode_source["MediaStreams"] if s["Type"] == "Subtitle"
    )
    assert encode_subtitle["DeliveryMethod"] == "Encode"
    assert encode_source["SupportsDirectPlay"] is False
    assert encode_source["SupportsDirectStream"] is False
    assert "SubtitleStreamIndex=2" in encode_source["TranscodingUrl"]
    assert "SubtitleMethod=Encode" in encode_source["TranscodingUrl"]

    # libass-capable client keeps external ASS and direct play.
    external_source = await playback_info(
        {
            "SubtitleStreamIndex": 2,
            "DeviceProfile": {"SubtitleProfiles": [{"Format": "ass", "Method": "External"}]},
        }
    )
    external_subtitle = next(
        s for s in external_source["MediaStreams"] if s["Type"] == "Subtitle"
    )
    assert external_subtitle["DeliveryMethod"] == "External"
    assert "Stream.ass" in external_subtitle["DeliveryUrl"]
    assert external_source["SupportsDirectPlay"] is True


@pytest.mark.asyncio
async def test_jellyfin_playing_start_handles_null_play_count(
    api_client: httpx.AsyncClient,
    db_settings: Settings,
    db_sessionmaker: async_sessionmaker[AsyncSession],
) -> None:
    """Rows created outside the plugin may have a NULL play_count; starting
    playback must not fail with a TypeError."""
    from app.db.models import UserItemState

    await _setup_admin(api_client)
    lib_id, _ = await _create_library(db_settings, db_sessionmaker, "nullcount", "movie")
    login = await api_client.post(
        "/Users/AuthenticateByName",
        json={"Username": ADMIN["username"], "Pw": ADMIN["password"]},
    )
    assert login.status_code == 200
    headers = {"X-Emby-Token": login.json()["AccessToken"]}
    user_id = login.json()["User"]["Id"]

    item_id = str(uuid.uuid4())
    async with db_sessionmaker() as session:
        session.add(
            MediaItem(
                id=item_id,
                library_id=lib_id,
                type="movie",
                title="Null Count",
                sort_title="null count",
                movie=Movie(item_id=item_id),
            )
        )
        await session.commit()
        session.add(
            UserItemState(
                user_id=user_id,
                item_id=item_id,
                play_count=None,
                played=False,
                favorite=False,
                position_ms=0,
            )
        )
        await session.commit()

    res = await api_client.post(
        "/Sessions/Playing", headers=headers, json={"ItemId": item_id, "PositionTicks": 0}
    )
    assert res.status_code == 204

    async with db_sessionmaker() as session:
        state = await session.get(UserItemState, (user_id, item_id))
        assert state is not None and state.play_count == 1
