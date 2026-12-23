"""Deterministic, clock-anchored programme schedules for every channel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from .catalog import CatalogSnapshot, Channel
from .config import Config
from .stash import Scene

ANCHOR_DATE = date(2026, 1, 1)


@dataclass(frozen=True)
class Program:
    channel: Channel
    scene: Scene
    start: datetime
    stop: datetime

    @property
    def duration(self) -> float:
        return max(0.0, (self.stop - self.start).total_seconds())


class ChannelSchedule:
    def __init__(self, channel: Channel, anchor: datetime) -> None:
        self.channel = channel
        self.anchor = anchor
        self.scenes = channel.scenes
        self.durations = [scene.playable_duration for scene in self.scenes]
        self.cycle_seconds = sum(self.durations)

    def locate(self, when: datetime) -> tuple[int, float]:
        if not self.scenes or self.cycle_seconds <= 0:
            raise ValueError("channel has no playable scenes")
        elapsed = (when - self.anchor).total_seconds()
        pos = elapsed % self.cycle_seconds
        for index, duration in enumerate(self.durations):
            if pos < duration:
                return index, pos
            pos -= duration
        return len(self.scenes) - 1, self.durations[-1] - 0.001

    def at(self, when: datetime) -> Program:
        index, offset = self.locate(when)
        scene = self.scenes[index]
        start = when - timedelta(seconds=offset)
        stop = start + timedelta(seconds=scene.playable_duration)
        return Program(self.channel, scene, start, stop)

    def iter_programs(self, start: datetime, end: datetime):
        if not self.scenes or self.cycle_seconds <= 0:
            return
        index, offset = self.locate(start)
        current = start - timedelta(seconds=offset)
        guard = 0
        max_programmes = 100000
        while current < end and guard < max_programmes:
            guard += 1
            scene = self.scenes[index]
            stop = current + timedelta(seconds=scene.playable_duration)
            if stop > start:
                yield Program(self.channel, scene, current, stop)
            current = stop
            index = (index + 1) % len(self.scenes)

    def upcoming(self, when: datetime, seconds: float, max_entries: int):
        """Return (scene, offset, play_for) entries starting at `when`."""
        index, offset = self.locate(when)
        entries: list[tuple[Scene, float, float]] = []
        remaining = max(1.0, seconds)
        guard = 0
        while remaining > 0 and guard < max_entries:
            guard += 1
            scene = self.scenes[index]
            duration = scene.playable_duration
            start_offset = offset if guard == 1 else 0.0
            play_for = max(0.01, duration - start_offset)
            entries.append((scene, start_offset, play_for))
            remaining -= play_for
            offset = 0.0
            index = (index + 1) % len(self.scenes)
        return entries

    def full_cycle(self, when: datetime):
        """Return (join_entry, cycle_entries).

        `join_entry` is the remainder of the programme that is on air when a
        player tunes in; it is played once. `cycle_entries` is the complete,
        ordered channel cycle starting at the next programme. The feeder loops
        only `cycle_entries`, so the channel does not restart from the middle
        of the join programme on every loop.
        """
        index, offset = self.locate(when)
        count = len(self.scenes)
        current = self.scenes[index]
        join: tuple[Scene, float, float] | None = None
        if offset > 0.01:
            join = (current, offset, max(0.01, current.playable_duration - offset))

        entries: list[tuple[Scene, float, float]] = []
        if join is None:
            start = index
            steps = count
        else:
            start = (index + 1) % count
            steps = count
        for step in range(steps):
            scene = self.scenes[(start + step) % count]
            entries.append((scene, 0.0, scene.playable_duration))
        return join, entries


class Schedule:
    def __init__(self, config: Config, snapshot: CatalogSnapshot) -> None:
        anchor = datetime.combine(ANCHOR_DATE, time.min, tzinfo=config.timezone)
        self.config = config
        self.snapshot = snapshot
        self.channels: dict[str, ChannelSchedule] = {}
        for channel in snapshot.channels:
            if channel.scenes:
                self.channels[channel.id] = ChannelSchedule(channel, anchor)

    def channel(self, channel_id: str) -> ChannelSchedule | None:
        return self.channels.get(channel_id)

    def now(self) -> datetime:
        return datetime.now(tz=self.config.timezone)

    def programme_at(self, channel_id: str, when: datetime | None = None) -> Program | None:
        schedule = self.channels.get(channel_id)
        if not schedule:
            return None
        return schedule.at(when or self.now())
