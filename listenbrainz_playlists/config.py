"""Effective playlist options shared by the provider and playlist manager."""

from dataclasses import dataclass

DEFAULT_JAMS_AND_EXPLORATIONS = True
DEFAULT_YEARLY_PLAYLISTS = False
DEFAULT_KEEP_OLD_PLAYLISTS = False
DEFAULT_ADD_LIBRARY_PLAYLISTS = False


@dataclass(frozen=True, kw_only=True)
class PlaylistOptions:
    """Immutable playlist settings for one loaded provider instance."""

    jams_and_explorations: bool
    yearly_playlists: bool
    keep_old_playlists: bool
    add_library_playlists: bool
