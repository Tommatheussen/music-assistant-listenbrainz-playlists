"""Read-only playlist endpoints extending Music Assistant's ListenBrainz client."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from music_assistant_models.errors import InvalidDataError, RateLimited

from music_assistant.constants import MASS_USER_AGENT
from music_assistant.helpers.json import json_loads
from music_assistant.helpers.throttle_retry import parse_retry_after, throttle_with_retries
from music_assistant.providers.musicbrainz.listenbrainz import (
    LB_BASE_URL,
    REQUEST_TIMEOUT,
    ListenBrainzClient,
)

from .api_models import ListenBrainzPlaylist, ListenBrainzPlaylistPage


class ListenBrainzPlaylistsClient(ListenBrainzClient):
    """Fetch public playlists using the core client's shared session and throttler."""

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
        """Fetch JSON, sharing pacing and rate-limit cooldown with the core client."""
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
