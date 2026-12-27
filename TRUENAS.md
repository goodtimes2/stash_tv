# TrueNAS SCALE

IP_SMASH is published as a Linux Docker image:

```text
ghcr.io/goodtimes2/stash_tv:latest
```

It runs on **TrueNAS SCALE 24.10 “Electric Eel” or newer**, where Apps use
Docker/Compose. It does **not** run on TrueNAS CORE (FreeBSD) or on the older
Kubernetes-based SCALE apps without an extra step.

Check the version in **System → About** or:

```bash
midclt call system.info | jq -r '.version'
```

- **24.10 / 25.04 / 25.10+** — Docker; install from the Apps UI.
- **24.04 “Dragonfish” or older** — Kubernetes-based Apps; this YAML is not
  used directly. Upgrade to 24.10+, use **Launch Docker Image** if present, or
  run a Linux VM with Docker.
- **CORE** — no Docker. Use a Linux VM (bhyve) with Docker, or migrate to
  SCALE.

## Install from the Apps UI

The image is public in GHCR, so no image build or Shell step is needed.

1. **Apps → Discover → Custom App → Install via YAML**.
2. Give the app a lowercase name such as `ip-smash`.
3. Paste the `docker-compose.truenas.yml` content and edit the placeholders:

   ```dotenv
   STASH_URL=http://YOUR_STASH_HOST:9999   # LAN address, not localhost
   STASH_API_KEY=                          # only if Stash auth is enabled
   IPTV_TOKEN=CHANGE_ME                    # generate one
   PUBLIC_URL=http://<truenas-ip>:8090     # what the TV uses
   TZ=America/Chicago
   MAX_STREAMS=1
   ```

4. Change the `hls` volume path if your pool/dataset is not `tank`.
5. Deploy.

If the GHCR package is private, either make it public in the GitHub package
settings or add GitHub Container Registry credentials in TrueNAS. The default
package is intended to be public.

The UI may generate its own container name. If you need the container named
exactly `IP_SMASH`, use the SSH `docker compose` route instead.

## Stash networking

- **Stash on another machine** — use its LAN IP.
- **Stash on this same TrueNAS** — use the TrueNAS LAN IP. `localhost` inside
  the container is the container itself. If Stash is not published on the LAN,
  use `http://host.docker.internal:<port>` and keep the `extra_hosts` line in
  the compose file.
- **Stash auth enabled** — put the API key in `STASH_API_KEY`. IP_SMASH only
  sends read queries and media GETs, but Stash API keys are full-access.
- **Port conflict** — change `8090:8090` to e.g. `8091:8090` and update
  `PUBLIC_URL` to `http://<truenas-ip>:8091`.

## Config notes

- `IPTV_TOKEN` is the bearer token in playlist/EPG/stream URLs.
- `XTREAM_USERNAME` / `XTREAM_PASSWORD` are the Xtream Codes login. Use a
  short, typeable password if you like.
- `CATCHUP_MINUTES=60` advertises and serves catch-up for the last hour.
- `SERIES_START_OFFSET=90` starts every Xtream series episode 1:30 in. Series
  → Studios in TiviMate gives each studio's scenes with next/previous; the
  episode is a copy remux into a temporary HLS playlist, not a transcode.
- `SERIES_START_SEGMENTS=6` waits for a small buffer of segments before the
  series playlist is served, so players do not receive a one-segment stub.
- `SERIES_MAX_SESSIONS=1` caps concurrent episode jobs. Copy jobs are cheap;
  4K transcodes are not, so one at a time is safest on a small NAS.
- `SERIES_IDLE_SECONDS=120` stops a running series/VOD job after two minutes
  with no playlist or segment request. This prevents an abandoned 4K
  transcode from pinning every CPU core. Raise it if you pause playback for
  long periods and want to resume without restarting the job.
- `SERIES_TRANSCODE=auto` copies H.264/AAC episodes up to `SERIES_MAX_HEIGHT`
  (default `1080`) and transcodes 4K/non-H.264 sources down to that height for
  the series wrapper. Set `SERIES_MAX_HEIGHT=720` if the device still
  struggles.
- `VOD_TRANSCODE=never` (default) serves Movies as the original MP4 with
  Range support, which is the most compatible path (and the 0.5 behavior).
  `auto` transcodes 4K/unsupported movies; `always` transcodes all of them.
- To make series episodes direct MP4s with no transcode, set
  `SERIES_START_OFFSET=0` and `SERIES_TRANSCODE=never`.
- `TALENTS_GENDER=f` adds a **Talents** series per female performer. Episodes
  are ordered youngest-first by the performer's age when each scene was
  released, using Stash birthdates. `m` is male-only, `both` adds
  Female/Male/Other subcategories as in-player filters, and `off` hides the
  category. `TALENTS_MIN_SCENES=2` skips one-scene performers.
  `TALENTS_SORT` chooses the list order: `scenes` (most scenes first), `age`
  (youngest performers first, using Stash birthdates), or `name`
  (alphabetical).
