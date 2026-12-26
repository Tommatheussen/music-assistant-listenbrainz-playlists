"""Read-only ListenBrainz playlist endpoints."""

from __future__ import annotations

import logging
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote

from aiohttp import ClientTimeout
from music_assistant_models.errors import InvalidDataError, RateLimited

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
    """Fetch public playlists without a ListenBrainz token."""

    throttler = _get_throttler()

    def __init__(self, mass: MusicAssistant) -> None:
        """Initialize the client with Music Assistant's HTTP session."""
        self.mass = mass
        self.logger = logging.getLogger(__name__)

    async def get_createdfor_playlists(self, username: str) -> list[ListenBrainzPlaylist]:
        """
        Fetch all public playlist metadata created for a user, without recordings.

        :param username: The ListenBrainz username.
        """
        return await self._get_playlists(f"user/{quote(username, safe='')}/playlists/createdfor")

    async def get_user_playlists(self, username: str) -> list[ListenBrainzPlaylist]:
        """
        Fetch all public playlist metadata owned by a user, without authentication.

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
        Fetch a public playlist, optionally decoding its recording metadata.

        :param playlist_id: The ListenBrainz playlist MBID.
        :param include_tracks: Whether to decode recordings from the returned payload.
        """
        result = await self._get_data(f"playlist/{quote(playlist_id, safe='')}")
        return ListenBrainzPlaylist.from_jspf(result["playlist"], include_tracks=include_tracks)

    @throttle_with_retries
    async def _get_data(self, endpoint: str) -> Any:
        """Fetch JSON using the shared ListenBrainz throttle and cooldown."""
        async with self.mass.http_session.get(
            f"{LB_BASE_URL}/{endpoint}",
            headers={"User-Agent": MASS_USER_AGENT},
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
