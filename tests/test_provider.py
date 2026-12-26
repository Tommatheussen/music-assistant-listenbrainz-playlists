"""Network-free checks of the metadata-only playlist provider."""

from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from music_assistant_models.background_task import BackgroundTask, TaskSchedule
from music_assistant_models.config_entries import ProviderConfig
from music_assistant_models.enums import ConfigEntryType, ExternalID, ProviderFeature, ProviderType
from music_assistant_models.errors import InvalidToken, MediaNotFoundError, SetupFailedError
from music_assistant_models.media_items import Artist, Playlist, ProviderMapping, Track
from music_assistant_models.provider import ProviderManifest

from listenbrainz_playlists import ListenBrainzPlaylistsProvider, setup
from listenbrainz_playlists.api_client import ListenBrainzPlaylistsClient
from listenbrainz_playlists.api_models import (
    ListenBrainzArtist,
    ListenBrainzPlaylist,
    ListenBrainzTrack,
)
from listenbrainz_playlists.config import PlaylistOptions
from listenbrainz_playlists.playlist import ListenBrainzPlaylistCollection
from music_assistant.constants import CONF_USERNAME
from music_assistant.controllers.music.controller import MusicController
from music_assistant.controllers.music.media.artists import ArtistsController
from music_assistant.controllers.player_queues.media_resolver import MediaResolver
from music_assistant.helpers.throttle_retry import ThrottlerManager
from music_assistant.models.plugin import PluginProvider
from tests import DOMAIN, REPOSITORY
from tests.test_api_client import response_context


def source_playlist() -> ListenBrainzPlaylist:
    """Return synthetic metadata; playlist classification must not depend on the title."""
    return ListenBrainzPlaylist(
        playlist_id="00000000-0000-4000-8000-000000000001",
        title="Synthetic renamed playlist",
        annotation="<p>Synthetic description</p>",
        creator="synthetic-bot",
        date=None,
        created_for="synthetic-user",
        source_patch="weekly-jams",
        last_modified_at=None,
        expires_at=None,
        tracks=None,
    )


async def create_provider() -> tuple[ListenBrainzPlaylistsProvider, MagicMock]:
    """Construct the real provider with mocked cache, task and configuration boundaries."""
    mass = MagicMock()
    mass.config.get.return_value = {CONF_USERNAME: "synthetic-user"}
    mass.config.decrypt_string.side_effect = lambda value: value
    mass.cache.get = AsyncMock(return_value=None)
    mass.cache.set = AsyncMock()
    mass.tasks.unregister_scheduled_task_and_wait = AsyncMock(return_value=True)
    mass.music.tracks.get_item_by_external_id = AsyncMock(return_value=None)
    mass.get_provider.return_value = None
    mass.music.playlists.get_library_item_by_prov_id = AsyncMock(return_value=None)
    mass.music.playlists.add_item_to_library = AsyncMock()
    manifest = await ProviderManifest.parse(str(REPOSITORY / DOMAIN / "manifest.json"))
    config = ProviderConfig(
        values={}, type=manifest.type, domain=DOMAIN, instance_id="synthetic-instance"
    )
    provider = await setup(mass, manifest, config)
    assert isinstance(provider, ListenBrainzPlaylistsProvider)
    return provider, mass


async def enable_library_playlists(
    provider: ListenBrainzPlaylistsProvider, mass: MagicMock
) -> None:
    """Opt this provider instance into the stable library playlists."""
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    entry = entries["add_library_playlists"]
    assert entry.type == ConfigEntryType.BOOLEAN
    assert entry.default_value is False
    assert entry.depends_on == "jams_and_explorations"
    provider.config.values[entry.key] = entry
    mass.config.get_raw_provider_config_value.return_value = True


@pytest.mark.parametrize(
    ("multiple", "custom_name", "expected"),
    [
        (False, None, "ListenBrainz Playlists"),
        (True, None, "ListenBrainz Playlists [synthetic-user]"),
        (True, "Synthetic custom label", "Synthetic custom label"),
    ],
)
async def test_instance_display_name(
    *, multiple: bool, custom_name: str | None, expected: str
) -> None:
    """Use the configured username to distinguish instances without overriding custom names."""
    provider, mass = await create_provider()
    instance_ids = [provider.instance_id]
    if multiple:
        instance_ids.append("synthetic-other-instance")
    settings = {
        "providers": {
            instance_id: {"domain": DOMAIN, "instance_id": instance_id}
            for instance_id in instance_ids
        },
        f"providers/{provider.instance_id}/setup_data": {CONF_USERNAME: "synthetic-user"},
    }
    mass.config.get.side_effect = settings.get
    mass.cache.get.return_value = ListenBrainzPlaylistCollection(sources=()).to_dict()
    provider.config.name = custom_name

    await provider.handle_async_init()

    assert provider.name == expected


