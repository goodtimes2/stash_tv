"""Xtream Codes-compatible panel API.

The endpoint names and response shapes follow the de-facto Xtream Codes
panel API used by TiviMate, IPTV Smarters and similar apps:

    /player_api.php?username=...&password=...&action=...
    /get.php?username=...&password=...&type=m3u_plus&output=ts
    /xmltv.php?username=...&password=...
    /live/<user>/<pass>/<stream_id>.m3u8 (legacy .ts redirects here)
    /movie/<user>/<pass>/<stream_id>.<ext>
    /series/<user>/<pass>/<episode_id>.<ext>

IP_SMASH's own token URLs are still used underneath for HLS segments and
VOD redirects, so the two access methods share the same library and settings.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    jsonify,
    redirect,
    request,
    url_for,
)

from .catalog import CatalogSnapshot, Channel
from .config import Config
from .guide import build_m3u, image_url, video_title, vod_scenes, vod_url
from .schedule import Schedule
from .series import needs_transcode
from .stash import Performer, Scene
from .streams import StreamError

bp = Blueprint("xtream", __name__)
log = logging.getLogger(__name__)

VOD_CATEGORY = "On demand"
WATCHED_CATEGORY = "Recently watched"
VOD_TAG_PREFIX = "Tags - "
SERIES_CATEGORY = "Shows"
STUDIO_SERIES_CATEGORY = "Studios"
TALENT_SERIES_CATEGORY = "Talents"
TALENT_FEMALE_CATEGORY = "Talents - Female"
TALENT_MALE_CATEGORY = "Talents - Male"
TALENT_OTHER_CATEGORY = "Talents - Other"
TAG_SERIES_CATEGORY = "Tags"
TALENT_CATEGORY_ORDER = (
    TALENT_SERIES_CATEGORY,
    TALENT_FEMALE_CATEGORY,
    TALENT_MALE_CATEGORY,
    TALENT_OTHER_CATEGORY,
)
FEMALE_GENDERS = frozenset({"FEMALE", "TRANSGENDER_FEMALE"})
MALE_GENDERS = frozenset({"MALE", "TRANSGENDER_MALE"})


# ---------------------------------------------------------------- auth/context


def _config() -> Config:
    return current_app.config["IP_SMASH_CONFIG"]


def _state():
    return current_app.config["IP_SMASH_STATE"]


def _base_url(config: Config) -> str:
    if config.public_url:
        return config.public_url.rstrip("/")
    return request.host_url.rstrip("/")


def _auth_ok(config: Config, username: str, password: str) -> bool:
    if not config.xtream_enabled:
        return False
    return hmac.compare_digest(username, config.xtream_username) and hmac.compare_digest(
        password, config.xtream_password
    )


def _query_auth() -> tuple[Config, str, str] | None:
    config = _config()
    if not config.xtream_enabled:
        abort(404)
    username = request.values.get("username", "")
    password = request.values.get("password", "")
    if not _auth_ok(config, username, password):
        return None
    return config, username, password


def _path_auth(config: Config, username: str, password: str) -> None:
    if not config.xtream_enabled:
        abort(404)
    if not _auth_ok(config, username, password):
        abort(401)


def _auth_fail():
    return (
        jsonify(
            {
                "user_info": {
                    "auth": 0,
                    "status": "Invalid username or password",
                }
            }
        ),
        401,
    )


# ------------------------------------------------------------------ id helpers


def _numeric_id(kind: str, value: str) -> int:
    # 31 bits keeps stream/category IDs inside a signed 32-bit int, which
    # some Xtream clients still use internally.
    digest = hashlib.sha1(f"{kind}:{value}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) & 0x7FFFFFFF


def _unique_id(kind: str, value: str, used: set[int]) -> int:
    candidate = _numeric_id(kind, value)
    while candidate in used:
        candidate = (candidate + 1) % (1 << 31)
    used.add(candidate)
    return candidate


def _normalize_category(value: str) -> str:
    value = str(value or "").strip()
    return "" if value in {"", "0", "all", "undefined", "null"} else value


def _to_int(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _category_id(name: str) -> str:
    return str(_numeric_id("category", name.strip().lower()))


def _epoch(value: str) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        try:
            return int(datetime.strptime(value[:10], "%Y-%m-%d").timestamp())
        except ValueError:
            return 0


def _duration_str(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


# --------------------------------------------------------------- catalogue maps


def _live_map(snapshot: CatalogSnapshot) -> dict[int, Channel]:
    used: set[int] = set()
    return {
        _unique_id("live", channel.id, used): channel
        for channel in snapshot.channels
    }


def _vod_map(config: Config, snapshot: CatalogSnapshot) -> dict[int, Scene]:
    scenes = vod_scenes(config, snapshot)
    if config.vod_sort == "watched":
        scenes = sorted(
            scenes,
            key=lambda scene: (
                scene.last_played_at or "",
                scene.created_at or scene.date or "",
                _scene_id_key(scene.id),
            ),
            reverse=True,
        )
    elif config.vod_sort == "age":
        scenes = sorted(scenes, key=lambda scene: _scene_age_key(config, scene))
    used: set[int] = set()
    return {_unique_id("vod", scene.id, used): scene for scene in scenes}


@dataclass
class SeriesEntry:
    id: int
    source_id: str
    name: str
    scenes: list[Scene]
    kind: str
    categories: tuple[str, ...]
    cover_kind: str = "scene"
    cover_id: str = ""


def _series_map(config: Config, snapshot: CatalogSnapshot) -> dict[int, SeriesEntry]:
    used: set[int] = set()
    result: dict[int, SeriesEntry] = {}

    # Stash groups become "Shows".
    buckets: dict[str, list[Scene]] = {}
    names: dict[str, str] = {}
    for scene in snapshot.scenes:
        for group_id, group_name in zip(scene.group_ids, scene.group_names):
            buckets.setdefault(group_id, []).append(scene)
            names.setdefault(group_id, group_name)

    ordered = sorted(
        buckets,
        key=lambda group_id: (-len(buckets[group_id]), names[group_id].lower()),
    )
    for group_id in ordered:
        scenes = sorted(
            buckets[group_id],
            key=lambda scene: (
                scene.group_indexes.get(group_id, 0),
                scene.date or scene.created_at,
                _scene_id_key(scene.id),
            ),
        )
        series_id = _unique_id("series", f"group:{group_id}", used)
        result[series_id] = SeriesEntry(
            id=series_id,
            source_id=group_id,
            name=names[group_id],
            scenes=scenes,
            kind="group",
            categories=(SERIES_CATEGORY,),
            cover_kind="scene",
            cover_id=scenes[0].id if scenes else "",
        )

    # Every live studio channel also becomes a series. This is the "pick a
    # studio, then next/previous through its videos" view.
    for channel in snapshot.channels:
        if channel.kind != "studio" or not channel.scenes:
            continue
        series_id = _unique_id("series", f"studio:{channel.id}", used)
        result[series_id] = SeriesEntry(
            id=series_id,
            source_id=channel.id,
            name=channel.name,
            scenes=channel.scenes,
            kind="studio",
            categories=(STUDIO_SERIES_CATEGORY,),
            cover_kind=channel.logo_kind,
            cover_id=channel.logo_id,
        )

    _add_talent_series(config, snapshot, result, used)
    _add_tag_series(config, snapshot, result, used)
    return result


def _add_talent_series(
    config: Config,
    snapshot: CatalogSnapshot,
    result: dict[int, SeriesEntry],
    used: set[int],
) -> None:
    if config.talents_gender == "off":
        return

    buckets: dict[str, list[Scene]] = {}
    performers: dict[str, Performer] = {}
    for scene in snapshot.scenes:
        seen: set[str] = set()
        for performer in scene.performer_refs:
            if not performer.id or performer.id in seen:
                continue
            seen.add(performer.id)
            if not _gender_matches(performer.gender, config.talents_gender):
                continue
            buckets.setdefault(performer.id, []).append(scene)
            performers.setdefault(performer.id, performer)

    def talent_order(performer_id: str) -> tuple:
        performer = performers[performer_id]
        name = performer.name.lower()
        if config.talents_sort == "scenes":
            return (0, -len(buckets[performer_id]), name)
        if config.talents_sort == "age":
            age = _current_age(performer.birthdate)
            if age is None:
                return (1, 0, name)
            return (0, age, name)
        return (0, 0, name)

    for performer_id in sorted(buckets, key=talent_order):
        bucket = buckets[performer_id]
        if len(bucket) < config.talents_min_scenes:
            continue
        performer = performers[performer_id]
        scenes = _talent_scenes(
            bucket, performer.birthdate, config.max_scenes_per_channel
        )
        series_id = _unique_id("series", f"talent:{performer_id}", used)
        result[series_id] = SeriesEntry(
            id=series_id,
            source_id=performer_id,
            name=performer.name,
            scenes=scenes,
            kind="talent",
            categories=_talent_categories(
                performer.gender, config.talents_gender
            ),
            cover_kind="performer",
            cover_id=performer_id,
        )


def _add_tag_series(
    config: Config,
    snapshot: CatalogSnapshot,
    result: dict[int, SeriesEntry],
    used: set[int],
) -> None:
    if not config.tags_series:
        return

    buckets: dict[str, list[Scene]] = {}
    for scene in snapshot.scenes:
        seen: set[str] = set()
        for tag in scene.tags:
            if not tag or tag in seen:
                continue
            seen.add(tag)
            buckets.setdefault(tag, []).append(scene)

    def tag_order(tag: str) -> tuple:
        if config.tags_sort == "scenes":
            return (-len(buckets[tag]), tag.lower())
        return (tag.lower(),)

    for tag in sorted(buckets, key=tag_order):
        bucket = buckets[tag]
        if len(bucket) < config.tags_min_scenes:
            continue
        scenes = _tag_scenes(config, bucket)
        series_id = _unique_id("series", f"tag:{tag}", used)
        result[series_id] = SeriesEntry(
            id=series_id,
            source_id=tag,
            name=tag,
            scenes=scenes,
            kind="tag",
            categories=(TAG_SERIES_CATEGORY,),
            cover_kind="scene",
            cover_id=scenes[0].id if scenes else "",
        )


def _tag_scenes(config: Config, bucket: list[Scene]) -> list[Scene]:
    # Keep the newest scenes in the cap, then optionally order them by the
    # youngest performer's age at the scene.
    scenes = sorted(
        bucket,
        key=lambda scene: (
            scene.date or scene.created_at,
            _scene_id_key(scene.id),
        ),
        reverse=True,
    )[: config.max_scenes_per_channel]
    if config.tags_episode_sort == "age":
        scenes.sort(key=lambda scene: _scene_age_key(config, scene))
    return scenes


def _gender_matches(gender: str, wanted: str) -> bool:
    if wanted == "both":
        return True
    gender = (gender or "").upper()
    if wanted == "f":
        return gender in FEMALE_GENDERS
    if wanted == "m":
        return gender in MALE_GENDERS
    return False


def _talent_categories(gender: str, wanted: str) -> tuple[str, ...]:
    if wanted != "both":
        return (TALENT_SERIES_CATEGORY,)
    gender = (gender or "").upper()
    if gender in FEMALE_GENDERS:
        split = TALENT_FEMALE_CATEGORY
    elif gender in MALE_GENDERS:
        split = TALENT_MALE_CATEGORY
    else:
        split = TALENT_OTHER_CATEGORY
    return (TALENT_SERIES_CATEGORY, split)


def _talent_scenes(
    bucket: list[Scene], birthdate: str, limit: int
) -> list[Scene]:
    # Keep the newest episodes when a performer exceeds the cap, then show
    # them youngest-first using her age when each scene was released. If Stash
    # has no birthdate/date, fall back to the scene's own chronology.
    recent = sorted(
        bucket,
        key=lambda scene: (
            scene.date or scene.created_at,
            _scene_id_key(scene.id),
        ),
        reverse=True,
    )[:limit]
    recent.sort(key=lambda scene: _talent_age_key(scene, birthdate))
    return recent


def _talent_age_key(scene: Scene, birthdate: str) -> tuple:
    age = _age_at(birthdate, scene.date or scene.created_at)
    if age is not None:
        return (0, age, scene.date or scene.created_at, _scene_id_key(scene.id))
    return (1, 0, scene.date or scene.created_at, _scene_id_key(scene.id))


def _age_at(birthdate: str, value: str) -> int | None:
    born = _parse_date(birthdate)
    when = _parse_date(value)
    if not born or not when:
        return None
    return when.year - born.year - (
        (when.month, when.day) < (born.month, born.day)
    )


def _current_age(birthdate: str) -> int | None:
    born = _parse_date(birthdate)
    if not born:
        return None
    today = date.today()
    return today.year - born.year - (
        (today.month, today.day) < (born.month, born.day)
    )


def _scene_age_key(config: Config, scene: Scene) -> tuple:
    """Sort key for a scene's youngest performer matching the talent view.

    A scene can have several performers, so there is no single age. Prefer
    performers matching TALENTS_GENDER, then any performer, and use the
    youngest known age at the scene's release date. Scenes without a usable
    birthdate/date sort after the known ones.
    """
    when = scene.date or scene.created_at
    preferred: list[int] = []
    fallback: list[int] = []
    for performer in scene.performer_refs:
        age = _age_at(performer.birthdate, when)
        if age is None:
            continue
        fallback.append(age)
        gender = (performer.gender or "").upper()
        if config.talents_gender == "f":
            if gender in FEMALE_GENDERS:
                preferred.append(age)
        elif config.talents_gender == "m":
            if gender in MALE_GENDERS:
                preferred.append(age)
        else:
            preferred.append(age)
    ages = preferred or fallback
    if ages:
        return (0, min(ages), when, _scene_id_key(scene.id))
    return (1, 0, when, _scene_id_key(scene.id))


def _parse_date(value: str) -> date | None:
    raw = str(value or "").strip()[:10]
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def _episode_map(config: Config, snapshot: CatalogSnapshot) -> dict[int, Scene]:
    scenes: dict[str, Scene] = {}
    for series in _series_map(config, snapshot).values():
        for scene in series.scenes:
            scenes.setdefault(scene.id, scene)
    used: set[int] = set()
    result: dict[int, Scene] = {}
    for scene_id in sorted(scenes, key=_scene_id_key):
        result[_unique_id("episode", scene_id, used)] = scenes[scene_id]
    return result


def _episode_offset(config: Config, scene: Scene) -> int:
    if config.series_start_offset <= 0:
        return 0
    # Leave a few seconds at the end rather than starting at/past the end.
    upper = max(0, int(scene.playable_duration) - 5)
    return min(config.series_start_offset, upper)


def _episode_extension(config: Config, scene: Scene, offset: int) -> str:
    if offset > 0 or needs_transcode(config, scene):
        return "m3u8"
    return scene.extension


def _vod_extension(config: Config, scene: Scene) -> str:
    return (
        "m3u8"
        if needs_transcode(config, scene, config.vod_transcode)
        else scene.extension
    )


def _scene_id_key(value: str) -> tuple[int, str]:
    try:
        return int(value), value
    except (TypeError, ValueError):
        return 0, str(value)


# --------------------------------------------------------------------- payloads


def _login_payload(config: Config, state) -> dict[str, Any]:
    base = _base_url(config)
    parsed = urlparse(base)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    now = datetime.now(config.timezone)
    return {
        "user_info": {
            "username": config.xtream_username,
            "password": config.xtream_password,
            "message": "IP_SMASH",
            "auth": 1,
            "status": "Active",
            "exp_date": None,
            "is_trial": "0",
            "active_cons": str(len(state.streams.status())),
            "created_at": str(int(time.time())),
            "max_connections": "8",
            "allowed_output_formats": ["m3u8"],
        },
        "server_info": {
            "url": parsed.hostname or "localhost",
            "port": str(port),
            "https_port": str(port) if parsed.scheme == "https" else "",
            "server_protocol": parsed.scheme,
            "rtmp_port": "",
            "timezone": str(config.timezone),
            "timestamp_now": int(time.time()),
            "time_now": now.strftime("%Y-%m-%d %H:%M:%S"),
        },
    }


def _live_categories(snapshot: CatalogSnapshot) -> list[dict[str, Any]]:
    seen: dict[str, str] = {}
    for channel in snapshot.channels:
        seen.setdefault(channel.group_title, _category_id(channel.group_title))
    return [
        {"category_id": category_id, "category_name": name, "parent_id": 0}
        for name, category_id in seen.items()
    ]


def _live_streams(
    config: Config, snapshot: CatalogSnapshot, category_id: str = ""
) -> list[dict[str, Any]]:
    base = _base_url(config)
    result = []
    for number, (stream_id, channel) in enumerate(
        _live_map(snapshot).items(), start=1
    ):
        channel_category = _category_id(channel.group_title)
        if category_id and category_id != channel_category:
            continue
        result.append(
            {
                "num": number,
                "name": channel.name,
                "stream_type": "live",
                "stream_id": stream_id,
                "stream_icon": image_url(
                    config, base, channel.logo_kind, channel.logo_id
                ),
                "epg_channel_id": channel.id,
                "added": str(int(snapshot.fetched_at or time.time())),
                "category_id": channel_category,
                "custom_sid": "",
                "tv_archive": 1 if config.catchup_minutes > 0 else 0,
                "direct_source": "",
                "tv_archive_duration": str(config.catchup_minutes),
            }
        )
    return result


VOD_STUDIO_PREFIX = "Studios - "
VOD_TALENT_PREFIX = "Talents - "


@dataclass(frozen=True)
class VodCategorySpec:
    category_id: str
    name: str
    kind: str
    value: str
    count: int


def _vod_tag_label(tag: str) -> str:
    return f"{VOD_TAG_PREFIX}{tag}"


def _vod_tag_counts(
    config: Config, snapshot: CatalogSnapshot
) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for scene in vod_scenes(config, snapshot):
        for tag in set(scene.tags):
            if tag:
                counts[tag] = counts.get(tag, 0) + 1
    return sorted(
        (
            (tag, count)
            for tag, count in counts.items()
            if count >= config.vod_tag_min_scenes
        ),
        key=lambda item: (-item[1], item[0].lower()),
    )


def _vod_category_specs(
    config: Config, snapshot: CatalogSnapshot
) -> list[VodCategorySpec]:
    scenes = vod_scenes(config, snapshot)
    specs: list[VodCategorySpec] = []

    if config.vod_studio_categories:
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for scene in scenes:
            key = scene.studio_id or ""
            counts[key] = counts.get(key, 0) + 1
            names.setdefault(key, scene.studio_name or "Unsorted")
        for key, count in sorted(
            counts.items(), key=lambda item: (-item[1], names[item[0]].lower())
        ):
            if count < config.vod_studio_min_scenes:
                continue
            name = f"{VOD_STUDIO_PREFIX}{names[key]}"
            specs.append(
                VodCategorySpec(
                    category_id=_category_id(f"{name}:{key}"),
                    name=name,
                    kind="studio",
                    value=key,
                    count=count,
                )
            )

    if config.vod_talent_categories and config.talents_gender != "off":
        counts = {}
        names = {}
        for scene in scenes:
            seen: set[str] = set()
            for performer in scene.performer_refs:
                if not performer.id or performer.id in seen:
                    continue
                seen.add(performer.id)
                if not _gender_matches(
                    performer.gender, config.talents_gender
                ):
                    continue
                counts[performer.id] = counts.get(performer.id, 0) + 1
                names.setdefault(performer.id, performer.name)
        for performer_id, count in sorted(
            counts.items(),
            key=lambda item: (-item[1], names[item[0]].lower()),
        ):
            if count < config.vod_talent_min_scenes:
                continue
            name = f"{VOD_TALENT_PREFIX}{names[performer_id]}"
            specs.append(
                VodCategorySpec(
                    category_id=_category_id(f"{name}:{performer_id}"),
                    name=name,
                    kind="talent",
                    value=performer_id,
                    count=count,
                )
            )

    if config.vod_tag_categories:
        for tag, count in _vod_tag_counts(config, snapshot):
            name = _vod_tag_label(tag)
            specs.append(
                VodCategorySpec(
                    category_id=_category_id(name),
                    name=name,
                    kind="tag",
                    value=tag,
                    count=count,
                )
            )
    return specs


def _vod_category_index(
    config: Config, snapshot: CatalogSnapshot
) -> dict[str, Any]:
    specs = _vod_category_specs(config, snapshot)
    return {
        "on_demand": _category_id(VOD_CATEGORY),
        "watched": _category_id(WATCHED_CATEGORY),
        "watch_tag": config.watch_tag,
        "specs": specs,
        "studio": {
            spec.value: spec.category_id
            for spec in specs
            if spec.kind == "studio"
        },
        "talent": {
            spec.value: spec.category_id
            for spec in specs
            if spec.kind == "talent"
        },
        "tag": {
            spec.value: spec.category_id
            for spec in specs
            if spec.kind == "tag"
        },
    }


def _vod_category_ids(scene: Scene, index: dict[str, Any]) -> list[str]:
    ids = [index["on_demand"]]
    watch_tag = index["watch_tag"]
    if watch_tag and watch_tag in scene.tags:
        ids.append(index["watched"])
    studio = index["studio"].get(scene.studio_id)
    if studio:
        ids.append(studio)
    for performer in scene.performer_refs:
        talent = index["talent"].get(performer.id)
        if talent and talent not in ids:
            ids.append(talent)
    for tag in scene.tags:
        tag_id = index["tag"].get(tag)
        if tag_id and tag_id not in ids:
            ids.append(tag_id)
    return ids


def _vod_categories(config: Config, snapshot: CatalogSnapshot) -> list[dict[str, Any]]:
    scenes = vod_scenes(config, snapshot)
    if not config.vod_scenes or not scenes:
        return []
    categories = [
        {
            "category_id": _category_id(VOD_CATEGORY),
            "category_name": VOD_CATEGORY,
            "parent_id": 0,
        }
    ]
    if config.watch_tag and any(
        config.watch_tag in scene.tags for scene in scenes
    ):
        categories.append(
            {
                "category_id": _category_id(WATCHED_CATEGORY),
                "category_name": WATCHED_CATEGORY,
                "parent_id": 0,
            }
        )
    for spec in _vod_category_specs(config, snapshot):
        categories.append(
            {
                "category_id": spec.category_id,
                "category_name": spec.name,
                "parent_id": 0,
            }
        )
    return categories


def _vod_streams(
    config: Config, snapshot: CatalogSnapshot, category_id: str = ""
) -> list[dict[str, Any]]:
    if not config.vod_scenes:
        return []
    index = _vod_category_index(config, snapshot)
    on_demand = index["on_demand"]
    category_id = category_id or on_demand
    watched = category_id == index["watched"]
    spec: VodCategorySpec | None = None
    if not watched and category_id != on_demand:
        spec = next(
            (
                item
                for item in index["specs"]
                if item.category_id == category_id
            ),
            None,
        )
        if not spec:
            return []
    items = list(_vod_map(config, snapshot).items())
    if watched:
        if not config.watch_tag:
            return []
        items = [
            (stream_id, scene)
            for stream_id, scene in items
            if config.watch_tag in scene.tags
        ]
        items.sort(
            key=lambda item: item[1].last_played_at or "", reverse=True
        )
    elif spec:
        filtered = []
        for stream_id, scene in items:
            if spec.kind == "studio" and scene.studio_id != spec.value:
                continue
            if spec.kind == "talent" and not any(
                performer.id == spec.value
                for performer in scene.performer_refs
            ):
                continue
            if spec.kind == "tag" and spec.value not in scene.tags:
                continue
            filtered.append((stream_id, scene))
        items = filtered
        if spec.kind == "tag" and spec.value == config.watch_tag:
            items.sort(
                key=lambda item: item[1].last_played_at or "",
                reverse=True,
            )
    base = _base_url(config)
    result = []
    for stream_id, scene in items:
        result.append(
            {
                "num": len(result) + 1,
                "name": video_title(scene),
                "stream_type": "movie",
                "stream_id": stream_id,
                "stream_icon": image_url(config, base, "scene", scene.id),
                "rating": "0",
                "rating_5based": 0,
                "added": str(_epoch(scene.created_at or scene.date)),
                "is_adult": "0",
                "category_id": category_id,
                "category_ids": _vod_category_ids(scene, index),
                "container_extension": _vod_extension(config, scene),
                "custom_sid": "",
                "direct_source": "",
            }
        )
    return result


def _vod_info(
    config: Config, snapshot: CatalogSnapshot, vod_id: int
) -> dict[str, Any]:
    scene = _vod_map(config, snapshot).get(vod_id)
    if not scene:
        return {}
    base = _base_url(config)
    icon = image_url(config, base, "scene", scene.id)
    index = _vod_category_index(config, snapshot)
    return {
        "info": {
            "name": video_title(scene),
            "plot": scene.details,
            "movie_image": icon,
            "genre": scene.studio_name,
            "releasedate": scene.date,
            "duration_secs": int(scene.playable_duration),
            "duration": _duration_str(scene.playable_duration),
            "rating": "0",
            "cast": ", ".join(scene.performers),
            "director": "",
            "backdrop_path": [],
            "youtube_trailer": "",
        },
        "movie_data": {
            "stream_id": vod_id,
            "name": video_title(scene),
            "added": str(_epoch(scene.created_at or scene.date)),
            "category_id": _category_id(VOD_CATEGORY),
            "category_ids": _vod_category_ids(scene, index),
            "container_extension": _vod_extension(config, scene),
            "custom_sid": "",
            "direct_source": "",
        },
    }


def _series_categories(
    config: Config, snapshot: CatalogSnapshot
) -> list[dict[str, Any]]:
    series = _series_map(config, snapshot)
    if not series:
        return []
    categories = []
    names = (
        SERIES_CATEGORY,
        STUDIO_SERIES_CATEGORY,
        *TALENT_CATEGORY_ORDER,
        TAG_SERIES_CATEGORY,
    )
    for name in names:
        if any(name in entry.categories for entry in series.values()):
            categories.append(
                {
                    "category_id": _category_id(name),
                    "category_name": name,
                    "parent_id": 0,
                }
            )
    return categories


def _series_list(
    config: Config, snapshot: CatalogSnapshot, category_id: str = ""
) -> list[dict[str, Any]]:
    base = _base_url(config)
    result = []
    for number, series in enumerate(
        _series_map(config, snapshot).values(), start=1
    ):
        if category_id and not any(
            _category_id(name) == category_id for name in series.categories
        ):
            continue
        first = series.scenes[0] if series.scenes else None
        icon = (
            image_url(config, base, series.cover_kind, series.cover_id)
            if series.cover_id
            else ""
        )
        listed_category = next(
            (
                name
                for name in series.categories
                if _category_id(name) == category_id
            ),
            series.categories[0],
        )
        result.append(
            {
                "num": number,
                "name": series.name,
                "series_id": series.id,
                "cover": icon,
                "cover_big": icon,
                "plot": _series_plot(series),
                "cast": _series_cast(series),
                "director": "",
                "genre": first.studio_name if first else "",
                "releaseDate": first.date if first else "",
                "last_modified": "",
                "rating": "0",
                "rating_5based": 0,
                "backdrop_path": [],
                "youtube_trailer": "",
                "episode_run_time": "",
                "category_id": _category_id(listed_category),
            }
        )
    return result


def _series_plot(series: SeriesEntry) -> str:
    if series.kind in {"talent", "tag"}:
        return f"{len(series.scenes)} scenes"
    first = series.scenes[0] if series.scenes else None
    return first.details if first else ""


def _series_cast(series: SeriesEntry) -> str:
    if series.kind == "talent":
        return series.name
    first = series.scenes[0] if series.scenes else None
    return ", ".join(first.performers) if first else ""


def _episode_title(series: SeriesEntry, scene: Scene) -> str:
    if series.kind in {"talent", "tag"}:
        return video_title(scene)
    return scene.title


def _series_info(
    config: Config, snapshot: CatalogSnapshot, series_id: int
) -> dict[str, Any]:
    series = _series_map(config, snapshot).get(series_id)
    if not series:
        return {"seasons": [], "info": {}, "episodes": {}}
    base = _base_url(config)
    first = series.scenes[0] if series.scenes else None
    icon = (
        image_url(config, base, series.cover_kind, series.cover_id)
        if series.cover_id
        else ""
    )
    episode_ids = {
        scene.id: episode_id
        for episode_id, scene in _episode_map(config, snapshot).items()
    }
    episodes = []
    for number, scene in enumerate(series.scenes, start=1):
        episode_id = episode_ids.get(scene.id)
        if not episode_id:
            continue
        offset = _episode_offset(config, scene)
        effective_duration = max(1.0, scene.playable_duration - offset)
        episodes.append(
            {
                "id": str(episode_id),
                "episode_num": number,
                "title": _episode_title(series, scene),
                "container_extension": _episode_extension(
                    config, scene, offset
                ),
                "info": {
                    "plot": scene.details,
                    "duration_secs": int(effective_duration),
                    "duration": _duration_str(effective_duration),
                    "movie_image": image_url(config, base, "scene", scene.id),
                    "releasedate": scene.date,
                    "rating": "0",
                    "season": 1,
                },
                "custom_sid": "",
                "added": str(_epoch(scene.created_at or scene.date)),
                "season": 1,
                "direct_source": "",
            }
        )
    log.info(
        "series info %s episodes=%d first_ext=%s",
        series.name,
        len(episodes),
        episodes[0]["container_extension"] if episodes else "",
    )
    return {
        "seasons": [
            {
                "air_date": first.date if first else "",
                "episode_count": len(episodes),
                "id": 1,
                "name": "Season 1",
                "overview": "",
                "season_number": 1,
                "cover": icon,
                "cover_big": icon,
            }
        ]
        if episodes
        else [],
        "info": {
            "name": series.name,
            "cover": icon,
            "cover_big": icon,
            "plot": _series_plot(series),
            "cast": _series_cast(series),
            "director": "",
            "genre": first.studio_name if first else "",
            "releaseDate": first.date if first else "",
            "last_modified": "",
            "rating": "0",
            "rating_5based": 0,
            "backdrop_path": [],
            "youtube_trailer": "",
            "episode_run_time": "",
            "category_id": _category_id(series.categories[0]),
        },
        "episodes": {"1": episodes},
    }


def _epg_listings(
    config: Config,
    snapshot: CatalogSnapshot,
    schedule: Schedule,
    stream_id: int,
    limit: int,
    hours: int,
) -> dict[str, Any]:
    channel = _live_map(snapshot).get(stream_id)
    if not channel:
        return {"epg_listings": []}
    channel_schedule = schedule.channel(channel.id)
    if not channel_schedule:
        return {"epg_listings": []}
    now = schedule.now()
    start = now - timedelta(seconds=1)
    end = now + timedelta(hours=hours)
    listings = []
    for program in channel_schedule.iter_programs(start, end):
        if len(listings) >= limit:
            break
        title = base64.b64encode(program.scene.title.encode("utf-8")).decode("ascii")
        description = base64.b64encode(
            _epg_description(program.scene).encode("utf-8")
        ).decode("ascii")
        listings.append(
            {
                "id": str(
                    _numeric_id(
                        "epg", f"{channel.id}:{int(program.start.timestamp())}"
                    )
                ),
                "epg_id": str(_numeric_id("epg_channel", channel.id)),
                "title": title,
                "lang": "en",
                "start": program.start.strftime("%Y-%m-%d %H:%M:%S"),
                "end": program.stop.strftime("%Y-%m-%d %H:%M:%S"),
                "description": description,
                "channel_id": channel.id,
                "start_timestamp": str(int(program.start.timestamp())),
                "stop_timestamp": str(int(program.stop.timestamp())),
                "now_playing": 1 if program.start <= now < program.stop else 0,
                "has_archive": 0,
            }
        )
    return {"epg_listings": listings}


def _epg_description(scene: Scene) -> str:
    parts = []
    if scene.studio_name:
        parts.append(f"Studio: {scene.studio_name}")
    if scene.group_names:
        parts.append(f"Show: {', '.join(scene.group_names)}")
    if scene.date:
        parts.append(f"Date: {scene.date}")
    if scene.details:
        parts.append(scene.details)
    return "\n".join(parts)


# ----------------------------------------------------------------------- routes


@bp.route("/player_api.php", methods=["GET", "POST"])
def player_api() -> Response:
    config = _config()
    if not config.xtream_enabled:
        abort(404)
    username = request.values.get("username", "")
    password = request.values.get("password", "")
    if not _auth_ok(config, username, password):
        return _auth_fail()

    action = (request.values.get("action") or "").strip().lower()
    if action in ("", "get_user_info", "get_server_info"):
        return jsonify(_login_payload(config, _state()))

    snapshot, schedule = _state().guide()

    if action == "get_live_categories":
        return jsonify(_live_categories(snapshot))
    if action == "get_live_streams":
        return jsonify(
            _live_streams(
                config,
                snapshot,
                _normalize_category(request.values.get("category_id", "")),
            )
        )
    if action == "get_vod_categories":
        return jsonify(_vod_categories(config, snapshot))
    if action == "get_vod_streams":
        return jsonify(
            _vod_streams(
                config,
                snapshot,
                _normalize_category(request.values.get("category_id", "")),
            )
        )
    if action == "get_vod_info":
        return jsonify(
            _vod_info(config, snapshot, _to_int(request.values.get("vod_id")))
        )
    if action == "get_series_categories":
        return jsonify(_series_categories(config, snapshot))
    if action == "get_series":
        return jsonify(
            _series_list(
                config,
                snapshot,
                _normalize_category(request.values.get("category_id", "")),
            )
        )
    if action == "get_series_info":
        return jsonify(
            _series_info(
                config, snapshot, _to_int(request.values.get("series_id"))
            )
        )
    if action == "get_short_epg":
        return jsonify(
            _epg_listings(
                config,
                snapshot,
                schedule,
                _to_int(request.values.get("stream_id")),
                min(50, max(1, _to_int(request.values.get("limit") or 4))),
                hours=6,
            )
        )
    if action in ("get_simple_data_table", "get_epg"):
        return jsonify(
            _epg_listings(
                config,
                snapshot,
                schedule,
                _to_int(request.values.get("stream_id")),
                limit=50,
                hours=24,
            )
        )
    return jsonify([])


@bp.get("/get.php")
def get_php() -> Response:
    auth = _query_auth()
    if auth is None:
        return Response("Unauthorized\n", status=401, mimetype="text/plain")
    config, _username, _password = auth
    snapshot, _schedule = _state().guide()
    body = build_m3u(config, snapshot, _base_url(config)).encode("utf-8")
    response = _gzip_response(body, "audio/x-mpegurl")
    response.headers["Content-Disposition"] = 'inline; filename="ip_smash.m3u"'
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/xmltv.php")
def xmltv_php() -> Response:
    auth = _query_auth()
    if auth is None:
        return Response("Unauthorized\n", status=401, mimetype="text/plain")
    config, _username, _password = auth
    snapshot, schedule = _state().guide()
    body = _state().cached_epg(snapshot, schedule, _base_url(config))
    response = _gzip_response(body, "application/xml")
    response.headers["Cache-Control"] = "public, max-age=60"
    return response


@bp.route("/live/<username>/<password>/<stream_id>.<ext>", methods=["GET", "HEAD"])
def live_stream(username: str, password: str, stream_id: str, ext: str) -> Response:
    config = _config()
    _path_auth(config, username, password)
    if not stream_id.isdigit():
        abort(404)
    snapshot, _schedule = _state().guide()
    channel = _live_map(snapshot).get(int(stream_id))
    if not channel:
        abort(404)

    if ext.lower() == "ts":
        # Legacy TiviMate sources may still ask for the old TS URL. Send them
        # to HLS; the login now advertises m3u8 only.
        return redirect(
            url_for(
                "xtream.live_stream",
                username=username,
                password=password,
                stream_id=stream_id,
                ext="m3u8",
            ),
            code=302,
        )
    if ext.lower() != "m3u8":
        abort(404)
    try:
        session = _state().streams.get_live(channel.id)
    except StreamError as exc:
        return Response(f"# IP_SMASH stream error\n# {exc}\n", 503, mimetype="text/plain")
    try:
        body = _state().streams.playlist_for(session)
    except StreamError as exc:
        return Response(f"# IP_SMASH stream error\n# {exc}\n", 503, mimetype="text/plain")
    response = Response(body, mimetype="application/vnd.apple.mpegurl")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.get("/live/<username>/<password>/<stream_id>")
def live_stream_no_ext(username: str, password: str, stream_id: str) -> Response:
    config = _config()
    _path_auth(config, username, password)
    return redirect(
        url_for(
            "xtream.live_stream",
            username=username,
            password=password,
            stream_id=stream_id,
            ext="m3u8",
        ),
        code=302,
    )


@bp.get("/streaming/timeshift.php")
def timeshift_php() -> Response:
    config = _config()
    if not config.xtream_enabled:
        abort(404)
    username = request.values.get("username", "")
    password = request.values.get("password", "")
    if not _auth_ok(config, username, password):
        abort(401)
    stream_id = _to_int(
        request.values.get("stream") or request.values.get("stream_id")
    )
    start = _parse_catchup_start(
        request.values.get("start", ""), config
    )
    return _catchup_redirect(config, stream_id, start)


@bp.get(
    "/timeshift/<username>/<password>/<duration>/<start>/<stream_id>.<ext>"
)
def timeshift_path(
    username: str,
    password: str,
    duration: str,
    start: str,
    stream_id: str,
    ext: str,
) -> Response:
    config = _config()
    _path_auth(config, username, password)
    return _catchup_redirect(
        config,
        _to_int(stream_id),
        _parse_catchup_start(_date_segment(start, duration), config),
    )


@bp.get("/timeshift/<username>/<password>/<duration>/<start>/<stream_id>")
def timeshift_path_no_ext(
    username: str,
    password: str,
    duration: str,
    start: str,
    stream_id: str,
) -> Response:
    config = _config()
    _path_auth(config, username, password)
    return _catchup_redirect(
        config,
        _to_int(stream_id),
        _parse_catchup_start(_date_segment(start, duration), config),
    )


@bp.get("/movie/<username>/<password>/<stream_id>.<ext>")
def movie_stream(
    username: str, password: str, stream_id: str, ext: str
) -> Response:
    config = _config()
    _path_auth(config, username, password)
    if not stream_id.isdigit():
        abort(404)
    snapshot, _schedule = _state().guide()
    scene = _vod_map(config, snapshot).get(int(stream_id))
    if not scene:
        abort(404)
    return redirect(
        vod_url(
            config,
            _base_url(config),
            scene.id,
            _vod_extension(config, scene),
        ),
        code=302,
    )


@bp.get("/series/<username>/<password>/<episode_id>.<ext>")
def series_stream(
    username: str, password: str, episode_id: str, ext: str
) -> Response:
    config = _config()
    _path_auth(config, username, password)
    if not episode_id.isdigit():
        abort(404)
    ua = request.headers.get("User-Agent", "")[:80]
    log.info("series request episode=%s ext=%s ua=%s", episode_id, ext, ua)
    snapshot, _schedule = _state().guide()
    scene = _episode_map(config, snapshot).get(int(episode_id))
    if not scene:
        log.warning("series episode %s not found in episode map", episode_id)
        abort(404)
    offset = _episode_offset(config, scene)
    transcode = needs_transcode(config, scene)
    extension = _episode_extension(config, scene, offset)
    log.info(
        "series episode %s requested_ext=%s using_ext=%s offset=%s transcode=%s",
        scene.id,
        ext,
        extension,
        offset,
        transcode,
    )
    if offset > 0 or transcode:
        return redirect(
            url_for(
                "start_scene",
                token=config.token,
                scene_id=scene.id,
                extension=extension,
                offset=offset,
            ),
            code=302,
        )
    return redirect(
        vod_url(config, _base_url(config), scene.id, extension), code=302
    )


# --------------------------------------------------------------------- helpers


def _date_segment(start: str, duration: str) -> str:
    # Different Xtream providers put duration/start in either order. A date
    # contains '-' or ':', a plain duration does not.
    return start if any(char in start for char in "-:") else duration


def _parse_catchup_start(raw: str, config: Config) -> datetime | None:
    raw = str(raw or "").strip()
    if not raw:
        return None
    formats = (
        "%Y-%m-%d:%H-%M",
        "%Y-%m-%d:%H:%M",
        "%Y-%m-%d:%H-%M-%S",
        "%Y-%m-%d:%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
    )
    for fmt in formats:
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=config.timezone)
        except ValueError:
            continue
    try:
        return datetime.fromtimestamp(int(raw), tz=config.timezone)
    except (TypeError, ValueError, OSError):
        return None


def _catchup_redirect(
    config: Config, stream_id: int, requested: datetime | None
) -> Response:
    if config.catchup_minutes <= 0 or not stream_id or requested is None:
        abort(404)
    snapshot, schedule = _state().guide()
    channel = _live_map(snapshot).get(stream_id)
    if not channel:
        abort(404)
    channel_schedule = schedule.channel(channel.id)
    if not channel_schedule:
        abort(404)

    now = schedule.now()
    earliest = now - timedelta(minutes=config.catchup_minutes)
    candidates = []
    naive = requested.replace(tzinfo=None)
    for zone in (config.timezone, timezone.utc):
        candidate = naive.replace(tzinfo=zone)
        if not (earliest <= candidate <= now + timedelta(minutes=5)):
            continue
        program = channel_schedule.at(candidate)
        difference = abs((program.start - candidate).total_seconds())
        candidates.append((difference, candidate, program))
    if not candidates:
        abort(404)
    candidates.sort(key=lambda item: item[0])
    _difference, _candidate, program = candidates[0]

    # The EPG programme is one Stash scene. Catch-up is the original file,
    # which is Range-capable and can be seeked/fast-forwarded in the player.
    return redirect(
        vod_url(
            config,
            _base_url(config),
            program.scene.id,
            _vod_extension(config, program.scene),
        ),
        code=302,
    )


def _gzip_response(body: bytes, mimetype: str) -> Response:
    if "gzip" in request.headers.get("Accept-Encoding", "").lower() and len(body) > 1024:
        body = gzip.compress(body, compresslevel=6)
        response = Response(body, mimetype=mimetype)
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Vary"] = "Accept-Encoding"
        return response
    return Response(body, mimetype=mimetype)



