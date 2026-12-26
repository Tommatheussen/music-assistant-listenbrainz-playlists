"""Network-free checks of playlist metadata snapshots and refresh."""

from asyncio import CancelledError, TaskGroup
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp import ClientResponseError, ContentTypeError
from music_assistant_models.config_entries import CoreConfig, ProviderConfig
from music_assistant_models.enums import ExternalID, ImageType, ProviderType
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidToken,
    MediaNotFoundError,
    RateLimited,
)
from music_assistant_models.media_items import MediaItemImage, ProviderMapping, Track
from music_assistant_models.provider import ProviderManifest

from listenbrainz_playlists import ListenBrainzPlaylistsProvider
from listenbrainz_playlists.api_client import ListenBrainzPlaylistsClient
from listenbrainz_playlists.api_models import (
    ListenBrainzPlaylist,
    ListenBrainzTrack,
)
from listenbrainz_playlists.config import PlaylistOptions
from listenbrainz_playlists.const import (
    CACHE_KEY,
    CACHE_RETENTION,
    PLAYLIST_EXTENSION,
    TRACK_EXTENSION,
)
from listenbrainz_playlists.playlist import (
    ListenBrainzPlaylistCollection,
    PlaylistManager,
)
from music_assistant.controllers.cache import CacheController
from music_assistant.controllers.music.media.tracks import TracksController
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.mass import MusicAssistant
from music_assistant.providers.musicbrainz import MusicbrainzProvider
from music_assistant.providers.musicbrainz.api_client import MusicBrainzAPIClient
from tests.helpers import response_context


def source_playlist() -> ListenBrainzPlaylist:
    """Return a synthetic metadata-only weekly playlist."""
    return ListenBrainzPlaylist(
        playlist_id="00000000-0000-4000-8000-000000000001",
        title="Synthetic playlist",
        annotation=None,
        creator="synthetic-bot",
        date=None,
        created_for="synthetic-user",
        source_patch="weekly-jams",
        last_modified_at=None,
        expires_at="2099-01-01T00:00:00+00:00",
        tracks=None,
    )


def source_recording() -> ListenBrainzTrack:
    """Return a synthetic recording for track-population tests."""
    return ListenBrainzTrack(
        recording_mbid="00000000-0000-4000-8000-000000000002",
        title="Synthetic recording",
        creator="Synthetic artist",
        album=None,
        duration_ms=123000,
        artists=(),
    )


@pytest.fixture
def manager() -> tuple[PlaylistManager, MagicMock]:
    """Construct the manager without running Music Assistant or opening connections."""
    provider = MagicMock()
    provider.instance_id = "synthetic-instance"
    provider.username = "synthetic-user"
    provider.api.get_createdfor_playlists = AsyncMock(return_value=[source_playlist()])
    provider.api.get_playlist = AsyncMock()
    provider.mass.cache.get = AsyncMock(return_value=None)
    provider.mass.cache.set = AsyncMock()
    provider.mass.music.tracks.get_item_by_external_id = AsyncMock(return_value=None)
    provider.mass.music.tracks.get_library_items_by_external_id_batch = AsyncMock(return_value={})
    provider.mass.get_provider.return_value = None
    options = PlaylistOptions(
        jams_and_explorations=True,
        yearly_playlists=False,
        your_playlists=False,
        keep_old_playlists=False,
        add_library_playlists=False,
    )
    return PlaylistManager(cast("ListenBrainzPlaylistsProvider", provider), options), provider


@pytest.mark.parametrize(
    "source_patch", ["top-discoveries-of-2024", "top-missed-recordings-of-2026"]
)
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("expires_at", [None, "1970-01-01T00:00:00+00:00"])
async def test_yearly_playlist_is_reused_after_first_fetch(
    manager: tuple[PlaylistManager, MagicMock],
    source_patch: str,
    expires_at: str | None,
    *,
    empty: bool,
) -> None:
    """Reuse yearly contents without proactive warming, retaining on-demand resolution."""
    playlists, provider = manager
    playlists = PlaylistManager(
        provider, replace(playlists.options, jams_and_explorations=False, yearly_playlists=True)
    )
    musicbrainz = MagicMock()
    musicbrainz.get_recording_details = AsyncMock()
    provider.mass.get_provider.return_value = musicbrainz
    source = replace(source_playlist(), source_patch=source_patch, expires_at=expires_at)
    detail = replace(source, tracks=() if empty else (source_recording(),))
    provider.api.get_createdfor_playlists.return_value = [source]
    provider.api.get_playlist.return_value = detail
    await playlists.initialize()
    await playlists.refresh()
    provider.api.get_playlist.assert_awaited_once_with(source.playlist_id, include_tracks=True)
    provider.mass.music.tracks.get_item_by_external_id.assert_not_awaited()
    musicbrainz.get_recording_details.assert_not_awaited()
    saved = provider.mass.cache.set.call_args.args[1]
    assert ListenBrainzPlaylistCollection.from_dict(saved).sources == (detail,)
    provider.mass.cache.get.return_value = saved
    restored = PlaylistManager(provider, playlists.options)
    await restored.initialize()

    for collection in (playlists, restored):
        await collection.refresh()
        tracks = await collection.get_playlist_tracks(source.playlist_id)
        assert [track.mbid for track in tracks] == (
            [] if empty else [source_recording().recording_mbid]
        )
    provider.api.get_playlist.assert_awaited_once()
    musicbrainz.get_recording_details.assert_not_awaited()
    provider.mass.music.tracks.get_library_items_by_external_id_batch.assert_not_awaited()
    if not empty:
        provider.mass.music.tracks.get_item_by_external_id.assert_awaited_with(
            source_recording().recording_mbid, ExternalID.MB_RECORDING
        )


