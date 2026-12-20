"""Map Hearth ORM models into Jellyfin-compatible JSON DTOs."""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.db.models import (
    Image as ImageModel,
)
from app.db.models import (
    Library,
    MediaFile,
    MediaItem,
    User,
    UserItemState,
)
from app.services.media.probe import ProbeResult
from app.services.playback_state import chapters_from_streams
from app.services.subtitles import discover_subtitles, encode_subtitle_id, subtitle_language

TICKS_PER_SECOND = 10_000_000
TICKS_PER_MS = 10_000

_LIBRARY_COLLECTION_TYPE = {
    "movie": "movies",
    "tv": "tvshows",
    "music": "music",
    "book": "books",
}

_ITEM_TYPE_MAP = {
    "movie": "Movie",
    "series": "Series",
    "season": "Season",
    "episode": "Episode",
    "artist": "MusicArtist",
    "album": "MusicAlbum",
    "track": "Audio",
    "book": "Book",
}

_MEDIA_TYPE_MAP = {
    "movie": "Video",
    "episode": "Video",
    "track": "Audio",
    "book": "Book",
}

_IMAGE_KIND_MAP = {
    "poster": "Primary",
    "backdrop": "Backdrop",
    "logo": "Logo",
    "thumb": "Thumb",
    "banner": "Banner",
}


def seconds_to_ticks(seconds: float | None) -> int | None:
    """Convert seconds to Jellyfin 100-nanosecond ticks."""
    if seconds is None or seconds < 0:
        return None
    return int(round(seconds * TICKS_PER_SECOND))


def ms_to_ticks(ms: int | None) -> int:
    """Convert milliseconds to Jellyfin 100-nanosecond ticks."""
    if ms is None or ms <= 0:
        return 0
    return int(ms) * TICKS_PER_MS


