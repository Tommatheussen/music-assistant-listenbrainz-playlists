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
   you can opt into [five rotating library playlists](#library-playlists-and-automations).

You need at least one music source set up in Music Assistant for playback. ListenBrainz provides
the playlists, not the audio. Tracks that Music Assistant can't match to your library or music
sources stay visible but may be unavailable to play. The first time you open or play a playlist,
it may take a while for Music Assistant to find matches.

Choose which playlists appear in the plugin's settings:

| Option | Playlists | Default |
| --- | --- | --- |
| **Jams and explorations** | Daily Jams, Weekly Jams and Weekly Exploration | On |
| **Yearly playlists** | Top Discoveries and Top Missed Recordings for each available year | Off |

Only playlists already generated for your ListenBrainz account are shown, including Daily Jams
when available.

Disabled categories are hidden, including cached editions, and their tracks are not fetched.
Newly enabled categories appear from cache when available; otherwise, they are discovered on
the next scheduled check.

The plugin checks for new playlists every six hours. **Keep old playlists** is off by
default, so playlists that ListenBrainz no longer lists are removed from Browse and the cache on
the next successful check. Turn it on to keep those cached playlists without refreshing their
tracks. All enabled playlists still listed by ListenBrainz remain visible.

## Library playlists and automations

Turn on **Add playlists to the library** in the plugin's settings to add five read-only
entries under **Library → Playlists**. This option is off by default and applies per plugin instance.

| Library playlist | What it plays |
| --- | --- |
| **Daily Jams** | The newest loaded Daily Jams edition |
| **Weekly Jams** | The newest loaded Weekly Jams edition |
| **Last Week's Jams** | The second-newest loaded Weekly Jams edition |
| **Weekly Exploration** | The newest loaded Weekly Exploration edition |
| **Last Week's Exploration** | The second-newest loaded Weekly Exploration edition |

These are references, not copies. Each keeps the same Music Assistant library ID as its tracks
change with each edition. **Use the `library://playlist/<id>` URI in automations**, not the URI
of an individual edition from Browse. A reference stays empty until its edition has loaded;
if only one edition of a type is available, the last-week reference stays empty.
Turning the option off stops the plugin from adding these entries. Any it already added stay in the
library, continue to follow the latest editions, and keep their automation URIs.
Disabling **Jams and explorations** also stops new library entries from being added;
existing entries remain in the library but are empty until you enable the category again.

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