@pytest.mark.parametrize(
    ("cached_version", "listed_version", "refetch"),
    [
        ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", False),
        ("2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00", True),
        ("2026-01-01T00:00:00+00:00", None, True),
        (None, "2026-01-01T00:00:00+00:00", True),
        (None, None, True),
    ],
)
async def test_public_playlist_uses_listing_version(
    manager: tuple[PlaylistManager, MagicMock],
    cached_version: str | None,
    listed_version: str | None,
    *,
    refetch: bool,
) -> None:
    """Reuse a fetched public playlist only when the current listing confirms its version."""
    playlists, provider = manager
    playlists = PlaylistManager(
        provider, replace(playlists.options, jams_and_explorations=False, your_playlists=True)
    )
    cached = replace(
        source_playlist(),
        creator="synthetic-user",
        source_patch=None,
        expires_at=None,
        last_modified_at=cached_version,
        tracks=(),
    )
    listed = replace(cached, last_modified_at=listed_version, tracks=None)
    detail = replace(
        listed,
        title="Synthetic updated playlist",
        last_modified_at="2026-01-03T00:00:00+00:00",
        tracks=(source_recording(),),
    )
    provider.api.get_user_playlists = AsyncMock(return_value=[listed])
    provider.api.get_playlist.return_value = detail
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(cached,)
    ).to_dict()
    await playlists.initialize()

    await playlists.refresh()

    assert (await playlists.get_playlist(cached.playlist_id)).name == (
        detail.title if refetch else cached.title
    )
    tracks = await playlists.get_playlist_tracks(cached.playlist_id)
    if refetch:
        provider.api.get_playlist.assert_awaited_once_with(cached.playlist_id, include_tracks=True)
        assert [track.mbid for track in tracks] == [source_recording().recording_mbid]
        saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
        assert saved.sources == (detail,)
    else:
        provider.api.get_playlist.assert_not_awaited()
        provider.mass.cache.set.assert_not_awaited()
        assert tracks == []


@pytest.mark.parametrize("source_patch", ["weekly-jams", "daily-jams"])
async def test_populate_playlist_tracks(
    manager: tuple[PlaylistManager, MagicMock], source_patch: str
) -> None:
    """Populate tracks in source order and preserve duplicate rows when lookup misses."""
    playlists, provider = manager
    source = replace(source_playlist(), source_patch=source_patch)
    provider.api.get_createdfor_playlists.return_value = [source]
    await playlists.initialize()
    recording = source_recording()
    provider.api.get_playlist.return_value = replace(source, tracks=(recording, recording))

    await playlists.refresh()

    provider.api.get_playlist.assert_awaited_once_with(source.playlist_id, include_tracks=True)
    lookup = provider.mass.music.tracks.get_item_by_external_id
    lookup.assert_not_awaited()
    tracks = await playlists.get_playlist_tracks(source.playlist_id)
    assert [track.name for track in tracks] == [recording.title, recording.title]
    assert [track.position for track in tracks] == [1, 2]
    assert [track.mbid for track in tracks] == [recording.recording_mbid, recording.recording_mbid]
    assert all(track.provider == "external" and not track.provider_mappings for track in tracks)
    assert tracks[0] is not tracks[1]
    credit = tracks[0].artists[0]
    assert await playlists.get_artist(credit.item_id) is credit
    assert await playlists.get_playlist_tracks(source.playlist_id, page=1) == []
    await playlists.refresh()
    provider.api.get_playlist.assert_awaited_once()
    lookup.assert_awaited_once_with(recording.recording_mbid, ExternalID.MB_RECORDING)


