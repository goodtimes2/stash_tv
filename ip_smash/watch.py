"""Asynchronous Stash watch tracking for IP_SMASH."""

from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime, timezone

from .config import Config
from .stash import Scene, StashClient, StashError

log = logging.getLogger(__name__)

# A player can issue several Range/probe requests for one playback start.
WATCH_COOLDOWN_SECONDS = 120


class WatchTracker:
    """Marks scenes as watched and records Stash play history.

    Playback must not wait for Stash writes, so the mutations run on a single
    background worker. The in-memory snapshot is updated immediately so the
    Recently watched category and watch-order sort reflect the new play even
    before the next catalog refresh.
    """

    def __init__(self, config: Config, client: StashClient) -> None:
        self.config = config
        self.client = client
        self.tag = (config.watch_tag or "").strip()
        self.enabled = bool(self.tag) and self.tag.lower() not in {
            "off",
            "none",
            "0",
        }
        self._tag_id = ""
        self._tag_lock = threading.Lock()
        self._lock = threading.Lock()
        self._last_mark: dict[str, float] = {}
        self._queue: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None
        if self.enabled:
            self._worker = threading.Thread(
                target=self._run, name="ip-smash-watch", daemon=True
            )
            self._worker.start()

    def mark(self, scene: Scene) -> None:
        if not self.enabled or not scene.id:
            return
        now = time.monotonic()
        with self._lock:
            previous = self._last_mark.get(scene.id, 0.0)
            if now - previous < WATCH_COOLDOWN_SECONDS:
                return
            self._last_mark[scene.id] = now

        when = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        tagged = self.tag in scene.tags
        scene.last_played_at = when
        scene.play_count += 1
        if not tagged:
            scene.tags = scene.tags + (self.tag,)
        self._queue.put((scene.id, when, tagged))

    def shutdown(self) -> None:
        if not self.enabled or not self._worker:
            return
        self._queue.put(None)
        self._worker.join(timeout=5)

    # ------------------------------------------------------------- internals

    def _run(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                self._queue.task_done()
                return
            scene_id, when, tagged = item
            try:
                if not tagged:
                    tag_id = self._ensure_tag()
                    if tag_id:
                        self.client.add_scene_tag(scene_id, tag_id)
                self.client.record_play(scene_id, when)
            except Exception as exc:
                log.warning(
                    "watch tracking failed for scene %s: %s", scene_id, exc
                )
            finally:
                self._queue.task_done()

    def _ensure_tag(self) -> str:
        if self._tag_id:
            return self._tag_id
        with self._tag_lock:
            if self._tag_id:
                return self._tag_id
            try:
                tag_id = self.client.find_tag_id(self.tag)
            except StashError as exc:
                log.warning("cannot look up watch tag %r: %s", self.tag, exc)
                tag_id = None
            if not tag_id:
                try:
                    tag_id = self.client.create_tag(self.tag)
                except StashError:
                    # Another writer may have created it between find/create.
                    try:
                        tag_id = self.client.find_tag_id(self.tag)
                    except StashError as exc:
                        log.warning(
                            "cannot create watch tag %r: %s", self.tag, exc
                        )
                        tag_id = None
            self._tag_id = tag_id or ""
            if self._tag_id:
                log.info("watch tag %r id=%s", self.tag, self._tag_id)
            return self._tag_id