@pytest.mark.parametrize("source_patch", ["weekly-jams", "daily-jams"])
async def test_two_instances_keep_separate_stable_library_playlists(
    tmp_path: Path, source_patch: str
) -> None:
    """Two accounts can use the same slot IDs without merging their library playlists."""
    first, mass = await create_provider()
    first.config.instance_id = f"{DOMAIN}--synthetic-one"
    await enable_library_playlists(first, mass)
    second_config = replace(first.config, instance_id=f"{DOMAIN}--synthetic-two")
    second = await setup(mass, first.manifest, second_config)
    assert isinstance(second, ListenBrainzPlaylistsProvider)
    providers = {provider.instance_id: provider for provider in (first, second)}
    settings = {
        f"providers/{first.instance_id}/setup_data": {CONF_USERNAME: "synthetic-user"},
        f"providers/{second.instance_id}/setup_data": {CONF_USERNAME: "synthetic-other-user"},
    }
    mass.config.get.side_effect = settings.get
    mass.storage_path = str(tmp_path)
    mass.config.get_raw_core_config_value.return_value = "GLOBAL"
    mass.get_provider.side_effect = lambda instance_id, **_: providers.get(instance_id)
    mass.cache.handle_refresh.side_effect = lambda _: AsyncMock()
    mass.streams.audio_analysis.get_tracks_audio_metadata = AsyncMock(return_value=[None])
    music = mass.music = MusicController(mass)
    slot = f"latest-{source_patch}"
    references: dict[str, str] = {}
    recordings: dict[str, str] = {}
    try:
        await music._setup_database()  # noqa: SLF001 - exercise library storage without a server
        for index, provider in enumerate(providers.values(), 1):
            provider.available = True
            recording_id = f"00000000-0000-4000-8000-{index:012d}"
            recording = ListenBrainzTrack(
                recording_mbid=recording_id,
                title="Synthetic recording",
                creator=None,
                album=None,
                duration_ms=None,
                artists=(),
            )
            source = replace(
                source_playlist(),
                playlist_id=recording_id,
                source_patch=source_patch,
                tracks=(recording,),
            )
            mass.cache.get.return_value = ListenBrainzPlaylistCollection(
                sources=(source,)
            ).to_dict()
            await provider.handle_async_init()
            await provider.loaded_in_mass()
            reference = await music.playlists.get_library_item_by_prov_id(
                item_id=slot, provider_instance_id_or_domain=provider.instance_id
            )
            assert reference is not None
            references[provider.instance_id] = reference.item_id
            recordings[provider.instance_id] = recording_id

        assert references[first.instance_id] != references[second.instance_id]
        for provider in providers.values():
            await provider.loaded_in_mass()
            (reference,) = await music.playlists.get_library_items_by_prov_id(
                provider_instance=provider.instance_id, provider_item_id=slot
            )
            assert reference.item_id == references[provider.instance_id]
            (mapping,) = reference.provider_mappings
            assert mapping.provider_instance == provider.instance_id
            with patch.object(
                music.tracks, "get_item_by_external_id", AsyncMock(return_value=None)
            ):
                (track,) = [
                    item async for item in music.playlists.iter_tracks(reference.item_id, "library")
                ]
            assert isinstance(track, Track)
            assert track.mbid == recordings[provider.instance_id]
    finally:
        await music.database.close()


async def test_config_sections() -> None:
    """Group all playlist categories separately from general behavior."""
    provider, _ = await create_provider()
    entries = await provider.get_config_entries()

    assert [(entry.key, entry.category) for entry in entries] == [
        ("your_playlists", "playlist_selection"),
        ("jams_and_explorations", "playlist_selection"),
        ("yearly_playlists", "playlist_selection"),
        ("add_library_playlists", "general"),
        ("keep_old_playlists", "general"),
    ]