@pytest.mark.parametrize("batch_available", [True, False])
async def test_refresh_warms_musicbrainz_after_publication(
    manager: tuple[PlaylistManager, MagicMock], *, batch_available: bool
) -> None:
    """Publish all contents but warm only distinct jams and exploration library misses."""
    playlists, provider = manager
    playlists = PlaylistManager(provider, replace(playlists.options, yearly_playlists=True))
    recording = source_recording()
    other = replace(recording, recording_mbid="00000000-0000-4000-8000-000000000003")
    library_id = "00000000-0000-4000-8000-00000000000a"
    library_recording = replace(recording, recording_mbid=library_id)
    first = replace(source_playlist(), tracks=(recording, recording, library_recording))
    second = replace(
        first,
        playlist_id="00000000-0000-4000-8000-000000000004",
        source_patch="weekly-exploration",
        tracks=(recording, other),
    )
    yearly_recording = replace(recording, recording_mbid="00000000-0000-4000-8000-000000000005")
    discoveries = replace(
        first,
        playlist_id="00000000-0000-4000-8000-000000000006",
        source_patch="top-discoveries-of-2024",
        expires_at=None,
        tracks=(recording, yearly_recording),
    )
    missed = replace(
        discoveries,
        playlist_id="00000000-0000-4000-8000-000000000007",
        source_patch="top-missed-recordings-of-2026",
        tracks=(yearly_recording,),
    )
    daily_recording = replace(recording, recording_mbid="00000000-0000-4000-8000-000000000009")
    daily = replace(
        first,
        playlist_id="00000000-0000-4000-8000-000000000008",
        source_patch="daily-jams",
        tracks=(recording, daily_recording),
    )
    sources = (first, discoveries, daily, second, missed)
    provider.api.get_createdfor_playlists.return_value = [
        replace(source, tracks=None) for source in sources
    ]
    provider.api.get_playlist.side_effect = sources
    await playlists.initialize()

    async def assert_published() -> None:
        saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
        assert saved.sources == sources
        for source in sources:
            assert (await playlists.get_playlist(source.playlist_id)).name == source.title
        assert (await playlists.get_artist("Synthetic artist")).name == "Synthetic artist"

    async def find_library_items(*_args: object) -> dict[str, Track]:
        await assert_published()
        return {
            library_id: Track(
                item_id="123", provider="library", name="Synthetic track", provider_mappings=set()
            )
        }

    async def lookup(_recording_id: str) -> None:
        await assert_published()

    batch = AsyncMock(side_effect=find_library_items)
    if batch_available:
        provider.mass.music.tracks.get_library_items_by_external_id_batch = batch
    else:
        del provider.mass.music.tracks.get_library_items_by_external_id_batch
    musicbrainz = MagicMock()
    provider.mass.get_provider.return_value = musicbrainz
    musicbrainz.get_recording_details = AsyncMock(side_effect=lookup)
    await playlists.refresh()

    provider.mass.get_provider.assert_called_with("musicbrainz")
    if batch_available:
        batch.assert_awaited_once_with(
            ExternalID.MB_RECORDING,
            (
                recording.recording_mbid,
                library_id,
                daily_recording.recording_mbid,
                other.recording_mbid,
            ),
        )
    else:
        batch.assert_not_awaited()
    expected_ids = [
        recording.recording_mbid,
        *([] if batch_available else [library_id]),
        daily_recording.recording_mbid,
        other.recording_mbid,
    ]
    assert musicbrainz.get_recording_details.await_args_list == [call(x) for x in expected_ids]
    provider.mass.music.tracks.get_item_by_external_id.assert_not_awaited()
    batch.reset_mock()
    musicbrainz.get_recording_details.reset_mock()
    await playlists.refresh()
    batch.assert_not_awaited()
    musicbrainz.get_recording_details.assert_not_awaited()


@pytest.mark.parametrize("error_type", [InvalidDataError, TimeoutError, CancelledError])
async def test_musicbrainz_warmup_failure_keeps_published_tracks(
    manager: tuple[PlaylistManager, MagicMock], error_type: type[BaseException]
) -> None:
    """Skip bad recordings, stop on service failure, and propagate cancellation."""
    playlists, provider = manager
    first = source_recording()
    second = replace(first, recording_mbid="00000000-0000-4000-8000-000000000003")
    source = replace(source_playlist(), tracks=(first, second))
    provider.api.get_playlist.return_value = source
    musicbrainz = MagicMock()
    provider.mass.get_provider.return_value = musicbrainz
    lookup = musicbrainz.get_recording_details = AsyncMock(side_effect=[error_type, None])
    await playlists.initialize()

    if error_type is CancelledError:
        with pytest.raises(CancelledError):
            await playlists.refresh()
    else:
        await playlists.refresh()

    assert lookup.await_args_list == (
        [call(first.recording_mbid), call(second.recording_mbid)]
        if error_type is InvalidDataError
        else [call(first.recording_mbid)]
    )
    provider.mass.music.tracks.get_item_by_external_id.assert_not_awaited()
    tracks = await playlists.get_playlist_tracks(source.playlist_id)
    assert [track.mbid for track in tracks] == [first.recording_mbid, second.recording_mbid]
    saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
    assert saved.sources == (source,)


