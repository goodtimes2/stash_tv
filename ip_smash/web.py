"""Flask HTTP surface: status page, M3U, XMLTV, HLS and media proxy."""

from __future__ import annotations

import gzip
import hmac
import logging
import os
import threading
import time
from datetime import datetime, timezone
from functools import wraps
from typing import Any, Callable

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from .catalog import Catalog, CatalogSnapshot
from .config import Config
from .guide import (
    build_epg,
    build_m3u,
    epg_url,
    image_url,
    playlist_url,
)
from .schedule import Schedule
from .series import SeriesError, SeriesManager, needs_transcode
from .stash import Scene
from .streams import StreamError, StreamManager
from .watch import WatchTracker
from .xtream import bp as xtream_bp

log = logging.getLogger(__name__)

PLACEHOLDER_PNG = (
    b"iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk"
    b"+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class AppState:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.catalog = Catalog(config)
        self._lock = threading.RLock()
        self._snapshot = CatalogSnapshot()
        self._schedule = Schedule(config, self._snapshot)
        self.streams = StreamManager(config, self.catalog, self._schedule)
        self.series = SeriesManager(config)
        self.watch = WatchTracker(config, self.catalog.client)
        self._epg_cache_key: tuple = ()
        self._epg_cache_body = b""

    def guide(self, force: bool = False) -> tuple[CatalogSnapshot, Schedule]:
        snapshot = self.catalog.get(force=force)
        with self._lock:
            if snapshot is not self._snapshot:
                self._snapshot = snapshot
                self._schedule = Schedule(self.config, snapshot)
                self.streams.schedule = self._schedule
                self._epg_cache_key = ()
                self._epg_cache_body = b""
            return snapshot, self._schedule

    def cached_epg(
        self, snapshot: CatalogSnapshot, schedule: Schedule, base_url: str
    ) -> bytes:
        # Regenerate at most once a minute; the guide moves with the clock.
        key = (
            snapshot.fetched_at,
            base_url,
            self.config.token,
            int(time.time() // 60),
        )
        with self._lock:
            if key == self._epg_cache_key and self._epg_cache_body:
                return self._epg_cache_body
            body = build_epg(self.config, snapshot, schedule, base_url)
            self._epg_cache_key = key
            self._epg_cache_body = body
            return body

    def shutdown(self) -> None:
        self.watch.shutdown()
        self.streams.shutdown()
        self.series.shutdown()


def create_app(config: Config | None = None) -> Flask:
    config = config or Config.from_env()
    logging.basicConfig(
        level=getattr(logging, str(os.getenv("LOG_LEVEL", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = Flask(__name__, template_folder="../templates")
    app.config["IP_SMASH_CONFIG"] = config
    state = AppState(config)
    app.config["IP_SMASH_STATE"] = state
    app.register_blueprint(xtream_bp)

    @app.get("/")
    def index() -> str:
        snapshot, schedule = state.guide()
        base_url = _base_url(config)
        return render_template(
            "index.html",
            config=config,
            snapshot=snapshot,
            schedule=schedule,
            base_url=base_url,
            playlist=playlist_url(config, base_url),
            epg=epg_url(config, base_url),
            channels=_channel_payload(config, snapshot, schedule, base_url),
            streams=state.streams.status(),
            now=schedule.now(),
            xtream_enabled=config.xtream_enabled,
            xtream_username=config.xtream_username,
            xtream_password=config.xtream_password,
            xtream_server=base_url,
        )

    @app.get("/healthz")
    def healthz() -> Response:
        return jsonify({"ok": True, "version": config.version})

    @app.get("/api/status")
    def api_status() -> Response:
        snapshot, schedule = state.guide()
        return jsonify(_status_payload(config, snapshot, schedule, state))

    @app.post("/api/refresh")
    def api_refresh() -> Response:
        snapshot, schedule = state.guide(force=True)
        return jsonify(_status_payload(config, snapshot, schedule, state))

    @app.route("/iptv/<token>/playlist.m3u", methods=["GET", "HEAD"])
    @_token_required(config)
    def playlist(token: str) -> Response:
        snapshot, schedule = state.guide()
        body = build_m3u(config, snapshot, _base_url(config))
        response = _maybe_gzip(body.encode("utf-8"), "audio/x-mpegurl")
        response.headers["Content-Disposition"] = 'inline; filename="ip_smash.m3u"'
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.route("/iptv/<token>/epg.xml", methods=["GET", "HEAD"])
    @_token_required(config)
    def epg(token: str) -> Response:
        snapshot, schedule = state.guide()
        body = state.cached_epg(snapshot, schedule, _base_url(config))
        response = _maybe_gzip(body, "application/xml")
        response.headers["Cache-Control"] = "public, max-age=60"
        return response

    @app.route("/iptv/<token>/stream/<channel_id>.m3u8", methods=["GET", "HEAD"])
    @_token_required(config)
    def live_stream(token: str, channel_id: str) -> Response:
        snapshot, schedule = state.guide()
        if not snapshot.channel(channel_id):
            abort(404)
        try:
            session = state.streams.get_live(channel_id)
            body = state.streams.playlist_for(session)
        except StreamError as exc:
            log.warning("stream start failed for %s: %s", channel_id, exc)
            return Response(
                f"# IP_SMASH stream error\n# {exc}\n",
                status=503,
                mimetype="text/plain",
            )
        response = Response(body, mimetype="application/vnd.apple.mpegurl")
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/iptv/<token>/hls/<session_id>/<filename>")
    @_token_required(config)
    def hls_file(token: str, session_id: str, filename: str) -> Response:
        path = state.streams.segment_path(session_id, filename)
        if not path:
            abort(404)
        mimetype = "application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t"
        response = send_file(path, mimetype=mimetype, conditional=True)
        response.headers["Cache-Control"] = "public, max-age=60"
        return response

    @app.route("/iptv/<token>/raw/<scene_id>", methods=["GET", "HEAD"])
    @_token_required(config)
    def raw_scene(token: str, scene_id: str) -> Response:
        if not scene_id.isdigit():
            abort(404)
        snapshot, _schedule = state.guide()
        scene = _find_scene(snapshot, scene_id)
        if scene and request.method == "GET":
            state.watch.mark(scene)
        return _proxy_scene(state, scene_id)

    @app.route(
        "/iptv/<token>/vod/<scene_id>.<extension>", methods=["GET", "HEAD"]
    )
    @_token_required(config)
    def vod_scene(token: str, scene_id: str, extension: str) -> Response:
        if not scene_id.isdigit() or not extension.isalnum():
            abort(404)
        snapshot, _schedule = state.guide()
        scene = _find_scene(snapshot, scene_id)
        if scene and request.method == "GET":
            state.watch.mark(scene)
        if scene and needs_transcode(config, scene, config.vod_transcode):
            return redirect(
                url_for(
                    "start_scene",
                    token=token,
                    scene_id=scene_id,
                    extension=extension,
                    offset=0,
                    transcode=1,
                ),
                code=302,
            )
        return _proxy_scene(state, scene_id)

    @app.route(
        "/iptv/<token>/start/<scene_id>.<extension>", methods=["GET", "HEAD"]
    )
    @_token_required(config)
    def start_scene(token: str, scene_id: str, extension: str) -> Response:
        if not scene_id.isdigit() or not extension.isalnum():
            abort(404)
        try:
            offset = int(request.args.get("offset", config.series_start_offset))
        except (TypeError, ValueError):
            offset = config.series_start_offset
        offset = max(0, min(offset, 3600))
        snapshot, _schedule = state.guide()
        scene = _find_scene(snapshot, scene_id)
        if scene and request.method == "GET":
            state.watch.mark(scene)
        mode = (request.args.get("transcode") or "auto").lower()
        if mode == "1":
            transcode = True
        elif mode == "0":
            transcode = False
        else:
            transcode = needs_transcode(config, scene) if scene else False
        log.info(
            "start scene=%s requested_ext=%s offset=%s mode=%s transcode=%s ua=%s",
            scene_id,
            extension,
            offset,
            mode,
            transcode,
            request.headers.get("User-Agent", "")[:80],
        )
        if offset <= 0 and not transcode:
            return _proxy_scene(state, scene_id)
        if scene is None:
            log.warning(
                "series scene %s is not in the catalog; using direct stream",
                scene_id,
            )
            return _proxy_scene(state, scene_id)
        try:
            session = state.series.get_episode(scene, offset, transcode)
        except SeriesError as exc:
            # Fall back to the original file (seekable, but from the start)
            # rather than failing the episode outright.
            log.warning("series job failed for %s: %s", scene_id, exc)
            return _proxy_scene(state, scene_id)
        return redirect(
            url_for(
                "series_file",
                token=token,
                session_id=session.id,
                filename="index.m3u8",
            ),
            code=302,
        )

    @app.get("/iptv/<token>/series/<session_id>/<filename>")
    @_token_required(config)
    def series_file(token: str, session_id: str, filename: str) -> Response:
        ua = request.headers.get("User-Agent", "")[:80]
        if filename.endswith(".m3u8"):
            log.info("series playlist session=%s ua=%s", session_id, ua)
            session = state.series.get_session(session_id)
            if not session:
                log.warning(
                    "series playlist missing session=%s ua=%s", session_id, ua
                )
                abort(404)
            try:
                body = state.series.playlist_for(session)
            except SeriesError:
                log.warning(
                    "series playlist not ready session=%s ua=%s",
                    session_id,
                    ua,
                )
                abort(404)
            response = Response(body, mimetype="application/vnd.apple.mpegurl")
            response.headers["Cache-Control"] = "no-store"
            return response
        path = state.series.segment_path(session_id, filename)
        if not path:
            log.warning(
                "series segment missing session=%s file=%s ua=%s",
                session_id,
                filename,
                ua,
            )
            abort(404)
        log.debug("series segment session=%s file=%s", session_id, filename)
        response = send_file(path, mimetype="video/mp2t", conditional=True)
        response.headers["Cache-Control"] = "public, max-age=3600"
        return response

    @app.get("/iptv/<token>/img/<kind>/<object_id>")
    @_token_required(config)
    def image(token: str, kind: str, object_id: str) -> Response:
        if kind not in {"scene", "studio", "performer", "group"}:
            abort(404)
        if config.icon_debug:
            log.info("image request %s/%s", kind, object_id)
        try:
            upstream = state.catalog.client.open_image(kind, object_id)
        except Exception as exc:
            log.warning("image proxy failed for %s/%s: %s", kind, object_id, exc)
            return _placeholder()
        if upstream.status_code != 200:
            log.warning(
                "image %s/%s upstream HTTP %s (%s)",
                kind,
                object_id,
                upstream.status_code,
                upstream.headers.get("Content-Type", "unknown"),
            )
            upstream.close()
            return _placeholder()

        content_type = upstream.headers.get("Content-Type", "unknown")
        if config.icon_debug:
            log.info("image %s/%s -> %s", kind, object_id, content_type)
        else:
            log.debug("image %s/%s -> %s", kind, object_id, content_type)

        def generate():
            try:
                for chunk in upstream.iter_content(chunk_size=64 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()

        headers = {}
        # requests already decompresses gzip. Forwarding the compressed
        # Content-Length would make Waitress truncate the image (and log a
        # content-length warning), so let the response stream normally.
        encoded = bool(upstream.headers.get("Content-Encoding"))
        for name in ("Content-Type", "Content-Length", "ETag", "Last-Modified"):
            if name == "Content-Length" and encoded:
                continue
            value = upstream.headers.get(name)
            if value:
                headers[name] = value
        if "Content-Type" not in headers:
            headers["Content-Type"] = "image/jpeg"
        response = Response(generate(), headers=headers)
        response.headers["Cache-Control"] = "public, max-age=86400"
        return response

    @app.errorhandler(404)
    def not_found(_error):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": "not found"}), 404
        return Response("Not found\n", status=404, mimetype="text/plain")

    @app.after_request
    def log_http_error(response: Response) -> Response:
        if response.status_code >= 400:
            log.warning(
                "HTTP %s endpoint=%s status=%s ua=%s",
                request.method,
                request.endpoint or "unknown",
                response.status_code,
                request.headers.get("User-Agent", "")[:80],
            )
        return response

    return app


def _find_scene(snapshot: CatalogSnapshot, scene_id: str) -> Scene | None:
    for scene in snapshot.scenes:
        if scene.id == scene_id:
            return scene
    return None


def _proxy_scene(state: AppState, scene_id: str) -> Response:
    range_header = request.headers.get("Range")
    try:
        upstream = state.catalog.client.open_scene_stream(scene_id, range_header)
    except Exception as exc:
        log.warning("scene proxy failed for %s: %s", scene_id, exc)
        return Response("Stash is unreachable\n", status=502, mimetype="text/plain")

    if upstream.status_code not in (200, 206):
        status = upstream.status_code if upstream.status_code in (404, 416) else 502
        upstream.close()
        return Response("Scene stream unavailable\n", status=status, mimetype="text/plain")

    headers = {}
    for name in (
        "Content-Type",
        "Content-Length",
        "Content-Range",
        "Accept-Ranges",
        "Last-Modified",
        "ETag",
    ):
        value = upstream.headers.get(name)
        if value:
            headers[name] = value
    headers.setdefault("Content-Type", "video/mp4")
    headers.setdefault("Accept-Ranges", "bytes")

    if request.method == "HEAD":
        upstream.close()
        return Response(status=upstream.status_code, headers=headers)

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=256 * 1024):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(generate(), status=upstream.status_code, headers=headers)


def _placeholder() -> Response:
    import base64

    response = Response(base64.b64decode(PLACEHOLDER_PNG), mimetype="image/png")
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


def _maybe_gzip(body: bytes, mimetype: str) -> Response:
    accepts = request.headers.get("Accept-Encoding", "").lower()
    if "gzip" in accepts and len(body) > 1024:
        body = gzip.compress(body, compresslevel=6)
        response = Response(body, mimetype=mimetype)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Vary"] = "Accept-Encoding"
        return response
    return Response(body, mimetype=mimetype)


def _token_required(config: Config) -> Callable:
    def decorator(view: Callable) -> Callable:
        @wraps(view)
        def wrapped(token: str, *args, **kwargs):
            if config.token and not hmac.compare_digest(token, config.token):
                abort(404)
            return view(token, *args, **kwargs)

        return wrapped

    return decorator


def _base_url(config: Config) -> str:
    if config.public_url:
        return config.public_url.rstrip("/")
    return request.host_url.rstrip("/")


def _status_payload(
    config: Config,
    snapshot: CatalogSnapshot,
    schedule: Schedule,
    state: AppState,
) -> dict[str, Any]:
    base_url = _base_url(config)
    return {
        "ok": not snapshot.error,
        "version": config.version,
        "demo_mode": config.demo_mode,
        "base_url": base_url,
        "playlist": playlist_url(config, base_url),
        "epg": epg_url(config, base_url),
        "stash": {
            "url": config.stash_url,
            "connected": not snapshot.error,
            "error": snapshot.error,
            "total_scenes": snapshot.total_scenes,
            "local_scenes": snapshot.local_scenes,
            "max_scenes": config.max_scenes,
            "has_local_content": snapshot.has_local_content,
            "refreshed_at": _iso(snapshot.fetched_at),
            "age_seconds": round(snapshot.age_seconds, 1),
        },
        "channels": _channel_payload(config, snapshot, schedule, base_url),
        "vod": {
            "enabled": config.vod_scenes,
            "count": min(config.max_vod_scenes, len(snapshot.scenes))
            if config.vod_scenes
            else 0,
        },
        "xtream": {
            "enabled": config.xtream_enabled,
            "server": base_url,
            "username": config.xtream_username,
        },
        "streams": state.streams.status(),
        "series_sessions": state.series.status(),
        "settings": {
            "channel_modes": list(config.channel_modes),
            "include_all": config.include_all,
            "max_channels": config.max_channels,
            "max_scenes_per_channel": config.max_scenes_per_channel,
            "epg_days": config.epg_days,
            "timezone": str(config.timezone),
            "max_height": config.max_height,
            "video_bitrate": config.video_bitrate,
            "max_streams": config.max_streams,
            "catchup_minutes": config.catchup_minutes,
            "series_start_offset": config.series_start_offset,
            "series_start_segments": config.series_start_segments,
            "series_max_sessions": config.series_max_sessions,
            "series_idle_seconds": config.series_idle_seconds,
            "series_transcode": config.series_transcode,
            "series_max_height": config.series_max_height,
            "talents_gender": config.talents_gender,
            "talents_min_scenes": config.talents_min_scenes,
            "talents_sort": config.talents_sort,
            "vod_tag_categories": config.vod_tag_categories,
            "vod_tag_min_scenes": config.vod_tag_min_scenes,
            "vod_studio_categories": config.vod_studio_categories,
            "vod_studio_min_scenes": config.vod_studio_min_scenes,
            "vod_talent_categories": config.vod_talent_categories,
            "vod_talent_min_scenes": config.vod_talent_min_scenes,
            "vod_sort": config.vod_sort,
            "vod_transcode": config.vod_transcode,
            "watch_tag": config.watch_tag,
            "tags_series": config.tags_series,
            "tags_min_scenes": config.tags_min_scenes,
            "tags_sort": config.tags_sort,
            "tags_episode_sort": config.tags_episode_sort,
            "stream_idle_seconds": config.stream_idle_seconds,
        },
    }


def _channel_payload(
    config: Config,
    snapshot: CatalogSnapshot,
    schedule: Schedule,
    base_url: str,
) -> list[dict[str, Any]]:
    now = schedule.now()
    result = []
    for channel in snapshot.channels:
        program = schedule.programme_at(channel.id, now)
        result.append(
            {
                "id": channel.id,
                "name": channel.name,
                "kind": channel.kind,
                "group_title": channel.group_title,
                "scene_count": channel.scene_count,
                "logo": image_url(config, base_url, channel.logo_kind, channel.logo_id),
                "stream": f"{base_url}/iptv/{config.token}/stream/{channel.id}.m3u8",
                "now": {
                    "title": program.scene.title,
                    "scene_id": program.scene.id,
                    "start": program.start.isoformat(),
                    "stop": program.stop.isoformat(),
                    "start_local": program.start.strftime("%a %H:%M"),
                    "stop_local": program.stop.strftime("%H:%M"),
                }
                if program
                else None,
            }
        )
    return result


def _iso(timestamp: float) -> str:
    if not timestamp:
        return ""
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
