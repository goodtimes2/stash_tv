"""Live HLS sessions backed by ffmpeg.

A channel is a continuous HLS stream. Stash files have wildly different
codecs, resolutions and audio layouts, so each scene is transcoded to a
normalised MPEG-TS clip. A long-lived HLS muxer reads those clips one after
another and writes the live playlist. This avoids opening dozens of Stash
streams at once and lets a channel with only a few scenes loop forever.

Only a small number of channels are allowed to transcode at once. A new
channel evicts the least-recently-used one, which keeps a small host from
being overwhelmed when a player channel-surfs.
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from .catalog import Catalog
from .config import Config
from .schedule import Schedule
from .stash import Scene

log = logging.getLogger(__name__)

# Live segments are short-lived. Catch-up is served from the original Stash
# files rather than a long transcoded ring, so this stays on disk only briefly.
HLS_ROOT = Path("/var/lib/ip-smash/hls")


class StreamError(RuntimeError):
    pass


@dataclass
class StreamEntry:
    scene: Scene
    offset: float
    play_for: float


@dataclass
class StreamSpec:
    key: str
    entries: list[StreamEntry]
    initial: StreamEntry | None = None
    live: bool = True


@dataclass
class HlsSession:
    id: str
    key: str
    directory: Path
    muxer: subprocess.Popen
    log_path: Path
    live: bool
    stop_event: threading.Event = field(default_factory=threading.Event)
    feeder: threading.Thread | None = None
    transcoder: subprocess.Popen | None = None
    started_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    current_scene: str = ""
    current_title: str = ""
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def playlist_path(self) -> Path:
        return self.directory / "index.m3u8"

    @property
    def alive(self) -> bool:
        return self.muxer.poll() is None and bool(self.feeder and self.feeder.is_alive())

    def touch(self) -> None:
        self.last_access = time.time()

    def status(self) -> dict:
        with self.lock:
            return {
                "scene_id": self.current_scene,
                "title": self.current_title,
            }


class StreamManager:
    def __init__(
        self,
        config: Config,
        catalog: Catalog,
        schedule: Schedule,
    ) -> None:
        self.config = config
        self.catalog = catalog
        self.schedule = schedule
        self._lock = threading.RLock()
        self._admission = threading.Lock()
        self._sessions: dict[str, HlsSession] = {}
        self._stop_event = threading.Event()
        self._cleaner = threading.Thread(
            target=self._cleanup_loop, name="ip-smash-cleaner", daemon=True
        )
        HLS_ROOT.mkdir(parents=True, exist_ok=True)
        # A restart drops old processes; remove any segment directories they
        # left behind.
        for child in HLS_ROOT.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        self._cleaner.start()

    # ------------------------------------------------------------------ API

    def get_live(self, channel_id: str) -> HlsSession:
        key = f"live:{channel_id}"
        session = self._find_usable(key)
        if session:
            return session

        # One start at a time. This does not hold the status/cleanup lock, so
        # the UI and segment requests stay responsive while ffmpeg warms up.
        if not self._admission.acquire(timeout=90):
            raise StreamError("another channel is starting; try again")
        try:
            session = self._find_usable(key)
            if session:
                return session

            with self._lock:
                victims: list[HlsSession] = []
                stale = self._sessions.pop(key, None)
                if stale:
                    victims.append(stale)
                if len(self._sessions) >= self.config.max_streams:
                    ordered = sorted(
                        self._sessions.items(),
                        key=lambda item: item[1].last_access,
                    )
                    while (
                        len(self._sessions) >= self.config.max_streams
                        and ordered
                    ):
                        victim_key, victim = ordered.pop(0)
                        if self._sessions.pop(victim_key, None) is not None:
                            victims.append(victim)

            for victim in victims:
                log.info("stream %s stopping for capacity", victim.key)
                self._stop_session(victim, force=True)
                shutil.rmtree(victim.directory, ignore_errors=True)

            channel_schedule = self.schedule.channel(channel_id)
            if not channel_schedule:
                raise StreamError("unknown or empty channel")

            join, cycle = channel_schedule.full_cycle(self.schedule.now())
            if not cycle:
                raise StreamError("channel has no playable scenes")
            spec = StreamSpec(
                key=key,
                initial=StreamEntry(scene=join[0], offset=join[1], play_for=join[2])
                if join
                else None,
                entries=[
                    StreamEntry(scene=scene, offset=offset, play_for=play_for)
                    for scene, offset, play_for in cycle
                ],
                live=True,
            )
            session = self._start(spec)
            with self._lock:
                self._sessions[key] = session
            return session
        finally:
            self._admission.release()

    def get_session(self, session_id: str) -> HlsSession | None:
        with self._lock:
            return self._get_session_unlocked(session_id)

    def playlist_for(self, session: HlsSession) -> str:
        path = session.playlist_path
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise StreamError("stream playlist is not ready") from exc
        session.touch()
        return self._rewrite_playlist(text, session)

    def segment_path(self, session_id: str, filename: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
            return None
        with self._lock:
            session = self._get_session_unlocked(session_id)
            if not session:
                return None
            session.touch()
            path = session.directory / filename
            try:
                if path.is_file() and path.parent == session.directory:
                    return path
            except OSError:
                return None
        return None

    def status(self) -> list[dict]:
        now = time.time()
        with self._lock:
            sessions = list(self._sessions.values())
        result = []
        for session in sessions:
            current = session.status()
            result.append(
                {
                    "id": session.id,
                    "key": session.key,
                    "live": session.live,
                    "alive": session.alive,
                    "uptime": round(now - session.started_at, 1),
                    "idle": round(now - session.last_access, 1),
                    "now": current["title"],
                    "log": str(session.log_path),
                }
            )
        return result

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            self._stop_session(session, force=True)
            shutil.rmtree(session.directory, ignore_errors=True)

    # ------------------------------------------------------------- internals

    def _find_usable(self, key: str) -> HlsSession | None:
        with self._lock:
            session = self._sessions.get(key)
            if session and self._usable(session):
                session.touch()
                return session
        return None

    def _get_session_unlocked(self, session_id: str) -> HlsSession | None:
        for session in self._sessions.values():
            if session.id == session_id:
                return session
        return None

    def _usable(self, session: HlsSession) -> bool:
        if not session.alive:
            return False
        idle = time.time() - session.last_access
        return idle <= self.config.stream_idle_seconds

    def _start(self, spec: StreamSpec) -> HlsSession:
        session_id = secrets.token_hex(8)
        directory = HLS_ROOT / session_id
        directory.mkdir(parents=True, exist_ok=True)
        playlist = directory / "index.m3u8"
        log_path = directory / "ffmpeg.log"
        muxer_log = open(log_path, "wb")

        muxer_command = _muxer_command(self.config, directory, playlist)
        log.debug("starting muxer for %s", spec.key)
        muxer = subprocess.Popen(
            muxer_command,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=muxer_log,
            start_new_session=True,
        )
        muxer_log.close()

        session = HlsSession(
            id=session_id,
            key=spec.key,
            directory=directory,
            muxer=muxer,
            log_path=log_path,
            live=spec.live,
        )
        feeder = threading.Thread(
            target=self._feed,
            args=(session, spec, log_path),
            name=f"feeder-{session_id}",
            daemon=True,
        )
        session.feeder = feeder
        feeder.start()

        deadline = time.time() + 30
        try:
            while time.time() < deadline:
                if muxer.poll() is not None:
                    raise StreamError(
                        "HLS muxer stopped before the first segment: "
                        + _tail(log_path)
                    )
                if _playlist_ready(playlist, self.config.hls_start_segments):
                    log.info(
                        "stream %s ready in %.1fs (%s scenes in rotation%s)",
                        spec.key,
                        time.time() - session.started_at,
                        len(spec.entries),
                        ", joining mid-programme" if spec.initial else "",
                    )
                    return session
                time.sleep(0.25)
            raise StreamError("ffmpeg did not produce a segment in time")
        except Exception:
            self._stop_session(session, force=True)
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def _feed(self, session: HlsSession, spec: StreamSpec, log_path: Path) -> None:
        cumulative = 0.0
        try:
            if spec.initial is not None:
                self._feed_scene(session, spec.initial, cumulative, log_path)
                cumulative += spec.initial.play_for
            while not session.stop_event.is_set():
                for entry in spec.entries:
                    if session.stop_event.is_set():
                        break
                    self._feed_scene(session, entry, cumulative, log_path)
                    cumulative += entry.play_for
                if not spec.live:
                    break
        except Exception as exc:
            log.warning("feeder for %s stopped: %s", spec.key, exc)
        finally:
            try:
                if session.muxer.stdin:
                    session.muxer.stdin.close()
            except OSError:
                pass

    def _feed_scene(
        self,
        session: HlsSession,
        entry: StreamEntry,
        cumulative: float,
        log_path: Path,
    ) -> None:
        with session.lock:
            session.current_scene = entry.scene.id
            session.current_title = entry.scene.title
        log.info(
            "stream %s scene %s: offset=%.2fs play=%.2fs ts=%.1fs",
            session.key,
            entry.scene.id,
            entry.offset,
            entry.play_for,
            cumulative,
        )
        command = _transcoder_command(self.config, entry, cumulative)
        with open(log_path, "ab") as log_file:
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=log_file,
                start_new_session=True,
            )
        with session.lock:
            session.transcoder = process
        try:
            assert process.stdout is not None
            while not session.stop_event.is_set():
                chunk = process.stdout.read(64 * 1024)
                if not chunk:
                    break
                try:
                    assert session.muxer.stdin is not None
                    session.muxer.stdin.write(chunk)
                    session.muxer.stdin.flush()
                except (BrokenPipeError, OSError, ValueError):
                    session.stop_event.set()
                    break
            process.wait(timeout=5)
            if process.returncode not in (0, None):
                log.warning(
                    "stream %s scene %s transcoder exited %s: %s",
                    session.key,
                    entry.scene.id,
                    process.returncode,
                    _tail(log_path, 4),
                )
        except subprocess.TimeoutExpired:
            _terminate(process)
        except Exception:
            _terminate(process)
            raise
        finally:
            with session.lock:
                session.transcoder = None
            if process.poll() is None:
                _terminate(process)
            try:
                process.stdout.close()  # type: ignore[union-attr]
            except Exception:
                pass

    def _stop_session(self, session: HlsSession, force: bool = False) -> None:
        session.stop_event.set()
        with session.lock:
            transcoder = session.transcoder
        if force:
            for process in (transcoder, session.muxer):
                if process is not None and process.poll() is None:
                    try:
                        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        try:
                            process.kill()
                        except Exception:
                            pass
            try:
                if session.muxer.stdin:
                    session.muxer.stdin.close()
            except (OSError, ValueError):
                pass
            return
        if transcoder and transcoder.poll() is None:
            _terminate(transcoder)
        # Closing the muxer's stdin lets it flush and exit.
        try:
            if session.muxer.stdin:
                session.muxer.stdin.close()
        except (OSError, ValueError):
            pass
        if session.muxer.poll() is None:
            try:
                os.killpg(os.getpgid(session.muxer.pid), signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                session.muxer.terminate()
            try:
                session.muxer.wait(timeout=4)
            except subprocess.TimeoutExpired:
                _terminate(session.muxer)

    def _rewrite_playlist(self, text: str, session: HlsSession) -> str:
        base = f"/iptv/{quote(self.config.token, safe='')}/hls/{session.id}/"
        out: list[str] = []
        map_re = re.compile(r'(#EXT-X-MAP:URI=")([^"]+)(")')
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                out.append(
                    map_re.sub(
                        lambda m: m.group(1) + base + m.group(2) + m.group(3),
                        stripped,
                    )
                )
                continue
            out.append(base + stripped)
        return "\n".join(out) + "\n"

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(10):
            now = time.time()
            expired: list[HlsSession] = []
            with self._lock:
                for key, session in list(self._sessions.items()):
                    if session.alive:
                        if (
                            session.live
                            and now - session.last_access
                            > self.config.stream_idle_seconds
                        ):
                            self._sessions.pop(key, None)
                            expired.append(session)
                        continue
                    self._sessions.pop(key, None)
                    expired.append(session)
            for session in expired:
                log.info("stream %s idle/ended; stopping", session.key)
                self._stop_session(session, force=True)
                shutil.rmtree(session.directory, ignore_errors=True)


def _muxer_command(
    config: Config, directory: Path, playlist: Path
) -> list[str]:
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-y",
        "-f",
        "mpegts",
        # The feeder is real-time. The muxer's default 5s/5MB probe would wait
        # for several seconds of slow input before writing the first segment.
        "-probesize",
        "500000",
        "-analyzeduration",
        "1000000",
        "-i",
        "pipe:0",
        "-c",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        str(config.hls_time),
        "-hls_init_time",
        str(config.hls_time),
        "-hls_segment_type",
        "mpegts",
        "-hls_list_size",
        str(config.hls_list_size),
        "-hls_flags",
        "delete_segments+independent_segments+temp_file",
        "-hls_segment_filename",
        str(directory / "seg_%05d.ts"),
        str(playlist),
    ]


def _transcoder_command(
    config: Config,
    entry: StreamEntry,
    cumulative: float,
) -> list[str]:
    width, height = config.output_size
    fps = 30
    gop = fps * config.hls_time
    scene_url = (
        f"{config.stash_url.rstrip('/')}/scene/"
        f"{quote(entry.scene.id, safe='')}/stream"
    )
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
    ]
    if config.stash_api_key:
        command.extend(
            ["-headers", f"ApiKey: {config.stash_api_key}\r\n"]
        )
    command.extend(
        [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-rw_timeout",
            "15000000",
            "-re",
        ]
    )
    if entry.offset > 0.05:
        command.extend(["-ss", f"{entry.offset:.3f}"])
    command.extend(["-t", f"{entry.play_for:.3f}"])
    command.extend(["-i", scene_url])

    filter_parts = [
        f"[0:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}[v]"
    ]
    if entry.scene.has_audio:
        filter_parts.append(
            "[0:a]aresample=async=1:first_pts=0,"
            "aformat=sample_fmts=fltp:sample_rates=48000:"
            "channel_layouts=stereo[a]"
        )
    else:
        command.extend(
            [
                "-f",
                "lavfi",
                "-t",
                f"{entry.play_for:.3f}",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=48000",
            ]
        )
        filter_parts.append(
            "[1:a]aformat=sample_fmts=fltp:sample_rates=48000:"
            "channel_layouts=stereo[a]"
        )

    command.extend(["-filter_complex", ";".join(filter_parts)])
    command.extend(["-map", "[v]", "-map", "[a]"])
    command.extend(
        [
            "-c:v",
            "libx264",
            "-preset",
            config.video_preset,
            "-crf",
            str(config.video_crf),
            "-maxrate",
            config.video_bitrate,
            "-bufsize",
            _double_bitrate(config.video_bitrate),
            "-pix_fmt",
            "yuv420p",
            "-g",
            str(gop),
            "-keyint_min",
            str(gop),
            "-sc_threshold",
            "0",
            "-c:a",
            "aac",
            "-b:a",
            config.audio_bitrate,
            "-ac",
            "2",
            "-t",
            f"{entry.play_for:.3f}",
            "-output_ts_offset",
            f"{cumulative:.3f}",
            "-mpegts_flags",
            "+resend_headers",
            "-f",
            "mpegts",
            "pipe:1",
        ]
    )
    return command


def _playlist_ready(path: Path, min_segments: int = 3) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if text.count("#EXTINF") < max(1, min_segments):
        return False
    directory = path.parent
    for line in text.splitlines():
        if line and not line.startswith("#") and (directory / line).is_file():
            return True
    return False


def _terminate(process: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()


def _double_bitrate(value: str) -> str:
    match = re.fullmatch(r"(\d+)([kKmM]?)", value.strip())
    if not match:
        return value
    number = int(match.group(1)) * 2
    return f"{number}{match.group(2)}"


def _tail(path: Path, lines: int = 12) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "no ffmpeg log"
    return " | ".join(data[-lines:]) or "no ffmpeg output"