@pytest.mark.parametrize("legacy_snapshot", [False, True])
async def test_playlist_cover_art_survives_cache_restore(
    manager: tuple[PlaylistManager, MagicMock], *, legacy_snapshot: bool
) -> None:
    """Use the source's release artwork for an unmatched row after reloading the cache."""
    playlists, provider = manager
    recording_id = source_recording().recording_mbid
    release_id = "00000000-0000-4000-8000-000000000005"
    recording = ListenBrainzTrack.from_jspf(
        {
            "identifier": [f"https://musicbrainz.org/recording/{recording_id}"],
            "title": "Synthetic source track",
            "album": "Synthetic source album",
            "duration": 123456,
            "extension": {
                TRACK_EXTENSION: {
                    "additional_metadata": {
                        "artists": [
                            {
                                "artist_mbid": "00000000-0000-4000-8000-000000000003",
                                "artist_credit_name": "Synthetic source artist",
                            }
                        ],
                        "caa_release_mbid": release_id,
                        "caa_id": 98765,
                    }
                }
            },
        }
    )
    source = replace(source_playlist(), tracks=(recording,))
    provider.api.get_playlist.return_value = source
    lookup = provider.mass.music.tracks.get_item_by_external_id
    await playlists.initialize()
    await playlists.refresh()
    lookup.assert_not_awaited()

    snapshot = provider.mass.cache.set.call_args.args[1]
    if legacy_snapshot:
        del snapshot["sources"][0]["tracks"][0]["cover_url"]
    provider.mass.cache.get.return_value = snapshot
    await playlists.initialize()
    lookup.assert_not_awaited()
    (track,) = await playlists.get_playlist_tracks(source.playlist_id)
    assert track.mbid == recording_id
    assert track.name == "Synthetic source track"
    assert track.artist_str == "Synthetic source artist"
    assert track.album is not None
    assert track.album.name == "Synthetic source album"
    assert track.duration == 123
    assert not track.provider_mappings
    if legacy_snapshot:
        assert track.image is None
        return
    assert track.image is not None
    assert track.image.path == f"https://coverartarchive.org/release/{release_id}/98765-500.jpg"
    assert track.image.type == ImageType.THUMB
    assert track.image.provider == "coverartarchive"
    assert track.image.remotely_accessible


@pytest.mark.parametrize("has_native_cover", [False, True])
async def test_playlist_uses_source_art_only_for_unmatched_track(
    manager: tuple[PlaylistManager, MagicMock], *, has_native_cover: bool
) -> None:
    """Use native metadata for a match and retain source artwork when no match is found."""
    playlists, provider = manager
    recording = replace(
        source_recording(),
        cover_url="https://coverartarchive.org/release/00000000-0000-4000-8000-000000000005/98765-500.jpg",
    )
    source = replace(source_playlist(), tracks=(recording,))
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(source,)
    ).to_dict()
    matched = Track(
        item_id="synthetic-native-track",
        provider="synthetic-music-provider",
        name="Synthetic playable recording",
        duration=150,
        provider_mappings={
            ProviderMapping(
                item_id="synthetic-native-track",
                provider_domain="synthetic-music",
                provider_instance="synthetic-music-provider",
            )
        },
    )
    if has_native_cover:
        matched.metadata.add_image(
            MediaItemImage(
                type=ImageType.THUMB,
                path="synthetic-provider-cover",
                provider="synthetic-music-provider",
            )
        )
    original = matched.to_dict()
    provider.mass.music.tracks.get_item_by_external_id.side_effect = [matched, None]
    await playlists.initialize()

    (hit,) = await playlists.get_playlist_tracks(source.playlist_id)
    assert hit.to_dict() == replace(matched, position=1).to_dict()
    assert matched.to_dict() == original
    (miss,) = await playlists.get_playlist_tracks(source.playlist_id)
    assert miss.provider == "external"
    assert miss.image is not None
    assert miss.image.path == recording.cover_url


async def test_list_tracks_resolves_recordings(manager: tuple[PlaylistManager, MagicMock]) -> None:
    """Return playable copies at their source positions without dropping unresolved rows."""
    playlists, provider = manager
    recording = source_recording()
    unavailable = replace(recording, recording_mbid="00000000-0000-4000-8000-000000000003")
    source = replace(source_playlist(), tracks=(recording, unavailable, recording))
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(source,)
    ).to_dict()
    resolved = Track(
        item_id="synthetic-native-track",
        provider="synthetic-music-provider",
        name="Synthetic playable recording",
        provider_mappings={
            ProviderMapping(
                item_id="synthetic-native-track",
                provider_domain="synthetic-music",
                provider_instance="synthetic-music-provider",
            )
        },
    )
    lookup = provider.mass.music.tracks.get_item_by_external_id
    lookup.side_effect = [resolved, TimeoutError, None, None]
    await playlists.initialize()
    lookup.assert_not_awaited()

    first, second, third = await playlists.get_playlist_tracks(source.playlist_id)

    assert [track.position for track in (first, second, third)] == [1, 2, 3]
    assert first.uri == third.uri == resolved.uri
    assert first.available
    assert third.available
    assert first is not third
    assert resolved.position is None
    assert second.provider == "external"
    assert second.mbid == unavailable.recording_mbid
    assert lookup.await_args_list == [
        call(recording.recording_mbid, ExternalID.MB_RECORDING),
        call(unavailable.recording_mbid, ExternalID.MB_RECORDING),
    ]
    retried = await playlists.get_playlist_tracks(source.playlist_id)
    assert all(track.provider == "external" for track in retried)
    assert lookup.await_count == 4


