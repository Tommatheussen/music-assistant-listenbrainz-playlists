"""Cached playlist discovery and per-playlist refresh."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from time import time
from typing import TYPE_CHECKING

from aiohttp import ClientError
from mashumaro import DataClassDictMixin
from mashumaro.exceptions import MissingField
from music_assistant_models.enums import ExternalID
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import Artist

from .api_models import ListenBrainzPlaylist
from .parsers import parse_playlist, parse_track

if TYPE_CHECKING:
    from music_assistant_models.media_items import Playlist, Track

    from . import ListenBrainzPlaylistsProvider

CACHE_KEY = "weekly_playlist_metadata"
CACHE_RETENTION = 30 * 24 * 3600
WEEKLY_PATCHES = {"weekly-jams", "weekly-exploration"}


@dataclass(frozen=True, kw_only=True)
class ListenBrainzPlaylistCollection(DataClassDictMixin):
    """Cached ListenBrainz playlist metadata and fetched recordings."""

    sources: tuple[ListenBrainzPlaylist, ...]


@dataclass(frozen=True, kw_only=True)
class ManagedPlaylist:
    """One playlist's source data and published metadata and tracks."""

    source: ListenBrainzPlaylist
    media_item: Playlist
    tracks: tuple[Track, ...]

    @property
    def needs_refresh(self) -> bool:
        """Fetch missing recordings, otherwise refresh only after source expiration."""
        if self.source.tracks is None or not self.source.expires_at:
            return True
        try:
            expiration = datetime.fromisoformat(self.source.expires_at)
        except ValueError:
            return True
        return expiration.tzinfo is None or expiration.timestamp() <= time()


