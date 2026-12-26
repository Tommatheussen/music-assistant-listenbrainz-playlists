"""Browse ListenBrainz generated and user-owned playlists in Music Assistant."""

from __future__ import annotations

from typing import TYPE_CHECKING, override

from music_assistant_models.background_task import TaskSchedule
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import SetupFailedError

from music_assistant.constants import CONF_PROVIDERS, CONF_USERNAME
from music_assistant.models.plugin import PluginProvider

from .api_client import ListenBrainzPlaylistsClient
from .config import PlaylistOptions
from .const import (
    CONF_ADD_LIBRARY_PLAYLISTS,
    CONF_JAMS_AND_EXPLORATIONS,
    CONF_KEEP_OLD_PLAYLISTS,
    CONF_USER_TOKEN,
    CONF_YEARLY_PLAYLISTS,
    CONF_YOUR_PLAYLISTS,
    DEFAULT_ADD_LIBRARY_PLAYLISTS,
    DEFAULT_JAMS_AND_EXPLORATIONS,
    DEFAULT_KEEP_OLD_PLAYLISTS,
    DEFAULT_YEARLY_PLAYLISTS,
    DEFAULT_YOUR_PLAYLISTS,
    SUPPORTED_FEATURES,
)
from .playlist import PlaylistManager

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.media_items import Artist, Playlist, Track
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType


async def setup(
    mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig
) -> ProviderInstanceType:
    """Initialize the provider for one settings entry."""
    return ListenBrainzPlaylistsProvider(mass, manifest, config, SUPPORTED_FEATURES)


class ListenBrainzPlaylistsProvider(PluginProvider):
    """Expose provider-owned playlists with external-ID recording metadata."""

    username: str = ""
    api: ListenBrainzPlaylistsClient
    playlists: PlaylistManager
    playlist_options: PlaylistOptions

    @property
    @override
    def instance_name_postfix(self) -> str | None:
        """Use the configured ListenBrainz username to distinguish instances."""
        return self.username or None

    @override
    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Return playlist category, retention and library options."""
        return (
            ConfigEntry(
                key=CONF_YOUR_PLAYLISTS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_YOUR_PLAYLISTS,
                category="playlist_selection",
            ),
            ConfigEntry(
                key=CONF_JAMS_AND_EXPLORATIONS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_JAMS_AND_EXPLORATIONS,
                category="playlist_selection",
            ),
            ConfigEntry(
                key=CONF_YEARLY_PLAYLISTS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_YEARLY_PLAYLISTS,
                category="playlist_selection",
            ),
            ConfigEntry(
                key=CONF_ADD_LIBRARY_PLAYLISTS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_ADD_LIBRARY_PLAYLISTS,
                category="general",
                depends_on=CONF_JAMS_AND_EXPLORATIONS,
            ),
            ConfigEntry(
                key=CONF_KEEP_OLD_PLAYLISTS,
                type=ConfigEntryType.BOOLEAN,
                default_value=DEFAULT_KEEP_OLD_PLAYLISTS,
                category="general",
            ),
        )

    async def handle_async_init(self) -> None:
        """Initialize the account and restore cached playlists or discover them on a cold start."""
        self.logger.debug("Initializing ListenBrainz playlists")
        remove_legacy_username = await self._initialize_account()

        self.playlist_options = PlaylistOptions(
            your_playlists=self.get_config_value(
                CONF_YOUR_PLAYLISTS, default=DEFAULT_YOUR_PLAYLISTS
            ),
            jams_and_explorations=self.get_config_value(
                CONF_JAMS_AND_EXPLORATIONS, default=DEFAULT_JAMS_AND_EXPLORATIONS
            ),
            yearly_playlists=self.get_config_value(
                CONF_YEARLY_PLAYLISTS, default=DEFAULT_YEARLY_PLAYLISTS
            ),
            keep_old_playlists=self.get_config_value(
                CONF_KEEP_OLD_PLAYLISTS, default=DEFAULT_KEEP_OLD_PLAYLISTS
            ),
            add_library_playlists=self.get_config_value(
                CONF_ADD_LIBRARY_PLAYLISTS, default=DEFAULT_ADD_LIBRARY_PLAYLISTS
            ),
        )
        self.playlists = PlaylistManager(self, self.playlist_options)
        await self.playlists.initialize()

        if remove_legacy_username:
            self.mass.config.remove(
                f"{CONF_PROVIDERS}/{self.instance_id}/setup_data/{CONF_USERNAME}"
            )

    async def _initialize_account(self) -> bool:
        """Validate credentials and report whether the legacy username can be removed."""
        username = self.get_setup_value(CONF_USERNAME)
        token = self.get_setup_value(CONF_USER_TOKEN)
        if username is not None and not isinstance(username, str):
            raise SetupFailedError("A ListenBrainz username must be text")
        if token is not None and not isinstance(token, str):
            raise SetupFailedError("A ListenBrainz token must be text")
        username = username if username and username.strip() else None
        token = token if token and token.strip() else None
        if not username and not token:
            raise SetupFailedError(
                "A ListenBrainz user token is required",
                translation_key="token_required",
                translation_owner="provider.listenbrainz_playlists",
            )

        self.api = ListenBrainzPlaylistsClient(self.mass, token=token)
        self.api.logger = self.logger
        token_username = await self.api.validate_token() if token else None
        if username and token_username and username.lower() != token_username.lower():
            raise SetupFailedError(
                "ListenBrainz token belongs to a different user",
                translation_key="username_mismatch",
                translation_owner="provider.listenbrainz_playlists",
            )
        self.username = token_username or username or ""
        if not token:
            self.logger.warning(
                "Username-only configuration is deprecated and only provides public playlists. "
                "Reconfigure this plugin with your ListenBrainz user token to access private playlists."
            )
        return bool(username and token_username)

    async def loaded_in_mass(self) -> None:
        """Register managed refreshes and add library playlist references if enabled."""
        task_id = f"refresh_{self.instance_id}"
        self.logger.debug("Registering playlist refresh task %s", task_id)
        task = self.mass.tasks.register_scheduled_task(
            task_id=task_id,
            name="Refresh ListenBrainz playlists",
            handler=self.playlists.refresh,
            schedule=TaskSchedule.hourly(every=6),
        )
        # Config changes reload the provider; a recent task run must not delay discovery.
        if task.schedule is not None and task.schedule.enabled:
            self.mass.tasks.run_task(task_id)
        if self.playlist_options.add_library_playlists:
            await self.playlists.ensure_library_references()

    @override
    async def unload(self, is_removed: bool = False) -> None:
        """Unregister the refresh task and cancel its active work."""
        self.logger.debug("Unregistering playlist refresh task (removed=%s)", is_removed)
        await self.mass.tasks.unregister_scheduled_task_and_wait(
            f"refresh_{self.instance_id}",
            clear_persisted_state=is_removed,
        )

    async def browse(self, path: str) -> list[Playlist]:
        """Return enabled playlists at the provider's browse root."""
        return await self.playlists.browse(path)

    async def get_playlist(self, prov_playlist_id: str) -> Playlist:
        """Return metadata of a loaded playlist."""
        return await self.playlists.get_playlist(prov_playlist_id)

    async def get_artist(self, prov_artist_id: str) -> Artist:
        """Return the published artist credit without external lookups."""
        return await self.playlists.get_artist(prov_artist_id)

    async def get_playlist_tracks(self, prov_playlist_id: str, page: int = 0) -> list[Track]:
        """Return the published track page without fetching or resolving recordings."""
        return await self.playlists.get_playlist_tracks(prov_playlist_id, page=page)