def test_playlist_options_require_explicit_values() -> None:
    """The options snapshot requires resolved settings rather than supplying defaults."""
    values: dict[str, bool] = {}
    with pytest.raises(TypeError):
        PlaylistOptions(**values)


@pytest.mark.parametrize("saved", [False, True])
async def test_playlist_options_are_shared_snapshot(*, saved: bool) -> None:
    """Share effective defaults or saved settings without rereading them during registration."""
    provider, mass = await create_provider()
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    defaults = {
        "jams_and_explorations": True,
        "yearly_playlists": False,
        "your_playlists": False,
        "keep_old_playlists": False,
        "add_library_playlists": False,
    }
    assert {key: entries[key].default_value for key in defaults} == defaults
    settings = dict.fromkeys(defaults, True) if saved else {}
    provider.config.values.update({key: entries[key] for key in settings})
    mass.config.get_raw_provider_config_value.side_effect = lambda _, key: settings.get(key)
    mass.cache.get.return_value = ListenBrainzPlaylistCollection(sources=()).to_dict()
    await provider.handle_async_init()

    assert asdict(provider.playlist_options) == (settings if saved else defaults)
    assert provider.playlists.options is provider.playlist_options
    settings.update(dict.fromkeys(defaults, False))
    await provider.loaded_in_mass()

    if saved:
        mass.music.playlists.add_item_to_library.assert_awaited()
    else:
        mass.music.playlists.add_item_to_library.assert_not_awaited()


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(
    ("jams", "yearly"),
    [(None, None), (False, False), (False, True), (True, False), (True, True)],
)
async def test_playlist_category_options(
    *, cached: bool, jams: bool | None, yearly: bool | None
) -> None:
    """Apply category defaults and saved options to discovery, restore and detail fetching."""
    provider, mass = await create_provider()
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    options = {"jams_and_explorations": jams, "yearly_playlists": yearly}
    for key, value in options.items():
        entry = entries[key]
        assert entry.type == ConfigEntryType.BOOLEAN
        assert entry.default_value is (key == "jams_and_explorations")
        if value is not None:
            provider.config.values[key] = entry
    mass.config.get_raw_provider_config_value.side_effect = lambda _, key: options.get(key)
    sources = [
        replace(
            source_playlist(),
            playlist_id=f"00000000-0000-4000-8000-{index:012d}",
            source_patch=source_patch,
        )
        for index, source_patch in enumerate(
            (
                "weekly-jams",
                "weekly-exploration",
                "daily-jams",
                "top-missed-recordings-of-2024",
                "top-discoveries-of-2026",
                "unsupported",
                None,
            ),
            1,
        )
    ]
    expected = [*(sources[:3] if jams is not False else []), *(sources[3:5] if yearly else [])]
    if cached:
        mass.cache.get.return_value = ListenBrainzPlaylistCollection(
            sources=tuple(sources)
        ).to_dict()
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(return_value=sources)
    client.get_playlist = AsyncMock(
        side_effect=lambda item_id, **_: replace(
            next(source for source in sources if source.playlist_id == item_id), tracks=()
        )
    )
    with patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client):
        await provider.handle_async_init()
        assert [item.item_id for item in await provider.browse("synthetic-instance://")] == [
            source.playlist_id for source in expected
        ]
        if cached:
            client.get_createdfor_playlists.assert_not_awaited()
        else:
            saved = ListenBrainzPlaylistCollection.from_dict(mass.cache.set.call_args.args[1])
            assert saved.sources == tuple(expected)
        await provider.playlists.refresh()

    assert [args.args[0] for args in client.get_playlist.await_args_list] == [
        source.playlist_id for source in expected
    ]
    for source in sources:
        if source in expected:
            assert (await provider.get_playlist(source.playlist_id)).name == source.title
            assert await provider.get_playlist_tracks(source.playlist_id) == []
        else:
            with pytest.raises(MediaNotFoundError):
                await provider.get_playlist(source.playlist_id)
            with pytest.raises(MediaNotFoundError):
                await provider.get_playlist_tracks(source.playlist_id)


