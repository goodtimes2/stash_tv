# IP_SMASH

**IPTV live channels and an XMLTV guide for a local Stash library.**
Published image: `ghcr.io/goodtimes2/stash_tv:latest`.
One Docker container (`IP_SMASH`) turns the scenes that have files on disk into
per-studio live channels, optional per-show/performer/tag channels, and an
on-demand list. Point TiviMate, IPTV Smarters, Threadfin, VLC or any M3U/XMLTV
player at it. A small Stash UI plugin adds local-library counts and a link to
the app inside Stash.

```text
Stash library ──GraphQL──▶ IP_SMASH ──M3U + XMLTV──▶ IPTV app
   (local files)             │  ffmpeg
                             └── HLS live channels + direct VOD
```

## Why this is a container (and also a Stash plugin)

An IPTV player needs an HTTP endpoint for the playlist, guide, HLS segments and
media bytes. A Stash UI plugin can add a page to Stash, but it cannot serve
those endpoints, so the streaming part has to be its own process/container.
IP_SMASH therefore ships as:

- **`IP_SMASH` Docker container** — the actual M3U/EPG/HLS server, with the
  full status page, channel list and copyable playlist/EPG URLs.
- **`stash-plugin/ip_smash`** — a zero-build Stash UI plugin that adds an
  **IP_SMASH** nav item and page. It reads local scene/studio/show counts from
  Stash itself and links to the app. Stash's CSP only allows same-origin
  connections, so the plugin cannot call the app's API directly; the app page
  is one click away in a new tab.

## Local files only

Stash scenes can exist in two forms:

- **local** — a video file on disk. IP_SMASH can stream this.
- **metadata-only** — imported from StashDB for a subscription, with no file.
  There is no media for any player to open, so IP_SMASH cannot stream it.

That is a hard limit of the source, not a missing feature. The app and plugin
both show a clear "no local files" message with the Stash scene counts. The
bundled demo seeds four fake local clips so you can test the full player flow
without touching a real library.

## Quick start (demo library)

```bash
cd ip-smash
cp .env.example .env
# for the bundled demo, set these two lines:
#   STASH_URL=http://host.docker.internal:9976
#   DEMO_MODE=1
# also put a fixed IPTV_TOKEN in .env so URLs survive restarts
(cd demo && ./seed.sh)             # demo Stash: http://localhost:9976
docker compose up -d --build       # app: http://localhost:8090
```

