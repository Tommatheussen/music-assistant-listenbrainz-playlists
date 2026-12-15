"""Synthetic contract tests for ListenBrainz response decoding."""

from typing import Any

import pytest

from listenbrainz_playlists.api_models import (
    ListenBrainzPlaylist,
    ListenBrainzPlaylistPage,
    ListenBrainzTrack,
)

PLAYLIST_ID = "00000000-0000-4000-8000-000000000001"
RECORDING_ID = "00000000-0000-4000-8000-000000000002"
ARTIST_ID = "00000000-0000-4000-8000-000000000003"
RELEASE_ID = "00000000-0000-4000-8000-000000000004"
PLAYLIST_EXTENSION = "https://musicbrainz.org/doc/jspf#playlist"
TRACK_EXTENSION = "https://musicbrainz.org/doc/jspf#track"


def test_decode_playlist() -> None:
    """Flatten JSPF extensions while retaining source units, order and artist credits."""
    track = {
        "identifier": [f"https://musicbrainz.org/recording/{RECORDING_ID}"],
        "title": "Synthetic recording",
        "creator": "Synthetic artist",
        "album": "Synthetic album",
        "duration": 123456,
        "extension": {
            TRACK_EXTENSION: {
                "additional_metadata": {
                    "artists": [
                        {
                            "artist_mbid": ARTIST_ID,
                            "artist_credit_name": "Synthetic artist",
                            "join_phrase": " & ",
                        }
                    ]
                }
            }
        },
    }
    raw = {
        "identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}",
        "title": "Synthetic playlist",
        "annotation": "<p>Synthetic description</p>",
        "creator": "synthetic-bot",
        "date": "2026-01-01T00:00:00+00:00",
        "extension": {
            PLAYLIST_EXTENSION: {
                "created_for": "synthetic-user",
                "last_modified_at": "2026-01-02T00:00:00+00:00",
                "additional_metadata": {
                    "algorithm_metadata": {"source_patch": "weekly-jams"},
                    "expires_at": "2026-01-09T00:00:00+00:00",
                },
            }
        },
        "track": [track, track],
    }

    playlist = ListenBrainzPlaylist.from_jspf(raw)

    assert playlist.playlist_id == PLAYLIST_ID
    assert playlist.title == raw["title"]
    assert playlist.annotation == raw["annotation"]
    assert playlist.creator == "synthetic-bot"
    assert playlist.created_for == "synthetic-user"
    assert playlist.date == raw["date"]
    assert playlist.source_patch == "weekly-jams"
    assert playlist.last_modified_at == "2026-01-02T00:00:00+00:00"
    assert playlist.expires_at == "2026-01-09T00:00:00+00:00"
    assert playlist.tracks is not None
    assert len(playlist.tracks) == 2
    assert playlist.tracks[0] == playlist.tracks[1]
    recording = playlist.tracks[0]
    assert recording.recording_mbid == RECORDING_ID
    assert recording.title == "Synthetic recording"
    assert recording.creator == "Synthetic artist"
    assert recording.album == "Synthetic album"
    assert recording.duration_ms == 123456
    assert recording.artists[0].artist_mbid == ARTIST_ID
    assert recording.artists[0].name == "Synthetic artist"
    assert recording.artists[0].join_phrase == " & "


@pytest.mark.parametrize("null_fields", [False, True])
def test_optional_metadata(*, null_fields: bool) -> None:
    """Missing and null display metadata do not discard a valid recording identity."""
    track: dict[str, Any] = {
        "identifier": [f"https://musicbrainz.org/recording/{RECORDING_ID}"],
    }
    raw: dict[str, Any] = {
        "identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}",
        "track": [track],
    }
    if null_fields:
        raw.update(title=None, annotation=None, creator=None, date=None, extension=None)
        track.update(title=None, creator=None, album=None, duration=None, extension=None)
    playlist = ListenBrainzPlaylist.from_jspf(raw)
    assert playlist.title is None
    assert playlist.source_patch is None
    assert playlist.tracks is not None
    assert playlist.tracks[0].recording_mbid == RECORDING_ID
    assert playlist.tracks[0].title is None
    assert playlist.tracks[0].album is None
    assert playlist.tracks[0].duration_ms is None
    assert playlist.tracks[0].artists == ()