async def test_disabled_jams_and_explorations_do_not_create_library_references() -> None:
    """Disabling jams and explorations leaves aliases empty without creating new ones."""
    provider, mass = await create_provider()
    await enable_library_playlists(provider, mass)
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    provider.config.values["jams_and_explorations"] = entries["jams_and_explorations"]
    options = {"jams_and_explorations": False, "add_library_playlists": True}
    mass.config.get_raw_provider_config_value.side_effect = lambda _, key: options.get(key)
    mass.cache.get.return_value = ListenBrainzPlaylistCollection(
        sources=(replace(source_playlist(), tracks=()),)
    ).to_dict()

    await provider.handle_async_init()
    await provider.loaded_in_mass()

    assert await provider.browse("synthetic-instance://") == []
    assert (await provider.get_playlist("latest-weekly-jams")).name == "Weekly Jams"
    assert await provider.get_playlist_tracks("latest-weekly-jams") == []
    assert (await provider.get_playlist("latest-daily-jams")).name == "Daily Jams"
    assert await provider.get_playlist_tracks("latest-daily-jams") == []
    mass.music.playlists.add_item_to_library.assert_not_awaited()


@pytest.mark.parametrize("keep_old", [None, False, True])
async def test_keep_old_playlists_option(*, keep_old: bool | None) -> None:
    """Prune by default for existing instances without a saved option."""
    provider, mass = await create_provider()
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    entry = entries["keep_old_playlists"]
    assert entry.type == ConfigEntryType.BOOLEAN
    assert entry.default_value is False
    if keep_old is not None:
        provider.config.values[entry.key] = entry
        mass.config.get_raw_provider_config_value.return_value = keep_old
    source = source_playlist()
    mass.cache.get.return_value = ListenBrainzPlaylistCollection(sources=(source,)).to_dict()
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(return_value=[])
    client.get_playlist = AsyncMock()

    with patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client):
        await provider.handle_async_init()
        await provider.playlists.refresh()

    assert [item.item_id for item in await provider.browse("synthetic-instance://")] == (
        [source.playlist_id] if keep_old is True else []
    )
    client.get_playlist.assert_not_awaited()


@pytest.mark.parametrize(
    ("source_patch", "latest_name", "previous_name"),
    [
        ("weekly-jams", "Weekly Jams", "Last Week's Jams"),
        ("weekly-exploration", "Weekly Exploration", "Last Week's Exploration"),
        ("daily-jams", "Daily Jams", None),
    ],
)
async def test_library_playlists_follow_new_sources(  # noqa: PLR0915
    tmp_path: Path, source_patch: str, latest_name: str, previous_name: str | None
) -> None:
    """Existing URIs remain visible as editions rotate, even after turning off creation."""
    provider, mass = await create_provider()
    await enable_library_playlists(provider, mass)
    mass.storage_path = str(tmp_path)
    mass.config.get_raw_core_config_value.return_value = "GLOBAL"
    mass.cache.handle_refresh.side_effect = lambda _: AsyncMock()
    mass.streams.audio_analysis.get_tracks_audio_metadata = AsyncMock(return_value=[None])
    mass.get_provider.side_effect = lambda domain, **_: (
        None if domain == "musicbrainz" else provider
    )
    provider.available = True
    lookup = mass.music.tracks.get_item_by_external_id
    resolver = MediaResolver(MagicMock(mass=mass))
    music = mass.music = MusicController(mass)
    first = replace(source_playlist(), date="2026-01-05T00:00:00+00:00", source_patch=source_patch)
    second = replace(
        first, playlist_id="00000000-0000-4000-8000-000000000002", date="2026-01-12T00:00:00+00:00"
    )
    older = replace(
        first, playlist_id="00000000-0000-4000-8000-000000000003", date="2025-12-29T00:00:00+00:00"
    )
    recordings = {
        source.playlist_id: ListenBrainzTrack(
            recording_mbid=source.playlist_id,
            title="Synthetic recording",
            creator=None,
            album=None,
            duration_ms=None,
            artists=(),
        )
        for source in (older, first, second)
    }
    details = {
        source.playlist_id: replace(
            source, expires_at="2099-01-01T00:00:00+00:00", tracks=(recordings[source.playlist_id],)
        )
        for source in (older, first, second)
    }
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(return_value=[older, first])
    client.get_playlist = AsyncMock(side_effect=lambda item_id, **_: details[item_id])
    lookup.side_effect = lambda mbid, _: Track(
        item_id=mbid,
        provider="synthetic-music",
        name="Synthetic matched track",
        external_ids={(ExternalID.MB_RECORDING, mbid)},
        provider_mappings={
            ProviderMapping(
                item_id=mbid,
                provider_domain="synthetic-music",
                provider_instance="synthetic-music",
            )
        },
    )

    try:
        await music._setup_database()  # noqa: SLF001 - exercise library storage without a server
        with (
            patch.object(music.tracks, "get_item_by_external_id", lookup),
            patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client),
        ):
            await provider.handle_async_init()
            await provider.loaded_in_mass()
            assert await provider.get_playlist_tracks(f"latest-{source_patch}") == []
            await provider.playlists.refresh()
            library = music.playlists

            async def assert_reference(slot: str, expected: ListenBrainzPlaylist) -> str:
                reference = await library.get_library_item_by_prov_id(
                    f"{slot}-{source_patch}", provider.instance_id
                )
                assert reference is not None
                assert reference.uri is not None
                assert not reference.is_editable
                assert reference.name == (latest_name if slot == "latest" else previous_name)
                assert reference.uri in {item.uri for item in await library.library_items()}
                item = await music.get_item_by_uri(reference.uri)
                assert isinstance(item, Playlist)
                (mapping,) = item.provider_mappings
                assert mapping.item_id == f"{slot}-{source_patch}"
                assert mapping.url is None
                (track,) = await resolver.get_playlist_tracks(item, start_item=None)
                assert isinstance(track, Track)
                assert track.mbid == recordings[expected.playlist_id].recording_mbid
                return reference.uri

            latest_uri = await assert_reference("latest", first)
            previous_uri = await assert_reference("previous", older) if previous_name else None
            if previous_uri is not None:
                assert latest_uri != previous_uri
            initial_uris = {item.uri for item in await library.library_items()}
            assert len(initial_uris) == 5
            client.get_createdfor_playlists.return_value = [first, second]
            await provider.playlists.refresh()
            assert await assert_reference("latest", second) == latest_uri
            mass.cache.get.return_value = mass.cache.set.call_args.args[1]
            await provider.unload()
            mass.config.get_raw_provider_config_value.return_value = False
            await provider.handle_async_init()
            await provider.loaded_in_mass()
            assert await assert_reference("latest", second) == latest_uri
            if previous_uri is not None:
                assert await assert_reference("previous", first) == previous_uri
            assert {item.uri for item in await library.library_items()} == initial_uris
    finally:
        await music.database.close()


