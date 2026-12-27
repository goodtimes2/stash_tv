"""Environment-driven configuration for IP_SMASH."""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

VERSION = "0.8.0"


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    try:
        value = int(raw) if raw not in (None, "") else default
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def _csv(name: str, default: str) -> tuple[str, ...]:
    raw = os.getenv(name, default)
    parts = [part.strip().lower() for part in raw.split(",") if part.strip()]
    return tuple(dict.fromkeys(parts))


@dataclass(frozen=True)
class Config:
    version: str
    stash_url: str
    stash_api_key: str
    port: int
    token: str
    public_url: str
    xtream_enabled: bool
    xtream_username: str
    xtream_password: str
    timezone: ZoneInfo
    channel_modes: tuple[str, ...]
    include_all: bool
    min_scenes: int
    max_channels: int
    max_scenes: int
    max_scenes_per_channel: int
    max_channel_name: int
    vod_scenes: bool
    max_vod_scenes: int
    vod_tag_categories: bool
    vod_tag_min_scenes: int
    vod_studio_categories: bool
    vod_studio_min_scenes: int
    vod_talent_categories: bool
    vod_talent_min_scenes: int
    vod_sort: str
    vod_transcode: str
    watch_tag: str
    epg_days: int
    epg_past_hours: int
    epg_max_programs_per_channel: int
    catalog_ttl: int
    stream_idle_seconds: int
    max_streams: int
    catchup_minutes: int
    series_start_offset: int
    series_start_segments: int
    series_max_sessions: int
    series_idle_seconds: int
    series_transcode: str
    series_max_height: int
    talents_gender: str
    talents_min_scenes: int
    talents_sort: str
    tags_series: bool
    tags_min_scenes: int
    tags_sort: str
    tags_episode_sort: str
    icon_debug: bool
    hls_time: int
    hls_list_size: int
    hls_start_segments: int
    max_height: int
    video_preset: str
    video_crf: int
    video_bitrate: str
    audio_bitrate: str
    demo_mode: bool

    @property
    def auth_enabled(self) -> bool:
        return bool(self.token)

    @property
    def output_size(self) -> tuple[int, int]:
        width = 1280 if self.max_height <= 720 else 1920
        return width, self.max_height

    @property
    def all_enabled(self) -> bool:
        return self.include_all

    @classmethod
    def from_env(cls) -> "Config":
        token = os.getenv("IPTV_TOKEN", "").strip()
        if not token:
            # Stable enough for a single container lifetime. Set IPTV_TOKEN
            # in .env to keep playlist URLs valid across restarts.
            token = secrets.token_urlsafe(18)

        tz_name = os.getenv("TZ", "UTC").strip() or "UTC"
        try:
            tz = ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            tz = ZoneInfo("UTC")

        modes = _csv("CHANNEL_MODES", "studios,groups")
        valid_modes = {"studios", "groups", "performers", "tags"}
        modes = tuple(mode for mode in modes if mode in valid_modes)

        stash_url = os.getenv("STASH_URL", "http://localhost:9999").strip().rstrip("/")
        if not stash_url:
            stash_url = "http://localhost:9999"

        talents_gender = os.getenv("TALENTS_GENDER", "both").strip().lower()
        if talents_gender not in {"f", "m", "both", "off"}:
            talents_gender = "both"

        talents_sort = os.getenv("TALENTS_SORT", "name").strip().lower()
        if talents_sort not in {"name", "scenes", "age"}:
            talents_sort = "name"

        tags_sort = os.getenv("TAGS_SORT", "scenes").strip().lower()
        if tags_sort not in {"name", "scenes"}:
            tags_sort = "scenes"

        tags_episode_sort = os.getenv("TAGS_EPISODE_SORT", "recent").strip().lower()
        if tags_episode_sort not in {"recent", "age"}:
            tags_episode_sort = "recent"

        vod_sort = os.getenv("VOD_SORT", "recent").strip().lower()
        if vod_sort not in {"recent", "age", "watched"}:
            vod_sort = "recent"

        watch_tag = os.getenv("WATCH_TAG", "1_watched_tv").strip()
        if watch_tag.lower() in {"off", "none", "0"}:
            watch_tag = ""

        vod_transcode = os.getenv("VOD_TRANSCODE", "never").strip().lower()
        if vod_transcode not in {"auto", "always", "never"}:
            vod_transcode = "never"

        series_transcode = os.getenv("SERIES_TRANSCODE", "auto").strip().lower()
        if series_transcode not in {"auto", "always", "never"}:
            series_transcode = "auto"

        public_url = os.getenv("PUBLIC_URL", "").strip().rstrip("/")
        if public_url and not public_url.startswith(("http://", "https://")):
            # A bare host:port breaks generated movie/logo URLs.
            public_url = f"http://{public_url}"

        return cls(
            version=VERSION,
            stash_url=stash_url,
            stash_api_key=os.getenv("STASH_API_KEY", "").strip(),
            port=_int("PORT", 8090, 1, 65535),
            token=token,
            public_url=public_url,
            xtream_enabled=_bool("XTREAM_ENABLED", True),
            xtream_username=os.getenv("XTREAM_USERNAME", "ip_smash").strip()
            or "ip_smash",
            xtream_password=os.getenv("XTREAM_PASSWORD", "").strip() or token,
            timezone=tz,
            channel_modes=modes,
            include_all=_bool("INCLUDE_ALL", True),
            min_scenes=_int("MIN_SCENES", 1, 1, 10000),
            max_channels=_int("MAX_CHANNELS", 80, 1, 1000),
            max_scenes=_int("MAX_SCENES", 5000, 50, 200000),
            max_scenes_per_channel=_int("MAX_SCENES_PER_CHANNEL", 300, 1, 5000),
            max_channel_name=_int("MAX_CHANNEL_NAME", 80, 10, 250),
            vod_scenes=_bool("VOD_SCENES", True),
            max_vod_scenes=_int("MAX_VOD_SCENES", 250, 0, 5000),
            vod_tag_categories=_bool("VOD_TAG_CATEGORIES", True),
            vod_tag_min_scenes=_int("VOD_TAG_MIN_SCENES", 2, 1, 1000),
            vod_studio_categories=_bool("VOD_STUDIO_CATEGORIES", True),
            vod_studio_min_scenes=_int("VOD_STUDIO_MIN_SCENES", 1, 1, 1000),
            vod_talent_categories=_bool("VOD_TALENT_CATEGORIES", True),
            vod_talent_min_scenes=_int("VOD_TALENT_MIN_SCENES", 2, 1, 1000),
            vod_sort=vod_sort,
            vod_transcode=vod_transcode,
            watch_tag=watch_tag,
            epg_days=_int("EPG_DAYS", 7, 1, 30),
            epg_past_hours=_int("EPG_PAST_HOURS", 6, 0, 168),
            epg_max_programs_per_channel=_int(
                "EPG_MAX_PROGRAMS_PER_CHANNEL", 1200, 50, 10000
            ),
            catalog_ttl=_int("CATALOG_TTL", 1800, 30, 86400),
            stream_idle_seconds=_int("STREAM_IDLE_SECONDS", 60, 15, 3600),
            max_streams=_int("MAX_STREAMS", 2, 1, 12),
            catchup_minutes=_int("CATCHUP_MINUTES", 60, 0, 1440),
            series_start_offset=_int("SERIES_START_OFFSET", 0, 0, 3600),
            series_start_segments=_int("SERIES_START_SEGMENTS", 6, 1, 30),
            series_max_sessions=_int("SERIES_MAX_SESSIONS", 2, 1, 8),
            series_idle_seconds=_int("SERIES_IDLE_SECONDS", 180, 15, 7200),
            series_transcode=series_transcode,
            series_max_height=_int("SERIES_MAX_HEIGHT", 1080, 360, 2160),
            talents_gender=talents_gender,
            talents_min_scenes=_int("TALENTS_MIN_SCENES", 2, 1, 1000),
            talents_sort=talents_sort,
            tags_series=_bool("TAGS_SERIES", True),
            tags_min_scenes=_int("TAGS_MIN_SCENES", 2, 1, 1000),
            tags_sort=tags_sort,
            tags_episode_sort=tags_episode_sort,
            icon_debug=_bool("ICON_DEBUG", False),
            hls_time=_int("HLS_TIME", 4, 1, 10),
            hls_list_size=_int("HLS_LIST_SIZE", 24, 6, 600),
            hls_start_segments=_int("HLS_START_SEGMENTS", 3, 1, 12),
            max_height=_int("MAX_HEIGHT", 720, 360, 1080),
            video_preset=os.getenv("VIDEO_PRESET", "veryfast").strip() or "veryfast",
            video_crf=_int("VIDEO_CRF", 23, 0, 51),
            video_bitrate=os.getenv("VIDEO_BITRATE", "3500k").strip() or "3500k",
            audio_bitrate=os.getenv("AUDIO_BITRATE", "128k").strip() or "128k",
            demo_mode=_bool("DEMO_MODE", False),
        )
