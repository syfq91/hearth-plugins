"""Unit tests for OpenSubsonic auth, response envelopes, and DTO mapping."""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.config import Settings
from app.db.models import Album, Artist, Genre, MediaFile, MediaItem, Track, UserItemState
from hearth_opensubsonic.auth import (
    create_opensubsonic_api_key,
    decode_opensubsonic_api_key,
    decode_subsonic_password,
)
from hearth_opensubsonic.mapper import album_to_id3, artist_to_id3, track_to_child
from hearth_opensubsonic.responses import SubsonicError, subsonic_error, subsonic_ok


def test_decode_subsonic_password_and_api_key(tmp_path: Path) -> None:
    assert decode_subsonic_password("secret123") == "secret123"
    assert decode_subsonic_password("enc:" + b"correct horse".hex()) == "correct horse"
    with pytest.raises(SubsonicError) as exc_info:
        decode_subsonic_password("enc:not-hex!")
    assert exc_info.value.code == 40

    settings = Settings(env="testing", data_dir=tmp_path, db_path=tmp_path / "h.db")
    key = b"k" * 32
    token, _ = create_opensubsonic_api_key(
        user_id="u-1", token_version=2, settings=settings, key=key
    )
    uid, tv = decode_opensubsonic_api_key(token, settings=settings, key=key)
    assert uid == "u-1"
    assert tv == 2


def test_subsonic_response_formats() -> None:
    json_resp = subsonic_ok(
        {"genres": {"genre": [{"value": "Rock", "songCount": 3, "albumCount": 1}]}}, fmt="json"
    )
    data = json.loads(json_resp.body)
    assert data["subsonic-response"]["status"] == "ok"
    assert data["subsonic-response"]["openSubsonic"] is True

    xml_resp = subsonic_ok(
        {"genres": {"genre": [{"value": "Rock", "songCount": 3, "albumCount": 1}]}}, fmt="xml"
    )
    root = ET.fromstring(xml_resp.body)
    assert root.attrib["status"] == "ok"
    assert root.attrib["openSubsonic"] == "true"
    genre_el = root.find(".//{http://subsonic.org/restapi}genre")
    assert genre_el is not None
    assert genre_el.text == "Rock"
    assert genre_el.attrib["songCount"] == "3"

    jsonp_resp = subsonic_error(41, "Token auth unsupported", fmt="jsonp", callback="cb")
    text = jsonp_resp.body.decode("utf-8")
    assert text.startswith("cb(") and text.endswith(");")
    assert '"code": 41' in text


def test_music_dto_mapping() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    artist_item = MediaItem(
        id="ar-1",
        library_id="lib-1",
        type="artist",
        title="Daft Punk",
        sort_title="daft punk",
        added_at=now,
        artist=Artist(item_id="ar-1", musicbrainz_id="mb-ar-1", sort_name="Daft Punk"),
    )
    album_item = MediaItem(
        id="al-1",
        library_id="lib-1",
        type="album",
        title="Discovery",
        sort_title="discovery",
        year=2001,
        added_at=now,
        genres=[Genre(id="g-1", name="Electronic")],
        album=Album(
            item_id="al-1",
            artist_id="ar-1",
            album_artist="Daft Punk",
            musicbrainz_id="mb-al-1",
            artist=artist_item.artist,
        ),
    )
    track_file = MediaFile(
        id="f-1",
        item_id="tr-1",
        path="/music/Daft Punk/Discovery/01 - One More Time.flac",
        size_bytes=30_000_000,
        mtime=1.0,
        partial_hash="h1",
        container="flac",
        duration_seconds=320.0,
        bit_rate=950_000,
    )
    track_item = MediaItem(
        id="tr-1",
        library_id="lib-1",
        type="track",
        title="One More Time",
        sort_title="one more time",
        year=2001,
        added_at=now,
        genres=[Genre(id="g-1", name="Electronic")],
        track=Track(
            item_id="tr-1",
            album_id="al-1",
            artist_id="ar-1",
            file_id="f-1",
            disc_number=1,
            track_number=1,
            duration_seconds=320.0,
            bitrate=950_000,
            sample_rate=44100,
            channels=2,
            replaygain_track_gain=-4.2,
            replaygain_track_peak=0.98,
            musicbrainz_track_id="mb-tr-1",
            album=album_item.album,
            artist=artist_item.artist,
            file=track_file,
        ),
        files=[track_file],
    )
    state = UserItemState(user_id="u-1", item_id="tr-1", favorite=True, play_count=5)

    ar_dto = artist_to_id3(artist_item, album_count=1)
    assert ar_dto["musicBrainzId"] == "mb-ar-1"
    assert ar_dto["albumCount"] == 1

    al_dto = album_to_id3(album_item, song_count=14, duration=3600, user_rating=5)
    assert al_dto["artist"] == "Daft Punk"
    assert al_dto["genre"] == "Electronic"
    assert al_dto["userRating"] == 5

    tr_dto = track_to_child(track_item, state=state, user_rating=4)
    assert tr_dto["suffix"] == "flac"
    assert tr_dto["contentType"] == "audio/flac"
    assert tr_dto["bitRate"] == 950
    assert tr_dto["samplingRate"] == 44100
    assert tr_dto["channelCount"] == 2
    assert tr_dto["replayGain"]["trackGain"] == -4.2
    assert tr_dto["playCount"] == 5
    assert "starred" in tr_dto
