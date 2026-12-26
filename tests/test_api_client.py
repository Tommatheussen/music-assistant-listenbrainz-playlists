"""Network-free tests of the ListenBrainz playlist client."""

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from runpy import run_path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from aiohttp import ClientResponseError, ClientTimeout
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidToken,
    ResourceTemporarilyUnavailable,
    RetriesExhausted,
)

from listenbrainz_playlists import api_client
from listenbrainz_playlists.api_client import ListenBrainzPlaylistsClient
from listenbrainz_playlists.api_models import ListenBrainzPlaylist
from music_assistant.constants import MASS_USER_AGENT
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import ThrottlerManager

NEW_CLIENT_MODULE = "music_assistant.providers.listenbrainz.client"
OLD_CLIENT_MODULE = "music_assistant.providers.musicbrainz.listenbrainz"

CAPTURED_RESPONSES = {
    name: json.loads(
        (Path(__file__).parent / "fixtures" / f"{name}.json").read_text(encoding="utf-8")
    )
    for name in ("createdfor", "playlist")
}


@pytest.fixture(autouse=True)
def isolated_throttler() -> Iterator[ThrottlerManager]:
    """Keep test pacing and cooldown isolated."""
    original = ListenBrainzPlaylistsClient.throttler
    with patch.object(
        ListenBrainzPlaylistsClient,
        "throttler",
        ThrottlerManager(rate_limit=100, period=1, retry_attempts=1),
    ):
        yield original


def load_playlist_client() -> type[ListenBrainzPlaylistsClient]:
    """Load a fresh client class without reloading the provider used by other tests."""
    assert api_client.__file__ is not None
    namespace = run_path(api_client.__file__, run_name="listenbrainz_playlists._test_client")
    client: type[ListenBrainzPlaylistsClient] = namespace["ListenBrainzPlaylistsClient"]
    return client


@pytest.mark.parametrize(
    "available_modules",
    [(), (OLD_CLIENT_MODULE,), (NEW_CLIENT_MODULE,), (NEW_CLIENT_MODULE, OLD_CLIENT_MODULE)],
    ids=["neither", "old", "new", "both"],
)
def test_playlist_client_limiter_compatibility(
    monkeypatch: pytest.MonkeyPatch, available_modules: tuple[str, ...]
) -> None:
    """Share the server limiter when present, otherwise share one across playlist clients."""
    limiters = {}
    for path in (NEW_CLIENT_MODULE, OLD_CLIENT_MODULE):
        module = None
        if path in available_modules:
            limiters[path] = ThrottlerManager(rate_limit=1, period=1, retry_attempts=1)
            module = ModuleType(path)
            module.__dict__["ListenBrainzClient"] = SimpleNamespace(throttler=limiters[path])
        monkeypatch.setitem(sys.modules, path, module)

    client = load_playlist_client()
    first, second = client(MagicMock()), client(MagicMock())
    assert isinstance(first.throttler, ThrottlerManager)
    assert first.throttler is second.throttler
    if available_modules:
        assert first.throttler is limiters[available_modules[0]]


def test_playlist_client_preserves_core_import_errors() -> None:
    """Do not silently replace the limiter when a core client has a broken dependency."""
    error = ModuleNotFoundError(name="synthetic_missing_dependency")
    with (
        patch("importlib.import_module", side_effect=error),
        pytest.raises(ModuleNotFoundError) as raised,
    ):
        load_playlist_client()
    assert raised.value is error


def response_context(payload: Any) -> MagicMock:
    """Return an HTTP response context without opening a connection."""
    response = MagicMock(status=200, headers={})
    response.json = AsyncMock(return_value=payload)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


@pytest.mark.parametrize("token", [None, "synthetic-token"])
async def test_get_playlist(token: str | None) -> None:
    """Fetch and unwrap a playlist with its recording metadata."""
    mass = MagicMock()
    playlist_id = "00000000-0000-4000-8000-000000000001"
    playlist = {
        "identifier": f"https://listenbrainz.org/playlist/{playlist_id}",
        "title": "Synthetic playlist",
        "track": [],
    }
    context = response_context({"playlist": playlist})
    mass.http_session.get.return_value = context
    client = ListenBrainzPlaylistsClient(mass, token=token)

    result = await client.get_playlist(playlist_id)
    assert isinstance(result, ListenBrainzPlaylist)
    assert result.playlist_id == playlist_id
    assert result.title == playlist["title"]
    assert result.tracks == ()

    mass.http_session.get.assert_called_once_with(
        f"https://api.listenbrainz.org/1/playlist/{playlist_id}",
        headers={
            "User-Agent": MASS_USER_AGENT,
            **({"Authorization": f"Token {token}"} if token else {}),
        },
        timeout=ClientTimeout(total=15),
    )
    response = context.__aenter__.return_value
    response.raise_for_status.assert_called_once_with()
    response.json.assert_awaited_once_with(loads=json_loads)


