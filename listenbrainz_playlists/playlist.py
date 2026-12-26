"""Cached playlist discovery and per-playlist refresh."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from time import time
from typing import TYPE_CHECKING, cast

from aiohttp import ClientError
from mashumaro import DataClassDictMixin
from mashumaro.exceptions import MissingField
from music_assistant_models.enums import ExternalID
from music_assistant_models.errors import InvalidDataError, MediaNotFoundError, MusicAssistantError
from music_assistant_models.media_items import Artist, Playlist, ProviderMapping

from .api_models import ListenBrainzPlaylist
from .const import (
    CACHE_KEY,
    CACHE_RETENTION,
    JAMS_AND_EXPLORATIONS_PATCHES,
    PLAYLIST_REFERENCES,
)
from .parsers import parse_playlist, parse_track

if TYPE_CHECKING:
    from logging import Logger

    from music_assistant_models.media_items import Track

    from music_assistant.providers.musicbrainz import MusicbrainzProvider

    from . import ListenBrainzPlaylistsProvider
    from .config import PlaylistOptions


def _is_yearly_source_patch(source_patch: str | None) -> bool:
    """Recognize yearly playlists independently of their display titles."""
    return bool(
        source_patch
        and re.fullmatch(r"(?:top-discoveries|top-missed-recordings)-of-[0-9]{4}", source_patch)
    )


def _playlist_creation_date(playlist: ManagedPlaylist) -> datetime:
    """Return a sortable source creation date, putting unknown dates last."""
    try:
        date = datetime.fromisoformat(playlist.source.date or "")
    except ValueError:
        return datetime.min.replace(tzinfo=UTC)
    return date if date.tzinfo is not None else date.replace(tzinfo=UTC)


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

    def needs_refresh(self, listed_last_modified_at: str | None) -> bool:
        """
        Check whether recordings are missing, expired, or out of date.

        :param listed_last_modified_at: Modification timestamp from the current listing.
        """
        if self.source.tracks is None:
            return True
        # Yearly playlists are not expected to change once generated.
        if _is_yearly_source_patch(self.source.source_patch):
            return False
        if self.source.source_patch not in JAMS_AND_EXPLORATIONS_PATCHES:
            return (
                not listed_last_modified_at
                or listed_last_modified_at != self.source.last_modified_at
            )
        if not self.source.expires_at:
            return True
        try:
            expiration = datetime.fromisoformat(self.source.expires_at)
        except ValueError:
            return True
        return expiration.tzinfo is None or expiration.timestamp() <= time()


class PlaylistManager:
    """Discover enabled playlists and apply the configured retention policy."""

    def __init__(self, provider: ListenBrainzPlaylistsProvider, options: PlaylistOptions) -> None:
        """Initialize an empty collection with the owning provider's option snapshot."""
        self.provider = provider
        self.options = options
        self._playlists: dict[str, ManagedPlaylist] = {}
        self._source_playlists: ListenBrainzPlaylistCollection | None = None

    @property
    def logger(self) -> Logger:
        """Return the owning provider's logger."""
        return self.provider.logger

    async def initialize(self) -> None:
        """Restore known playlists or discover them on a cache miss, without detail requests."""
        self.logger.debug("Loading cached playlist collection")
        cached = await self.provider.mass.cache.get(
            CACHE_KEY, provider=self.provider.instance_id, checksum=self.provider.username
        )
        if cached is not None:
            try:
                snapshot = ListenBrainzPlaylistCollection.from_dict(cached)
                playlists = self._build_playlists(snapshot)
            except MissingField, TypeError, ValueError, AttributeError:
                self.logger.warning("Ignoring invalid cached playlist metadata")
            else:
                self._playlists = playlists
                self._source_playlists = snapshot
                self.logger.debug("Restored %s cached playlists", len(playlists))
                return
        self.logger.debug("No usable cached playlist collection; discovering playlists")
        await self._discover_playlists()

    def _build_playlists(
        self, snapshot: ListenBrainzPlaylistCollection
    ) -> dict[str, ManagedPlaylist]:
        """Select supported playlists from the complete discovery listing."""
        return {
            source.playlist_id: self._build_playlist(source)
            for source in snapshot.sources
            if self._is_enabled_playlist(source)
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
        """Persist known IDs and metadata under the resolved username."""
        await self.provider.mass.cache.set(
            CACHE_KEY,
            snapshot.to_dict(),
            provider=self.provider.instance_id,
            checksum=self.provider.username,
            expiration=CACHE_RETENTION,
        )

    async def refresh(self) -> None:
        """Discover new playlists and refresh only playlists still listed by ListenBrainz."""
        self.logger.debug("Starting playlist refresh (%s known)", len(self._playlists))
        listed_playlists = await self._discover_playlists()
        refreshed = 0
        recording_ids: list[str] = []
        for playlist_id, listed_source in listed_playlists.items():
            playlist = self._playlists[playlist_id]
            if not playlist.needs_refresh(listed_source.last_modified_at):
                self.logger.debug("Reusing cached recordings for playlist %s", playlist_id)
            else:
                self.logger.debug(
                    "Fetching playlist %s (recordings loaded=%s, cached expires_at=%s, "
                    "cached last_modified_at=%s, listed last_modified_at=%s)",
                    playlist_id,
                    playlist.source.tracks is not None,
                    playlist.source.expires_at,
                    playlist.source.last_modified_at,
                    listed_source.last_modified_at,
                )
                if not await self._refresh_playlist(playlist):
                    continue
                refreshed += 1
                if playlist.source.source_patch in JAMS_AND_EXPLORATIONS_PATCHES:
                    recording_ids.extend(
                        track.mbid for track in self._playlists[playlist_id].tracks if track.mbid
                    )

        self.logger.debug(
            "Playlist refresh complete: %s refreshed, %s available in Browse",
            refreshed,
            len(self._playlists),
        )
        await self._warm_musicbrainz_cache(recording_ids)

    async def _warm_musicbrainz_cache(self, recording_ids: list[str]) -> None:
        """Prepare shared recording metadata without resolving any music providers."""
        if not recording_ids:
            return
        musicbrainz = cast(
            "MusicbrainzProvider | None", self.provider.mass.get_provider("musicbrainz")
        )
        if musicbrainz is None:
            return
        unique_ids = tuple(dict.fromkeys(recording_ids))
        batch_lookup = getattr(
            self.provider.mass.music.tracks, "get_library_items_by_external_id_batch", None
        )
        # A library hit only skips prefetching; matching remains on demand for each user.
        library_matches = (
            await batch_lookup(ExternalID.MB_RECORDING, unique_ids) if batch_lookup else {}
        )
        for recording_id in unique_ids:
            if recording_id in library_matches:
                continue
            try:
                await musicbrainz.get_recording_details(recording_id)
            except InvalidDataError:
                self.logger.debug("Skipping invalid MusicBrainz recording %s", recording_id)
            except (MusicAssistantError, ClientError, TimeoutError) as err:
                self.logger.debug("Stopping MusicBrainz cache warm-up: %s", type(err).__name__)
                break

    async def _discover_playlists(self) -> dict[str, ListenBrainzPlaylist]:
        """Reconcile membership and return current listing metadata by ID."""
        sources = await self.provider.api.get_createdfor_playlists(self.provider.username)
        if self.options.your_playlists:
            sources.extend(await self.provider.api.get_user_playlists(self.provider.username))
        listed_playlists = self._filter_playlists(sources)
        new_sources = {
            playlist_id: source
            for playlist_id, source in listed_playlists.items()
            if playlist_id not in self._playlists
        }
        self.logger.debug(
            "Playlist discovery: %s returned, %s enabled, %s new",
            len(sources),
            len(listed_playlists),
            len(new_sources),
        )
        removed_ids = (
            set() if self.options.keep_old_playlists else self._playlists.keys() - listed_playlists
        )
        if self._source_playlists is not None and not new_sources and not removed_ids:
            return listed_playlists

        playlists = {
            playlist_id: playlist
            for playlist_id, playlist in self._playlists.items()
            if playlist_id not in removed_ids
        }
        playlists.update(
            (playlist_id, self._build_playlist(source))
            for playlist_id, source in new_sources.items()
        )
        snapshot = ListenBrainzPlaylistCollection(
            sources=tuple(playlist.source for playlist in playlists.values())
        )
        await self._store_source_playlist_snapshot(snapshot)
        self._playlists = playlists
        self._source_playlists = snapshot
        self.logger.debug(
            "Updated Browse playlist collection: %s added, %s removed",
            len(new_sources),
            len(removed_ids),
        )
        return listed_playlists

    def _is_enabled_playlist(self, source: ListenBrainzPlaylist) -> bool:
        """Apply the same category selection to discovery, restore and detail responses."""
        if source.creator == self.provider.username:
            return self.options.your_playlists
        return (
            self.options.jams_and_explorations
            and source.source_patch in JAMS_AND_EXPLORATIONS_PATCHES
        ) or (self.options.yearly_playlists and _is_yearly_source_patch(source.source_patch))

    def _filter_playlists(
        self, sources: list[ListenBrainzPlaylist]
    ) -> dict[str, ListenBrainzPlaylist]:
        """Return matching playlists keyed by ID."""
        return {
            source.playlist_id: source for source in sources if self._is_enabled_playlist(source)
        }

    async def _refresh_playlist(self, playlist: ManagedPlaylist) -> bool:
        """Publish a replacement, or return False if this playlist's details can't be used."""
        playlist_id = playlist.source.playlist_id
        try:
            source = await self.provider.api.get_playlist(playlist_id, include_tracks=True)
        except (InvalidDataError, MediaNotFoundError) as err:
            self.logger.warning("Skipping ListenBrainz playlist %s: %s", playlist_id, err)
            return False
        if source.playlist_id != playlist_id or not self._is_enabled_playlist(source):
            self.logger.warning(
                "Skipping ListenBrainz playlist %s: unexpected metadata", playlist_id
            )
            return False
        if source.tracks is None:
            self.logger.warning(
                "Skipping ListenBrainz playlist %s: missing recordings", playlist_id
            )
            return False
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
        self.logger.debug(
            "Persisted and published playlist %s: %s recordings (expires_at=%s, last_modified_at=%s)",
            playlist_id,
            len(refreshed_playlist.tracks),
            source.expires_at,
            source.last_modified_at,
        )
        return True

    async def browse(self, path: str) -> list[Playlist]:
        """Return current playlist metadata without I/O."""
        if path != f"{self.provider.instance_id}://":
            return []
        return [playlist.media_item for playlist in self._playlists.values()]

    async def ensure_library_references(self) -> None:
        """Ensure the stable playlist references are listed in the library."""
        if not self.options.jams_and_explorations:
            return
        library = self.provider.mass.music.playlists
        for item_id in PLAYLIST_REFERENCES:
            existing = await library.get_library_item_by_prov_id(
                item_id=item_id, provider_instance_id_or_domain=self.provider.instance_id
            )
            if existing is None:
                await library.add_item_to_library(self._reference_playlist(item_id))

    def _reference_playlist(self, item_id: str) -> Playlist:
        """Return metadata for a stable playlist reference."""
        _, name, _ = PLAYLIST_REFERENCES[item_id]
        return Playlist(
            item_id=item_id,
            provider=self.provider.instance_id,
            name=name,
            is_editable=False,
            provider_mappings={
                ProviderMapping(
                    item_id=item_id,
                    provider_domain=self.provider.domain,
                    provider_instance=self.provider.instance_id,
                    in_library=True,
                    is_unique=True,
                )
            },
        )

    def _track_source(self, playlist_id: str) -> ManagedPlaylist | None:
        """Resolve a stable reference or look up a concrete playlist."""
        if reference := PLAYLIST_REFERENCES.get(playlist_id):
            source_patch, _, index = reference
            candidates = sorted(
                (
                    playlist
                    for playlist in self._playlists.values()
                    if playlist.source.source_patch == source_patch
                    and playlist.source.tracks is not None
                ),
                key=_playlist_creation_date,
                reverse=True,
            )
            return candidates[index] if len(candidates) > index else None
        if playlist := self._playlists.get(playlist_id):
            return playlist
        raise MediaNotFoundError(f"Playlist {playlist_id} not found")

    async def get_playlist(self, playlist_id: str) -> Playlist:
        """Return published metadata, or report a missing playlist."""
        if playlist_id in PLAYLIST_REFERENCES:
            return self._reference_playlist(playlist_id)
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
        playlist = self._track_source(playlist_id)
        if playlist is None or page != 0:
            return []

        self.logger.debug(
            "Listing playlist %s: resolving %s recording rows", playlist_id, len(playlist.tracks)
        )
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
                    match = resolved[recording_id]
                    if match is None:
                        self.logger.debug(
                            "No match for recording %s; retaining external entry", recording_id
                        )
                    else:
                        self.logger.debug("Resolved recording %s to %s", recording_id, match.uri)
                except (MusicAssistantError, ClientError, TimeoutError) as err:
                    self.logger.debug(
                        "Could not resolve recording %s: %s", recording_id, type(err).__name__
                    )
                    resolved[recording_id] = None
            match = resolved[recording_id]
            tracks.append(replace(match, position=track.position) if match else track)
        self.logger.debug(
            "Listed playlist %s: %s rows, %s unique recordings matched, %s unmatched",
            playlist_id,
            len(tracks),
            sum(match is not None for match in resolved.values()),
            sum(match is None for match in resolved.values()),
        )
        return tracks