@pytest.mark.parametrize("cached", [False, True])
async def test_weekly_playlist_metadata(*, cached: bool) -> None:
    """Make metadata available on load and queue refresh on both cold and cached starts."""
    provider, mass = await create_provider()
    first = source_playlist()
    second = replace(
        first,
        playlist_id="00000000-0000-4000-8000-000000000002",
        source_patch="weekly-exploration",
    )
    excluded = [
        replace(first, source_patch=patch_name, title="Weekly Jams")
        for patch_name in ("top-missed-recordings-of-2026", "top-discoveries-of-2026", None)
    ]
    if cached:
        mass.cache.get.return_value = ListenBrainzPlaylistCollection(
            sources=(first, *excluded, second)
        ).to_dict()
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(return_value=[first, *excluded, second])
    client.get_playlist = AsyncMock()
    with (
        patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client),
        patch("listenbrainz_playlists.playlist.time", return_value=100000),
    ):
        await provider.handle_async_init()
        await provider.loaded_in_mass()

    task_id = "refresh_synthetic-instance"
    mass.tasks.register_scheduled_task.assert_called_once()
    registration = mass.tasks.register_scheduled_task.call_args.kwargs
    assert registration["task_id"] == task_id
    assert registration["handler"] == provider.playlists.refresh
    assert registration["schedule"].every == 6
    mass.tasks.run_task.assert_called_once_with(task_id)

    assert provider.supported_features == {ProviderFeature.BROWSE}
    mass.music.playlists.add_item_to_library.assert_not_awaited()
    playlists = await provider.browse("synthetic-instance://")
    assert [playlist.item_id for playlist in playlists] == [first.playlist_id, second.playlist_id]
    assert playlists[0].name == first.title
    assert playlists[0].provider == provider.instance_id
    assert (await provider.get_playlist(first.playlist_id)).name == first.title
    assert await provider.get_playlist_tracks(first.playlist_id) == []
    assert await provider.get_playlist_tracks(first.playlist_id, page=1) == []
    assert (await provider.get_playlist(second.playlist_id)).name == second.title
    assert await provider.get_playlist_tracks(second.playlist_id) == []
    assert await provider.browse("synthetic-instance://unsupported") == []
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist(excluded[0].playlist_id + "-missing")
    with pytest.raises(MediaNotFoundError):
        await provider.get_playlist_tracks("synthetic-missing-playlist")
    if not cached:
        client.get_createdfor_playlists.assert_awaited_once_with("synthetic-user")
        mass.cache.set.assert_awaited_once()
        persisted = ListenBrainzPlaylistCollection.from_dict(mass.cache.set.call_args.args[1])
        assert persisted.sources == (first, second)
    else:
        client.get_createdfor_playlists.assert_not_awaited()
        mass.cache.set.assert_not_awaited()
    client.get_playlist.assert_not_awaited()
    assert mass.music.tracks.mock_calls == []
    await provider.unload()
    mass.tasks.unregister_scheduled_task_and_wait.assert_awaited_once_with(
        task_id, clear_persisted_state=False
    )