async def test_get_playlist_metadata_only() -> None:
    """Metadata refresh must not decode recordings in a detail response."""
    mass = MagicMock()
    playlist_id = "00000000-0000-4000-8000-000000000001"
    mass.http_session.get.return_value = response_context(
        {
            "playlist": {
                "identifier": f"https://listenbrainz.org/playlist/{playlist_id}",
                "title": "Synthetic playlist",
                "track": [{"title": "Synthetic undecodable recording"}],
            }
        }
    )
    result = await ListenBrainzPlaylistsClient(mass).get_playlist(playlist_id, include_tracks=False)
    assert result.title == "Synthetic playlist"
    assert result.tracks is None


@pytest.mark.parametrize("count", [1, 25])
@pytest.mark.parametrize("owned", [False, True])
async def test_playlist_listing_pagination(count: int, *, owned: bool) -> None:
    """Follow response offsets and allow a page size greater than the total."""
    client = ListenBrainzPlaylistsClient(MagicMock())
    first = {
        "identifier": "https://listenbrainz.org/playlist/00000000-0000-4000-8000-000000000001",
        "title": "Synthetic first playlist",
        "track": [],
    }
    second = {
        "identifier": "https://listenbrainz.org/playlist/00000000-0000-4000-8000-000000000002",
        "title": "Synthetic second playlist",
        "track": [],
    }
    pages = [
        {
            "playlists": [{"playlist": first}],
            "count": count,
            "offset": 0,
            "playlist_count": 2 if count == 1 else 1,
        },
        {"playlists": [{"playlist": second}], "count": 1, "offset": 1, "playlist_count": 2},
    ]
    with (
        patch.object(client, "_get_data", new_callable=AsyncMock, side_effect=pages) as get_data,
        patch.object(client.logger, "debug") as debug,
    ):
        listing = client.get_user_playlists if owned else client.get_createdfor_playlists
        playlists = await listing("synthetic user")

    endpoint = "user/synthetic%20user/playlists" + ("" if owned else "/createdfor")
    expected_calls = [call(endpoint)]
    if count == 1:
        expected_calls.append(call(f"{endpoint}?offset=1"))
    assert get_data.await_args_list == expected_calls
    expected = [first, second] if count == 1 else [first]
    assert [playlist.title for playlist in playlists] == [raw["title"] for raw in expected]
    assert all(isinstance(playlist, ListenBrainzPlaylist) for playlist in playlists)
    assert all(playlist.tracks is None for playlist in playlists)
    assert debug.call_count == len(expected_calls)


@pytest.mark.parametrize("page_size", [0, 25])
async def test_incomplete_createdfor_listing(page_size: int) -> None:
    """Reject truncated listings rather than letting callers treat omissions as deletions."""
    mass = MagicMock()
    mass.http_session.get.return_value = response_context(
        {"playlists": [], "count": page_size, "offset": 0, "playlist_count": 2}
    )
    with pytest.raises(InvalidDataError):
        await ListenBrainzPlaylistsClient(mass).get_createdfor_playlists("synthetic-user")


async def test_playlist_http_error() -> None:
    """Playlist access errors must not use popularity's 401-as-empty behavior."""
    mass = MagicMock()
    context = response_context({})
    response = context.__aenter__.return_value
    response.status = 401
    error = ClientResponseError(MagicMock(), (), status=401)
    response.raise_for_status.side_effect = error
    mass.http_session.get.return_value = context

    with pytest.raises(ClientResponseError) as raised:
        await ListenBrainzPlaylistsClient(mass).get_playlist("synthetic-playlist")

    assert raised.value is error
    response.json.assert_not_awaited()
    context.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("playlist_first", [True, False])
async def test_rate_limit_is_shared(
    isolated_throttler: ThrottlerManager, *, playlist_first: bool
) -> None:
    """A 429 from either client prevents the other client sending an HTTP request."""
    core_module = sys.modules.get(NEW_CLIENT_MODULE) or sys.modules.get(OLD_CLIENT_MODULE)
    if core_module is None:
        pytest.skip("This server has no ListenBrainz popularity client")
    core_client = core_module.__dict__["ListenBrainzClient"]
    assert core_client.throttler is isolated_throttler
    playlist_mass, core_mass = MagicMock(), MagicMock()
    playlists = ListenBrainzPlaylistsClient(playlist_mass)
    core = (
        core_client(core_mass, "synthetic-token")
        if core_module.__name__ == NEW_CLIENT_MODULE
        else core_client(core_mass)
    )
    context = response_context({})
    response = context.__aenter__.return_value
    response.status = 429
    response.headers = {"X-RateLimit-Reset-In": "3600"}
    first_mass = playlist_mass if playlist_first else core_mass
    second_mass = core_mass if playlist_first else playlist_mass
    first_mass.http_session.get.return_value = context

    core_request = core._get_top_recordings  # noqa: SLF001 - exercise the shared HTTP boundary
    first_request = playlists.get_playlist if playlist_first else core_request
    second_request = core_request if playlist_first else playlists.get_playlist
    item_id = "00000000-0000-4000-8000-000000000001"
    with patch.object(core_client, "throttler", playlists.throttler):
        with pytest.raises(RetriesExhausted):
            await first_request(item_id)
        with pytest.raises(RetriesExhausted):
            await second_request(item_id)

    first_mass.http_session.get.assert_called_once()
    second_mass.http_session.get.assert_not_called()


