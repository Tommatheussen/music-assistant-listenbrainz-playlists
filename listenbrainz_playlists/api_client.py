"""Read-only ListenBrainz playlist endpoints."""

from __future__ import annotations

import logging
from http import HTTPStatus
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from aiohttp import ClientResponseError, ClientTimeout, ContentTypeError
from music_assistant_models.errors import (
    InvalidDataError,
    InvalidToken,
    MediaNotFoundError,
    RateLimited,
    ResourceTemporarilyUnavailable,
)

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import (
    ThrottlerManager,
    parse_retry_after,
    throttle_with_retries,
)

from .api_models import ListenBrainzPlaylist, ListenBrainzPlaylistPage

if TYPE_CHECKING:
    from music_assistant.mass import MusicAssistant

LB_BASE_URL = "https://api.listenbrainz.org/1"
REQUEST_TIMEOUT = ClientTimeout(total=15)


def _get_throttler() -> ThrottlerManager:
    """
    Share the server's popularity limiter even when its provider is not loaded.

    - Dev builds with server PR #9379 (e.g. 2.12.0.dev2026122503) use ``listenbrainz.client``.
    - Releases such as 2.11.2 and 2.12.0b2 use ``musicbrainz.listenbrainz``.
    - The 2.11.3 backport (server PR #9378) removes the old module without adding the new one,
      so all playlist instances share a local limiter instead.

    Check which module is present rather than comparing version strings.
    """
    for path in (
        "music_assistant.providers.listenbrainz.client",
        "music_assistant.providers.musicbrainz.listenbrainz",
    ):
        try:
            module = import_module(path)
        except ModuleNotFoundError as err:
            if err.name and (path == err.name or path.startswith(f"{err.name}.")):
                continue
            raise
        return cast("ThrottlerManager", module.ListenBrainzClient.throttler)
    return ThrottlerManager(rate_limit=1, period=1, retry_attempts=1)


class ListenBrainzPlaylistsClient:
    """Fetch public playlists and optionally authenticate private playlist reads."""

    throttler = _get_throttler()

    def __init__(self, mass: MusicAssistant, *, token: str | None = None) -> None:
        """Initialize the client with Music Assistant's HTTP session and optional token."""
        self.mass = mass
        self.logger = logging.getLogger(__name__)
        self._token = token

    async def validate_token(self) -> str:
        """Return the authenticated username, rejecting invalid or malformed responses."""
        try:
            result = await self._get_data("validate-token")
        except ClientResponseError as err:
            if 500 <= err.status < 600:
                raise ResourceTemporarilyUnavailable(
                    "ListenBrainz token validation is temporarily unavailable"
                ) from err
            raise
        except TimeoutError as err:
            raise ResourceTemporarilyUnavailable("ListenBrainz token validation timed out") from err
        if not isinstance(result, dict):
            raise InvalidDataError("Invalid ListenBrainz token validation response")
        if result.get("valid") is False:
            raise InvalidToken("Invalid ListenBrainz user token")
        username = result.get("user_name")
        if result.get("valid") is not True or not isinstance(username, str) or not username.strip():
            raise InvalidDataError("Invalid ListenBrainz token validation response")
        return username

    async def get_createdfor_playlists(self, username: str) -> list[ListenBrainzPlaylist]:
        """
        Fetch all public playlist metadata created for a user, without recordings.

        :param username: The ListenBrainz username.
        """
        return await self._get_playlists(f"user/{quote(username, safe='')}/playlists/createdfor")

    async def get_user_playlists(self, username: str) -> list[ListenBrainzPlaylist]:
        """
        Fetch owned playlist metadata, including private playlists for the token owner.

        :param username: The ListenBrainz username.
        """
        return await self._get_playlists(f"user/{quote(username, safe='')}/playlists")

    async def _get_playlists(self, endpoint: str) -> list[ListenBrainzPlaylist]:
        """Fetch and validate a complete paginated playlist listing without recordings."""
        playlists: list[ListenBrainzPlaylist] = []
        offset = 0
        while True:
            path = f"{endpoint}?offset={offset}" if offset else endpoint
            page = ListenBrainzPlaylistPage.from_dict(await self._get_data(path))
            remaining = page.playlist_count - offset
            if (
                page.offset != offset
                or remaining < 0
                or (remaining > 0 and page.count == 0)
                or len(page.playlists) != min(page.count, remaining)
            ):
                raise InvalidDataError("Incomplete ListenBrainz playlist listing")
            playlists.extend(page.playlists)
            self.logger.debug(
                "Fetched %s playlists at offset %s (%s/%s collected)",
                len(page.playlists),
                page.offset,
                len(playlists),
                page.playlist_count,
            )
            next_offset = page.offset + page.count
            if next_offset >= page.playlist_count:
                if len({playlist.playlist_id for playlist in playlists}) != page.playlist_count:
                    raise InvalidDataError("Inconsistent ListenBrainz playlist listing")
                return playlists
            offset = next_offset

    async def get_playlist(
        self, playlist_id: str, *, include_tracks: bool = True
    ) -> ListenBrainzPlaylist:
        """
        Fetch an accessible playlist, optionally decoding its recording metadata.

        :param playlist_id: The ListenBrainz playlist MBID.
        :param include_tracks: Whether to decode recordings from the returned payload.
        """
        try:
            result = await self._get_data(f"playlist/{quote(playlist_id, safe='')}")
            if not isinstance(result, dict) or not isinstance(
                playlist := result.get("playlist"), dict
            ):
                raise InvalidDataError("Expected a ListenBrainz playlist response object")
            return ListenBrainzPlaylist.from_jspf(playlist, include_tracks=include_tracks)
        except (ContentTypeError, ValueError) as err:
            raise InvalidDataError("Invalid ListenBrainz playlist details") from err
        except ClientResponseError as err:
            if err.status == HTTPStatus.NOT_FOUND:
                raise MediaNotFoundError("ListenBrainz playlist not found") from err
            raise

    @throttle_with_retries
    async def _get_data(self, endpoint: str) -> Any:
        """Fetch JSON using the shared ListenBrainz throttle and cooldown."""
        headers = {"User-Agent": MASS_USER_AGENT}
        if self._token:
            headers["Authorization"] = f"Token {self._token}"
        async with self.mass.http_session.get(
            f"{LB_BASE_URL}/{endpoint}",
            headers=headers,
            timeout=REQUEST_TIMEOUT,
        ) as response:
            if response.status == 429:
                backoff_time = parse_retry_after(response.headers.get("X-RateLimit-Reset-In"))
                self.logger.debug(
                    "ListenBrainz rate limited playlist request; cooldown=%s", backoff_time
                )
                raise RateLimited("ListenBrainz rate limit", backoff_time=backoff_time)
            response.raise_for_status()
            return await response.json(loads=json_loads)
