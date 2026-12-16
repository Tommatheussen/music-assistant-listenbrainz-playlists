"""Typed, immutable projections of ListenBrainz JSPF responses."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from music_assistant.providers.coverartarchive import CAA_BASE_URL

PLAYLIST_EXTENSION = "https://musicbrainz.org/doc/jspf#playlist"
TRACK_EXTENSION = "https://musicbrainz.org/doc/jspf#track"


def _object(value: Any) -> dict[str, Any]:
    """Require a JSON object."""
    if not isinstance(value, dict):
        raise ValueError("Expected a JSPF object")  # noqa: TRY004 - invalid remote response
    return value


def _optional_object(value: Any) -> dict[str, Any]:
    """Treat omitted or null optional extensions as empty objects."""
    return {} if value is None else _object(value)


def _text(value: Any) -> str | None:
    """Require a string when optional text is present."""
    if value is not None and not isinstance(value, str):
        raise ValueError("Expected JSPF text or null")
    return value


def _mbid(value: Any, prefix: str) -> str:
    """Extract a UUID from the expected JSPF identifier URI without rewriting it."""
    if not isinstance(value, str) or not value.startswith(prefix):
        raise ValueError("Invalid JSPF identifier URI")
    identifier = value.removeprefix(prefix)
    if str(UUID(identifier)) != identifier.lower():
        raise ValueError("Expected a hyphenated UUID in the JSPF identifier")
    return identifier


def _cover_art_url(metadata: dict[str, Any]) -> str | None:
    """Use the release explicitly named for the cover, not the recording's release."""
    release_id = metadata.get("caa_release_mbid")
    image_id = metadata.get("caa_id")
    if not isinstance(release_id, str) or type(image_id) is not int or image_id <= 0:
        return None
    try:
        canonical_release_id = str(UUID(release_id))
    except ValueError:
        return None
    if canonical_release_id != release_id.lower():
        return None
    return f"{CAA_BASE_URL}/release/{canonical_release_id}/{image_id}-500.jpg"


@dataclass(frozen=True, kw_only=True)
class ListenBrainzArtist:
    """An artist credit, including its source name and join phrase."""

    artist_mbid: str | None
    name: str | None
    join_phrase: str | None

    @classmethod
    def from_jspf(cls, raw: dict[str, Any]) -> ListenBrainzArtist:
        """Decode an artist from the track's additional metadata."""
        raw = _object(raw)
        return cls(
            artist_mbid=_text(raw.get("artist_mbid")),
            name=_text(raw.get("artist_credit_name")),
            join_phrase=_text(raw.get("join_phrase")),
        )


@dataclass(frozen=True, kw_only=True)
class ListenBrainzTrack:
    """A recording with optional display metadata; duration remains in milliseconds."""

    recording_mbid: str
    title: str | None
    creator: str | None
    album: str | None
    duration_ms: int | None
    artists: tuple[ListenBrainzArtist, ...]
    cover_url: str | None = None

    @classmethod
    def from_jspf(cls, raw: dict[str, Any]) -> ListenBrainzTrack:
        """Decode one recording and flatten its artist credits."""
        raw = _object(raw)
        identifiers = raw.get("identifier")
        if not isinstance(identifiers, list) or not identifiers:
            raise ValueError("Expected recording identifier URIs")
        recording_mbid = _mbid(identifiers[0], "https://musicbrainz.org/recording/")
        extension = _optional_object(_optional_object(raw.get("extension")).get(TRACK_EXTENSION))
        metadata = _optional_object(extension.get("additional_metadata"))
        artists = metadata.get("artists")
        if artists is None:
            artists = []
        if not isinstance(artists, list):
            raise ValueError("Expected an artist credit array")  # noqa: TRY004 - invalid remote response
        duration = raw.get("duration")
        if duration is not None and (type(duration) is not int or duration < 0):
            raise ValueError("Expected a non-negative duration in milliseconds")
        return cls(
            recording_mbid=recording_mbid,
            title=_text(raw.get("title")),
            creator=_text(raw.get("creator")),
            album=_text(raw.get("album")),
            duration_ms=duration,
            artists=tuple(ListenBrainzArtist.from_jspf(artist) for artist in artists),
            cover_url=_cover_art_url(metadata),
        )


@dataclass(frozen=True, kw_only=True)
class ListenBrainzPlaylist:
    """Playlist metadata with None tracks until recordings have been fetched."""

    playlist_id: str
    title: str | None
    annotation: str | None
    creator: str | None
    date: str | None
    created_for: str | None
    source_patch: str | None
    last_modified_at: str | None
    expires_at: str | None
    tracks: tuple[ListenBrainzTrack, ...] | None

    @classmethod
    def from_jspf(cls, raw: dict[str, Any], *, include_tracks: bool = True) -> ListenBrainzPlaylist:
        """
        Decode playlist metadata and optionally recordings.

        Listing endpoints emit empty track arrays even when recordings exist.
        Preserve their unfetched state by passing include_tracks=False.
        Annotation HTML and timestamp strings are retained as supplied by the API.
        """
        raw = _object(raw)
        playlist_id = _mbid(raw.get("identifier"), "https://listenbrainz.org/playlist/")
        extension = _optional_object(_optional_object(raw.get("extension")).get(PLAYLIST_EXTENSION))
        metadata = _optional_object(extension.get("additional_metadata"))
        algorithm = _optional_object(metadata.get("algorithm_metadata"))
        tracks = None
        if include_tracks and (raw_tracks := raw.get("track")) is not None:
            if not isinstance(raw_tracks, list):
                raise ValueError("Expected a playlist track array")
            tracks = tuple(ListenBrainzTrack.from_jspf(track) for track in raw_tracks)
        return cls(
            playlist_id=playlist_id,
            title=_text(raw.get("title")),
            annotation=_text(raw.get("annotation")),
            creator=_text(raw.get("creator")),
            date=_text(raw.get("date")),
            created_for=_text(extension.get("created_for")),
            source_patch=_text(algorithm.get("source_patch")),
            last_modified_at=_text(extension.get("last_modified_at")),
            expires_at=_text(metadata.get("expires_at")),
            tracks=tracks,
        )


def _pagination_integer(raw: dict[str, Any], field: str) -> int:
    """Require a non-negative pagination integer without coercing booleans or strings."""
    value = raw.get(field)
    if type(value) is not int or value < 0:
        raise ValueError(f"Expected a non-negative integer for {field}")
    return value


@dataclass(frozen=True, kw_only=True)
class ListenBrainzPlaylistPage:
    """One metadata page returned by the created-for playlist endpoint."""

    playlists: tuple[ListenBrainzPlaylist, ...]
    count: int
    offset: int
    playlist_count: int

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ListenBrainzPlaylistPage:
        """Decode the response envelope and its nested playlist metadata."""
        raw = _object(raw)
        entries = raw.get("playlists")
        if not isinstance(entries, list):
            raise ValueError("Expected a playlists array")  # noqa: TRY004 - invalid remote response
        return cls(
            playlists=tuple(
                ListenBrainzPlaylist.from_jspf(
                    _object(_object(entry).get("playlist")), include_tracks=False
                )
                for entry in entries
            ),
            count=_pagination_integer(raw, "count"),
            offset=_pagination_integer(raw, "offset"),
            playlist_count=_pagination_integer(raw, "playlist_count"),
        )