def ticks_to_ms(ticks: int | None) -> int:
    """Convert Jellyfin ticks to milliseconds."""
    if ticks is None:
        return 0
    try:
        value = int(ticks)
    except (TypeError, ValueError):
        return 0
    if value <= 0:
        return 0
    return int(value // TICKS_PER_MS)


def format_jf_premiere_date(value: str | None) -> str | None:
    """Normalize a Hearth date string into a Jellyfin ``PremiereDate``.

    Hearth stores release and air dates as ``YYYY``, ``YYYY-MM`` or
    ``YYYY-MM-DD``. Jellyfin clients parse these as full ISO 8601 timestamps,
    so a bare year such as ``2022`` must become ``2022-01-01T00:00:00.0000000Z``.
    """
    if not value:
        return None
    parts = value.strip().split("-")
    if not 1 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    try:
        parsed = date(
            int(parts[0]),
            int(parts[1]) if len(parts) > 1 else 1,
            int(parts[2]) if len(parts) > 2 else 1,
        )
    except ValueError:
        return None
    return f"{parsed.isoformat()}T00:00:00.0000000Z"


def format_jf_datetime(dt: datetime | None) -> str | None:
    """Format a datetime as ISO-8601 UTC string ending with Z."""
    if dt is None:
        return None
    aware = dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    return aware.strftime("%Y-%m-%dT%H:%M:%S.0000000Z")


def jellyfin_item_id(value: str) -> str:
    """Return a Jellyfin-style 32-character hex ID when the value is a UUID.

    Jellyfin clients assume item IDs are GUIDs in ``N`` format. Hearth stores
    UUIDs with hyphens, so strip them for DTOs while leaving non-UUID IDs alone.
    """
    compact = value.replace("-", "")
    if len(compact) == 32 and all(c in "0123456789abcdefABCDEF" for c in compact):
        return compact.lower()
    return value


def user_to_dto(user: User, server_id: str) -> dict[str, Any]:
    """Convert a Hearth User into a Jellyfin UserDto."""
    is_admin = user.role == "admin"
    return {
        "Name": user.username,
        "ServerId": server_id,
        "Id": user.id,
        "HasPassword": True,
        "HasConfiguredPassword": True,
        "HasConfiguredEasyPassword": False,
        "EnableAutoLogin": False,
        "LastLoginDate": format_jf_datetime(user.last_login_at),
        "LastActivityDate": format_jf_datetime(user.last_login_at or user.updated_at),
        "Configuration": {
            "AudioLanguagePreference": user.preferred_audio_language or "",
            "PlayDefaultAudioTrack": True,
            "SubtitleLanguagePreference": user.preferred_subtitle_language or "",
            "DisplayMissingEpisodes": False,
            "GroupedFolders": [],
            "SubtitleMode": "Always" if user.subtitle_mode == "always" else "Default",
            "DisplayCollectionsView": False,
            "EnableLocalPassword": False,
            "OrderedViews": [],
            "LatestItemsExcludes": [],
            "MyMediaExcludes": [],
            "HidePlayedInLatest": True,
            "RememberAudioSelections": True,
            "RememberSubtitleSelections": True,
            "EnableNextEpisodeAutoPlay": user.auto_play_next != "no",
        },
        "Policy": {
            "IsAdministrator": is_admin,
            "IsHidden": False,
            "IsDisabled": user.disabled,
            "BlockedTags": [],
            "AllowedTags": [],
            "EnableUserPreferenceAccess": True,
            "AccessSchedules": [],
            "BlockUnratedItems": [],
            "EnableRemoteControlOfOtherUsers": is_admin,
            "EnableSharedDeviceControl": is_admin,
            "EnableRemoteAccess": True,
            "EnableLiveTvManagement": False,
            "EnableLiveTvAccess": False,
            "EnableMediaPlayback": True,
            "EnableAudioPlaybackTranscoding": user.allow_transcode,
            "EnableVideoPlaybackTranscoding": user.allow_transcode,
            "EnablePlaybackRemuxing": True,
            "ForceRemoteSourceTranscoding": False,
            "EnableCollectionManagement": is_admin,
            "EnableContentDeletion": False,
            "EnableContentDeletionFromFolders": [],
            "EnableContentDownloading": True,
            "EnableLyricManagement": False,
            "EnableSubtitleManagement": False,
            "EnableSyncTranscoding": True,
            "EnableMediaConversion": False,
            "EnabledDevices": [],
            "EnableAllDevices": True,
            "EnabledChannels": [],
            "EnableAllChannels": True,
            "EnabledFolders": [],
            "EnableAllFolders": True,
            "InvalidLoginAttemptCount": 0,
            "LoginAttemptsBeforeLockout": -1,
            "MaxActiveSessions": 0,
            "EnablePublicSharing": True,
            "RemoteClientBitrateLimit": 0,
            "AuthenticationProviderId": "Hearth.LocalAuth",
            "PasswordResetProviderId": "Hearth.LocalAuth",
            "SyncPlayAccess": "CreateAndJoinGroups",
        },
    }


def display_preferences_dto(
    display_preferences_id: str,
    *,
    client: str = "",
) -> dict[str, Any]:
    """Build a Jellyfin ``DisplayPreferencesDto``.

    Clients such as Wholphin fetch display preferences while building the home
    feed; a missing route falls through to Hearth's HTML page and the client's
    deserializer fails. The plugin keeps no per-client UI state, so return
    Jellyfin's defaults — the round-trip only needs to succeed.
    """
    return {
        "Id": display_preferences_id,
        "ViewType": "emby",
        "SortBy": "SortName",
        "IndexBy": "",
        "RememberIndexing": False,
        "PrimaryImageHeight": 250,
        "PrimaryImageWidth": 250,
        "CustomPrefs": {},
        "ScrollDirection": "Vertical",
        "ShowBackdrop": True,
        "RememberSorting": True,
        "SortOrder": "Ascending",
        "ShowSidebar": True,
        "Client": client,
    }


def _container_name(media_file: MediaFile) -> str:
    """Return the Jellyfin container name for a file.

    Hearth stores ffprobe's ``format_name`` (for example ``matroska,webm``);
    Jellyfin clients expect the plain extension (``mkv``).
    """
    suffix = Path(media_file.path).suffix.lstrip(".").lower()
    if suffix:
        return suffix
    return (media_file.container or "mp4").split(",")[0].strip().lower() or "mp4"


# Music files are scanned with mutagen, and the scanner stores the *container*
# in ``streams_json["codec_name"]`` (``m4a``), never the real codec. An ``.m4a``
# file is therefore usually AAC but is very often ALAC — reporting ``aac`` for
# ALAC makes clients direct-play a stream their decoder cannot handle. Probe
# the MP4 sample entry (cached per path/size) and fall back to bitrate: lossy
# AAC in MP4 is essentially never encoded above ~800 kbps, while even CD-quality
# ALAC sits above it.
_MP4_AUDIO_CODEC_CACHE: dict[tuple[str, int | None], str | None] = {}
_ALAC_BITRATE_THRESHOLD = 800_000
_KNOWN_AUDIO_CODECS = {
    "aac",
    "ac3",
    "alac",
    "ape",
    "dts",
    "eac3",
    "flac",
    "mp3",
    "opus",
    "pcm_s16le",
    "pcm_s24le",
    "pcm_s32le",
    "truehd",
    "vorbis",
    "wavpack",
    "wmav2",
}


def _probe_mp4_audio_codec(media_file: MediaFile) -> str | None:
    """Return the real MP4 audio codec (``alac``/``aac``/...) via mutagen."""
    key = (media_file.path, media_file.size_bytes)
    if key in _MP4_AUDIO_CODEC_CACHE:
        return _MP4_AUDIO_CODEC_CACHE[key]
    codec: str | None = None
    try:
        from mutagen.mp4 import MP4

        raw = str(getattr(MP4(media_file.path).info, "codec", "") or "").strip().lower()
        if raw.startswith("mp4a"):
            codec = "aac"
        elif raw:
            codec = raw.split(".")[0]
    except Exception:
        codec = None
    if len(_MP4_AUDIO_CODEC_CACHE) > 512:
        _MP4_AUDIO_CODEC_CACHE.clear()
    _MP4_AUDIO_CODEC_CACHE[key] = codec
    return codec


def audio_codec_name(media_file: MediaFile) -> str:
    """Return the codec a Jellyfin client should believe a music file uses."""
    container = _container_name(media_file)
    raw = str((media_file.streams_json or {}).get("codec_name") or "").strip().lower()
    if raw == "alac" or raw.startswith("mp4a"):
        return "alac" if raw == "alac" else "aac"
    if container in {"m4a", "mp4", "m4b", "m4p"}:
        if raw == "aac":
            return "aac"
        probed = _probe_mp4_audio_codec(media_file)
        if probed:
            return probed
        bit_rate = media_file.bit_rate or 0
        return "alac" if bit_rate >= _ALAC_BITRATE_THRESHOLD else "aac"
    if raw in _KNOWN_AUDIO_CODECS:
        return raw
    codec_by_container = {
        "flac": "flac",
        "mp3": "mp3",
        "ogg": "vorbis",
        "opus": "opus",
        "wav": "pcm_s16le",
        "wv": "wavpack",
        "ape": "ape",
        "aac": "aac",
    }
    return codec_by_container.get(container) or raw or "aac"


def studio_id(network: str) -> str:
    """Return a stable UUID for a studio/network name (NameGuidPair requires one)."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"hearth:studio:{network}"))


def library_to_view_dto(library: Library, server_id: str) -> dict[str, Any]:
    """Convert a Hearth Library into a Jellyfin CollectionFolder view DTO."""
    return {
        "Name": library.name,
        "ServerId": server_id,
        "Id": library.id,
        # Android TV crashes with "Required value was null" when a user view
        # has no DisplayPreferencesId; real Jellyfin sends the compact ID.
        "DisplayPreferencesId": jellyfin_item_id(library.id),
        "Etag": library.id,
        "DateCreated": format_jf_datetime(library.created_at),
        "CanDelete": False,
        "CanDownload": False,
        "SortName": library.name.lower(),
        "Type": "CollectionFolder",
        "MediaType": "Unknown",
        "CollectionType": _LIBRARY_COLLECTION_TYPE.get(library.type, "movies"),
        "IsFolder": True,
        "ImageTags": {},
        "BackdropImageTags": [],
        "UserData": {
            "ItemId": library.id,
            "PlaybackPositionTicks": 0,
            "PlayCount": 0,
            "IsFavorite": False,
            "Played": False,
            "Key": library.id,
        },
    }


def _image_tags_for_item(images: list[ImageModel]) -> tuple[dict[str, str], list[str]]:
    image_tags: dict[str, str] = {}
    backdrop_tags: list[str] = []
    ordered = sorted(images, key=lambda img: (not img.is_primary, img.created_at))
    for img in ordered:
        jf_type = _IMAGE_KIND_MAP.get(img.kind)
        if jf_type is None:
            continue
        tag = img.id.replace("-", "")[:16]
        if jf_type == "Backdrop":
            backdrop_tags.append(tag)
        elif jf_type not in image_tags:
            image_tags[jf_type] = tag
    return image_tags, backdrop_tags


def _item_files(item: MediaItem) -> list[MediaFile]:
    if item.type == "episode" and item.episode and item.episode.file is not None:
        files = [item.episode.file]
    elif item.type == "track" and item.track and item.track.file is not None:
        files = [item.track.file]
    else:
        files = list(item.files)
    return [f for f in files if f.missing_since is None]


def _probe_from_file(media_file: MediaFile) -> ProbeResult:
    fallback_container = media_file.container or "mp4"
    try:
        data = {"container": fallback_container, **(media_file.streams_json or {})}
        return ProbeResult.model_validate(data)
    except Exception:
        return ProbeResult(container=fallback_container)


def build_media_sources(
    item: MediaItem,
    *,
    token: str | None = None,
    allow_transcoding: bool = True,
    external_ass: bool = False,
) -> list[dict[str, Any]]:
    """Build Jellyfin MediaSourceInfo entries from an item's registered MediaFiles."""
    sources: list[dict[str, Any]] = []
    files = _item_files(item)
    is_audio = item.type == "track"
    is_video = item.type in {"movie", "episode"}
    token_qs = f"&api_key={quote(token)}" if token else ""

    def stream_defaults(is_subtitle: bool = False) -> dict[str, Any]:
        # Required by Jellyfin's MediaStream DTO. Absent fields make the
        # Kotlin SDK fail deserialization before the client can render items.
        return {
            "IsInterlaced": False,
            "IsHearingImpaired": False,
            "IsOriginal": False,
            "IsTextSubtitleStream": is_subtitle,
            "SupportsExternalStream": is_subtitle,
            "AudioSpatialFormat": "None",
            "VideoRange": "Unknown",
            "VideoRangeType": "Unknown",
        }

    for media_file in files:
        probe = _probe_from_file(media_file)
        container = _container_name(media_file)
        duration_s = media_file.duration_seconds or item.runtime_seconds
        run_time_ticks = seconds_to_ticks(duration_s)

        streams: list[dict[str, Any]] = []
        for idx, stream in enumerate(probe.streams):
            stream_index = stream.index if stream.index is not None else idx
            if stream.codec_type == "video":
                streams.append(
                    {
                        **stream_defaults(),
                        "Codec": stream.codec_name or "h264",
                        "Language": stream.language,
                        "Title": stream.title,
                        "Index": stream_index,
                        "IsDefault": stream.is_default,
                        "IsForced": stream.is_forced,
                        "Type": "Video",
                        "Width": stream.width,
                        "Height": stream.height,
                        "BitRate": stream.bit_rate,
                        "VideoRange": "HDR" if stream.is_hdr else "SDR",
                        "VideoRangeType": "HDR10" if stream.is_hdr else "SDR",
                        "IsExternal": False,
                    }
                )
            elif stream.codec_type == "audio":
                streams.append(
                    {
                        **stream_defaults(),
                        "Codec": stream.codec_name or "aac",
                        "Language": stream.language,
                        "Title": stream.title,
                        "Index": stream_index,
                        "IsDefault": stream.is_default,
                        "IsForced": stream.is_forced,
                        "Type": "Audio",
                        "Channels": stream.channels or 2,
                        "SampleRate": stream.sample_rate,
                        "BitRate": stream.bit_rate,
                        "IsExternal": False,
                    }
                )
            elif stream.codec_type == "subtitle":
                sub_codec = (stream.codec_name or "subrip").lower()
                is_text_sub = sub_codec in {"subrip", "srt", "ass", "ssa", "webvtt", "vtt"}
                # Clients with a libass renderer (Android TV) declare ASS/SSA as
                # externally supported; serve the styled ASS instead of the
                # plain WebVTT conversion. The URL extension selects the
                # parser, so it must match the delivered format.
                sub_fmt = "ass" if external_ass and sub_codec in {"ass", "ssa"} else "vtt"
                streams.append(
                    {
                        **stream_defaults(is_subtitle=True),
                        "Codec": stream.codec_name or "subrip",
                        "Language": stream.language,
                        "Title": stream.title,
                        "Index": stream_index,
                        "IsDefault": stream.is_default,
                        "IsForced": stream.is_forced,
                        "Type": "Subtitle",
                        "IsExternal": False,
                        "DeliveryMethod": "External" if is_text_sub else "Embed",
                        "DeliveryUrl": (
                            f"/Videos/{item.id}/{media_file.id}/Subtitles/{stream_index}/0/"
                            f"Stream.{sub_fmt}?{token_qs.lstrip('&')}"
                        ).rstrip("?"),
                    }
                )

        # Include sidecar subtitles as external subtitle streams
        if is_video and media_file.sidecar_subtitles:
            next_idx = max((s["Index"] for s in streams), default=-1) + 1
            for sub_path in discover_subtitles(media_file.path):
                sub_id = encode_subtitle_id(media_file.id, sub_path.name)
                lang = subtitle_language(media_file.path, sub_path)
                sidecar_codec = sub_path.suffix.lstrip(".").lower() or "srt"
                sidecar_fmt = (
                    "ass"
                    if external_ass and sidecar_codec in {"ass", "ssa"}
                    else "vtt"
                )
                streams.append(
                    {
                        **stream_defaults(is_subtitle=True),
                        "Codec": sidecar_codec,
                        "Language": lang,
                        "Title": sub_path.stem,
                        "Index": next_idx,
                        "IsDefault": False,
                        "IsForced": False,
                        "Type": "Subtitle",
                        "IsExternal": True,
                        "DeliveryMethod": "External",
                        "DeliveryUrl": (
                            f"/Videos/{item.id}/{media_file.id}/Subtitles/{next_idx}/0/"
                            f"Stream.{sidecar_fmt}?subId={quote(sub_id)}{token_qs}"
                        ),
                    }
                )
                next_idx += 1

        # Music files are scanned with mutagen and carry no ffprobe stream
        # list, so synthesize the single audio stream a Jellyfin server
        # would report. Several clients assume at least one audio track.
        if is_audio and not any(s["Type"] == "Audio" for s in streams):
            streams.append(
                {
                    **stream_defaults(),
                    "Codec": audio_codec_name(media_file),
                    "Language": None,
                    "Title": None,
                    "Index": 0,
                    "IsDefault": True,
                    "IsForced": False,
                    "Type": "Audio",
                    "Channels": (media_file.streams_json or {}).get("channels") or 2,
                    "SampleRate": (media_file.streams_json or {}).get("sample_rate"),
                    "BitRate": media_file.bit_rate,
                    "IsExternal": False,
                }
            )

        if is_audio:
            direct_url = (
                f"/Audio/{item.id}/stream?Static=true&MediaSourceId={media_file.id}{token_qs}"
            )
            transcode_url = None
        else:
            direct_url = (
                f"/Videos/{item.id}/stream?Static=true&MediaSourceId={media_file.id}{token_qs}"
            )
            transcode_url = (
                f"/Videos/{item.id}/master.m3u8?MediaSourceId={media_file.id}{token_qs}"
                if allow_transcoding
                else None
            )

        # Embedded container attachments (fonts for ASS/SSA styling). Clients
        # such as Jellyfin Media Player fetch these to render the original
        # typeface instead of substituting a system font.
        media_attachments = [
            {
                "Codec": None,
                "CodecTag": None,
                "Comment": None,
                "Index": attachment.index,
                "FileName": attachment.filename,
                "MimeType": attachment.mime_type,
                "DeliveryUrl": (
                    f"/Videos/{item.id}/{media_file.id}/Attachments/{attachment.index}"
                    f"?{token_qs.lstrip('&')}"
                ).rstrip("?"),
            }
            for attachment in probe.all_attachments
        ]

        sources.append(
            {
                "Protocol": "File",
                "Id": media_file.id,
                "Path": media_file.path,
                "Type": "Default",
                "Container": container,
                "Size": media_file.size_bytes,
                "Name": media_file.version_label or Path(media_file.path).stem,
                "IsRemote": False,
                "RunTimeTicks": run_time_ticks,
                "SupportsTranscoding": bool(allow_transcoding and (is_video or is_audio)),
                "SupportsDirectStream": True,
                "SupportsDirectPlay": True,
                "IsInfiniteStream": False,
                "RequiresOpening": False,
                "RequiresClosing": False,
                "RequiresLooping": False,
                "SupportsProbing": True,
                "ReadAtNativeFramerate": False,
                "IgnoreDts": False,
                "IgnoreIndex": False,
                "GenPtsInput": False,
                "HasSegments": False,
                "MediaStreams": streams,
                "MediaAttachments": media_attachments,
                "Bitrate": media_file.bit_rate,
                "DefaultAudioStreamIndex": next(
                    (s["Index"] for s in streams if s["Type"] == "Audio" and s["IsDefault"]),
                    next((s["Index"] for s in streams if s["Type"] == "Audio"), None),
                ),
                "DirectStreamUrl": direct_url,
                "TranscodingUrl": transcode_url,
                # Required (non-null) by the Kotlin SDK model even when the
                # source cannot transcode; null fails deserialization.
                "TranscodingSubProtocol": "hls",
                "TranscodingContainer": "mp4" if transcode_url else None,
                "UseMostCompatibleTranscodingProfile": False,
            }
        )
    return sources


def user_data_dto(
    item_id: str,
    state: UserItemState | None,
    *,
    unplayed_count: int | None = None,
) -> dict[str, Any]:
    """Build a Jellyfin UserItemDataDto."""
    data: dict[str, Any] = {
        "ItemId": item_id,
        "PlaybackPositionTicks": ms_to_ticks(state.position_ms if state else 0),
        "PlayCount": state.play_count if state else 0,
        "IsFavorite": bool(state.favorite) if state else False,
        "Played": bool(state.played) if state else False,
        "Key": item_id,
    }
    if state and state.last_played_at:
        data["LastPlayedDate"] = format_jf_datetime(state.last_played_at)
    if unplayed_count is not None:
        data["UnplayedItemCount"] = unplayed_count
    return data


def media_item_to_dto(
    item: MediaItem,
    server_id: str,
    *,
    user_state: UserItemState | None = None,
    genres: list[str] | None = None,
    people: list[dict[str, Any]] | None = None,
    include_media_sources: bool = False,
    token: str | None = None,
    allow_transcoding: bool = True,
    unplayed_count: int | None = None,
    child_count: int | None = None,
) -> dict[str, Any]:
    """Convert a Hearth MediaItem into a Jellyfin BaseItemDto."""
    jf_type = _ITEM_TYPE_MAP.get(item.type, "Video")
    is_folder = item.type in {"series", "season", "artist", "album"}
    image_tags, backdrop_tags = _image_tags_for_item(list(item.images))

    files = _item_files(item)
    primary_file = files[0] if files else None
    runtime_seconds = item.runtime_seconds or (
        primary_file.duration_seconds if primary_file else None
    )
    if item.type == "track" and item.track and item.track.duration_seconds:
        runtime_seconds = item.track.duration_seconds

    # Finamp packs queue item IDs as raw 16-byte hex values. Tracks are the
    # only items it queues, so expose their UUIDs in Jellyfin's dashed-free form.
    dto_id = jellyfin_item_id(item.id) if item.type == "track" else item.id

    dto: dict[str, Any] = {
        "Name": item.title,
        "ServerId": server_id,
        "Id": dto_id,
        "Etag": item.id,
        "DateCreated": format_jf_datetime(item.added_at),
        "SortName": item.sort_title,
        "Type": jf_type,
        "MediaType": _MEDIA_TYPE_MAP.get(item.type, "Unknown"),
        "IsFolder": is_folder,
        "Overview": item.overview,
        "ProductionYear": item.year,
        "CommunityRating": item.rating,
        "OfficialRating": item.content_rating,
        "RunTimeTicks": seconds_to_ticks(runtime_seconds),
        "ParentId": item.library_id,
        "ImageTags": image_tags,
        "BackdropImageTags": backdrop_tags,
        "ProviderIds": {str(k).title(): str(v) for k, v in (item.provider_ids or {}).items()},
        "UserData": user_data_dto(dto_id, user_state, unplayed_count=unplayed_count),
        "CanDelete": False,
        "CanDownload": bool(files),
        # Jellyfin marks playable items without a file as Virtual so clients
        # show a "missing" prompt instead of crashing in the player.
        "LocationType": (
            "Virtual"
            if item.type in {"movie", "episode", "track", "book"} and not files
            else "FileSystem"
        ),
    }

    if genres is not None:
        dto["Genres"] = genres
    elif item.genres:
        dto["Genres"] = [g.name for g in item.genres]
    else:
        dto["Genres"] = []

    if people is not None:
        dto["People"] = people

    if child_count is not None:
        dto["ChildCount"] = child_count

    # Type-specific fields
    if item.type == "movie" and item.movie:
        dto["OriginalTitle"] = item.movie.original_title or item.title
        if item.movie.tagline:
            dto["Taglines"] = [item.movie.tagline]
        if item.movie.release_date:
            dto["PremiereDate"] = format_jf_premiere_date(item.movie.release_date)

    elif item.type == "series" and item.series:
        dto["OriginalTitle"] = item.series.original_title or item.title
        if item.series.status:
            status_norm = item.series.status.strip().lower()
            dto["Status"] = {
                "continuing": "Continuing",
                "returning series": "Continuing",
                "ended": "Ended",
                "canceled": "Ended",
                "cancelled": "Ended",
                "unreleased": "Unreleased",
                "upcoming": "Unreleased",
            }.get(status_norm, item.series.status)
        else:
            dto["Status"] = None
        if item.series.first_air_date:
            dto["PremiereDate"] = format_jf_premiere_date(item.series.first_air_date)
        if item.series.network:
            # NameGuidPair.Id is a required UUID in the Kotlin SDK; omitting
            # it makes the whole item query fail to deserialize.
            dto["Studios"] = [{"Name": item.series.network, "Id": studio_id(item.series.network)}]

    elif item.type == "season" and item.season:
        dto["IndexNumber"] = item.season.season_number
        dto["SeriesId"] = item.season.series_id
        dto["ParentId"] = item.season.series_id
        series_item = (
            item.season.series.item
            if item.season.series is not None and item.season.series.item is not None
            else None
        )
        if series_item is not None:
            dto["SeriesName"] = series_item.title
            series_tags, series_backdrops = _image_tags_for_item(list(series_item.images))
            if series_tags.get("Primary"):
                dto["SeriesPrimaryImageTag"] = series_tags["Primary"]
            if series_backdrops:
                dto["ParentBackdropItemId"] = series_item.id
                dto["ParentBackdropImageTags"] = series_backdrops
        if item.season.air_date:
            dto["PremiereDate"] = format_jf_premiere_date(item.season.air_date)

    elif item.type == "episode" and item.episode:
        dto["IndexNumber"] = item.episode.episode_number
        dto["ParentIndexNumber"] = item.episode.season_number
        dto["SeriesId"] = item.episode.series_id
        dto["SeasonId"] = item.episode.season_id
        dto["ParentId"] = item.episode.season_id or item.episode.series_id
        series_tags: dict[str, str] = {}
        series_backdrops: list[str] = []
        series_item = (
            item.episode.series.item
            if item.episode.series is not None and item.episode.series.item is not None
            else None
        )
        if series_item is not None:
            dto["SeriesName"] = series_item.title
            series_tags, series_backdrops = _image_tags_for_item(list(series_item.images))
            if series_tags.get("Primary"):
                dto["SeriesPrimaryImageTag"] = series_tags["Primary"]
            if series_backdrops:
                dto["ParentBackdropItemId"] = series_item.id
                dto["ParentBackdropImageTags"] = series_backdrops
        if item.episode.season and item.episode.season.item:
            season_item = item.episode.season.item
            dto["SeasonName"] = season_item.title
            season_tags, _ = _image_tags_for_item(list(season_item.images))
            thumb_tag = season_tags.get("Thumb") or series_tags.get("Thumb")
            # Clients render episode cards from a parent thumb. Hearth rarely has
            # one, so fall back to the series backdrop (served for Thumb
            # requests); otherwise the card is blank.
            if thumb_tag:
                dto["ParentThumbItemId"] = season_item.id
                dto["ParentThumbImageTag"] = thumb_tag
            elif series_item is not None and series_backdrops:
                dto["ParentThumbItemId"] = series_item.id
                dto["ParentThumbImageTag"] = series_backdrops[0]
            # Episodes rarely have their own thumbnail. Expose the series
            # backdrop as the item primary so clients that request the episode's
            # Primary image still render artwork (served by the image endpoint).
            if series_item is not None and "Primary" not in dto["ImageTags"]:
                fallback_tag = (
                    series_backdrops[0] if series_backdrops else series_tags.get("Primary")
                )
                if fallback_tag:
                    dto["ImageTags"]["Primary"] = fallback_tag
        if item.episode.air_date:
            dto["PremiereDate"] = format_jf_premiere_date(item.episode.air_date)

    elif item.type == "album" and item.album:
        dto["ParentId"] = item.album.artist_id or item.library_id
        if item.album.album_artist:
            dto["AlbumArtist"] = item.album.album_artist
            dto["AlbumArtists"] = [
                {"Name": item.album.album_artist, "Id": item.album.artist_id or item.id}
            ]
        elif item.album.artist and item.album.artist.item:
            dto["AlbumArtist"] = item.album.artist.item.title
            dto["AlbumArtists"] = [
                {"Name": item.album.artist.item.title, "Id": item.album.artist.item_id}
            ]
        if item.album.release_date:
            dto["PremiereDate"] = format_jf_premiere_date(item.album.release_date)

    elif item.type == "track" and item.track:
        dto["IndexNumber"] = item.track.track_number
        dto["ParentIndexNumber"] = item.track.disc_number
        dto["AlbumId"] = item.track.album_id
        dto["ParentId"] = item.track.album_id or item.library_id
        if item.track.album and item.track.album.item:
            dto["Album"] = item.track.album.item.title
            # Clients (Jamfish/Gelli) gate cover art on AlbumPrimaryImageTag:
            # null means "no album image" and they never request one, even
            # though the album item itself carries a Primary image.
            album_tags, _ = _image_tags_for_item(list(item.track.album.item.images))
            dto["AlbumPrimaryImageTag"] = album_tags.get("Primary")
        if item.track.artist and item.track.artist.item:
            dto["Artists"] = [item.track.artist.item.title]
            dto["ArtistItems"] = [
                {"Name": item.track.artist.item.title, "Id": item.track.artist.item_id}
            ]
            dto["AlbumArtist"] = item.track.artist.item.title

    if primary_file is not None:
        dto["Container"] = _container_name(primary_file)
        dto["Path"] = primary_file.path
        chapters = chapters_from_streams(primary_file.streams_json)
        if chapters:
            dto["Chapters"] = [
                {
                    "StartPositionTicks": seconds_to_ticks(ch.get("start_seconds")) or 0,
                    "Name": ch.get("title") or f"Chapter {i + 1}",
                    "ImageDateModified": format_jf_datetime(item.added_at)
                    or "1970-01-01T00:00:00.0000000Z",
                }
                for i, ch in enumerate(chapters)
            ]

    if include_media_sources and files:
        dto["MediaSources"] = build_media_sources(
            item, token=token, allow_transcoding=allow_transcoding
        )

    return dto