The checked-out `.env` in this workspace already points at the demo instance
(`STASH_URL=http://host.docker.internal:9976`, `DEMO_MODE=1`, and
`PUBLIC_URL` set to this machine's LAN address). Open:

- `http://localhost:8090/` — status, channels, copyable playlist/EPG URLs.
- `http://localhost:9976/ip-smash` — the same status inside Stash's UI.
- `http://localhost:9976/` — the demo Stash instance.

The demo script generates the fake clips inside the Stash container, creates
two studios and two shows, and loads the UI plugin. Re-running it is safe.

## Connect an IPTV app

From the status page, copy the **playlist** URL:

```text
http://<server-lan-ip>:8090/iptv/<token>/playlist.m3u
```

Add it as an **M3U playlist** in your player. The guide URL is embedded
(`url-tvg`/`x-tvg-url`), but you can also paste the **EPG** URL separately.
Use the server's LAN address, not `localhost`, when the TV/phone is a
different device.

### Xtream Codes API

Many apps ask for **Xtream Codes** instead of (or as well as) an M3U URL.
IP_SMASH implements the de-facto panel API. On the status page there is an
**Xtream Codes login** card with:

```text
Server:   http://192.168.1.20:8090
Username: ip_smash
Password: <IPTV_TOKEN>
```

The password defaults to `IPTV_TOKEN`; set `XTREAM_PASSWORD` if you want a
separate one. The endpoints are:

- `player_api.php` — login, live/VOD/series categories and lists, VOD info,
  series info, short EPG and the simple data table.
- `get.php?type=m3u_plus` — the same M3U playlist as the token URL.
- `xmltv.php` — the XMLTV guide (gzip when the client accepts it).
- `/live/<user>/<pass>/<stream_id>.m3u8` — live HLS.
- `/movie/<user>/<pass>/<stream_id>.<ext>` — on-demand scene.
- `/series/<user>/<pass>/<episode_id>.<ext>` — an episode from a Stash show.

`allowed_output_formats` advertises **HLS (`m3u8`) only**. Legacy clients that
still request `/live/...ts` are redirected to the HLS URL. Movies and series
streams redirect to the direct Stash proxy (Range-capable, no transcode); the
player must follow the redirect. Most Xtream clients do. If one does not, use
the M3U playlist instead.

### Catch-up / rewind

Channels advertise `tv_archive=1` and `tv_archive_duration=60`. Past
programmes within the last hour are available as catch-up in clients that
support it (TiviMate, IPTV Smarters, etc.). Selecting one plays the original
Stash scene from its start; because that is the source file, seeking,
rewinding and fast-forwarding within the programme work normally.

Two URL forms are implemented:

```text
/streaming/timeshift.php?username=...&password=...&stream=<id>&start=YYYY-MM-DD:HH-MM&duration=60
/timeshift/<user>/<pass>/<duration>/<start>/<stream_id>.m3u8
```

Catch-up maps the requested start to the EPG programme (one Stash scene) and
redirects to the direct, Range-capable scene stream. It does **not** need the
channel to be live/transcoding at the time. It only covers the configured
`CATCHUP_MINUTES` window; older requests return 404. The M3U mode does not add
catch-up tags, so catch-up is an Xtream-mode feature.

What appears:

- `Live` — the optional "All local scenes" channel.
- `Studios` — one channel per Stash studio.
- `Shows` — one channel per Stash group/show (when `groups` is enabled).
- `Performers` / `Tags` — optional channel families.
- `On demand` — individual scenes that play directly from Stash from the
  start (no transcode). These are VOD entries, not live channels.

Live channels loop their scenes on a fixed clock anchored at 2026-01-01 in the
configured timezone. The guide and stream use the same clock, so tuning in
starts at the current programme's offset. A channel with only a few scenes
simply loops them forever.

### Studio series / next video

In Xtream mode, every studio is also exposed as a **series**:

- Categories → **Studios** → pick a studio.
- Its episodes are that studio's local scenes.
- Use the player's **next/previous episode** controls to skip to another video
  in the same studio without waiting for the live channel's schedule.
- `SERIES_START_OFFSET=90` starts every episode **1:30 in**; `0` starts at the
  beginning.
- Episodes are remuxed to a seekable HLS playlist with `-c copy` (no
  re-encode), so fast-forward/rewind work. ffmpeg runs ahead of playback and
  the playlist becomes a complete VOD within seconds; timestamps start at the
  intro offset.
- `SERIES_MAX_SESSIONS` (default `2`) caps concurrent episode remuxes. A
  finished remux is deleted after 30 minutes without requests, so a short
  binge briefly uses disk at roughly the size of one or two episodes.

This does not change the live channels or the `On demand` entries; it is an
additional Xtream series view. Stash groups, when present, still appear under
**Shows**.

### Talent series

Every performer becomes a series under **Categories → Talents**:

- Episodes are that performer's scenes from the loaded library.
- Episodes are ordered **youngest-first** by the performer's age when each
  scene was released. The age comes from Stash birthdates; scenes without a
  usable date fall back to their own chronology at the end.
- Episodes use the performer's Stash image as the series cover and are
  seekable/start at `SERIES_START_OFFSET`, exactly like studio episodes.
- `TALENTS_GENDER` selects the view:
  - `f` — female performers (`FEMALE` + `TRANSGENDER_FEMALE`).
  - `m` — male performers (`MALE` + `TRANSGENDER_MALE`).
  - `both` — everyone, split into **Talents - Female**, **Talents - Male**
    and **Talents - Other** categories in addition to **Talents**.
  - `off` — hide Talents.
- `TALENTS_MIN_SCENES` (default `2`) skips performers with only one scene in
  the loaded window.
- `TALENTS_SORT` sets the Talents list order: `name` (default, alphabetical),
  `scenes` (most scenes first), or `age` (youngest performers first, using
  Stash birthdates; performers without a birthdate sort last). Clients that
  sort internally may override this — set their sort to provider/default
  order to see it.

The gender filter uses Stash's performer `gender` metadata. Performers with
gender unset only appear in `both` (under **Talents - Other**).

Xtream itself has no per-series filter API — clients only see categories.
The split Talents categories are the standard-IPTV way to filter inside the
player; TiviMate's Series search and favorites also work on top of them.
`TALENTS_MIN_SCENES` is the server-side scene-count filter: raise it to keep
only performers with more scenes.

### Tag series

Every Stash tag becomes a series under **Categories → Tags**:

- Episodes are the newest scenes carrying that tag, capped at
  `MAX_SCENES_PER_CHANNEL`.
- Covers are the newest scene's screenshot; episode titles include studio and
  release date.
- `TAGS_SERIES=0` hides the category. `TAGS_MIN_SCENES` (default `2`) skips
  tags that only appear on one scene.
- `TAGS_SORT` sets the tag list order: `scenes` (default, most-used first) or
  `name`.
- `TAGS_EPISODE_SORT` sets the order inside a tag: `recent` (default, newest
  first) or `age` (youngest performer at scene time first).
- Tag episodes are seekable and start at `SERIES_START_OFFSET` like every
  other series episode.

Tags come from the loaded scene window, so the tag list reflects the same
`MAX_SCENES`/`MAX_SCENES_PER_CHANNEL` limits as the rest of the app.

### Movie filter categories

Xtream Movies can be filtered by **studio**, **talent** and **tag** using
categories (the standard IPTV filter mechanism):

- **Movies → On demand** keeps the full list.
- **Movies → Studios - <studio>** contains that studio's movies.
- **Movies → Talents - <performer>** contains movies featuring that
  performer. The same `TALENTS_GENDER` filter applies (`f`, `m`, `both`,
  `off`).
- **Movies → Tags - <tag>** contains titles carrying that tag.
- A movie appears in every matching category. The full `get_vod_streams`
  response lists all of them in `category_ids`, so clients that build the
  category list from that response (e.g. Chipper) see the filters.
- `VOD_STUDIO_CATEGORIES`, `VOD_TALENT_CATEGORIES` and `VOD_TAG_CATEGORIES`
  toggle each family. The `*_MIN_SCENES` settings skip tiny categories;
  defaults are studio `1`, talent `2`, tag `2`.
- `VOD_SORT` orders all Movies lists: `recent` (default, newest created),
  `age` (youngest performer at scene time first), or `watched` (most recently
  played first).
- This uses the same `MAX_VOD_SCENES` window as On demand. It is an Xtream
  feature; the M3U playlist still lists On demand only.

A scene can have several performers, so its age sort uses the **youngest
performer matching `TALENTS_GENDER`** (female for `f`, male for `m`, anyone
for `both`); if none match, any performer is used. Scenes with no usable
birthdate/date sort last. `TAGS_EPISODE_SORT=age` uses the same rule.

### Watch tracking

When playback starts for a Movie, series episode, or catch-up item, IP_SMASH
asynchronously:

- creates the `WATCH_TAG` (`1_watched_tv` by default) in Stash if needed and
  applies it to the scene;
- records a play in Stash (`last_played_at` and play count), so Stash's own
  history and filters see it too.

The new **Movies → Recently watched** category lists watched titles from the
VOD window in actual watch order. Set `VOD_SORT=watched` to order the main
On demand list that way too.

- `WATCH_TAG=` (empty) or `off` disables watch tracking entirely.
- A repeated Range/probe for the same scene within two minutes is ignored.
- Live channels are not tagged; this tracks Movies, series episodes and
  catch-up.
- Writes need Stash write access. Stash API keys are full-access; leave
  `STASH_API_KEY` empty only when Stash authentication is off.
- The Recently watched category uses the loaded VOD window
  (`MAX_VOD_SCENES`); the Stash tag and play history persist for all scenes.

### Series and On-demand compatibility

Movies and series take different paths:

- **Movies (On demand)** are normally served as the **original file** with
  Range support. `VOD_TRANSCODE=never` (default) keeps that direct MP4 path,
  which is the most compatible with phones and players.
  `VOD_TRANSCODE=auto` transcodes 4K/unsupported movies, and `always`
  transcodes every movie.
- **Series episodes** are wrapped so they can start at `SERIES_START_OFFSET`
  and support next/previous. `SERIES_TRANSCODE` controls that wrapper:
  - `auto` (default) — copy H.264/AAC episodes up to `SERIES_MAX_HEIGHT`
    (default `1080`); transcode 4K sources and non-H.264/unsupported audio to
    H.264/AAC at that height.
  - `always` — transcode every episode.
  - `never` — copy the original (fastest, but the device must support it).

  If you do not need the 1:30 intro skip, `SERIES_START_OFFSET=0` plus
  `SERIES_TRANSCODE=never` makes series episodes **direct MP4s** just like
  Movies: no transcode, no HLS wrapper, and fast-forward works.

Transcoded jobs are seekable HLS and use CPU like a live channel; they are
capped by `SERIES_MAX_SESSIONS`. Live channels always transcode.

Abandoned jobs are stopped: if no playlist or segment has been requested for
`SERIES_IDLE_SECONDS` (default `180`), the running ffmpeg process is killed
and its temp files are removed. Without this, a 4K transcode that the player
abandoned would keep using CPU until it finished. Completed jobs are still
kept for 30 minutes so a paused player can resume.

Series episodes and On-demand titles that are served as HLS advertise
`container_extension = m3u8`, so players choose their HLS path instead of
expecting an MP4. Direct MP4 titles keep their original extension. Refresh
the Xtream source after changing this so the client sees the new extensions.

If a device still cannot play 1080p, set `SERIES_MAX_HEIGHT=720`.

For playback diagnostics, set `LOG_LEVEL=DEBUG` and reproduce the problem.
The log shows what extension the client requested, the extension the app
chose, the `start`/transcode mode, every series playlist fetch, missing
segments, and any HTTP 4xx/5xx with the endpoint and user agent.

## TrueNAS

Runs on **TrueNAS SCALE 24.10+** (Docker/Compose), not on CORE or the older
Kubernetes-based SCALE apps. The image is public in GHCR, so install it from
**Apps → Discover → Custom App → Install via YAML** with
[`docker-compose.truenas.yml`](docker-compose.truenas.yml). See
[`TRUENAS.md`](TRUENAS.md) for the Stash networking, CPU and volume notes.

## Point it at your real Stash

Edit `.env`:

```dotenv
STASH_URL=http://host.docker.internal:9999
STASH_API_KEY=            # only if Stash authentication is enabled
IPTV_TOKEN=<random>       # python3 -c "import secrets; print(secrets.token_urlsafe(24))"
DEMO_MODE=0
TZ=America/Chicago
PUBLIC_URL=               # optional, e.g. http://192.168.1.20:8090
```

Then:

```bash
docker compose up -d
```

Open `http://<server>:8090/` and press **Refresh library**. If Stash runs in
another compose project, use its service name and network instead of
`host.docker.internal`:

```yaml
services:
  ip-smash:
    networks: [stash_net]
  # ...
networks:
  stash_net:
    external: true
    name: stash_default
```

…and set `STASH_URL=http://stash:9999`.

### Stash authentication

Create an API key in **Stash → Settings → Security**. Put it in
`STASH_API_KEY`. IP_SMASH sends it as the `ApiKey` header to GraphQL, image
and stream endpoints.

## Install the Stash UI plugin

The plugin is optional but gives you the status page inside Stash.

```bash
./scripts/install-plugin.sh /path/to/stash/config/plugins
# then Settings → Plugins → Reload plugins
```

For the Docker stacks here, that is usually:

```bash
./scripts/install-plugin.sh ../stash-test/config/plugins
```

It adds an **IP_SMASH** item to the main nav and a page at `/ip-smash`. On
first visit it assumes the app is on the same host at port `8090`; change the
**IP_SMASH app URL** field if it is elsewhere. The page shows the counts Stash
reports (`local` vs `total` scenes, studios, shows) and opens the app for the
playlist, guide and channel list. The plugin never proxies media, and Stash's
`connect-src 'self'` CSP means it deliberately does not fetch the app's API.

## Channels and guide

| Setting | Default | Meaning |
| --- | --- | --- |
| `CHANNEL_MODES` | `studios,groups` | Any of `studios`, `groups`, `performers`, `tags`. |
| `INCLUDE_ALL` | `1` | Add the single "All local scenes" channel. |
| `MIN_SCENES` | `1` | Skip a studio/show/etc. with fewer local scenes. |
| `MAX_CHANNELS` | `80` | Overall cap. Kinds are picked round-robin so shows are not crowded out by studios. |
| `MAX_SCENES` | `5000` | Most local scenes read from Stash per refresh. |
| `MAX_SCENES_PER_CHANNEL` | `300` | Scenes looped per channel. |
| `VOD_SCENES` | `1` | Add individual scenes under `On demand`. |
| `MAX_VOD_SCENES` | `250` | VOD entries in the playlist. |
| `EPG_DAYS` | `7` | Guide horizon. |
| `EPG_PAST_HOURS` | `6` | Guide history. |
| `EPG_MAX_PROGRAMS_PER_CHANNEL` | `1200` | Safety cap for very short scenes. A normal 20–40 minute scene never hits it. |
| `TZ` | `Etc/UTC` | Programme clock and local display times. |
| `CATALOG_TTL` | `1800` | Seconds before library metadata is refreshed. |
| `MAX_STREAMS` | `2` | Maximum channels transcoded simultaneously; a new channel evicts the least-recently-used one. Set to `1` on a small host. |
| `STREAM_IDLE_SECONDS` | `60` | Stop a channel's ffmpeg processes after this long without a player request. |
| `CATCHUP_MINUTES` | `60` | Xtream catch-up window; `0` disables catch-up. |
| `SERIES_START_OFFSET` | `0` | Start every Xtream series episode this many seconds in; `90` skips the first 1:30. |
| `SERIES_START_SEGMENTS` | `6` | Segments buffered before the series playlist is served; large enough to avoid a 1-segment HLS stub. |
| `SERIES_MAX_SESSIONS` | `2` | How many series episodes may remux/transcode at once. |
| `SERIES_IDLE_SECONDS` | `180` | Stop a running series/VOD job after this long without a playlist/segment request. |
| `SERIES_TRANSCODE` | `auto` | `auto`, `always`, or `never` series episode compatibility transcode. |
| `SERIES_MAX_HEIGHT` | `1080` | Maximum copied height; taller sources transcode down to this. |
| `VOD_TRANSCODE` | `never` | Movies: `never` (direct MP4), `auto` (transcode 4K/unsupported), or `always`. |
| `TALENTS_GENDER` | `both` | Talents series: `f`, `m`, `both` (split categories), or `off`. |
| `TALENTS_MIN_SCENES` | `2` | Minimum scenes for a performer to get a Talents series. |
| `TALENTS_SORT` | `name` | Talents list order: `name`, `scenes`, or `age` (youngest first). |
| `TAGS_SERIES` | `1` | Add one Xtream series per Stash tag. `0` hides Tags. |
| `TAGS_MIN_SCENES` | `2` | Minimum scenes for a tag to get a Tags series. |
| `TAGS_SORT` | `scenes` | Tags list order: `scenes` (most-used first) or `name`. |
| `TAGS_EPISODE_SORT` | `recent` | Scenes inside a tag: `recent` or `age` (youngest first). |
| `VOD_STUDIO_CATEGORIES` | `1` | Add a Movies category per studio (`Studios - <name>`). |
| `VOD_STUDIO_MIN_SCENES` | `1` | Minimum movies for a studio category. |
| `VOD_TALENT_CATEGORIES` | `1` | Add a Movies category per performer (`Talents - <name>`). |
| `VOD_TALENT_MIN_SCENES` | `2` | Minimum movies for a talent category. |
| `VOD_TAG_CATEGORIES` | `1` | Add a Movies category per tag (`Tags - <tag>`) for tag filtering. |
| `VOD_TAG_MIN_SCENES` | `2` | Minimum movies in the VOD window for a tag category. |
| `VOD_SORT` | `recent` | Movies order: `recent`, `age` (youngest first), or `watched` (last played first). |
| `WATCH_TAG` | `1_watched_tv` | Stash tag applied on playback start; empty/`off` disables watch tracking. |
| `ICON_DEBUG` | `0` | Log every channel/image request at INFO; use temporarily when logos are not loading. |

The EPG is generated from the cached catalog, so a library refresh can shift
the future schedule slightly. Streams that are already running keep their
current session.

## Streaming details

- **HLS** (`application/vnd.apple.mpegurl`) with 1-second segments and a
  4-minute sliding playlist. The app can answer a fresh channel in about
  1.5–2 seconds; TiviMate adds its own buffer on top. Switching is fast
  because the old channel is SIGKILLed and the muxer probes only a short
  prefix of the live pipe.
- Sources are normalised to **H.264/AAC, 720p, 30 fps** by default. Mixed
  codecs (H.264/HEVC/AV1, AAC/Opus, different sizes) and silent clips are all
  handled. ffmpeg reads directly from Stash, not through the app's HTTP thread,
  so a long scene does not tie up a web worker.
- Only channels a player is actually tuned to are transcoded. At most
  `MAX_STREAMS` (default 2) run at once; a new channel immediately SIGKILLs
  the least-recently-used one so a channel switch is not held up by a graceful
  shutdown. Idle channels stop after `STREAM_IDLE_SECONDS` (default 60). Set
  `MAX_STREAMS=1` on a small host. Switching channels costs the new ffmpeg
  startup plus the player's buffer; about 2 seconds on the app side, then
  TiviMate's buffering.
- One active channel is roughly **one CPU core**. The stream is transcoded live;
  it is not a direct file copy. If playback stutters, check host load, set
  `MAX_STREAMS=1`, lower `MAX_HEIGHT`, or use `VIDEO_PRESET=ultrafast`.
- On-demand and catch-up entries proxy the original Stash file with HTTP Range
  support, no transcode. They work when the player supports the source codec.

## Configuration reference

All settings are environment variables; see `.env.example` for comments.
The most useful:

```dotenv
STASH_URL=http://host.docker.internal:9999
STASH_API_KEY=
IPTV_PORT=8090
IPTV_TOKEN=...
PUBLIC_URL=
TZ=Etc/UTC
CHANNEL_MODES=studios,groups
INCLUDE_ALL=1
MAX_CHANNELS=80
VOD_SCENES=1
EPG_DAYS=7
MAX_HEIGHT=720
VIDEO_BITRATE=3500k

# Xtream Codes API
XTREAM_ENABLED=1
XTREAM_USERNAME=ip_smash
XTREAM_PASSWORD=          # blank = IPTV_TOKEN
```

`IPTV_PORT` is the host port. The container always listens on 8090.

## Troubleshooting

**"Connected, but there are no local video files"**
Stash has scenes but no files on disk. Check the counts on the status page;
this is normal for a metadata-only subscription library. Add local files, or
point `STASH_URL` at the Stash instance that has them.

**"Can't reach Stash" from inside the container**
`localhost` inside the container is the container, not the host. Use
`host.docker.internal:9999` (the compose file adds the host-gateway mapping),
the Stash service name on a shared Docker network, or the host's LAN IP.
Verify with:

```bash
docker exec IP_SMASH python -c \
  "import urllib.request; print(urllib.request.urlopen('http://host.docker.internal:9999/', timeout=5).status)"
```

**Playlist loads but a channel returns 503**
The first tune-in starts ffmpeg and waits for the first segment. Check the
container logs; the per-session ffmpeg log path is shown in `/api/status`
under `streams[].log`. Common causes: the scene file disappeared, Stash
returned 401 (wrong API key), or the server is too slow to encode.

**Guide is huge or apps choke**
The EPG is gzip-compressed when the client sends `Accept-Encoding: gzip`.
`EPG_MAX_PROGRAMS_PER_CHANNEL` caps pathological short-scene loops. Lower
`EPG_DAYS` or `MAX_CHANNELS` for very large libraries.

**The TV can't reach the URLs**
The URLs are built from the request host, so opening the app via
`localhost` produces `localhost` links. Open the status page via the server's
LAN IP, or set `PUBLIC_URL` explicitly. Do not expose the port to the
internet: the token in the URL is the only password.

**Reverse proxy / HTTPS**
Set `PUBLIC_URL` to the external base URL, and make sure `/iptv/*` is proxied
with streaming (no buffering) and long read timeouts. The guide and playlist
are static-ish; HLS segments are short-lived files.

## Security

- The IPTV token is a bearer secret in the URL path. Treat the playlist/EPG
  links like passwords.
- No other authentication is built in. Run it on a trusted LAN or behind your
  own reverse-proxy auth. Do not publish port 8090 directly.
- The `/api/status` endpoint exposes the playlist/EPG URLs (and therefore the
  token). It is same-origin only; the Stash UI plugin does not call it (Stash's
  CSP blocks cross-origin fetches). Treat the endpoint as sensitive and do not
  expose the app to untrusted networks.

## Repository layout

```text
ip-smash/
  ip_smash/            Flask app, Stash client, catalog, schedule, guide,
                       streams, Xtream Codes API
  templates/           status page
  stash-plugin/        optional Stash UI plugin (ip_smash.yml/.js/.css)
  demo/                throwaway Stash stack + seed.py (fake local clips)
  docker-compose.yml   the IP_SMASH container (local build)
  docker-compose.truenas.yml  TrueNAS SCALE compose (GHCR image)
  TRUENAS.md           TrueNAS SCALE install guide
  Dockerfile           python + ffmpeg
  .env.example         all settings, commented
```

## Known limitations

- No remote/stream-link playback: metadata-only scenes have no direct media.
- Live channels are transcoded; no hardware acceleration is configured by
  default. Add `/dev/dri` and an ffmpeg `-hwaccel` variant if you need it.
- Catch-up is limited to `CATCHUP_MINUTES` (default 60) and is served from the
  original Stash files. It is per-programme, not a continuous 1-hour scrub bar
  on the live channel. The live HLS window itself is only a few segments.
- No per-user playlists or tokens yet; one token grants the whole library.
- IPTV apps differ in HLS/VOD support. Xtream clients can use HLS or TS live
  output; VOD/series rely on redirects, so use the M3U playlist if a client
  refuses them.
- Xtream series include both Stash groups (`Shows`) and studios (`Studios`); a
  scene in several groups appears in each series.