@pytest.mark.parametrize("restored", [False, True])
async def test_external_artist_lookup(*, restored: bool) -> None:
    """Fresh and restored credits route through core external-ID lookup, not this plugin."""
    provider, mass = await create_provider()
    credit = ListenBrainzArtist(
        artist_mbid="00000000-0000-4000-8000-000000000003",
        name="Synthetic artist",
        join_phrase="",
    )
    recording = ListenBrainzTrack(
        recording_mbid="00000000-0000-4000-8000-000000000002",
        title="Synthetic recording",
        creator=credit.name,
        album=None,
        duration_ms=None,
        artists=(credit,),
    )
    source = replace(source_playlist(), tracks=(recording,))
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(return_value=[replace(source, tracks=None)])
    client.get_playlist = AsyncMock(return_value=source)
    if restored:
        mass.cache.get.return_value = ListenBrainzPlaylistCollection(sources=(source,)).to_dict()
    with patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client):
        await provider.handle_async_init()
    if not restored:
        await provider.playlists.refresh()
    (track,) = await provider.get_playlist_tracks(source.playlist_id)
    artist = track.artists[0]
    client.reset_mock()

    assert artist.provider == "external"
    assert artist.item_id == f"musicbrainz_artistid:{credit.artist_mbid}"
    resolved = Artist(
        item_id="synthetic-native-artist",
        provider="synthetic-music-provider",
        name="Synthetic artist",
        provider_mappings=set(),
    )
    controller = ArtistsController(mass)
    with patch.object(
        controller, "get_item_by_external_id", new=AsyncMock(return_value=resolved)
    ) as lookup:
        result = await controller.get(artist.item_id, artist.provider)

    assert result is resolved
    lookup.assert_awaited_once_with(credit.artist_mbid, ExternalID.MB_ARTIST)
    mass.music.resolve_visible_provider.assert_not_called()
    client.get_createdfor_playlists.assert_not_awaited()
    client.get_playlist.assert_not_awaited()
    mass.http_session.get.assert_not_called()


async def test_playlist_track_delegation() -> None:
    """The provider serves the manager's cached track page without a metadata lookup."""
    provider, _ = await create_provider()
    provider.playlists = MagicMock()
    provider.playlists.get_playlist_tracks = AsyncMock(return_value=[])
    provider.playlists.get_playlist = AsyncMock()

    assert await provider.get_playlist_tracks("synthetic-playlist", page=1) == []

    provider.playlists.get_playlist_tracks.assert_awaited_once_with("synthetic-playlist", page=1)
    provider.playlists.get_playlist.assert_not_awaited()