async def test_cold_start(manager: tuple[PlaylistManager, MagicMock]) -> None:
    """Fetch, publish and persist playlist metadata when no snapshot exists."""
    playlists, provider = manager
    with patch("listenbrainz_playlists.playlist.time", return_value=10000):
        await playlists.initialize()

    assert [item.name for item in await playlists.browse("synthetic-instance://")] == [
        "Synthetic playlist"
    ]
    provider.mass.cache.get.assert_awaited_once_with(
        CACHE_KEY, provider="synthetic-instance", checksum="synthetic-user"
    )
    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")
    provider.mass.cache.set.assert_awaited_once()
    write = provider.mass.cache.set.call_args
    assert write.args[0] == CACHE_KEY
    assert "fetched_at" not in write.args[1]
    assert write.args[1]["sources"][0]["tracks"] is None
    assert write.kwargs == {
        "provider": "synthetic-instance",
        "checksum": "synthetic-user",
        "expiration": CACHE_RETENTION,
    }
    provider.api.get_playlist.assert_not_awaited()


@pytest.mark.parametrize(
    ("expires_at", "expected_stale"),
    [
        (datetime.fromtimestamp(10100, UTC).isoformat(), False),
        (datetime.fromtimestamp(10000, UTC).isoformat(), True),
        (datetime.fromtimestamp(9900, UTC).isoformat(), True),
        (None, True),
        ("invalid-timestamp", True),
        ("2026-01-01T00:00:00", True),
    ],
)
async def test_cached_startup(
    manager: tuple[PlaylistManager, MagicMock],
    expires_at: str | None,
    *,
    expected_stale: bool,
) -> None:
    """Restore immediately and use only source expiration to decide freshness."""
    playlists, provider = manager
    source = replace(source_playlist(), expires_at=expires_at, tracks=())
    source_playlists = ListenBrainzPlaylistCollection(sources=(source,))
    provider.mass.cache.get.return_value = source_playlists.to_dict()
    provider.api.get_playlist.return_value = replace(source_playlist(), tracks=())
    with patch("listenbrainz_playlists.playlist.time", return_value=10000):
        await playlists.initialize()
        assert len(await playlists.browse("synthetic-instance://")) == 1
        provider.api.get_createdfor_playlists.assert_not_awaited()
        provider.mass.cache.set.assert_not_awaited()
        await playlists.refresh()

    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")
    if expected_stale:
        provider.api.get_playlist.assert_awaited_once_with(source.playlist_id, include_tracks=True)
    else:
        provider.api.get_playlist.assert_not_awaited()
        provider.mass.cache.set.assert_not_awaited()


async def test_cold_start_caches_empty_listing(manager: tuple[PlaylistManager, MagicMock]) -> None:
    """An empty result on a cold start is saved as a valid collection."""
    playlists, provider = manager
    provider.api.get_createdfor_playlists.return_value = []

    await playlists.initialize()

    assert await playlists.browse("synthetic-instance://") == []
    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")
    provider.api.get_playlist.assert_not_awaited()
    provider.mass.cache.set.assert_awaited_once()
    assert provider.mass.cache.set.call_args.args[1] == {"sources": []}


async def test_cached_empty_listing(manager: tuple[PlaylistManager, MagicMock]) -> None:
    """A saved empty collection is a successful result, not a cold-start miss."""
    playlists, provider = manager
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(sources=()).to_dict()
    provider.api.get_createdfor_playlists.return_value = []
    await playlists.initialize()
    await playlists.refresh()
    assert await playlists.browse("synthetic-instance://") == []
    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")
    provider.api.get_playlist.assert_not_awaited()
    provider.mass.cache.set.assert_not_awaited()


