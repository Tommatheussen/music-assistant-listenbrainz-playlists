"""Pure conversion tests with synthetic ListenBrainz identities."""

import pytest
from music_assistant_models.enums import ExternalID
from music_assistant_models.media_items import Artist, Playlist, Track

from listenbrainz_playlists.api_models import (
    ListenBrainzArtist,
    ListenBrainzPlaylist,
    ListenBrainzTrack,
)
from listenbrainz_playlists.parsers import parse_artist, parse_playlist, parse_track

PROVIDER = "synthetic_playlist_instance"
PLAYLIST_ID = "00000000-0000-4000-8000-000000000001"


def test_parse_playlist() -> None:
    """Retain source ownership and a real source link without advertising edit support."""
    source = ListenBrainzPlaylist(
        playlist_id=PLAYLIST_ID,
        title="Synthetic playlist",
        annotation="<p>Synthetic &amp; personal.</p>\n<p>More&nbsp;music.</p>",
        creator="synthetic-bot",
        date=None,
        created_for="synthetic-user",
        source_patch="weekly-jams",
        last_modified_at=None,
        expires_at=None,
        tracks=None,
    )

    playlist = parse_playlist(source, PROVIDER)

    assert isinstance(playlist, Playlist)
    assert playlist.item_id == PLAYLIST_ID
    assert playlist.provider == PROVIDER
    assert playlist.name == "Synthetic playlist"
    assert playlist.owner == "synthetic-bot"
    assert playlist.is_editable is False
    assert playlist.metadata.description == "Synthetic & personal. More music."
    assert len(playlist.provider_mappings) == 1
    mapping = next(iter(playlist.provider_mappings))
    assert mapping.provider_domain == "listenbrainz_playlists"
    assert mapping.provider_instance == PROVIDER
    assert mapping.item_id == PLAYLIST_ID
    assert mapping.url == f"https://listenbrainz.org/playlist/{PLAYLIST_ID}"
    assert playlist.metadata.images is None


@pytest.mark.parametrize("artist_id", ["00000000-0000-4000-8000-000000000003", None])
def test_parse_artist(artist_id: str | None) -> None:
    """Use external artist identity only when the source provides a MusicBrainz ID."""
    source = ListenBrainzArtist(artist_mbid=artist_id, name="Synthetic artist", join_phrase=" & ")

    artist = parse_artist(source, PROVIDER)

    assert isinstance(artist, Artist)
    assert artist.item_id == (
        f"musicbrainz_artistid:{artist_id}" if artist_id else "Synthetic artist"
    )
    assert artist.provider == ("external" if artist_id else PROVIDER)
    assert artist.name == "Synthetic artist"
    assert artist.get_external_id(ExternalID.MB_ARTIST) == artist_id
    assert artist.provider_mappings == set()


def test_parse_track() -> None:
    """Use external recording identity without pretending ListenBrainz can stream it."""
    recording_id = "00000000-0000-4000-8000-000000000002"
    artists = (
        ListenBrainzArtist(
            artist_mbid="00000000-0000-4000-8000-000000000003",
            name="Synthetic first artist",
            join_phrase=" feat. ",
        ),
        ListenBrainzArtist(
            artist_mbid="00000000-0000-4000-8000-000000000004",
            name="Synthetic second artist",
            join_phrase="",
        ),
    )
    source = ListenBrainzTrack(
        recording_mbid=recording_id,
        title="Synthetic recording",
        creator="Synthetic first artist feat. Synthetic second artist",
        album="Synthetic album",
        duration_ms=123456,
        artists=artists,
    )

    track = parse_track(source, PROVIDER)

    assert isinstance(track, Track)
    assert track.provider == "external"
    assert track.item_id == f"musicbrainz_recordingid:{recording_id}"
    assert track.get_external_id(ExternalID.MB_RECORDING) == recording_id
    assert track.name == "Synthetic recording"
    assert track.duration == 123
    assert track.provider_mappings == set()
    assert track.position is None
    assert [artist.name for artist in track.artists] == [artist.name for artist in artists]
    assert [artist.mbid for artist in track.artists] == [artist.artist_mbid for artist in artists]
    assert track.album is not None
    assert track.album.name == "Synthetic album"
    assert track.album.provider == PROVIDER
    assert track.album.available is False
    assert track.album.external_ids == set()
    assert parse_track(source, PROVIDER) is not track


@pytest.mark.parametrize("creator", [None, "Synthetic combined artist credit"])
def test_parse_track_optional_metadata(creator: str | None) -> None:
    """Keep the recording identity and creator fallback when richer metadata is absent."""
    recording_id = "00000000-0000-4000-8000-000000000002"
    source = ListenBrainzTrack(
        recording_mbid=recording_id,
        title=None,
        creator=creator,
        album=None,
        duration_ms=None,
        artists=(),
    )

    track = parse_track(source, PROVIDER)

    assert track.name == recording_id
    assert track.mbid == recording_id
    assert track.duration == 0
    assert track.album is None
    assert [artist.name for artist in track.artists] == ([creator] if creator else [])
    assert all(artist.external_ids == set() for artist in track.artists)