@pytest.mark.parametrize("fixture_name", ["createdfor", "playlist"])
async def test_captured_api_response(fixture_name: str) -> None:
    """Decode every playlist/recording in the real captures without making network calls."""
    # File loading is synchronous outside the async request path.
    raw = CAPTURED_RESPONSES[fixture_name]
    mass = MagicMock()
    mass.http_session.get.return_value = response_context(raw)
    client = ListenBrainzPlaylistsClient(mass)
    if fixture_name == "createdfor":
        playlists = await client.get_createdfor_playlists("synthetic-user")
        sources = [entry["playlist"] for entry in raw["playlists"]]
        assert len(playlists) == raw["playlist_count"]
        assert all(playlist.tracks is None for playlist in playlists)
    else:
        sources = [raw["playlist"]]
        playlist_id = sources[0]["identifier"].rsplit("/", 1)[1]
        playlists = [await client.get_playlist(playlist_id)]
        tracks = playlists[0].tracks
        assert tracks is not None
        assert len(tracks) == len(sources[0]["track"])
        for track, source in zip(tracks, sources[0]["track"], strict=True):
            assert track.recording_mbid == source["identifier"][0].rsplit("/", 1)[1]
            assert track.title == source.get("title")
            assert track.creator == source.get("creator")
            assert track.album == source.get("album")
            assert track.duration_ms == source.get("duration")
            artists = source["extension"]["https://musicbrainz.org/doc/jspf#track"][
                "additional_metadata"
            ]["artists"]
            assert len(track.artists) == len(artists)
            for artist, credit in zip(track.artists, artists, strict=True):
                assert artist.artist_mbid == credit.get("artist_mbid")
                assert artist.name == credit.get("artist_credit_name")
                assert artist.join_phrase == credit.get("join_phrase")
    for playlist, source in zip(playlists, sources, strict=True):
        extension = source["extension"]["https://musicbrainz.org/doc/jspf#playlist"]
        metadata = extension["additional_metadata"]
        assert isinstance(playlist, ListenBrainzPlaylist)
        assert playlist.playlist_id == source["identifier"].rsplit("/", 1)[1]
        assert playlist.title == source["title"]
        assert playlist.annotation == source["annotation"]
        assert playlist.creator == source["creator"]
        assert playlist.date == source["date"]
        assert playlist.created_for == extension["created_for"]
        assert playlist.last_modified_at == extension["last_modified_at"]
        assert playlist.source_patch == metadata["algorithm_metadata"]["source_patch"]
        assert playlist.expires_at == metadata.get("expires_at")
    mass.http_session.get.assert_called_once()


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"valid": True, "user_name": "synthetic-token-owner"}, None),
        ({"valid": False}, InvalidToken),
        ({"valid": True}, InvalidDataError),
        ({"valid": "true", "user_name": "synthetic-token-owner"}, InvalidDataError),
    ],
)
async def test_validate_token(payload: Any, error: type[Exception] | None) -> None:
    """Validate the credential through the shared transport and return its owner."""
    mass = MagicMock()
    mass.http_session.get.return_value = response_context(payload)
    client = ListenBrainzPlaylistsClient(mass, token="synthetic-token")  # noqa: S106 - synthetic
    if error is not None:
        with pytest.raises(error):
            await client.validate_token()
    else:
        assert await client.validate_token() == "synthetic-token-owner"
    mass.http_session.get.assert_called_once_with(
        "https://api.listenbrainz.org/1/validate-token",
        headers={"User-Agent": MASS_USER_AGENT, "Authorization": "Token synthetic-token"},
        timeout=ClientTimeout(total=15),
    )


@pytest.mark.parametrize("status", [401, 503])
async def test_token_validation_http_failure(status: int) -> None:
    """Keep server outages retryable without reclassifying authentication HTTP errors."""
    mass = MagicMock()
    context = response_context({})
    response = context.__aenter__.return_value
    response.status = status
    response.raise_for_status.side_effect = ClientResponseError(MagicMock(), (), status=status)
    mass.http_session.get.return_value = context
    client = ListenBrainzPlaylistsClient(mass)
    with pytest.raises(ResourceTemporarilyUnavailable if status == 503 else ClientResponseError):
        await client.validate_token()
    response.json.assert_not_awaited()


async def test_token_validation_timeout() -> None:
    """A validation timeout must allow startup recovery rather than disabling the instance."""
    mass = MagicMock()
    mass.http_session.get.side_effect = TimeoutError
    with pytest.raises(ResourceTemporarilyUnavailable):
        await ListenBrainzPlaylistsClient(mass).validate_token()