async def test_refresh_discovers_new_playlists_and_keeps_unlisted_playlists(
    manager: tuple[PlaylistManager, MagicMock],
) -> None:
    """Keep old tracks without fetching their details unless the playlist reappears."""
    playlists, provider = manager
    playlists = PlaylistManager(provider, replace(playlists.options, keep_old_playlists=True))
    fresh = replace(source_playlist(), tracks=())
    old = replace(
        fresh,
        playlist_id="00000000-0000-4000-8000-000000000003",
        expires_at="1970-01-01T00:00:00+00:00",
        tracks=(source_recording(),),
    )
    new = replace(
        source_playlist(),
        playlist_id="00000000-0000-4000-8000-000000000004",
        source_patch="weekly-exploration",
    )
    unsupported = replace(
        new, playlist_id="00000000-0000-4000-8000-000000000005", source_patch="unsupported"
    )
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(old, fresh)
    ).to_dict()
    listing = provider.api.get_createdfor_playlists
    listing.side_effect = [[fresh, new, unsupported], [old, fresh, new], [old, fresh, new]]
    populated_new = replace(new, tracks=(source_recording(),))
    updated_old = replace(
        old, title="Synthetic updated playlist", expires_at=fresh.expires_at, tracks=()
    )
    provider.api.get_playlist.side_effect = [
        populated_new,
        updated_old,
    ]
    await playlists.initialize()
    listing.assert_not_awaited()

    with patch("listenbrainz_playlists.playlist.time", return_value=10001):
        await playlists.refresh()
        provider.api.get_playlist.assert_awaited_once_with(new.playlist_id, include_tracks=True)
        assert [item.item_id for item in await playlists.browse("synthetic-instance://")] == [
            old.playlist_id,
            fresh.playlist_id,
            new.playlist_id,
        ]
        saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
        assert saved.sources == (old, fresh, populated_new)
        (track,) = await playlists.get_playlist_tracks(old.playlist_id)
        assert track.mbid == source_recording().recording_mbid

        await playlists.refresh()
        assert (await playlists.get_playlist(old.playlist_id)).name == updated_old.title
        assert await playlists.get_playlist_tracks(old.playlist_id) == []
        saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
        assert saved.sources == (updated_old, fresh, populated_new)
        writes = provider.mass.cache.set.await_count

        await playlists.refresh()
        assert provider.mass.cache.set.await_count == writes

    assert listing.await_args_list == [call("synthetic-user")] * 3
    assert provider.api.get_playlist.await_args_list == [
        call(new.playlist_id, include_tracks=True),
        call(old.playlist_id, include_tracks=True),
    ]


@pytest.mark.parametrize("empty_listing", [False, True])
async def test_remove_unlisted_playlists(
    manager: tuple[PlaylistManager, MagicMock], *, empty_listing: bool
) -> None:
    """Prune omitted IDs from Browse and cache, even when discovery adds nothing."""
    playlists, provider = manager
    fresh = replace(source_playlist(), tracks=())
    older_listed = replace(fresh, playlist_id="00000000-0000-4000-8000-000000000003")
    unlisted = replace(
        fresh,
        playlist_id="00000000-0000-4000-8000-000000000004",
        expires_at="1970-01-01T00:00:00+00:00",
        tracks=(source_recording(),),
    )
    listed = () if empty_listing else (fresh, older_listed)
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(unlisted, fresh, older_listed)
    ).to_dict()
    provider.api.get_createdfor_playlists.return_value = list(listed)
    await playlists.initialize()
    await playlists.refresh()

    assert [item.item_id for item in await playlists.browse("synthetic-instance://")] == [
        source.playlist_id for source in listed
    ]
    with pytest.raises(MediaNotFoundError):
        await playlists.get_playlist(unlisted.playlist_id)
    provider.api.get_playlist.assert_not_awaited()
    saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
    assert saved.sources == listed


async def test_listing_failure_keeps_cached_playlists(
    manager: tuple[PlaylistManager, MagicMock],
) -> None:
    """A failed listing does not change published playlists or attempt detail requests."""
    playlists, provider = manager
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(source_playlist(),)
    ).to_dict()
    await playlists.initialize()
    original = await playlists.get_playlist(source_playlist().playlist_id)
    provider.api.get_createdfor_playlists.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        await playlists.refresh()

    assert await playlists.get_playlist(original.item_id) is original
    provider.api.get_playlist.assert_not_awaited()
    provider.mass.cache.set.assert_not_awaited()


async def test_invalid_cached_snapshot(manager: tuple[PlaylistManager, MagicMock]) -> None:
    """Discard an undecodable cache record and rebuild it from the listing."""
    playlists, provider = manager
    provider.mass.cache.get.return_value = {}
    await playlists.initialize()
    provider.api.get_createdfor_playlists.assert_awaited_once()
    assert len(await playlists.browse("synthetic-instance://")) == 1
    provider.logger.warning.assert_called_once()


@pytest.mark.parametrize("failure_stage", ["fetch", "persist"])
async def test_refresh_failure_keeps_published_playlist(
    manager: tuple[PlaylistManager, MagicMock], failure_stage: str
) -> None:
    """A fetch/cache-write failure cannot replace the last published metadata or expiry."""
    playlists, provider = manager
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(
            replace(
                source_playlist(),
                expires_at="1970-01-01T00:00:00+00:00",
                tracks=(source_recording(),),
            ),
        )
    ).to_dict()
    await playlists.initialize()
    original = await playlists.get_playlist(source_playlist().playlist_id)
    provider.api.get_playlist.return_value = replace(
        source_playlist(), title="Synthetic replacement", tracks=()
    )
    if failure_stage == "fetch":
        provider.api.get_playlist.side_effect = TimeoutError
    elif failure_stage == "persist":
        provider.mass.cache.set.side_effect = TimeoutError

    with pytest.raises(TimeoutError):
        await playlists.refresh()

    assert await playlists.get_playlist(original.item_id) is original
    tracks = await playlists.get_playlist_tracks(original.item_id)
    assert tracks[0].mbid == source_recording().recording_mbid
    provider.api.get_playlist.assert_awaited_once_with(original.item_id, include_tracks=True)
    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")

    provider.api.get_playlist.side_effect = None
    provider.mass.cache.set.side_effect = None
    updated = replace(source_playlist(), title="Synthetic replacement", tracks=())
    provider.api.get_playlist.return_value = updated
    await playlists.refresh()
    assert (await playlists.get_playlist(original.item_id)).name == updated.title


