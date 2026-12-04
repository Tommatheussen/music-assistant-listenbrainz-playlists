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
class PlaylistSnapshot(DataClassDictMixin):
    """Known playlist IDs with their latest source metadata."""

    sources: tuple[ListenBrainzPlaylist, ...]


@dataclass(frozen=True, kw_only=True)
class PlaylistState:
    """One playlist's source data and published metadata and tracks."""

    source: ListenBrainzPlaylist
    playlist: Playlist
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
    """Discover playlists once and maintain each supported playlist independently."""

    def __init__(self, provider: ListenBrainzPlaylistsProvider) -> None:
        """Initialize an empty collection for the owning provider."""
        self.provider = provider
        self._states: dict[str, PlaylistState] = {}
        self._snapshot: PlaylistSnapshot | None = None

    @property
    def needs_refresh(self) -> bool:
        """Report whether any known supported playlist has expired."""
        return self._snapshot is None or any(state.needs_refresh for state in self._states.values())

    async def initialize(self) -> None:
        """Restore known playlists or discover them on a cache miss, without detail requests."""
        cached = await self.provider.mass.cache.get(
            CACHE_KEY, provider=self.provider.instance_id, checksum=self.provider.username
        )
        if cached is not None:
            try:
                snapshot = PlaylistSnapshot.from_dict(cached)
                states = self._create_states(snapshot)
            except MissingField, TypeError, ValueError, AttributeError:
                self.provider.logger.warning("Ignoring invalid cached playlist metadata")
            else:
                self._states = states
                self._snapshot = snapshot
                self.provider.logger.debug("Restored %s cached weekly playlists", len(states))
                return
        await self._fetch_initial_playlists()

    async def _fetch_initial_playlists(self) -> None:
        """Fetch, persist and publish the initial playlist listing."""
        sources = await self.provider.api.get_createdfor_playlists(self.provider.username)
        snapshot = PlaylistSnapshot(sources=tuple(sources))
        states = self._create_states(snapshot)
        await self._store_snapshot(snapshot)
        self._states = states
        self._snapshot = snapshot
        self.provider.logger.debug("Discovered %s weekly playlists", len(states))

    def _create_states(self, snapshot: PlaylistSnapshot) -> dict[str, PlaylistState]:
        """Select supported playlists from the complete discovery listing."""
        return {
            source.playlist_id: self._create_state(source)
            for source in snapshot.sources
            if source.source_patch in WEEKLY_PATCHES
        }

    def _create_state(self, source: ListenBrainzPlaylist) -> PlaylistState:
        """Convert one source playlist and its ordered recordings without resolving them."""
        tracks = tuple(
            parse_track(recording, self.provider.instance_id) for recording in source.tracks or ()
        )
        for position, track in enumerate(tracks, 1):
            track.position = position
        return PlaylistState(
            source=source,
            playlist=parse_playlist(source, self.provider.instance_id),
            tracks=tracks,
        )

    async def _store_snapshot(self, snapshot: PlaylistSnapshot) -> None:
        """Persist known IDs and their current metadata under the configured username."""
        await self.provider.mass.cache.set(
            CACHE_KEY,
            snapshot.to_dict(),
            provider=self.provider.instance_id,
            checksum=self.provider.username,
            expiration=CACHE_RETENTION,
        )

    async def refresh(self) -> None:
        """Populate unfetched or expired known playlists without repeating discovery."""
        for state in tuple(self._states.values()):
            if state.needs_refresh:
                await self._refresh_playlist(state)

    async def _refresh_playlist(self, state: PlaylistState) -> None:
        """Persist and publish one replacement, leaving every other playlist untouched."""
        playlist_id = state.source.playlist_id
        source = await self.provider.api.get_playlist(playlist_id, include_tracks=True)
        if source.playlist_id != playlist_id or source.source_patch not in WEEKLY_PATCHES:
            raise InvalidDataError("Unexpected playlist metadata returned by ListenBrainz")
        if source.tracks is None:
            raise InvalidDataError("ListenBrainz playlist details did not include recordings")
        replacement = self._create_state(source)
        assert self._snapshot is not None
        snapshot = PlaylistSnapshot(
            sources=tuple(
                source if entry.playlist_id == playlist_id else entry
                for entry in self._snapshot.sources
            )
        )
        await self._store_snapshot(snapshot)
        self._states[playlist_id] = replacement
        self._snapshot = snapshot
        self.provider.logger.debug("Refreshed playlist %s", playlist_id)

    async def browse(self, path: str) -> list[Playlist]:
        """Return current playlist metadata without I/O."""
        if path != f"{self.provider.instance_id}://":
            return []
        return [state.playlist for state in self._states.values()]

    async def get_playlist(self, playlist_id: str) -> Playlist:
        """Return published metadata, or report a missing playlist."""
        if state := self._states.get(playlist_id):
            return state.playlist
        raise MediaNotFoundError(f"Playlist {playlist_id} not found")

    async def get_artist(self, artist_id: str) -> Artist:
        """Return a source-owned credit already present in the published tracks."""
        for state in self._states.values():
            for track in state.tracks:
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
        if (state := self._states.get(playlist_id)) is None:
            raise MediaNotFoundError(f"Playlist {playlist_id} not found")
        if page != 0:
            return []

        lookup = self.provider.mass.music.tracks.get_item_by_external_id
        resolved: dict[str, Track | None] = {}
        tracks: list[Track] = []
        for track in state.tracks:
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
