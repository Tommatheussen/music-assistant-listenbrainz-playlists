# ListenBrainz Playlists

Browse your [ListenBrainz](https://listenbrainz.org/) playlists in
[Music Assistant](https://www.music-assistant.io/). The playlists are read-only. Music Assistant
plays matching tracks from your existing music sources.

## Getting started

1. In Music Assistant, enable the community catalog in the Marketplace and install
   **ListenBrainz Playlists** if it is available for your server version. To try the plugin from
   this repository instead, see [Development](#development).
2. Add **ListenBrainz Playlists** under **Settings → Plugins** and enter your
   [ListenBrainz user token](https://listenbrainz.org/settings/).
3. Go to **Browse → ListenBrainz Playlists**. Enable **Your playlists** in the plugin settings to
   see playlists you own.

Music Assistant looks for matching tracks when you open or play a playlist. Unmatched tracks
stay visible but may not play.

## Playlist settings

| Option | What it does | Default |
| --- | --- | --- |
| **Your playlists** | Shows the public and private playlists you own on ListenBrainz. | Off |
| **Jams and explorations** | Shows Daily Jams, Weekly Jams and Weekly Exploration. | On |
| **Yearly playlists** | Shows Top Discoveries and Top Missed Recordings per year. | Off |
| **Add jams and explorations to the library** | Adds rotating Jams and Explorations to **Library → Playlists** with stable IDs. Requires **Jams and explorations**. | Off |
| **Keep old playlists** | Keeps cached playlists that ListenBrainz no longer lists. | Off |

Other Music Assistant users who can browse this plugin can also see your private ListenBrainz
playlists when **Your playlists** is on.

Playlists refresh every six hours by default. If **Keep old playlists** is off, the next successful
refresh removes playlists ListenBrainz no longer lists. Turning off a category hides its playlists
even when **Keep old playlists** is on.

## Library playlists and automations

Use `<instance_id>://playlist/<playlist_id>` in automations. Copy the part before `://` from an
edition's Browse URI, then use a playlist ID from the table below. For example,
`listenbrainz_playlists--a1B2c3D4://playlist/latest-weekly-jams` follows the latest Weekly Jams
instead of playing the same edition each time.

| Playlist | Playlist ID | What it plays |
| --- | --- | --- |
| **Daily Jams** | `latest-daily-jams` | The newest loaded Daily Jams edition |
| **Weekly Jams** | `latest-weekly-jams` | The newest loaded Weekly Jams edition |
| **Last Week's Jams** | `previous-weekly-jams` | The second-newest loaded Weekly Jams edition |
| **Weekly Exploration** | `latest-weekly-exploration` | The newest loaded Weekly Exploration edition |
| **Last Week's Exploration** | `previous-weekly-exploration` | The second-newest loaded Weekly Exploration edition |

**Last Week's** means the previous loaded edition, not necessarily one from last week.
The automation URIs work without adding the playlists to your library. Turning off
**Add jams and explorations to the library** leaves existing library entries in place.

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