@pytest.mark.parametrize(
    "failure", ["not-found", "missing-tracks", "malformed-recording", "non-json"]
)
async def test_bad_playlist_detail_does_not_block_other_playlists(
    manager: tuple[PlaylistManager, MagicMock], failure: str
) -> None:
    """Keep the failing playlist's snapshot while publishing the next playlist's tracks."""
    playlists, provider = manager
    recording = source_recording()
    first = replace(source_playlist(), expires_at="1970-01-01T00:00:00+00:00", tracks=(recording,))
    second = replace(source_playlist(), playlist_id="00000000-0000-4000-8000-000000000003")
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(first, second)
    ).to_dict()
    provider.api.get_createdfor_playlists.return_value = [first, second]
    provider.api.get_playlist = ListenBrainzPlaylistsClient(provider.mass).get_playlist

    first_payload: dict[str, object] = {
        "identifier": f"https://listenbrainz.org/playlist/{first.playlist_id}",
        "title": "Synthetic unusable replacement",
        "creator": first.creator,
        "extension": {
            PLAYLIST_EXTENSION: {
                "additional_metadata": {"algorithm_metadata": {"source_patch": first.source_patch}}
            }
        },
    }
    if failure == "malformed-recording":
        first_payload["track"] = [{"title": "Synthetic recording without an identifier"}]
    first_response = response_context({"playlist": first_payload})
    if failure == "not-found":
        response = first_response.__aenter__.return_value
        response.status = 404
        response.raise_for_status.side_effect = ClientResponseError(MagicMock(), (), status=404)
    elif failure == "non-json":
        first_response.__aenter__.return_value.json.side_effect = ContentTypeError(
            MagicMock(), (), status=200, message="Synthetic unexpected content type: text/html"
        )
    recording_uri = f"https://musicbrainz.org/recording/{recording.recording_mbid}"
    second_response = response_context(
        {
            "playlist": {
                **first_payload,
                "identifier": f"https://listenbrainz.org/playlist/{second.playlist_id}",
                "title": "Synthetic refreshed playlist",
                "track": [{"identifier": [recording_uri]}],
            }
        }
    )
    provider.mass.http_session.get.side_effect = [first_response, second_response]
    await playlists.initialize()

    with patch.object(
        ListenBrainzPlaylistsClient, "throttler", ThrottlerManager(rate_limit=100, period=1)
    ):
        await playlists.refresh()

    assert (await playlists.get_playlist(first.playlist_id)).name == first.title
    assert (await playlists.get_playlist(second.playlist_id)).name == "Synthetic refreshed playlist"
    (track,) = await playlists.get_playlist_tracks(second.playlist_id)
    assert track.mbid == recording.recording_mbid
    provider.mass.cache.set.assert_awaited_once()
    saved = ListenBrainzPlaylistCollection.from_dict(provider.mass.cache.set.call_args.args[1])
    assert saved.sources[0] == first
    assert saved.sources[1].tracks is not None


@pytest.mark.parametrize("error_type", [TimeoutError, InvalidToken, RateLimited, CancelledError])
async def test_later_failure_preserves_completed_refresh(
    manager: tuple[PlaylistManager, MagicMock], error_type: type[BaseException]
) -> None:
    """Stop on non-local failures without reordering Browse or losing completed updates."""
    playlists, provider = manager
    first = replace(source_playlist(), expires_at="1970-01-01T00:00:00+00:00")
    second = replace(first, playlist_id="00000000-0000-4000-8000-000000000002")
    third = replace(first, playlist_id="00000000-0000-4000-8000-000000000003")
    provider.api.get_createdfor_playlists.return_value = [first, second, third]
    provider.mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(second, first, third)
    ).to_dict()
    await playlists.initialize()
    replacement = replace(source_playlist(), title="Synthetic updated playlist", tracks=())

    async def fetch(playlist_id: str, *, include_tracks: bool) -> ListenBrainzPlaylist:
        assert include_tracks is True
        if playlist_id == first.playlist_id:
            return replacement
        assert (await playlists.get_playlist(first.playlist_id)).name == replacement.title
        raise error_type

    provider.api.get_playlist.side_effect = fetch
    with pytest.raises(error_type):
        await playlists.refresh()

    assert provider.api.get_playlist.await_args_list == [
        call(first.playlist_id, include_tracks=True),
        call(second.playlist_id, include_tracks=True),
    ]
    assert (await playlists.get_playlist(first.playlist_id)).name == replacement.title
    assert (await playlists.get_playlist(second.playlist_id)).name == second.title
    provider.mass.cache.set.assert_awaited_once()
    saved = provider.mass.cache.set.call_args.args[1]["sources"]
    assert [entry["title"] for entry in saved] == [second.title, replacement.title, third.title]
    assert [item.item_id for item in await playlists.browse("synthetic-instance://")] == [
        second.playlist_id,
        first.playlist_id,
        third.playlist_id,
    ]
    provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")


