"""Map Hearth ORM music models into OpenSubsonic-compatible JSON/XML DTOs."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.db.models import MediaFile, MediaItem, Playlist, UserItemState

_AUDIO_MIME_MAP = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "aac": "audio/aac",
    "ogg": "audio/ogg",
    "oga": "audio/ogg",
    "opus": "audio/opus",
    "wav": "audio/wav",
    "wma": "audio/x-ms-wma",
    "alac": "audio/mp4",
    "aiff": "audio/aiff",
    "wv": "audio/x-wavpack",
}


def format_subsonic_datetime(dt: datetime | None) -> str | None:
    """Format a datetime as ISO-8601 UTC string."""
    if dt is None:
        return None
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def suffix_content_type(suffix: str | None) -> str:
    """Return the MIME type for an audio container/extension."""
    if not suffix:
        return "application/octet-stream"
    return _AUDIO_MIME_MAP.get(suffix.lower().lstrip("."), "application/octet-stream")


def _track_file(item: MediaItem) -> MediaFile | None:
    if item.type == "track" and item.track and item.track.file is not None:
        return item.track.file if item.track.file.missing_since is None else None
    for f in item.files:
        if f.missing_since is None:
            return f
    return None


def _item_has_image(item: MediaItem | None) -> bool:
    return bool(item is not None and item.images)


def _cover_art_id(item: MediaItem) -> str | None:
    if _item_has_image(item):
        return item.id
    if (
        item.type == "track"
        and item.track
        and item.track.album
        and item.track.album.item
        and _item_has_image(item.track.album.item)
    ):
        return item.track.album_id
    return None


def _genre_names(item: MediaItem) -> list[str]:
    return [g.name for g in item.genres] if item.genres else []


def artist_to_id3(
    item: MediaItem,
    *,
    state: UserItemState | None = None,
    album_count: int | None = None,
) -> dict[str, Any]:
    """Convert a Hearth artist MediaItem into an OpenSubsonic ArtistID3 DTO."""
    count = (
        album_count
        if album_count is not None
        else (len(item.artist.albums) if item.artist and item.artist.albums else 0)
    )
    dto: dict[str, Any] = {
        "id": item.id,
        "name": item.title,
        "albumCount": count,
    }
    if _item_has_image(item):
        dto["coverArt"] = item.id
    if state and state.favorite:
        dto["starred"] = format_subsonic_datetime(state.last_played_at or item.added_at)
    if item.artist:
        if item.artist.musicbrainz_id:
            dto["musicBrainzId"] = item.artist.musicbrainz_id
        if item.artist.sort_name:
            dto["sortName"] = item.artist.sort_name
    return dto


def album_to_id3(
    item: MediaItem,
    *,
    state: UserItemState | None = None,
    song_count: int | None = None,
    duration: int | None = None,
    user_rating: int | None = None,
) -> dict[str, Any]:
    """Convert a Hearth album MediaItem into an OpenSubsonic AlbumID3 DTO."""
    album = item.album
    artist_name: str | None = None
    artist_id: str | None = album.artist_id if album else None
    if album:
        if album.album_artist:
            artist_name = album.album_artist
        elif album.artist and album.artist.item:
            artist_name = album.artist.item.title

    tracks = list(album.tracks) if album and album.tracks else []
    computed_song_count = (
        song_count
        if song_count is not None
        else (len(tracks) or (album.total_tracks if album and album.total_tracks else 0))
    )
    computed_duration = (
        duration
        if duration is not None
        else int(
            round(sum(t.duration_seconds or 0.0 for t in tracks) or (item.runtime_seconds or 0))
        )
    )
    genres = _genre_names(item)

    dto: dict[str, Any] = {
        "id": item.id,
        "name": item.title,
        "songCount": computed_song_count,
        "duration": computed_duration,
        "playCount": state.play_count if state else 0,
        "created": format_subsonic_datetime(item.added_at),
    }
    if artist_name:
        dto["artist"] = artist_name
    if artist_id:
        dto["artistId"] = artist_id
    if _item_has_image(item):
        dto["coverArt"] = item.id
    if state and state.favorite:
        dto["starred"] = format_subsonic_datetime(state.last_played_at or item.added_at)
    if item.year is not None:
        dto["year"] = item.year
    if genres:
        dto["genre"] = genres[0]
        dto["genres"] = [{"name": g} for g in genres]
    if album and album.musicbrainz_id:
        dto["musicBrainzId"] = album.musicbrainz_id
    if user_rating:
        dto["userRating"] = user_rating
    return dto


def track_to_child(
    item: MediaItem,
    *,
    state: UserItemState | None = None,
    user_rating: int | None = None,
) -> dict[str, Any]:
    """Convert a Hearth track MediaItem into an OpenSubsonic Child (song) DTO."""
    track = item.track
    media_file = _track_file(item)
    suffix = (
        (media_file.container or Path(media_file.path).suffix.lstrip(".") or "mp3").lower()
        if media_file
        else "mp3"
    )
    duration_s = (
        (track.duration_seconds if track and track.duration_seconds else None)
        or (media_file.duration_seconds if media_file else None)
        or item.runtime_seconds
        or 0
    )
    bit_rate_bps = (track.bitrate if track and track.bitrate else None) or (
        media_file.bit_rate if media_file else None
    )
    bit_rate_kbps = (
        int(round(bit_rate_bps / 1000)) if bit_rate_bps and bit_rate_bps > 1000 else bit_rate_bps
    )

    album_name = track.album.item.title if track and track.album and track.album.item else None
    artist_name = (
        track.artist.item.title
        if track and track.artist and track.artist.item
        else (
            track.album.album_artist if track and track.album and track.album.album_artist else None
        )
    )
    genres = _genre_names(item)
    cover_art = _cover_art_id(item)

    dto: dict[str, Any] = {
        "id": item.id,
        "parent": (track.album_id if track and track.album_id else item.library_id),
        "isDir": False,
        "title": item.title,
        "duration": int(round(duration_s)),
        "isVideo": False,
        "type": "music",
        "mediaType": "song",
        "playCount": state.play_count if state else 0,
        "created": format_subsonic_datetime(item.added_at),
        "suffix": suffix,
        "contentType": suffix_content_type(suffix),
    }
    if album_name:
        dto["album"] = album_name
    if artist_name:
        dto["artist"] = artist_name
    if track:
        if track.album_id:
            dto["albumId"] = track.album_id
        if track.artist_id:
            dto["artistId"] = track.artist_id
        if track.track_number is not None:
            dto["track"] = track.track_number
        if track.disc_number is not None:
            dto["discNumber"] = track.disc_number
        if track.sample_rate is not None:
            dto["samplingRate"] = track.sample_rate
        if track.channels is not None:
            dto["channelCount"] = track.channels
        if track.musicbrainz_track_id:
            dto["musicBrainzId"] = track.musicbrainz_track_id
        replay_gain: dict[str, float] = {}
        if track.replaygain_track_gain is not None:
            replay_gain["trackGain"] = track.replaygain_track_gain
        if track.replaygain_track_peak is not None:
            replay_gain["trackPeak"] = track.replaygain_track_peak
        if track.replaygain_album_gain is not None:
            replay_gain["albumGain"] = track.replaygain_album_gain
        if track.replaygain_album_peak is not None:
            replay_gain["albumPeak"] = track.replaygain_album_peak
        if replay_gain:
            dto["replayGain"] = replay_gain
    if item.year is not None:
        dto["year"] = item.year
    if genres:
        dto["genre"] = genres[0]
        dto["genres"] = [{"name": g} for g in genres]
    if cover_art:
        dto["coverArt"] = cover_art
    if media_file:
        dto["size"] = media_file.size_bytes
        dto["path"] = media_file.path
    if bit_rate_kbps is not None:
        dto["bitRate"] = int(bit_rate_kbps)
    if state and state.favorite:
        dto["starred"] = format_subsonic_datetime(state.last_played_at or item.added_at)
    if user_rating:
        dto["userRating"] = user_rating
    return dto


def playlist_to_dto(
    playlist: Playlist,
    owner_username: str,
    *,
    include_entries: bool = False,
    entries: list[MediaItem] | None = None,
    states: dict[str, UserItemState] | None = None,
    ratings: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Convert a Hearth Playlist into an OpenSubsonic Playlist / PlaylistWithSongs DTO."""
    items = (
        entries
        if entries is not None
        else [pi.item for pi in playlist.items if pi.item is not None]
    )
    duration = int(
        round(
            sum(
                (it.track.duration_seconds if it.track and it.track.duration_seconds else None)
                or it.runtime_seconds
                or 0
                for it in items
            )
        )
    )
    dto: dict[str, Any] = {
        "id": playlist.id,
        "name": playlist.name,
        "owner": owner_username,
        "public": False,
        "songCount": len(items),
        "duration": duration,
        "created": format_subsonic_datetime(playlist.created_at),
        "changed": format_subsonic_datetime(playlist.updated_at or playlist.created_at),
    }
    if playlist.description:
        dto["comment"] = playlist.description
    if items:
        first_cover = _cover_art_id(items[0])
        if first_cover:
            dto["coverArt"] = first_cover
    if include_entries:
        state_map = states or {}
        rating_map = ratings or {}
        dto["entry"] = [
            track_to_child(it, state=state_map.get(it.id), user_rating=rating_map.get(it.id))
            for it in items
        ]
    return dto
