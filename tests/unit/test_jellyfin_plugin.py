"""Unit tests for Jellyfin plugin auth, token isolation, and DTO mapping."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from starlette.requests import Request

from app.core.config import Settings
from app.core.errors import UnauthorizedError
from app.core.tokens import create_access_token, decode_access_token
from app.db.models import Episode, MediaFile, MediaItem, Movie, Season, Series, UserItemState
from hearth_jellyfin.auth import (
    JellyfinAuthHeader,
    create_jellyfin_token,
    decode_jellyfin_token,
    parse_jellyfin_auth_header,
)
from hearth_jellyfin.mapper import (
    TICKS_PER_SECOND,
    audio_codec_name,
    build_media_sources,
    display_preferences_dto,
    format_jf_datetime,
    format_jf_premiere_date,
    media_item_to_dto,
    ms_to_ticks,
    seconds_to_ticks,
    ticks_to_ms,
)
from hearth_jellyfin.router import (
    _client_supports_external_ass,
    _force_keep_alive_message,
    _subtitle_requires_burn_in,
    _universal_needs_transcode,
)


def _make_request(headers: dict[str, str], query_string: str = "") -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/Items",
        "headers": [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in headers.items()],
        "query_string": query_string.encode("latin-1"),
    }
    return Request(scope)


def test_parse_jellyfin_auth_header_variants() -> None:
    req1 = _make_request(
        {
            "X-Emby-Authorization": (
                'MediaBrowser Client="Findroid", Device="Pixel", '
                'DeviceId="dev-1", Version="0.14.0", Token="tok-123"'
            )
        }
    )
    parsed1 = parse_jellyfin_auth_header(req1)
    assert parsed1.client == "Findroid"
    assert parsed1.device == "Pixel"
    assert parsed1.device_id == "dev-1"
    assert parsed1.version == "0.14.0"
    assert parsed1.token == "tok-123"

    req2 = _make_request({"X-Emby-Token": "tok-456"})
    assert parse_jellyfin_auth_header(req2).token == "tok-456"

    req3 = _make_request({}, query_string="api_key=tok-789")
    assert parse_jellyfin_auth_header(req3).token == "tok-789"


def test_jellyfin_token_audience_isolation(tmp_path: Path) -> None:
    settings = Settings(env="testing", data_dir=tmp_path, db_path=tmp_path / "h.db")
    key = b"0" * 32
    header = JellyfinAuthHeader(client="Swiftfin", device="AppleTV", device_id="atv-1")

    jf_token, _ = create_jellyfin_token(
        user_id="user-1",
        token_version=3,
        auth_header=header,
        settings=settings,
        key=key,
    )
    claims = decode_jellyfin_token(jf_token, settings=settings, key=key)
    assert claims.user_id == "user-1"
    assert claims.token_version == 3
    assert claims.client == "Swiftfin"

    # Jellyfin token must NOT be accepted as a Hearth API access token
    with pytest.raises(UnauthorizedError):
        decode_access_token(jf_token, settings=settings, key=key)

    # Hearth API access token must NOT be accepted as a Jellyfin token
    hearth_token, _ = create_access_token(
        user_id="user-1",
        role="user",
        token_version=3,
        settings=settings,
        key=key,
    )
    with pytest.raises(UnauthorizedError):
        decode_jellyfin_token(hearth_token, settings=settings, key=key)


def test_tick_conversions_and_datetime() -> None:
    assert seconds_to_ticks(12.5) == int(12.5 * TICKS_PER_SECOND)
    assert seconds_to_ticks(None) is None
    assert ms_to_ticks(1500) == 15_000_000
    assert ticks_to_ms(15_000_000) == 1500
    assert format_jf_datetime(datetime(2026, 5, 1, 12, 30, 0, tzinfo=UTC)) == (
        "2026-05-01T12:30:00.0000000Z"
    )


def test_premiere_date_accepts_partial_hearth_dates() -> None:
    assert format_jf_premiere_date("2022") == "2022-01-01T00:00:00.0000000Z"
    assert format_jf_premiere_date("2022-07") == "2022-07-01T00:00:00.0000000Z"
    assert format_jf_premiere_date("2022-07-18") == "2022-07-18T00:00:00.0000000Z"
    assert format_jf_premiere_date("2022-13-40") is None
    assert format_jf_premiere_date("not-a-date") is None
    assert format_jf_premiere_date(None) is None


def test_media_item_to_dto_movie_and_episode() -> None:
    movie_file = MediaFile(
        id="file-1",
        item_id="movie-1",
        path="/media/movies/Inception (2010).mkv",
        size_bytes=1_000_000,
        mtime=1.0,
        partial_hash="abc",
        container="matroska",
        duration_seconds=8880.0,
        bit_rate=5_000_000,
        streams_json={
            "streams": [
                {
                    "index": 0,
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 1920,
                    "height": 1080,
                    "is_default": True,
                },
                {
                    "index": 1,
                    "codec_type": "audio",
                    "codec_name": "aac",
                    "language": "eng",
                    "channels": 2,
                    "is_default": True,
                },
            ]
        },
    )
    movie_item = MediaItem(
        id="movie-1",
        library_id="lib-1",
        type="movie",
        title="Inception",
        sort_title="inception",
        year=2010,
        overview="Dream heist.",
        rating=8.8,
        content_rating="PG-13",
        runtime_seconds=8880,
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        movie=Movie(item_id="movie-1", tagline="Your mind is the scene of the crime."),
        files=[movie_file],
        images=[],
        genres=[],
    )
    state = UserItemState(
        user_id="u-1",
        item_id="movie-1",
        played=False,
        position_ms=60_000,
        favorite=True,
        play_count=1,
    )
    dto = media_item_to_dto(
        movie_item,
        "srv-1",
        user_state=state,
        include_media_sources=True,
        token="jf-tok",
    )
    assert dto["Type"] == "Movie"
    assert dto["MediaType"] == "Video"
    assert dto["RunTimeTicks"] == 8880 * TICKS_PER_SECOND
    assert dto["UserData"]["PlaybackPositionTicks"] == 600_000_000
    assert dto["UserData"]["IsFavorite"] is True
    assert len(dto["MediaSources"]) == 1
    assert dto["MediaSources"][0]["DirectStreamUrl"].startswith("/Videos/movie-1/stream")

    series_item = MediaItem(
        id="ser-1",
        library_id="lib-2",
        type="series",
        title="Severance",
        sort_title="severance",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    series = Series(item_id="ser-1", item=series_item)
    season_item = MediaItem(
        id="sea-1",
        library_id="lib-2",
        type="season",
        title="Season 1",
        sort_title="season 1",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    season = Season(
        item_id="sea-1", series_id="ser-1", season_number=1, item=season_item, series=series
    )
    ep_item = MediaItem(
        id="ep-1",
        library_id="lib-2",
        type="episode",
        title="Good News About Hell",
        sort_title="good news about hell",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        episode=Episode(
            item_id="ep-1",
            series_id="ser-1",
            season_id="sea-1",
            season_number=1,
            episode_number=1,
            series=series,
            season=season,
            file=None,
        ),
        files=[],
        images=[],
        genres=[],
    )
    ep_dto = media_item_to_dto(ep_item, "srv-1")
    assert ep_dto["Type"] == "Episode"
    assert ep_dto["SeriesName"] == "Severance"
    assert ep_dto["ParentIndexNumber"] == 1
    assert ep_dto["IndexNumber"] == 1


def test_jellyfin_12_4_non_nullable_dto_fields() -> None:
    from app.db.models import Library, User
    from hearth_jellyfin.mapper import library_to_view_dto, user_to_dto

    user = User(
        id="u-1",
        username="alice",
        password_hash="hash",
        role="user",
    )
    user_dto = user_to_dto(user, "srv-1")
    assert {
        "EnableCollectionManagement",
        "EnableLyricManagement",
        "EnableSubtitleManagement",
    }.issubset(user_dto["Policy"])

    lib = Library(id="lib-1", name="Movies", type="movie")
    lib_dto = library_to_view_dto(lib, "srv-1")
    assert lib_dto["MediaType"] == "Unknown"

    series_item = MediaItem(
        id="ser-2",
        library_id="lib-2",
        type="series",
        title="Andor",
        sort_title="andor",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        series=Series(item_id="ser-2", status="returning series"),
    )
    series_dto = media_item_to_dto(series_item, "srv-1")
    assert series_dto["MediaType"] == "Unknown"
    assert series_dto["Status"] == "Continuing"

    movie_file = MediaFile(
        id="file-2",
        item_id="m-2",
        path="/media/movies/Test.mkv",
        size_bytes=100,
        mtime=1.0,
        partial_hash="h",
        container="matroska",
        streams_json={
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264", "is_hdr": True},
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
            ]
        },
    )
    movie_item = MediaItem(
        id="m-2",
        library_id="lib-1",
        type="movie",
        title="Test",
        sort_title="test",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        files=[movie_file],
    )
    movie_dto = media_item_to_dto(movie_item, "srv-1", include_media_sources=True)
    src = movie_dto["MediaSources"][0]
    assert src["UseMostCompatibleTranscodingProfile"] is False
    video_stream, audio_stream = src["MediaStreams"]
    assert video_stream["VideoRange"] == "HDR"
    assert video_stream["VideoRangeType"] == "HDR10"
    assert video_stream["AudioSpatialFormat"] == "None"
    assert audio_stream["AudioSpatialFormat"] == "None"
    assert audio_stream["VideoRange"] == "Unknown"
    assert audio_stream["VideoRangeType"] == "Unknown"


def _music_file(path: str, *, bit_rate: int, codec_name: str = "m4a") -> MediaFile:
    return MediaFile(
        id=f"file-{path}",
        item_id="t-1",
        path=path,
        size_bytes=1000,
        mtime=1.0,
        partial_hash="h",
        container=Path(path).suffix.lstrip("."),
        bit_rate=bit_rate,
        streams_json={"codec_name": codec_name, "sample_rate": 96000, "channels": 2},
    )


def test_audio_codec_name_detects_alac_m4a() -> None:
    # Scanner stores the container ("m4a") as codec_name; a 4.6 Mbps .m4a
    # cannot be lossy AAC and must be reported as ALAC so clients transcode.
    alac = _music_file("/media/music/unique-alac/track.m4a", bit_rate=4_608_000)
    assert audio_codec_name(alac) == "alac"

    aac = _music_file("/media/music/unique-aac/track.m4a", bit_rate=256_000)
    assert audio_codec_name(aac) == "aac"

    mp3 = _music_file("/media/music/unique-mp3/track.mp3", bit_rate=320_000, codec_name="mp3")
    assert audio_codec_name(mp3) == "mp3"

    explicit = _music_file(
        "/media/music/unique-tagged/track.m4a", bit_rate=1_000_000, codec_name="alac"
    )
    assert audio_codec_name(explicit) == "alac"


def test_universal_needs_transcode_matches_jamfish_profile() -> None:
    jamfish_containers = "flac|flac,mp3|mp3,opus|opus,m4a|aac,ogg|vorbis,ogg|opus,mka|opus"
    # ALAC in .m4a: container listed, codec not -> client expects HLS.
    assert _universal_needs_transcode(
        container_param=jamfish_containers,
        max_streaming_bitrate=10_000_000,
        source_container="m4a",
        source_codec="alac",
        source_bitrate=4_608_000,
    )
    # Real AAC in .m4a direct-plays.
    assert not _universal_needs_transcode(
        container_param=jamfish_containers,
        max_streaming_bitrate=10_000_000,
        source_container="m4a",
        source_codec="aac",
        source_bitrate=256_000,
    )
    # Opus file direct-plays.
    assert not _universal_needs_transcode(
        container_param=jamfish_containers,
        max_streaming_bitrate=10_000_000,
        source_container="opus",
        source_codec="opus",
        source_bitrate=128_000,
    )
    # No profile stated -> direct (legacy clients).
    assert not _universal_needs_transcode(
        container_param=None,
        max_streaming_bitrate=None,
        source_container="m4a",
        source_codec="alac",
        source_bitrate=4_608_000,
    )
    # Bitrate ceiling alone forces transcode.
    assert _universal_needs_transcode(
        container_param="mp3|mp3",
        max_streaming_bitrate=320_000,
        source_container="mp3",
        source_codec="mp3",
        source_bitrate=4_608_000,
    )


def test_track_dto_exposes_album_primary_image_tag() -> None:
    from app.db.models import Album, Track
    from app.db.models import Image as ImageModel

    album_id = "11111111-2222-3333-4444-555555555555"
    image = ImageModel(
        id="abc123def4567890abcd1234",
        item_id=album_id,
        kind="poster",
        is_primary=True,
        local_path="/media/images/cover.jpg",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    album_item = MediaItem(
        id=album_id,
        library_id="lib-1",
        type="album",
        title="Queendom",
        sort_title="queendom",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        images=[image],
    )
    album_row = Album(item_id=album_id, item=album_item)
    track_item = MediaItem(
        id="99999999-8888-7777-6666-555555555555",
        library_id="lib-1",
        type="track",
        title="PTT (Paint The Town)",
        sort_title="ptt",
        added_at=datetime(2026, 1, 1, tzinfo=UTC),
        track=Track(
            item_id="99999999-8888-7777-6666-555555555555", album_id=album_id, album=album_row
        ),
    )
    dto = media_item_to_dto(track_item, "srv-1")
    assert dto["AlbumId"] == album_id
    # Jamfish gates cover art on this field; null/absent means placeholder art.
    assert dto["AlbumPrimaryImageTag"] == "abc123def4567890"


def test_display_preferences_dto_has_required_fields() -> None:
    dto = display_preferences_dto("abc123", client="Wholphin")
    assert dto["Id"] == "abc123"
    assert dto["Client"] == "Wholphin"
    # Non-nullable in the Jellyfin Kotlin SDK; omitting them fails deserialization.
    assert {
        "RememberIndexing",
        "PrimaryImageHeight",
        "PrimaryImageWidth",
        "CustomPrefs",
        "ScrollDirection",
        "ShowBackdrop",
        "RememberSorting",
        "SortOrder",
        "ShowSidebar",
    }.issubset(dto)


def test_force_keep_alive_message_includes_message_id() -> None:
    message = _force_keep_alive_message()
    assert message["MessageType"] == "ForceKeepAlive"
    assert message["Data"] == 60
    # The Jellyfin SDK deserializer requires MessageId (a UUID); without it
    # clients throw on the frame and crash.
    uuid.UUID(message["MessageId"])


def test_client_supports_external_ass_detection() -> None:
    def profile(*entries: tuple[str, str]) -> dict[str, object]:
        return {
            "DeviceProfile": {
                "SubtitleProfiles": [
                    {"Format": fmt, "Method": method} for fmt, method in entries
                ]
            }
        }

    assert _client_supports_external_ass(profile(("ass", "External"))) is True
    assert _client_supports_external_ass(profile(("ssa", "external"))) is True
    assert _client_supports_external_ass(profile(("ass", "Encode"))) is False
    assert _client_supports_external_ass(profile(("vtt", "External"))) is False
    assert _client_supports_external_ass({}) is False


def test_build_media_sources_serves_ass_when_supported() -> None:
    subtitle_stream = {"index": 2, "codec_type": "subtitle", "codec_name": "ass"}
    media_file = MediaFile(
        id="file-ass",
        item_id="movie-ass",
        path="/media/movies/with-ass.mkv",
        size_bytes=100,
        mtime=1.0,
        partial_hash="h",
        container="matroska",
        streams_json={"streams": [subtitle_stream]},
    )
    item = MediaItem(
        id="movie-ass",
        library_id="lib-1",
        type="movie",
        title="With ASS",
        sort_title="with ass",
        files=[media_file],
    )

    def subtitle_url(external_ass: bool) -> str:
        source = build_media_sources(item, external_ass=external_ass)[0]
        subtitle = next(s for s in source["MediaStreams"] if s["Type"] == "Subtitle")
        return subtitle["DeliveryUrl"]

    assert "Stream.ass" in subtitle_url(True)
    assert "Stream.vtt" in subtitle_url(False)


def test_build_media_sources_exposes_media_attachments() -> None:
    media_file = MediaFile(
        id="file-font",
        item_id="movie-font",
        path="/media/movies/with-font.mkv",
        size_bytes=100,
        mtime=1.0,
        partial_hash="h",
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
    item = MediaItem(
        id="movie-font",
        library_id="lib-1",
        type="movie",
        title="With Font",
        sort_title="with font",
        files=[media_file],
    )

    source = build_media_sources(item)[0]
    attachment = source["MediaAttachments"][0]
    assert attachment["Index"] == 3
    assert attachment["FileName"] == "Roboto-Medium.ttf"
    assert attachment["MimeType"] == "application/x-truetype-font"
    assert "/Attachments/3" in attachment["DeliveryUrl"]


def test_subtitle_burn_in_selection() -> None:
    # Without libass, styled ASS/SSA must be burned in to keep its fonts/styles.
    assert _subtitle_requires_burn_in({}, "ass", False) is True
    assert _subtitle_requires_burn_in({}, "ssa", False) is True
    # libass-capable clients keep external ASS.
    assert _subtitle_requires_burn_in({}, "ass", True) is False
    # Bitmap subtitles cannot be delivered as text.
    assert _subtitle_requires_burn_in({}, "hdmv_pgs_subtitle", True) is True
    # Plain text stays external unless the client asks to always burn in.
    assert _subtitle_requires_burn_in({}, "subrip", False) is False
    assert (
        _subtitle_requires_burn_in({"AlwaysBurnInSubtitleWhenTranscoding": True}, "subrip", True)
        is True
    )
