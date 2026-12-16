"""Pure conversions from ListenBrainz response models to Music Assistant media items."""

from __future__ import annotations

import re
from html import unescape

from music_assistant_models.enums import ExternalID, ImageType, MediaType
from music_assistant_models.media_items import (
    Artist,
    ItemMapping,
    MediaItemImage,
    MediaItemMetadata,
    Playlist,
    ProviderMapping,
    Track,
)
from music_assistant_models.unique_list import UniqueList

from music_assistant.constants import EXTERNAL_ID_PROVIDER
from music_assistant.helpers.external_ids import external_item_id

from .api_models import ListenBrainzArtist, ListenBrainzPlaylist, ListenBrainzTrack


def parse_artist(source: ListenBrainzArtist, provider_instance: str) -> Artist:
    """
    Convert a source artist credit without resolving a music provider identity.

    :param source: Decoded artist credit.
    :param provider_instance: The provider instance owning this display metadata.
    """
    name = source.name or source.artist_mbid or "Unknown Artist"
    artist = Artist(
        item_id=(
            external_item_id(ExternalID.MB_ARTIST, source.artist_mbid)
            if source.artist_mbid
            else name
        ),
        provider=EXTERNAL_ID_PROVIDER if source.artist_mbid else provider_instance,
        name=name,
        provider_mappings=set(),
    )
    if source.artist_mbid:
        artist.add_external_id(ExternalID.MB_ARTIST, source.artist_mbid)
    return artist


def parse_track(source: ListenBrainzTrack, provider_instance: str) -> Track:
    """
    Convert a recording to an external-ID track without performing resolution.

    :param source: Decoded recording metadata.
    :param provider_instance: The provider instance owning artist and album display metadata.
    """
    track = Track(
        item_id=external_item_id(ExternalID.MB_RECORDING, source.recording_mbid),
        provider=EXTERNAL_ID_PROVIDER,
        name=source.title or source.recording_mbid,
        duration=(source.duration_ms or 0) // 1000,
        provider_mappings=set(),
        artists=UniqueList(parse_artist(artist, provider_instance) for artist in source.artists),
    )
    track.add_external_id(ExternalID.MB_RECORDING, source.recording_mbid)
    if source.cover_url:
        track.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path=source.cover_url,
                provider="coverartarchive",
                remotely_accessible=True,
            )
        )
    if not track.artists and source.creator:
        track.artists.append(
            parse_artist(
                ListenBrainzArtist(artist_mbid=None, name=source.creator, join_phrase=None),
                provider_instance,
            )
        )
    if source.album:
        # The API supplies an album name, not a release ID; this is display-only.
        track.album = ItemMapping(
            media_type=MediaType.ALBUM,
            item_id=f"{source.recording_mbid}:album",
            provider=provider_instance,
            name=source.album,
            available=False,
        )
    return track


def parse_playlist(source: ListenBrainzPlaylist, provider_instance: str) -> Playlist:
    """
    Convert source playlist metadata without fetching or resolving its contents.

    :param source: Decoded ListenBrainz playlist metadata.
    :param provider_instance: The owning ListenBrainz Playlists provider instance ID.
    """
    description = None
    if source.annotation:
        description = " ".join(re.sub(r"<[^>]+>", " ", unescape(source.annotation)).split()) or None
    return Playlist(
        item_id=source.playlist_id,
        provider=provider_instance,
        name=source.title or source.playlist_id,
        owner=source.creator or "",
        provider_mappings={
            ProviderMapping(
                item_id=source.playlist_id,
                provider_domain="listenbrainz_playlists",
                provider_instance=provider_instance,
                url=f"https://listenbrainz.org/playlist/{source.playlist_id}",
            )
        },
        metadata=MediaItemMetadata(description=description),
    )