class PlaylistManager:
    """Discover weekly playlists and retain previously loaded playlists."""

    def __init__(self, provider: ListenBrainzPlaylistsProvider) -> None:
        """Initialize an empty collection for the owning provider."""
        self.provider = provider
        self._playlists: dict[str, ManagedPlaylist] = {}
        self._source_playlists: ListenBrainzPlaylistCollection | None = None

    @property
    def needs_refresh(self) -> bool:
        """Report whether any known supported playlist has expired."""
        return self._source_playlists is None or any(
            playlist.needs_refresh for playlist in self._playlists.values()
        )

    async def initialize(self) -> None:
        """Restore known playlists or discover them on a cache miss, without detail requests."""
        cached = await self.provider.mass.cache.get(
            CACHE_KEY, provider=self.provider.instance_id, checksum=self.provider.username
        )
        if cached is not None:
            try:
                snapshot = ListenBrainzPlaylistCollection.from_dict(cached)
                playlists = self._build_playlists(snapshot)
            except MissingField, TypeError, ValueError, AttributeError:
                self.provider.logger.warning("Ignoring invalid cached playlist metadata")
            else:
                self._playlists = playlists
                self._source_playlists = snapshot
                self.provider.logger.debug("Restored %s cached weekly playlists", len(playlists))
                return
        await self._discover_playlists()

    def _build_playlists(
        self, snapshot: ListenBrainzPlaylistCollection
    ) -> dict[str, ManagedPlaylist]:
        """Select supported playlists from the complete discovery listing."""
        return {
            source.playlist_id: self._build_playlist(source)
            for source in snapshot.sources
            if source.source_patch in WEEKLY_PATCHES
        }

    def _build_playlist(self, source: ListenBrainzPlaylist) -> ManagedPlaylist:
        """Convert one source playlist and its ordered recordings without resolving them."""
        tracks = tuple(
            parse_track(recording, self.provider.instance_id) for recording in source.tracks or ()
        )
        for position, track in enumerate(tracks, 1):
            track.position = position
        return ManagedPlaylist(
            source=source,
            media_item=parse_playlist(source, self.provider.instance_id),
            tracks=tracks,
        )

    async def _store_source_playlist_snapshot(
        self, snapshot: ListenBrainzPlaylistCollection
    ) -> None:
        """Persist known IDs and their current metadata under the configured username."""
        await self.provider.mass.cache.set(
            CACHE_KEY,
            snapshot.to_dict(),
            provider=self.provider.instance_id,
            checksum=self.provider.username,
            expiration=CACHE_RETENTION,
        )

    async def refresh(self) -> None:
        """Discover new playlists and refresh only playlists still listed by ListenBrainz."""
        listed_ids = await self._discover_playlists()
        for playlist_id, playlist in tuple(self._playlists.items()):
            if playlist_id in listed_ids and playlist.needs_refresh:
                await self._refresh_playlist(playlist)

    async def _discover_playlists(self) -> set[str]:
        """Add newly listed playlists and return the supported IDs currently listed."""
        sources = await self.provider.api.get_createdfor_playlists(self.provider.username)
        listed_playlists = {
            source.playlist_id: source
            for source in sources
            if source.source_patch in WEEKLY_PATCHES
        }
        new_sources = {
            playlist_id: source
            for playlist_id, source in listed_playlists.items()
            if playlist_id not in self._playlists
        }
        if self._source_playlists is None:
            source_playlists = tuple(listed_playlists.values())
        elif new_sources:
            merged = {source.playlist_id: source for source in self._source_playlists.sources}
            merged.update(new_sources)
            source_playlists = tuple(merged.values())
        else:
            return set(listed_playlists)

        snapshot = ListenBrainzPlaylistCollection(sources=source_playlists)
        new_playlists = {
            playlist_id: self._build_playlist(source) for playlist_id, source in new_sources.items()
        }
        await self._store_source_playlist_snapshot(snapshot)
        self._playlists.update(new_playlists)
        self._source_playlists = snapshot
        self.provider.logger.debug("Discovered %s weekly playlists", len(new_playlists))
        return set(listed_playlists)

    async def _refresh_playlist(self, playlist: ManagedPlaylist) -> None:
        """Persist and publish one replacement, leaving every other playlist untouched."""
        playlist_id = playlist.source.playlist_id
        source = await self.provider.api.get_playlist(playlist_id, include_tracks=True)
        if source.playlist_id != playlist_id or source.source_patch not in WEEKLY_PATCHES:
            raise InvalidDataError("Unexpected playlist metadata returned by ListenBrainz")
        if source.tracks is None:
            raise InvalidDataError("ListenBrainz playlist details did not include recordings")
        refreshed_playlist = self._build_playlist(source)
        assert self._source_playlists is not None
        snapshot = ListenBrainzPlaylistCollection(
            sources=tuple(
                source if entry.playlist_id == playlist_id else entry
                for entry in self._source_playlists.sources
            )
        )
        await self._store_source_playlist_snapshot(snapshot)
        self._playlists[playlist_id] = refreshed_playlist
        self._source_playlists = snapshot
        self.provider.logger.debug("Refreshed playlist %s", playlist_id)

    async def browse(self, path: str) -> list[Playlist]:
        """Return current playlist metadata without I/O."""
        if path != f"{self.provider.instance_id}://":
            return []
        return [playlist.media_item for playlist in self._playlists.values()]

    async def get_playlist(self, playlist_id: str) -> Playlist:
        """Return published metadata, or report a missing playlist."""
        if playlist := self._playlists.get(playlist_id):
            return playlist.media_item
        raise MediaNotFoundError(f"Playlist {playlist_id} not found")

    async def get_artist(self, artist_id: str) -> Artist:
        """Return a source-owned credit already present in the published tracks."""
        for playlist in self._playlists.values():
            for track in playlist.tracks:
                for artist in track.artists:
                    if (
                        isinstance(artist, Artist)
                        and artist.provider == self.provider.instance_id
                        and artist.item_id == artist_id
                    ):
                        return artist
        raise MediaNotFoundError(f"Artist {artist_id} not found")

    async def get_playlist_tracks(self, playlist_id: str, page: int = 0) -> list[Track]:
        """Resolve tracks for the requesting user, retaining unresolved entries."""
        if (playlist := self._playlists.get(playlist_id)) is None:
            raise MediaNotFoundError(f"Playlist {playlist_id} not found")
        if page != 0:
            return []

        lookup = self.provider.mass.music.tracks.get_item_by_external_id
        resolved: dict[str, Track | None] = {}
        tracks: list[Track] = []
        for track in playlist.tracks:
            recording_id = track.mbid
            if not recording_id:
                tracks.append(track)
                continue
            # Keep results local to this listing: another user may see different sources.
            if recording_id not in resolved:
                try:
                    resolved[recording_id] = await lookup(recording_id, ExternalID.MB_RECORDING)
                except (MusicAssistantError, ClientError, TimeoutError) as err:
                    self.provider.logger.debug(
                        "Could not resolve recording %s: %s", recording_id, type(err).__name__
                    )
                    resolved[recording_id] = None
            match = resolved[recording_id]
            tracks.append(replace(match, position=track.position) if match else track)
        return tracks
