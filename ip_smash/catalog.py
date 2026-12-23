"""Turn a Stash library into live IPTV channels and on-demand entries."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Iterable

from .config import Config
from .stash import Scene, StashClient, StashError

log = logging.getLogger(__name__)


@dataclass
class Channel:
    id: str
    name: str
    kind: str
    group_title: str
    scenes: list[Scene]
    logo_kind: str = "scene"
    logo_id: str = ""

    @property
    def scene_count(self) -> int:
        return len(self.scenes)

    @property
    def playable_seconds(self) -> float:
        return sum(scene.playable_duration for scene in self.scenes)

    def identity(self) -> dict[str, str]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "group_title": self.group_title,
        }


@dataclass
class CatalogSnapshot:
    total_scenes: int = 0
    local_scenes: int = 0
    scenes: list[Scene] = field(default_factory=list)
    channels: list[Channel] = field(default_factory=list)
    fetched_at: float = 0.0
    error: str = ""

    @property
    def has_local_content(self) -> bool:
        return self.local_scenes > 0 and bool(self.scenes)

    @property
    def age_seconds(self) -> float:
        if not self.fetched_at:
            return 0.0
        return max(0.0, time.time() - self.fetched_at)

    def channel(self, channel_id: str) -> Channel | None:
        for channel in self.channels:
            if channel.id == channel_id:
                return channel
        return None




class Catalog:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.client = StashClient(config.stash_url, config.stash_api_key)
        self._lock = threading.RLock()
        self._snapshot = CatalogSnapshot()
        self._last_attempt = 0.0

    def get(self, force: bool = False) -> CatalogSnapshot:
        with self._lock:
            fresh = (
                self._snapshot.fetched_at > 0
                and self._snapshot.age_seconds < self.config.catalog_ttl
            )
            if fresh and not force:
                return self._snapshot
            # A failed refresh should not be retried by every request.
            if (
                not force
                and self._last_attempt
                and time.time() - self._last_attempt < 5
            ):
                return self._snapshot
            self._last_attempt = time.time()
            return self._refresh_locked()

    def refresh(self) -> CatalogSnapshot:
        return self.get(force=True)

    def _refresh_locked(self) -> CatalogSnapshot:
        started = time.time()
        try:
            total, local_count, scenes = self.client.fetch_local_scenes(
                limit=self.config.max_scenes,
                progress=lambda done, total_local: log.info(
                    "stash: read %s/%s local scenes", done, total_local
                ),
            )
            channels = build_channels(self.config, scenes)
            self._snapshot = CatalogSnapshot(
                total_scenes=total,
                local_scenes=local_count,
                scenes=scenes,
                channels=channels,
                fetched_at=time.time(),
                error="",
            )
            log.info(
                "stash: %s total scenes, %s local, %s channels in %.1fs",
                total,
                local_count,
                len(channels),
                time.time() - started,
            )
        except StashError as exc:
            log.warning("stash refresh failed: %s", exc)
            previous = self._snapshot
            self._snapshot = CatalogSnapshot(
                total_scenes=previous.total_scenes,
                local_scenes=previous.local_scenes,
                scenes=previous.scenes,
                channels=previous.channels,
                fetched_at=previous.fetched_at,
                error=str(exc),
            )
        except Exception as exc:  # keep serving the old catalog if anything odd happens
            log.exception("unexpected catalog refresh failure")
            previous = self._snapshot
            self._snapshot = CatalogSnapshot(
                total_scenes=previous.total_scenes,
                local_scenes=previous.local_scenes,
                scenes=previous.scenes,
                channels=previous.channels,
                fetched_at=previous.fetched_at,
                error=f"{type(exc).__name__}: {exc}",
            )
        return self._snapshot




def build_channels(config: Config, scenes: Iterable[Scene]) -> list[Channel]:
    scenes = [scene for scene in scenes if scene.id]
    by_kind: dict[str, list[Channel]] = {
        "studios": [],
        "groups": [],
        "performers": [],
        "tags": [],
    }

    if "studios" in config.channel_modes:
        by_kind["studios"] = _studio_channels(config, scenes)
    if "groups" in config.channel_modes:
        by_kind["groups"] = _group_channels(config, scenes)
    if "performers" in config.channel_modes:
        by_kind["performers"] = _performer_channels(config, scenes)
    if "tags" in config.channel_modes:
        by_kind["tags"] = _tag_channels(config, scenes)

    channels: list[Channel] = []
    if config.include_all and scenes:
        picked = _recent(scenes, config.max_scenes_per_channel)
        if len(picked) >= config.min_scenes:
            channels.append(
                Channel(
                    id="all",
                    name="All local scenes",
                    kind="all",
                    group_title="Live",
                    scenes=picked,
                    logo_kind="scene",
                    logo_id=picked[0].id if picked else "",
                )
            )

    # Round-robin across kinds so a library with 200 studios still gets a few
    # show channels in the guide. Each kind stays sorted by size.
    kind_order = [
        kind
        for kind in ("studios", "groups", "performers", "tags")
        if by_kind[kind]
    ]
    for kind in kind_order:
        by_kind[kind].sort(key=lambda channel: (-channel.scene_count, channel.name.lower()))

    cursor = {kind: 0 for kind in kind_order}
    while len(channels) < config.max_channels and kind_order:
        progressed = False
        for kind in kind_order:
            if len(channels) >= config.max_channels:
                break
            index = cursor[kind]
            candidates = by_kind[kind]
            if index < len(candidates):
                channels.append(candidates[index])
                cursor[kind] = index + 1
                progressed = True
        if not progressed:
            break

    return channels


def _studio_channels(config: Config, scenes: list[Scene]) -> list[Channel]:
    buckets: dict[str, list[Scene]] = {}
    names: dict[str, str] = {}
    for scene in scenes:
        key = scene.studio_id or "unsorted"
        buckets.setdefault(key, []).append(scene)
        if key not in names:
            names[key] = scene.studio_name or "Unsorted"
    channels = []
    for studio_id, bucket in buckets.items():
        picked = _recent(bucket, config.max_scenes_per_channel)
        if len(picked) < config.min_scenes:
            continue
        has_image = any(scene.studio_has_image for scene in picked)
        channels.append(
            Channel(
                id=f"studio-{studio_id}",
                name=_channel_name(names[studio_id], config),
                kind="studio",
                group_title="Studios",
                scenes=picked,
                logo_kind="studio" if has_image else "scene",
                logo_id=studio_id if has_image else picked[0].id,
            )
        )
    return channels


def _group_channels(config: Config, scenes: list[Scene]) -> list[Channel]:
    buckets: dict[str, list[Scene]] = {}
    names: dict[str, str] = {}
    for scene in scenes:
        for group_id, group_name in zip(scene.group_ids, scene.group_names):
            buckets.setdefault(group_id, []).append(scene)
            names.setdefault(group_id, group_name)
    channels = []
    for group_id, bucket in buckets.items():
        ordered = sorted(
            bucket,
            key=lambda scene: (
                scene.group_indexes.get(group_id, 0),
                _sort_time(scene.date or scene.created_at),
                _id_key(scene.id),
            ),
        )
        picked = ordered[: config.max_scenes_per_channel]
        if len(picked) < config.min_scenes:
            continue
        channels.append(
            Channel(
                id=f"group-{group_id}",
                name=_channel_name(names[group_id], config),
                kind="group",
                group_title="Shows",
                scenes=picked,
                logo_kind="scene",
                logo_id=picked[0].id,
            )
        )
    return channels


def _performer_channels(config: Config, scenes: list[Scene]) -> list[Channel]:
    buckets: dict[str, list[Scene]] = {}
    for scene in scenes:
        for performer in scene.performers:
            buckets.setdefault(performer, []).append(scene)
    channels = []
    for performer, bucket in buckets.items():
        picked = _recent(bucket, config.max_scenes_per_channel)
        if len(picked) < config.min_scenes:
            continue
        channels.append(
            Channel(
                id=f"performer-{_slug(performer)}-{_short_hash(performer)}",
                name=_channel_name(performer, config),
                kind="performer",
                group_title="Performers",
                scenes=picked,
                logo_kind="scene",
                logo_id=picked[0].id,
            )
        )
    return channels


def _tag_channels(config: Config, scenes: list[Scene]) -> list[Channel]:
    buckets: dict[str, list[Scene]] = {}
    for scene in scenes:
        for tag in scene.tags:
            buckets.setdefault(tag, []).append(scene)
    channels = []
    for tag, bucket in buckets.items():
        picked = _recent(bucket, config.max_scenes_per_channel)
        if len(picked) < config.min_scenes:
            continue
        channels.append(
            Channel(
                id=f"tag-{_slug(tag)}-{_short_hash(tag)}",
                name=_channel_name(tag, config),
                kind="tag",
                group_title="Tags",
                scenes=picked,
                logo_kind="scene",
                logo_id=picked[0].id,
            )
        )
    return channels


def _recent(scenes: list[Scene], limit: int) -> list[Scene]:
    if len(scenes) <= limit:
        return sorted(scenes, key=lambda scene: (_sort_time(scene.created_at), _id_key(scene.id)))
    ordered = sorted(
        scenes,
        key=lambda scene: (_sort_time(scene.created_at), _id_key(scene.id)),
        reverse=True,
    )
    picked = ordered[:limit]
    picked.reverse()
    return picked


def _channel_name(name: str, config: Config) -> str:
    name = " ".join(str(name or "").split()) or "Untitled"
    if len(name) > config.max_channel_name:
        return name[: config.max_channel_name - 1].rstrip() + "…"
    return name


def _sort_time(value: str) -> str:
    # Stash emits ISO-8601 timestamps, which sort correctly as strings.
    return str(value or "")


def _id_key(value: str) -> tuple[int, str]:
    try:
        return int(value), value
    except (TypeError, ValueError):
        return 0, str(value)


def _slug(value: str) -> str:
    import re

    cleaned = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return cleaned[:40] or "item"


def _short_hash(value: str) -> str:
    import hashlib

    return hashlib.sha1(value.encode("utf-8")).hexdigest()[:6]