def test_listing_tracks_are_not_fetched() -> None:
    """An empty listing track array differs from a fetched empty detail response."""
    raw = {"identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}", "track": []}
    assert ListenBrainzPlaylist.from_jspf(raw, include_tracks=False).tracks is None
    assert ListenBrainzPlaylist.from_jspf(raw).tracks == ()


@pytest.mark.parametrize(
    ("release_id", "image_id"),
    [(None, 42), ("not-a-release-id", 42), (RELEASE_ID, None), (RELEASE_ID, 0), (RELEASE_ID, True)],
)
def test_invalid_cover_art_does_not_discard_recording(release_id: object, image_id: object) -> None:
    """Require both a release MBID and a positive integer image ID for optional artwork."""
    recording = ListenBrainzTrack.from_jspf(
        {
            "identifier": [f"https://musicbrainz.org/recording/{RECORDING_ID}"],
            "extension": {
                TRACK_EXTENSION: {
                    "additional_metadata": {"caa_release_mbid": release_id, "caa_id": image_id}
                }
            },
        }
    )
    assert recording.recording_mbid == RECORDING_ID
    assert recording.cover_url is None


@pytest.mark.parametrize(
    "raw",
    [
        {},
        {"identifier": 123},
        {"identifier": "https://listenbrainz.org/playlist/not-a-uuid"},
        {"identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}", "title": 123},
        {"identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}", "track": [{}]},
    ],
)
def test_invalid_response(raw: dict[str, Any]) -> None:
    """Reject invalid identity or field types instead of constructing falsely typed models."""
    with pytest.raises(ValueError, match=r"JSPF|UUID|recording"):
        ListenBrainzPlaylist.from_jspf(raw)


def test_decode_playlist_page() -> None:
    """Decode pagination and nested metadata without mistaking listing tracks for details."""
    page = ListenBrainzPlaylistPage.from_dict(
        {
            "count": 25,
            "offset": 0,
            "playlist_count": 1,
            "playlists": [
                {
                    "playlist": {
                        "identifier": f"https://listenbrainz.org/playlist/{PLAYLIST_ID}",
                        "title": "Synthetic playlist",
                        "track": [],
                    }
                }
            ],
        }
    )
    assert (page.count, page.offset, page.playlist_count) == (25, 0, 1)
    assert isinstance(page.playlists, tuple)
    assert len(page.playlists) == 1
    assert page.playlists[0].playlist_id == PLAYLIST_ID
    assert page.playlists[0].title == "Synthetic playlist"
    assert page.playlists[0].tracks is None


@pytest.mark.parametrize("field", ["count", "offset", "playlist_count"])
@pytest.mark.parametrize("value", [-1, True, 1.5, "25", None])
def test_invalid_pagination(field: str, value: Any) -> None:
    """Pagination fields must be non-negative integers, never coerced values or booleans."""
    raw = {"playlists": [], "count": 0, "offset": 0, "playlist_count": 0}
    raw[field] = value
    with pytest.raises(ValueError, match=field):
        ListenBrainzPlaylistPage.from_dict(raw)


@pytest.mark.parametrize("field", ["count", "offset", "playlist_count"])
def test_missing_pagination(field: str) -> None:
    """A missing pagination field is an invalid response, not an implicit zero."""
    raw = {"playlists": [], "count": 0, "offset": 0, "playlist_count": 0}
    del raw[field]
    with pytest.raises(ValueError, match=field):
        ListenBrainzPlaylistPage.from_dict(raw)