@pytest.mark.parametrize("schedule_enabled", [True, False])
async def test_enabling_your_playlists_refreshes_browse_on_reload(
    *, schedule_enabled: bool
) -> None:
    """Queue discovery after enabling owned playlists despite a recent refresh."""
    provider, mass = await create_provider()
    generated = replace(source_playlist(), expires_at="2099-01-01T00:00:00+00:00")
    public = replace(
        source_playlist(),
        playlist_id="00000000-0000-4000-8000-000000000002",
        creator="synthetic-user",
        source_patch=None,
    )
    client = MagicMock()
    client.get_createdfor_playlists = AsyncMock(side_effect=lambda _: [generated])
    client.get_user_playlists = AsyncMock(return_value=[public])
    client.get_playlist = AsyncMock(
        side_effect=lambda item_id, **_: replace(
            generated if item_id == generated.playlist_id else public, tracks=()
        )
    )
    with patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client):
        await provider.handle_async_init()
        await provider.playlists.refresh()
        await provider.unload()
        mass.cache.get.return_value = mass.cache.set.call_args.args[1]
        client.get_playlist.reset_mock()

        entries = {entry.key: entry for entry in await provider.get_config_entries()}
        provider.config.values["your_playlists"] = entries["your_playlists"]
        mass.config.get_raw_provider_config_value.return_value = True
        reloaded = await setup(mass, provider.manifest, provider.config)
        assert isinstance(reloaded, ListenBrainzPlaylistsProvider)
        schedule = TaskSchedule.hourly(every=6)
        schedule.enabled = schedule_enabled
        task = BackgroundTask(
            id="refresh_synthetic-instance",
            name="Synthetic refresh",
            schedule=schedule,
            last_run=datetime.now(UTC) - timedelta(minutes=5),
        )
        mass.tasks.register_scheduled_task.return_value = task
        await reloaded.handle_async_init()
        await reloaded.loaded_in_mass()

        if not schedule_enabled:
            mass.tasks.run_task.assert_not_called()
            client.get_user_playlists.assert_not_awaited()
            return

        mass.tasks.run_task.assert_called_once_with(task.id)
        handler = mass.tasks.register_scheduled_task.call_args.kwargs["handler"]
        await handler()

    client.get_user_playlists.assert_awaited_once_with("synthetic-user")
    client.get_playlist.assert_awaited_once_with(public.playlist_id, include_tracks=True)
    assert [item.item_id for item in await reloaded.browse("synthetic-instance://")] == [
        generated.playlist_id,
        public.playlist_id,
    ]


async def test_setup_loads_playlist_plugin() -> None:
    """Register a browse-only playlist plugin that can be configured more than once."""
    provider, _ = await create_provider()
    assert provider.type == ProviderType.PLUGIN
    assert isinstance(provider, PluginProvider)
    assert not provider.manifest.provides
    assert provider.manifest.multi_instance
    assert not provider.manifest.self_service
    assert provider.supported_features == {ProviderFeature.BROWSE}


@pytest.mark.parametrize(
    ("username", "token", "expected"),
    [
        ("synthetic-user", None, "synthetic-user"),
        (None, "synthetic-token", "synthetic-token-owner"),
        ("", "synthetic-token", "synthetic-token-owner"),
        ("synthetic-token-owner", "synthetic-token", "synthetic-token-owner"),
        ("SYNTHETIC-TOKEN-OWNER", "synthetic-token", "synthetic-token-owner"),
    ],
)
async def test_username_or_token_setup(
    username: str | None, token: str | None, expected: str
) -> None:
    """Resolve one username from the token or retain username-only legacy support."""
    provider, mass = await create_provider()
    mass.config.get.return_value = {CONF_USERNAME: username, "user_token": token}
    client = MagicMock()
    client.validate_token = AsyncMock(return_value="synthetic-token-owner")
    client.get_createdfor_playlists = AsyncMock(return_value=[])
    with patch(
        "listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client
    ) as factory:
        await provider.handle_async_init()
    factory.assert_called_once_with(mass, token=token)
    assert provider.username == expected
    mass.cache.get.assert_awaited_once_with(
        "playlist_metadata", provider="synthetic-instance", checksum=expected
    )
    client.get_createdfor_playlists.assert_awaited_once_with(expected)
    if token:
        client.validate_token.assert_awaited_once_with()
    else:
        client.validate_token.assert_not_awaited()
    if username and token:
        mass.config.remove.assert_called_once_with(
            "providers/synthetic-instance/setup_data/username"
        )
    else:
        mass.config.remove.assert_not_called()


async def test_legacy_username_is_kept_when_initialization_fails() -> None:
    """Do not clear the matching legacy identity until playlist initialization succeeds."""
    provider, mass = await create_provider()
    mass.config.get.return_value = {
        CONF_USERNAME: "synthetic-token-owner",
        "user_token": "synthetic-token",
    }
    client = MagicMock()
    client.validate_token = AsyncMock(return_value="synthetic-token-owner")
    with (
        patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client),
        patch(
            "listenbrainz_playlists.PlaylistManager.initialize",
            AsyncMock(side_effect=RuntimeError("Synthetic initialization failure")),
        ),
        pytest.raises(RuntimeError, match="Synthetic initialization failure"),
    ):
        await provider.handle_async_init()
    mass.config.remove.assert_not_called()