async def test_refresh_warms_shared_musicbrainz_cache(
    manager: tuple[PlaylistManager, MagicMock], tmp_path: Path
) -> None:
    """The core recording resolver reuses metadata fetched during playlist refresh."""
    playlists, provider = manager
    provider.mass.cache_path = str(tmp_path)
    provider.mass.config.get_raw_core_config_value.return_value = "GLOBAL"
    cache = CacheController(provider.mass)
    provider.mass.cache = cache
    musicbrainz = MusicbrainzProvider(
        provider.mass,
        ProviderManifest(
            type=ProviderType.METADATA,
            domain="musicbrainz",
            name="Synthetic metadata provider",
            description="Synthetic description",
            codeowners=[],
        ),
        ProviderConfig(
            values={}, type=ProviderType.METADATA, domain="musicbrainz", instance_id="musicbrainz"
        ),
        set(),
    )
    provider.mass.get_provider.return_value = musicbrainz
    recording = source_recording()
    provider.api.get_playlist.return_value = replace(source_playlist(), tracks=(recording,))
    transport = AsyncMock(return_value={"id": recording.recording_mbid, "title": recording.title})
    try:
        await cache.setup(CoreConfig(domain="cache", values={}))
        await musicbrainz.handle_async_init()
        with patch.object(MusicBrainzAPIClient, "_request", transport):
            await playlists.initialize()
            async with TaskGroup() as tasks:
                provider.mass.create_task.side_effect = lambda coro, **_: tasks.create_task(coro)
                await playlists.refresh()
            transport.assert_awaited_once()
            provider.mass.music.tracks.get_item_by_external_id.assert_not_awaited()
            (track,) = await playlists.get_playlist_tracks(source_playlist().playlist_id)
            assert track.mbid is not None
            controller = TracksController(provider.mass)
            resolve = AsyncMock(return_value=None)
            with (
                patch.object(
                    controller, "get_library_items_by_external_id", AsyncMock(return_value=[])
                ),
                patch.object(controller, "_remembered_external_id", AsyncMock(return_value=None)),
                patch.object(controller, "resolve_musicbrainz_recording", resolve),
            ):
                assert (
                    await controller.get_item_by_external_id(track.mbid, ExternalID.MB_RECORDING)
                    is None
                )
            assert resolve.await_args is not None
            assert resolve.await_args.args[0].id == recording.recording_mbid
            transport.assert_awaited_once()
    finally:
        await cache.close()


async def test_sqlite_reopen_and_username_isolation(
    manager: tuple[PlaylistManager, MagicMock], tmp_path: Path
) -> None:
    """Real MA cache JSON survives close/reopen without starting any application service."""
    playlists, provider = manager
    provider.mass.cache_path = str(tmp_path)
    provider.mass.config.get_raw_core_config_value.return_value = "GLOBAL"
    cache = CacheController(cast("MusicAssistant", provider.mass))
    provider.mass.cache = cache
    config = CoreConfig(domain="cache", values={})
    try:
        await cache.setup(config)
        provider.api.get_createdfor_playlists.return_value = [
            replace(source_playlist(), expires_at="1970-01-01T00:00:00+00:00")
        ]
        provider.api.get_playlist.return_value = replace(
            source_playlist(),
            title="Synthetic refreshed playlist",
            tracks=(source_recording(), source_recording()),
        )
        await playlists.initialize()
        await playlists.refresh()
        await cache.close()
        cache = CacheController(cast("MusicAssistant", provider.mass))
        provider.mass.cache = cache
        await cache.setup(config)
        provider.api.get_createdfor_playlists.reset_mock()
        provider.api.get_playlist.reset_mock()
        restored = PlaylistManager(
            cast("ListenBrainzPlaylistsProvider", provider), playlists.options
        )
        await restored.initialize()
        assert (
            await restored.get_playlist(source_playlist().playlist_id)
        ).name == "Synthetic refreshed playlist"
        tracks = await restored.get_playlist_tracks(source_playlist().playlist_id)
        assert [track.position for track in tracks] == [1, 2]
        assert [track.mbid for track in tracks] == [source_recording().recording_mbid] * 2
        provider.api.get_createdfor_playlists.assert_not_awaited()
        provider.api.get_playlist.assert_not_awaited()
        await restored.refresh()
        provider.api.get_playlist.assert_not_awaited()
        provider.api.get_createdfor_playlists.reset_mock()

        provider.api.get_createdfor_playlists.return_value = []
        provider.username = "synthetic-other-user"
        other_user = PlaylistManager(
            cast("ListenBrainzPlaylistsProvider", provider), playlists.options
        )
        await other_user.initialize()
        provider.api.get_createdfor_playlists.assert_awaited_once_with("synthetic-other-user")
    finally:
        await cache.close()
