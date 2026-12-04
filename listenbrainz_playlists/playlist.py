"""Cached playlist metadata snapshots, independent of track loading and resolution."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from time import time
from typing import TYPE_CHECKING

from mashumaro import DataClassDictMixin
from mashumaro.exceptions import MissingField
from music_assistant_models.errors import MediaNotFoundError

from .api_models import ListenBrainzPlaylist
from .parsers import parse_playlist

if TYPE_CHECKING:
    from music_assistant_models.media_items import Playlist

    from . import ListenBrainzPlaylistsProvider

CACHE_KEY = "weekly_playlist_metadata"
CACHE_RETENTION = 30 * 24 * 3600
WEEKLY_PATCHES = {"weekly-jams", "weekly-exploration"}


@dataclass(frozen=True, kw_only=True)
class PlaylistSnapshot(DataClassDictMixin):
    """The last successful metadata listing, including its source timestamps."""

    sources: tuple[ListenBrainzPlaylist, ...]


class PlaylistManager:
    """Own the metadata snapshot and its cache, without looking up recordings."""

    def __init__(self, provider: ListenBrainzPlaylistsProvider) -> None:
        """Initialize an empty snapshot for the owning provider."""
        self.provider = provider
        self._playlists: dict[str, Playlist] = {}
        self._snapshot: PlaylistSnapshot | None = None

    @property
    def needs_refresh(self) -> bool:
        """Refresh when there are no weekly playlists or their source expiration has passed."""
        if self._snapshot is None:
            return True
        sources = [
            source for source in self._snapshot.sources if source.source_patch in WEEKLY_PATCHES
        ]
        if not sources:
            return True
        now = time()
        for source in sources:
            if not source.expires_at:
                return True
            try:
                expiration = datetime.fromisoformat(source.expires_at)
            except ValueError:
                return True
            if expiration.tzinfo is None or expiration.timestamp() <= now:
                return True
        return False

    async def initialize(self) -> None:
        """Restore metadata immediately, fetching only when no snapshot is available."""
        cached = await self.provider.mass.cache.get(
            CACHE_KEY, provider=self.provider.instance_id, checksum=self.provider.username
        )
        if cached is not None:
            try:
                snapshot = PlaylistSnapshot.from_dict(cached)
                playlists = self._parse_playlists(snapshot)
            except MissingField, TypeError, ValueError, AttributeError:
                self.provider.logger.warning("Ignoring invalid cached playlist metadata")
            else:
                self._playlists = playlists
                self._snapshot = snapshot
                self.provider.logger.debug("Restored %s cached weekly playlists", len(playlists))
                return
        await self.refresh()

    def _parse_playlists(self, snapshot: PlaylistSnapshot) -> dict[str, Playlist]:
        """Apply the same source filter to cached and freshly fetched metadata."""
        return {
            source.playlist_id: parse_playlist(source, self.provider.instance_id)
            for source in snapshot.sources
            if source.source_patch in WEEKLY_PATCHES
        }

    async def refresh(self) -> None:
        """Refresh stale metadata, persisting a complete replacement before publishing it."""
        if not self.needs_refresh:
            return
        sources = await self.provider.api.get_createdfor_playlists(self.provider.username)
        snapshot = PlaylistSnapshot(
            sources=tuple(source for source in sources if source.source_patch in WEEKLY_PATCHES),
        )
        playlists = self._parse_playlists(snapshot)
        await self.provider.mass.cache.set(
            CACHE_KEY,
            snapshot.to_dict(),
            provider=self.provider.instance_id,
            checksum=self.provider.username,
            expiration=CACHE_RETENTION,
        )
        self._playlists = playlists
        self._snapshot = snapshot
        self.provider.logger.debug("Loaded %s weekly playlists", len(playlists))

    async def browse(self, path: str) -> list[Playlist]:
        """Return the current snapshot without I/O."""
        if path != f"{self.provider.instance_id}://":
            return []
        return list(self._playlists.values())

    async def get_playlist(self, playlist_id: str) -> Playlist:
        """Return published metadata, or report a missing playlist."""
        if playlist := self._playlists.get(playlist_id):
            return playlist
        raise MediaNotFoundError(f"Playlist {playlist_id} not found")
