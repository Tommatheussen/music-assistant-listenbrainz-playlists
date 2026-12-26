"""Constants for the ListenBrainz Playlists provider."""

from music_assistant_models.enums import ProviderFeature

SUPPORTED_FEATURES = {
    ProviderFeature.BROWSE,
}

CONF_USER_TOKEN = "user_token"  # noqa: S105 - config key
CONF_KEEP_OLD_PLAYLISTS = "keep_old_playlists"
CONF_ADD_LIBRARY_PLAYLISTS = "add_library_playlists"
CONF_JAMS_AND_EXPLORATIONS = "jams_and_explorations"
CONF_YEARLY_PLAYLISTS = "yearly_playlists"
# Keep the saved public-playlist option when expanding it to authenticated owned playlists.
CONF_PUBLIC_PLAYLISTS = "public_playlists"

DEFAULT_JAMS_AND_EXPLORATIONS = True
DEFAULT_YEARLY_PLAYLISTS = False
DEFAULT_PUBLIC_PLAYLISTS = False
DEFAULT_KEEP_OLD_PLAYLISTS = False
DEFAULT_ADD_LIBRARY_PLAYLISTS = False

CACHE_KEY = "playlist_metadata"
CACHE_RETENTION = 30 * 24 * 3600

PLAYLIST_EXTENSION = "https://musicbrainz.org/doc/jspf#playlist"
TRACK_EXTENSION = "https://musicbrainz.org/doc/jspf#track"

PLAYLIST_REFERENCES = {
    "latest-daily-jams": ("daily-jams", "Daily Jams", 0),
    "latest-weekly-jams": ("weekly-jams", "Weekly Jams", 0),
    "latest-weekly-exploration": ("weekly-exploration", "Weekly Exploration", 0),
    "previous-weekly-jams": ("weekly-jams", "Last Week's Jams", 1),
    "previous-weekly-exploration": ("weekly-exploration", "Last Week's Exploration", 1),
}
JAMS_AND_EXPLORATIONS_PATCHES = {patch for patch, _, _ in PLAYLIST_REFERENCES.values()}
