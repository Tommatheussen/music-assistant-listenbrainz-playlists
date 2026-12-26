# ListenBrainz Playlists

Bring your personalized [ListenBrainz](https://listenbrainz.org/) playlists into
[Music Assistant](https://www.music-assistant.io/). ListenBrainz generates the
playlists from your listening history. The plugin shows them in Music Assistant and plays
matching tracks through the music sources you already use.

## Getting started

1. In Music Assistant, enable the community catalog in the Marketplace and install
   **ListenBrainz Playlists** if it is available for your server version. To try the plugin from
   this repository instead, see [Development](#development).
2. Add **ListenBrainz Playlists** under **Settings → Plugins** and enter your ListenBrainz
   username. You don't need a ListenBrainz password or API token.
3. Go to **Browse → ListenBrainz Playlists** to pick an individual edition. For automations,
   use the [stable URIs for rotating playlists](#library-playlists-and-automations).

You need at least one music source set up in Music Assistant for playback. ListenBrainz provides
the playlists, not the audio. Tracks that Music Assistant can't match to your library or music
sources stay visible but may be unavailable to play. The first time you open or play a playlist,
it may take a while for Music Assistant to find matches.

Choose which playlists appear in the plugin's settings:

| Option | Playlists | Default |
| --- | --- | --- |
| **Jams and explorations** | Daily Jams, Weekly Jams and Weekly Exploration | On |
| **Yearly playlists** | Top Discoveries and Top Missed Recordings for each available year | Off |
| **Your public playlists** | Public playlists owned by your configured ListenBrainz user | Off |

Generated playlists only appear once ListenBrainz has made them for your account. The plugin
does not fetch private playlists.

Disabled categories are hidden, including cached editions, and their tracks are not fetched.
Saving playlist settings queues a refresh as soon as the plugin reloads, unless its refresh task
is disabled. Newly enabled playlists appear in Browse as soon as they are discovered.

The plugin checks for new playlists every six hours. **Keep old playlists** is off by
default, so playlists that ListenBrainz no longer lists are removed from Browse and the cache on
the next successful check. Turn it on to keep those cached playlists without refreshing their
tracks. All enabled playlists still listed by ListenBrainz remain visible.

For your public playlists, the plugin reuses cached tracks when ListenBrainz reports the same
last-modified timestamp and fetches the playlist again if the timestamp changes or is missing.
Yearly playlists are not expected to change, so the plugin reuses their tracks once fetched.

## Library playlists and automations

For automations, use the stable Music Assistant URI
`<instance_id>://playlist/<playlist_id>`. These playlist IDs follow the latest or previous
loaded edition. A URI copied from an individual edition in Browse points to that edition only.

Use the full Music Assistant instance ID for your ListenBrainz account, not your username or just
`listenbrainz_playlists`. Reuse the part before `://` from that account's Browse edition URI, or look
up `instance_id` in Music Assistant's `providers` API response. For example, if your instance ID is
`listenbrainz_playlists--a1B2c3D4`, use
`listenbrainz_playlists--a1B2c3D4://playlist/latest-weekly-jams` for Weekly Jams. If you remove and
re-add the plugin instance, update your automations with the new instance ID.

| Playlist | Playlist ID | What it plays |
| --- | --- | --- |
| **Daily Jams** | `latest-daily-jams` | The newest loaded Daily Jams edition |
| **Weekly Jams** | `latest-weekly-jams` | The newest loaded Weekly Jams edition |
| **Last Week's Jams** | `previous-weekly-jams` | The second-newest loaded Weekly Jams edition |
| **Weekly Exploration** | `latest-weekly-exploration` | The newest loaded Weekly Exploration edition |
| **Last Week's Exploration** | `previous-weekly-exploration` | The second-newest loaded Weekly Exploration edition |

A rotating playlist is empty until the corresponding edition's tracks have loaded. The two
**Last Week's** entries use the previous loaded edition, which may not be from the previous
calendar week. This depends on the playlists the ListenBrainz created for your account, there have been issues in the past with generating the playlists.
They stay empty if only one edition of that type has loaded.

Turn on **Add playlists to the library** to show these five read-only references under
**Library → Playlists**. This option is off by default, applies per plugin instance, and isn't
required for the stable automation URIs. Turning it off stops adding entries but does not
remove existing ones. Existing `library://playlist/<id>` URIs still work for those entries.
Disabling **Jams and explorations** leaves the rotating playlists empty and stops new library
entries from being added.

Individual editions remain under **Browse → ListenBrainz Playlists** and follow **Keep old playlists**.
The plugin does not create or edit anything on ListenBrainz.

## Development

### Run from a checkout

Open this repository in VS Code with the **Dev Containers** extension and choose **Reopen in
Container**. When setup finishes, run the **Run Music Assistant** task or press **F5**.

On macOS or Linux, you can also run outside the dev container with Python 3.14 or newer,
[uv](https://docs.astral.sh/uv/), and ffmpeg 8 or newer:

```sh
uv sync --locked
./scripts/run.sh
```

Open <http://localhost:8095> and follow the plugin setup steps above. The script loads the plugin
from this checkout and keeps test data in `.data/`. Restart the dev server after changing the code.
A source checkout does not bundle Music Assistant's streaming service credentials. To try
playback with a local music source, use a file that has the same MusicBrainz recording ID as an
entry in your ListenBrainz playlist.

### Run with the Music Assistant dev image

To test the local plugin with the official Music Assistant dev image, run this from the repository
root. This uses the server bundled in the image rather than the version pinned in `pyproject.toml`.

```sh
docker run --rm \
  -p 127.0.0.1:8095:8095 \
  -v ma-listenbrainz-dev:/data \
  --mount "type=bind,source=$PWD,target=/dev-providers,readonly" \
  -e PYTHONDEVMODE=1 \
  ghcr.io/music-assistant/server:dev \
  --dev-providers-dir /dev-providers
```

Open <http://localhost:8095> and use the web player for local testing. The port mapping above
only exposes the server on this machine; network speakers may need a different network setup.

### Tests and releases

Run `uv run pytest` for the network-free test suite and `uv run pre-commit run --all-files` for
linting, formatting, type checking, and spelling checks.

The development server version is pinned in [`pyproject.toml`](pyproject.toml). To update it,
pass a server release version to `uv run python scripts/server_pin.py`, then run `uv lock`.

See the [community catalog rules](https://github.com/music-assistant/.github/blob/main/COMMUNITY_CATALOG_RULES.md)
and [maintainer guide](https://github.com/music-assistant/community-catalog/blob/main/MAINTAINING.md)
for release and submission requirements.

## Licence

[Apache-2.0](LICENSE).