- `TAGS_SERIES=1` adds a **Tags** series per Stash tag, newest scenes first.
  `TAGS_MIN_SCENES=2` skips one-scene tags; `TAGS_SORT=scenes` puts the
  most-used tags first (`name` is alphabetical). Set `TAGS_SERIES=0` to hide
  the category.
- Movies can be filtered by **studio**, **talent** and **tag** categories:
  `VOD_STUDIO_CATEGORIES`, `VOD_TALENT_CATEGORIES` and
  `VOD_TAG_CATEGORIES` (all default `1`). A movie appears in every matching
  category. `VOD_STUDIO_MIN_SCENES`, `VOD_TALENT_MIN_SCENES` and
  `VOD_TAG_MIN_SCENES` skip tiny categories. Talent categories use the same
  `TALENTS_GENDER=f|m|both|off` filter.
- `VOD_SORT=age|recent|watched` orders Movies by the youngest performer's age,
  newest created, or most recently played within the `MAX_VOD_SCENES` window.
  `TAGS_EPISODE_SORT=age` applies the age rule inside tag series. Scenes with
  several performers prefer the youngest one matching `TALENTS_GENDER`, then
  fall back to any performer. Scenes without a birthdate/date sort last.
- `WATCH_TAG=1_watched_tv` tags a scene in Stash and records a play when a
  Movie, series episode or catch-up starts. **Recently watched** appears under
  Movies in watch order. Set `WATCH_TAG=` or `off` to disable; writes require
  Stash write access (a Stash API key is full-access). Live channels are not
  tagged.
- `MAX_STREAMS=1` is the safe default on a small NAS. Raise only if the CPU can
  handle more than one 720p transcode.
- Catch-up and on-demand playback use the original Stash files, not a
  transcoded archive.

## CPU expectations

TrueNAS boxes are often low-power. On a 4-core Linux host, one 720p transcode
uses about 1.4 cores. If the NAS stutters:

```dotenv
MAX_STREAMS=1
MAX_HEIGHT=480
VIDEO_PRESET=ultrafast
```

Hardware-accelerated encoding is not implemented yet. The app currently
leaves the one-hour catch-up window to the source files, so it does not need a
large DVR disk.

## Storage and permissions

- The image is roughly 500 MB of Docker storage.
- The `hls` volume holds transient segments; a 4-minute buffer at 720p is
  roughly 100 MB per active channel.
- The container runs as root; the host directory must be writable by root. If
  the dataset is locked down, adjust permissions or add `user: "0:0"` to the
  service.
- No database lives in the container. Configuration is the compose
  environment.

## Local build alternative

If you want to run an unreleased checkout instead of GHCR:

```bash
# on a Linux machine with Docker
cd ip-smash
docker build -t ip-smash:latest .
docker save ip-smash:latest | gzip > ip-smash-image.tar.gz
scp ip-smash-image.tar.gz admin@truenas:/mnt/<pool>/apps/ip-smash/
```

On TrueNAS, load it via **System Settings → Shell** (no SSH client required):

```bash
sudo docker load -i /mnt/<pool>/apps/ip-smash/ip-smash-image.tar.gz
```

Then change the compose `image:` to `ip-smash:latest` (or use the SSH
`docker compose` route). The GHCR path is the normal install.

## Updating

The GitHub Action publishes `latest`, version tags such as `0.8.0`, and
`sha-<commit>`. To update on TrueNAS:

- Apps UI: open the app, change the image tag if desired, and redeploy.
- SSH: `sudo docker compose pull && sudo docker compose up -d`.

Pin a version tag (for example `ghcr.io/goodtimes2/stash_tv:0.8.0`) if you do
not want automatic `latest` updates.

## Quick troubleshooting

**Image pull failed** — the GHCR package may be private. Make it public or add
registry credentials in TrueNAS.

**Stash unreachable** — `localhost` inside the container is wrong. Use the LAN
IP or `host.docker.internal`; check the port and API key.

**Permission denied on `/var/lib/ip-smash/hls`** — fix the dataset ownership or
run the service as root (`user: "0:0"`).

**Port already in use** — change the host side of the port mapping and
`PUBLIC_URL`.

**TV can't connect** — use the TrueNAS LAN IP, not `localhost`; check the
TrueNAS firewall and that the TV is on the same network.

**Stutters** — check `sudo docker stats IP_SMASH` and host load; set
`MAX_STREAMS=1`, `MAX_HEIGHT=480`, or `VIDEO_PRESET=ultrafast`.
