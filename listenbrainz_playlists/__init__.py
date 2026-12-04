"""Browse ListenBrainz weekly playlist metadata in Music Assistant."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.enums import ProviderFeature
from music_assistant_models.errors import MediaNotFoundError, SetupFailedError

from music_assistant.constants import CONF_USERNAME
from music_assistant.models.plugin import PluginProvider

from .api_client import ListenBrainzPlaylistsClient
from .parsers import parse_playlist

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import Playlist, Track
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

SUPPORTED_FEATURES = {ProviderFeature.BROWSE}


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider for one settings entry."""
    return ListenBrainzPlaylistsProvider(mass, manifest, config, SUPPORTED_FEATURES)


class ListenBrainzPlaylistsProvider(PluginProvider):
    """Expose provider-owned playlist metadata without fetching any recordings."""

    _playlists: dict[str, Playlist]

    async def handle_async_init(self) -> None:
        """Load weekly playlist metadata once for this provider instance's lifetime."""
        username = self.get_setup_value(CONF_USERNAME)
        if not isinstance(username, str) or not username.strip():
            raise SetupFailedError("A ListenBrainz username is required")
        client = ListenBrainzPlaylistsClient(self.mass)
        sources = await client.get_createdfor_playlists(username)
        self._playlists = {
            source.playlist_id: parse_playlist(source, self.instance_id)
            for source in sources
            if source.source_patch in {"weekly-jams", "weekly-exploration"}
        }
        self.logger.debug("Loaded %s weekly playlists", len(self._playlists))

    async def browse(self, path: str) -> list[Playlist]:
        """Return weekly playlists at the provider's browse root."""
        if path != f"{self.instance_id}://":
            return []
        return list(self._playlists.values())

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return metadata of a loaded weekly playlist."""
        if playlist := self._playlists.get(prov_playlist_id):
            return playlist
        raise MediaNotFoundError(f"Playlist {prov_playlist_id} not found")

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return no tracks for now; recordings are deliberately not fetched yet."""
        await self.get_playlist(prov_playlist_id)
        return []
