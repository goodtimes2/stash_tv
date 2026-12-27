"""Small Stash GraphQL client used by the catalog builder."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

import requests


class StashError(RuntimeError):
    """Raised when Stash cannot be reached or returns GraphQL errors."""


LOCAL_SCENES_QUERY = """
query IPSmashLocalScenes($page: Int!, $perPage: Int!) {
  findScenes(
    scene_filter: { file_count: { value: 0, modifier: GREATER_THAN } }
    filter: {
      per_page: $perPage
      page: $page
      sort: "created_at"
      direction: DESC
    }
  ) {
    count
    scenes {
      id
      title
      details
      date
      created_at
      last_played_at
      play_count
      studio {
        id
        name
        image_path
      }
      groups {
        scene_index
        group {
          id
          name
        }
      }
      performers {
        id
        name
        gender
        birthdate
      }
      tags {
        id
        name
      }
      files {
        path
        duration
        video_codec
        audio_codec
        width
        height
        size
      }
    }
  }
}
"""

TOTAL_SCENES_QUERY = """
query IPSmashTotalScenes {
  findScenes(filter: { per_page: 1 }) {
    count
  }
}
"""


@dataclass(frozen=True)
class Performer:
    id: str
    name: str
    gender: str = ""
    birthdate: str = ""


@dataclass
class Scene:
    id: str
    title: str
    details: str = ""
    date: str = ""
    created_at: str = ""
    last_played_at: str = ""
    play_count: int = 0
    studio_id: str = ""
    studio_name: str = ""
    studio_has_image: bool = False
    group_ids: tuple[str, ...] = ()
    group_names: tuple[str, ...] = ()
    group_indexes: dict[str, int] = field(default_factory=dict)
    performers: tuple[str, ...] = ()
    performer_refs: tuple[Performer, ...] = ()
    tags: tuple[str, ...] = ()
    duration: float = 1800.0
    file_path: str = ""
    video_codec: str = ""
    audio_codec: str = ""
    width: int = 0
    height: int = 0
    size: int = 0

    @property
    def has_audio(self) -> bool:
        return bool(self.audio_codec)

    @property
    def playable_duration(self) -> float:
        # Stash occasionally reports zero/unknown duration for a file. A
        # 30-minute slot keeps the guide moving instead of creating a
        # zero-length programme that breaks players.
        if not self.duration or self.duration < 1:
            return 1800.0
        return float(self.duration)

    @property
    def extension(self) -> str:
        extension = os.path.splitext(self.file_path)[1].lstrip(".").lower()
        if extension in {
            "mp4", "m4v", "mkv", "webm", "avi", "mov", "wmv", "flv", "ts", "m2ts",
        }:
            return extension
        return "mp4"


class StashClient:
    def __init__(
        self,
        url: str,
        api_key: str = "",
        timeout: float = 20.0,
        session: requests.Session | None = None,
    ) -> None:
        self.url = url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.session = session or requests.Session()
        if session is None:
            # One connection per active channel transcoder plus GRAPHQL/image
            # requests. The default pool of 10 is too small for a busy guide.
            adapter = requests.adapters.HTTPAdapter(
                pool_connections=32, pool_maxsize=64, max_retries=0
            )
            self.session.mount("http://", adapter)
            self.session.mount("https://", adapter)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["ApiKey"] = self.api_key
        return headers

    def gql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        try:
            response = self.session.post(
                f"{self.url}/graphql",
                json={"query": query, "variables": variables or {}},
                headers=self._headers(),
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise StashError(f"cannot reach Stash at {self.url}: {exc}") from exc

        if response.status_code != 200:
            raise StashError(
                f"Stash returned HTTP {response.status_code} for {self.url}/graphql"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise StashError("Stash returned a non-JSON GraphQL response") from exc
        if payload.get("errors"):
            first = payload["errors"][0]
            message = first.get("message", "unknown GraphQL error")
            raise StashError(f"Stash GraphQL error: {message}")
        return payload.get("data") or {}

    def total_scene_count(self) -> int:
        data = self.gql(TOTAL_SCENES_QUERY)
        return int((data.get("findScenes") or {}).get("count") or 0)

    def local_scene_count(self) -> int:
        data = self.gql(
            """
            query IPSmashLocalCount {
              findScenes(
                scene_filter: { file_count: { value: 0, modifier: GREATER_THAN } }
                filter: { per_page: 1 }
              ) { count }
            }
            """
        )
        return int((data.get("findScenes") or {}).get("count") or 0)

    def fetch_local_scenes(
        self,
        limit: int = 5000,
        per_page: int = 500,
        progress: Any = None,
    ) -> tuple[int, int, list[Scene]]:
        """Return (total scenes, local scene count, local scenes up to limit)."""

        total = self.total_scene_count()
        first = self.gql(LOCAL_SCENES_QUERY, {"page": 1, "perPage": per_page})
        find = first.get("findScenes") or {}
        local_count = int(find.get("count") or 0)
        scenes: list[Scene] = [
            _parse_scene(raw) for raw in (find.get("scenes") or [])
        ]

        max_pages = max(1, (min(limit, local_count) + per_page - 1) // per_page)
        for page in range(2, max_pages + 1):
            if progress:
                progress(len(scenes), min(limit, local_count))
            data = self.gql(LOCAL_SCENES_QUERY, {"page": page, "perPage": per_page})
            find = data.get("findScenes") or {}
            scenes.extend(_parse_scene(raw) for raw in (find.get("scenes") or []))
            if len(scenes) >= limit:
                break

        scenes = scenes[:limit]
        if progress:
            progress(len(scenes), min(limit, local_count))
        return total, local_count, scenes

    def open_image(self, kind: str, object_id: str) -> requests.Response:
        paths = {
            "scene": f"/scene/{object_id}/screenshot",
            "studio": f"/studio/{object_id}/image",
            "performer": f"/performer/{object_id}/image",
            "group": f"/group/{object_id}/frontimage",
        }
        path = paths.get(kind)
        if not path:
            raise StashError(f"unknown image kind: {kind}")
        headers = {}
        if self.api_key:
            headers["ApiKey"] = self.api_key
        return self.session.get(
            f"{self.url}{path}",
            headers=headers,
            stream=True,
            timeout=self.timeout,
            allow_redirects=True,
        )

    def open_scene_stream(
        self, scene_id: str, range_header: str | None = None
    ) -> requests.Response:
        headers = {}
        if self.api_key:
            headers["ApiKey"] = self.api_key
        if range_header:
            headers["Range"] = range_header
        return self.session.get(
            f"{self.url}/scene/{scene_id}/stream",
            headers=headers,
            stream=True,
            timeout=(10, 300),
            allow_redirects=True,
        )

    def find_tag_id(self, name: str) -> str | None:
        data = self.gql(
            """
            query IPSmashFindTag($name: String!) {
              findTags(
                tag_filter: {name: {value: $name, modifier: EQUALS}}
                filter: {per_page: 1}
              ) {
                tags { id }
              }
            }
            """,
            {"name": name},
        )
        tags = (data.get("findTags") or {}).get("tags") or []
        return str(tags[0].get("id")) if tags else None

    def create_tag(self, name: str) -> str:
        data = self.gql(
            """
            mutation IPSmashCreateTag($name: String!) {
              tagCreate(input: {name: $name}) { id }
            }
            """,
            {"name": name},
        )
        tag = data.get("tagCreate") or {}
        tag_id = str(tag.get("id") or "")
        if not tag_id:
            raise StashError("Stash tagCreate returned no id")
        return tag_id

    def add_scene_tag(self, scene_id: str, tag_id: str) -> None:
        self.gql(
            """
            mutation IPSmashAddSceneTag($scene_id: ID!, $tag_id: ID!) {
              bulkSceneUpdate(
                input: {
                  ids: [$scene_id]
                  tag_ids: {ids: [$tag_id], mode: ADD}
                }
              ) { id }
            }
            """,
            {"scene_id": scene_id, "tag_id": tag_id},
        )

    def record_play(self, scene_id: str, when: str) -> None:
        self.gql(
            """
            mutation IPSmashRecordPlay($scene_id: ID!, $when: Timestamp!) {
              sceneAddPlay(id: $scene_id, times: [$when]) { count }
            }
            """,
            {"scene_id": scene_id, "when": when},
        )


def _parse_scene(raw: dict[str, Any]) -> Scene:
    files = raw.get("files") or []
    video = files[0] if files else {}
    studio = raw.get("studio") or {}
    groups = []
    group_indexes: dict[str, int] = {}
    for entry in raw.get("groups") or []:
        group = entry.get("group") or {}
        group_id = str(group.get("id") or "")
        group_name = _clean(group.get("name")) or "Show"
        if group_id:
            groups.append((group_id, group_name))
            try:
                group_indexes[group_id] = int(entry.get("scene_index") or 0)
            except (TypeError, ValueError):
                group_indexes[group_id] = 0

    title = _clean(raw.get("title"))
    if not title:
        title = f"Scene {raw.get('id')}"

    performer_refs: list[Performer] = []
    seen_performers: set[str] = set()
    for raw_performer in raw.get("performers") or []:
        performer_id = str(raw_performer.get("id") or "")
        name = _clean(raw_performer.get("name"))
        if not performer_id and not name:
            continue
        key = performer_id or name.lower()
        if key in seen_performers:
            continue
        seen_performers.add(key)
        performer_refs.append(
            Performer(
                id=performer_id,
                name=name or f"Performer {performer_id}",
                gender=str(raw_performer.get("gender") or "").upper(),
                birthdate=str(raw_performer.get("birthdate") or ""),
            )
        )

    return Scene(
        id=str(raw.get("id") or ""),
        title=title,
        details=_clean(raw.get("details")),
        date=str(raw.get("date") or ""),
        created_at=str(raw.get("created_at") or ""),
        last_played_at=str(raw.get("last_played_at") or ""),
        play_count=_as_int(raw.get("play_count")),
        studio_id=str(studio.get("id") or ""),
        studio_name=_clean(studio.get("name")),
        studio_has_image=bool(studio.get("image_path"))
        and "default=true" not in str(studio.get("image_path")),
        group_ids=tuple(group_id for group_id, _ in groups),
        group_names=tuple(group_name for _, group_name in groups),
        group_indexes=group_indexes,
        performers=tuple(p.name for p in performer_refs),
        performer_refs=tuple(performer_refs),
        tags=tuple(
            name
            for name in (_clean(t.get("name")) for t in raw.get("tags") or [])
            if name
        ),
        duration=_as_float(video.get("duration"), 1800.0),
        file_path=str(video.get("path") or ""),
        video_codec=str(video.get("video_codec") or ""),
        audio_codec=str(video.get("audio_codec") or ""),
        width=_as_int(video.get("width")),
        height=_as_int(video.get("height")),
        size=_as_int(video.get("size")),
    )


def _clean(value: Any) -> str:
    return " ".join(str(value or "").split())


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0