async def test_legacy_username_must_match_token() -> None:
    """Reject another account's token before restoring the saved account's playlists."""
    provider, mass = await create_provider()
    mass.config.get.return_value = {
        CONF_USERNAME: "synthetic-existing-user",
        "user_token": "synthetic-token",
    }
    client = MagicMock()
    client.validate_token = AsyncMock(return_value="synthetic-other-user")
    client.get_createdfor_playlists = AsyncMock(return_value=[])
    with (
        patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client),
        pytest.raises(SetupFailedError) as error,
    ):
        await provider.handle_async_init()
    assert error.value.translation_key == "username_mismatch"
    assert error.value.translation_owner == "provider.listenbrainz_playlists"
    mass.cache.get.assert_not_awaited()
    mass.config.remove.assert_not_called()


@pytest.mark.parametrize("invalid_token", [False, True])
async def test_invalid_credentials_do_not_restore_cache(*, invalid_token: bool) -> None:
    """Reject absent credentials or an invalid supplied token before exposing saved playlists."""
    provider, mass = await create_provider()
    mass.config.get.return_value = (
        {CONF_USERNAME: "synthetic-user", "user_token": "synthetic-invalid-token"}
        if invalid_token
        else {}
    )
    client = MagicMock()
    client.validate_token = AsyncMock(side_effect=InvalidToken("Synthetic invalid token"))
    with (
        patch("listenbrainz_playlists.ListenBrainzPlaylistsClient", return_value=client),
        pytest.raises(InvalidToken if invalid_token else SetupFailedError),
    ):
        await provider.handle_async_init()
    mass.cache.get.assert_not_awaited()
    mass.config.remove.assert_not_called()


async def test_private_playlist_pipeline() -> None:
    """Populate and list a private owned playlist through the real authenticated HTTP client."""
    provider, mass = await create_provider()
    mass.config.get.return_value = {"user_token": "synthetic-token"}
    entries = {entry.key: entry for entry in await provider.get_config_entries()}
    provider.config.values["your_playlists"] = entries["your_playlists"]
    mass.config.get_raw_provider_config_value.return_value = True
    playlist_id = "00000000-0000-4000-8000-000000000001"
    recording_id = "00000000-0000-4000-8000-000000000002"
    playlist = {
        "identifier": f"https://listenbrainz.org/playlist/{playlist_id}",
        "title": "Synthetic private playlist",
        "creator": "synthetic-token-owner",
        "extension": {"https://musicbrainz.org/doc/jspf#playlist": {"public": False}},
        "track": [{"identifier": [f"https://musicbrainz.org/recording/{recording_id}"]}],
    }
    listing = {
        "playlists": [{"playlist": {**playlist, "track": []}}],
        "count": 25,
        "offset": 0,
        "playlist_count": 1,
    }
    payloads = {
        "validate-token": {"valid": True, "user_name": "synthetic-token-owner"},
        "user/synthetic-token-owner/playlists/createdfor": {
            "playlists": [],
            "count": 25,
            "offset": 0,
            "playlist_count": 0,
        },
        "user/synthetic-token-owner/playlists": listing,
        f"playlist/{playlist_id}": {"playlist": playlist},
    }
    mass.http_session.get.side_effect = lambda url, **_: response_context(
        payloads[url.removeprefix("https://api.listenbrainz.org/1/")]
    )
    with patch.object(
        ListenBrainzPlaylistsClient,
        "throttler",
        ThrottlerManager(rate_limit=100, period=1, retry_attempts=1),
    ):
        await provider.handle_async_init()
        await provider.playlists.refresh()
    assert [item.name for item in await provider.browse("synthetic-instance://")] == [
        "Synthetic private playlist"
    ]
    assert [track.mbid for track in await provider.get_playlist_tracks(playlist_id)] == [
        recording_id
    ]
    for request in mass.http_session.get.call_args_list:
        assert request.kwargs["headers"]["Authorization"] == "Token synthetic-token"
