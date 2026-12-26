"""Seekable HLS jobs for Xtream series episodes.

Live channels are real-time pipes, which players cannot seek. Series episodes
instead get a one-off HLS job: ffmpeg starts at the configured intro offset
and writes a normal seekable playlist. Compatible sources are stream-copied;
4K or odd codecs are transcoded down to SERIES_MAX_HEIGHT so devices that
cannot decode the original format still play them.

Copy jobs are light on CPU but briefly use disk at roughly the size of the
episode. A capped number run at once and finished ones are deleted after the
player has been idle for a while.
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

from .config import Config
from .stash import Scene
from .streams import HLS_ROOT

log = logging.getLogger(__name__)

# Finished remuxes are kept briefly so a paused player can resume or seek
# without another ffmpeg run.
SERIES_KEEP_SECONDS = 1800
# Safety net for a job that is still being watched but never finishes. This
# is deliberately long: a slow 4K transcode can legitimately outlast a short
# episode. Idle jobs are stopped much sooner by SERIES_IDLE_SECONDS.
SERIES_RUN_LIMIT_SECONDS = 4 * 3600


class SeriesError(RuntimeError):
    pass


@dataclass
class EpisodeSession:
    id: str
    scene_id: str
    offset: int
    transcode: bool
    directory: Path
    process: subprocess.Popen
    log_path: Path
    started_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    ended_at: float = 0.0
    lock: threading.RLock = field(default_factory=threading.RLock)

    @property
    def playlist_path(self) -> Path:
        return self.directory / "index.m3u8"

    @property
    def running(self) -> bool:
        return self.process.poll() is None

    def touch(self) -> None:
        self.last_access = time.time()

    def status(self) -> dict:
        return {
            "id": self.id,
            "scene_id": self.scene_id,
            "offset": self.offset,
            "transcode": self.transcode,
            "running": self.running,
            "idle": round(time.time() - self.last_access, 1),
            "log": str(self.log_path),
        }


class SeriesManager:
    """Runs one ffmpeg remux per series episode, capped and auto-cleaned."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self.root = HLS_ROOT / "series"
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._sessions: dict[str, EpisodeSession] = {}
        self._stop_event = threading.Event()
        self.root.mkdir(parents=True, exist_ok=True)
        # A restart drops old processes; remove any leftover segments.
        for child in self.root.iterdir():
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
        self._cleaner = threading.Thread(
            target=self._cleanup_loop, name="ip-smash-series-cleaner", daemon=True
        )
        self._cleaner.start()

    # ------------------------------------------------------------------ API

    def get_episode(
        self, scene: Scene, offset: int, transcode: bool
    ) -> EpisodeSession:
        key = f"{scene.id}:{offset}:{'t' if transcode else 'c'}"
        session = self._find(key)
        if session:
            return session

        # One start at a time so two players requesting the same episode do
        # not race each other into duplicate ffmpeg runs.
        with self._start_lock:
            session = self._find(key)
            if session:
                return session

            with self._lock:
                victims: list[EpisodeSession] = []
                stale = self._sessions.pop(key, None)
                if stale:
                    victims.append(stale)
                if len(self._sessions) >= self.config.series_max_sessions:
                    ordered = sorted(
                        self._sessions.items(),
                        key=lambda item: item[1].last_access,
                    )
                    while (
                        len(self._sessions) >= self.config.series_max_sessions
                        and ordered
                    ):
                        victim_key, victim = ordered.pop(0)
                        if self._sessions.pop(victim_key, None) is not None:
                            victims.append(victim)
            for victim in victims:
                log.info("series job %s stopping for capacity", victim.id)
                _kill(victim.process)
                shutil.rmtree(victim.directory, ignore_errors=True)

            session = self._start(scene, offset, transcode)
            with self._lock:
                self._sessions[key] = session
            return session

    def get_session(self, session_id: str) -> EpisodeSession | None:
        with self._lock:
            for session in self._sessions.values():
                if session.id == session_id:
                    session.touch()
                    return session
        return None

    def playlist_for(self, session: EpisodeSession) -> str:
        try:
            text = session.playlist_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SeriesError("series playlist is not ready") from exc
        session.touch()
        base = f"/iptv/{quote(self.config.token, safe='')}/series/{session.id}/"
        out: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            out.append(stripped if stripped.startswith("#") else base + stripped)
        return "\n".join(out) + "\n"

    def segment_path(self, session_id: str, filename: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", filename):
            return None
        with self._lock:
            session = next(
                (item for item in self._sessions.values() if item.id == session_id),
                None,
            )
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
        with self._lock:
            sessions = list(self._sessions.values())
        return [session.status() for session in sessions]

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for session in sessions:
            _kill(session.process)
            shutil.rmtree(session.directory, ignore_errors=True)

    # ------------------------------------------------------------- internals

    def _find(self, key: str) -> EpisodeSession | None:
        with self._lock:
            session = self._sessions.get(key)
            if not session:
                return None
            if session.running:
                session.touch()
                return session
            idle = time.time() - max(session.last_access, session.ended_at)
            if idle <= SERIES_KEEP_SECONDS and session.playlist_path.is_file():
                session.touch()
                return session
            self._sessions.pop(key, None)
        _kill(session.process)
        shutil.rmtree(session.directory, ignore_errors=True)
        return None

    def _start(
        self, scene: Scene, offset: int, transcode: bool
    ) -> EpisodeSession:
        session_id = secrets.token_hex(8)
        directory = self.root / session_id
        directory.mkdir(parents=True, exist_ok=True)
        log_path = directory / "ffmpeg.log"
        command = (
            _transcode_command(self.config, scene, offset, directory)
            if transcode
            else _copy_command(self.config, scene.id, offset, directory)
        )
        with open(log_path, "wb") as log_file:
            process = subprocess.Popen(
                command,
                stdout=subprocess.DEVNULL,
                stderr=log_file,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
        session = EpisodeSession(
            id=session_id,
            scene_id=scene.id,
            offset=offset,
            transcode=transcode,
            directory=directory,
            process=process,
            log_path=log_path,
        )
        deadline = time.time() + 45
        try:
            while time.time() < deadline:
                if process.poll() is not None:
                    raise SeriesError(
                        "ffmpeg stopped before the first segment: "
                        + _tail(log_path)
                    )
                if _playlist_ready(
                    session.playlist_path, self.config.series_start_segments
                ):
                    threading.Thread(
                        target=self._finish,
                        args=(session,),
                        name=f"series-finish-{session_id}",
                        daemon=True,
                    ).start()
                    log.info(
                        "series %s %s starting at %ss (%s)",
                        "transcode" if transcode else "copy",
                        scene.id,
                        offset,
                        session_id,
                    )
                    return session
                time.sleep(0.25)
            raise SeriesError("ffmpeg did not produce a segment in time")
        except Exception:
            _kill(process)
            shutil.rmtree(directory, ignore_errors=True)
            raise

    def _finish(self, session: EpisodeSession) -> None:
        returncode = session.process.wait()
        session.ended_at = time.time()
        if returncode != 0:
            log.warning(
                "series job %s exited %s: %s",
                session.id,
                returncode,
                _tail(session.log_path, 4),
            )
            return
        # ffmpeg normally writes the end marker itself; add it if a flag ever
        # changes that, so players treat the playlist as a complete VOD.
        path = session.playlist_path
        try:
            text = path.read_text(encoding="utf-8")
            if "#EXT-X-ENDLIST" not in text:
                temp = path.with_suffix(".m3u8.tmp")
                temp.write_text(text.rstrip("\n") + "\n#EXT-X-ENDLIST\n", encoding="utf-8")
                os.replace(temp, path)
        except OSError:
            pass
        log.info(
            "series %s %s finished (%s, %ss in)",
            "transcode" if session.transcode else "copy",
            session.scene_id,
            session.id,
            session.offset,
        )

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(10):
            now = time.time()
            expired: list[EpisodeSession] = []
            with self._lock:
                for key, session in list(self._sessions.items()):
                    if session.running:
                        idle = now - session.last_access
                        if idle > self.config.series_idle_seconds:
                            self._sessions.pop(key, None)
                            expired.append(session)
                        elif now - session.started_at > SERIES_RUN_LIMIT_SECONDS:
                            self._sessions.pop(key, None)
                            expired.append(session)
                        continue
                    idle = now - max(session.last_access, session.ended_at)
                    if idle > SERIES_KEEP_SECONDS:
                        self._sessions.pop(key, None)
                        expired.append(session)
            for session in expired:
                log.info("series job %s idle/ended; stopping", session.id)
                _kill(session.process)
                shutil.rmtree(session.directory, ignore_errors=True)


def needs_transcode(
    config: Config, scene: Scene, mode: str | None = None
) -> bool:
    """Whether a title must be re-encoded for device compatibility."""
    mode = mode or config.series_transcode
    if mode == "never":
        return False
    if mode == "always":
        return True
    if (scene.video_codec or "").lower() != "h264":
        return True
    if scene.height and scene.height > config.series_max_height:
        return True
    if scene.audio_codec and scene.audio_codec.lower() not in {"aac", "mp3"}:
        return True
    return False


def _series_output_size(config: Config, scene: Scene) -> tuple[int, int]:
    source = scene.height or config.series_max_height
    height = max(360, min(int(source), config.series_max_height))
    height -= height % 2
    width = int(round(height * 16 / 9))
    width -= width % 2
    return width, height


def _copy_command(
    config: Config, scene_id: str, offset: int, directory: Path
) -> list[str]:
    scene_url = (
        f"{config.stash_url.rstrip('/')}/scene/{quote(scene_id, safe='')}/stream"
    )
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-y",
    ]
    if config.stash_api_key:
        command.extend(["-headers", f"ApiKey: {config.stash_api_key}\r\n"])
    command.extend(
        [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
        ]
    )
    if offset > 0:
        command.extend(["-ss", str(offset)])
    command.extend(
        [
            "-i",
            scene_url,
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-c",
            "copy",
            "-f",
            "hls",
            "-hls_time",
            str(config.hls_time),
            "-hls_playlist_type",
            "event",
            "-hls_list_size",
            "0",
            "-hls_flags",
            "independent_segments+temp_file",
            "-hls_segment_filename",
            str(directory / "seg_%05d.ts"),
            str(directory / "index.m3u8"),
        ]
    )
    return command


def _transcode_command(
    config: Config, scene: Scene, offset: int, directory: Path
) -> list[str]:
    scene_url = (
        f"{config.stash_url.rstrip('/')}/scene/{quote(scene.id, safe='')}/stream"
    )
    width, height = _series_output_size(config, scene)
    fps = 30
    gop = fps * config.hls_time
    command = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-y",
    ]
    if config.stash_api_key:
        command.extend(["-headers", f"ApiKey: {config.stash_api_key}\r\n"])
    command.extend(
        [
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
        ]
    )
    if offset > 0:
        command.extend(["-ss", str(offset)])
    command.extend(["-i", scene_url, "-map", "0:v:0", "-map", "0:a:0?"])
    video_filter = (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps}"
    )
    command.extend(
        [
            "-vf",
            video_filter,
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
            "-f",
            "hls",
            "-hls_time",
            str(config.hls_time),
            "-hls_playlist_type",
            "event",
            "-hls_list_size",
            "0",
            "-hls_flags",
            "independent_segments+temp_file",
            "-hls_segment_filename",
            str(directory / "seg_%05d.ts"),
            str(directory / "index.m3u8"),
        ]
    )
    return command


def _double_bitrate(value: str) -> str:
    match = re.fullmatch(r"(\d+)([kKmM]?)", value.strip())
    if not match:
        return value
    number = int(match.group(1)) * 2
    return f"{number}{match.group(2)}"


def _playlist_ready(path: Path, min_segments: int = 1) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    needed = max(1, min_segments)
    segments = [
        line for line in text.splitlines() if line and not line.startswith("#")
    ]
    if len(segments) < needed:
        return False
    directory = path.parent
    return all((directory / name).is_file() for name in segments[:needed])


def _kill(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except Exception:
            pass


def _tail(path: Path, lines: int = 12) -> str:
    try:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return "no ffmpeg log"
    return " | ".join(data[-lines:]) or "no ffmpeg output"
