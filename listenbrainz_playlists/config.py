"""Effective playlist options shared by the provider and playlist manager."""

from dataclasses import dataclass


@dataclass(frozen=True, kw_only=True)
class PlaylistOptions:
    """Immutable playlist settings for one loaded provider instance."""

    your_playlists: bool
    jams_and_explorations: bool
    yearly_playlists: bool
    keep_old_playlists: bool
    add_library_playlists: bool
