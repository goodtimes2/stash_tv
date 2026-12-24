"""M3U playlist and XMLTV EPG generation."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from .catalog import CatalogSnapshot
from .config import Config
from .schedule import Schedule
from .stash import Scene

CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def token_path(config: Config) -> str:
    return quote(config.token, safe="")


def playlist_url(config: Config, base_url: str) -> str:
    return f"{base_url.rstrip('/')}/iptv/{token_path(config)}/playlist.m3u"


def epg_url(config: Config, base_url: str) -> str:
    return f"{base_url.rstrip('/')}/iptv/{token_path(config)}/epg.xml"


def channel_stream_url(config: Config, base_url: str, channel_id: str) -> str:
    return (
        f"{base_url.rstrip('/')}/iptv/{token_path(config)}/stream/"
        f"{quote(channel_id, safe='')}.m3u8"
    )


def vod_url(
    config: Config, base_url: str, scene_id: str, extension: str = "mp4"
) -> str:
    extension = extension.lstrip(".").lower() or "mp4"
    return (
        f"{base_url.rstrip('/')}/iptv/{token_path(config)}/vod/"
        f"{quote(str(scene_id), safe='')}.{quote(extension, safe='')}"
    )


def image_url(config: Config, base_url: str, kind: str, object_id: str) -> str:
    return (
        f"{base_url.rstrip('/')}/iptv/{token_path(config)}/img/"
        f"{quote(kind, safe='')}/{quote(str(object_id), safe='')}"
    )


def build_m3u(
    config: Config,
    snapshot: CatalogSnapshot,
    base_url: str,
) -> str:
    lines = [
        f'#EXTM3U url-tvg="{epg_url(config, base_url)}" '
        f'x-tvg-url="{epg_url(config, base_url)}"'
    ]
    number = 1
    for channel in snapshot.channels:
        if not channel.scenes:
            continue
        logo = image_url(config, base_url, channel.logo_kind, channel.logo_id)
        name = _attr(channel.name)
        lines.append(
            f'#EXTINF:-1 tvg-id="{_attr(channel.id)}" tvg-chno="{number}" '
            f'tvg-name="{name}" tvg-logo="{logo}" '
            f'group-title="{_attr(channel.group_title)}",{_text(channel.name)}'
        )
        lines.append(channel_stream_url(config, base_url, channel.id))
        number += 1

    if config.vod_scenes:
        for scene in vod_scenes(config, snapshot):
            logo = image_url(config, base_url, "scene", scene.id)
            title = _vod_title(scene)
            lines.append(
                f'#EXTINF:{int(scene.playable_duration)} '
                f'tvg-id="vod-{_attr(scene.id)}" tvg-name="{_attr(title)}" '
                f'tvg-logo="{logo}" group-title="On demand",{_text(title)}'
            )
            lines.append(vod_url(config, base_url, scene.id, scene.extension))

    return "\n".join(lines) + "\n"


def build_epg(
    config: Config,
    snapshot: CatalogSnapshot,
    schedule: Schedule,
    base_url: str,
    now: datetime | None = None,
) -> bytes:
    now = now or schedule.now()
    start = now - timedelta(hours=config.epg_past_hours)
    end = now + timedelta(days=config.epg_days)
    root = ET.Element(
        "tv",
        {
            "generator-info-name": f"IP_SMASH {config.version}",
            "date": now.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S"),
        },
    )

    for channel in snapshot.channels:
        if not channel.scenes:
            continue
        channel_el = ET.SubElement(root, "channel", {"id": channel.id})
        ET.SubElement(channel_el, "display-name").text = channel.name
        ET.SubElement(
            channel_el,
            "icon",
            {
                "src": image_url(
                    config, base_url, channel.logo_kind, channel.logo_id
                )
            },
        )

    for channel in snapshot.channels:
        channel_schedule = schedule.channel(channel.id)
        if not channel_schedule:
            continue
        for index, program in enumerate(
            channel_schedule.iter_programs(start, end)
        ):
            if index >= config.epg_max_programs_per_channel:
                break
            programme = ET.SubElement(
                root,
                "programme",
                {
                    "channel": channel.id,
                    "start": _xmltv_time(program.start),
                    "stop": _xmltv_time(program.stop),
                },
            )
            ET.SubElement(programme, "title", {"lang": "en"}).text = _text(
                program.scene.title
            )
            description = _description(program.scene)
            if description:
                ET.SubElement(programme, "desc", {"lang": "en"}).text = description
            ET.SubElement(
                programme,
                "icon",
                {"src": image_url(config, base_url, "scene", program.scene.id)},
            )
            categories = []
            if program.scene.studio_name:
                categories.append(program.scene.studio_name)
            categories.extend(program.scene.group_names[:2])
            categories.extend(program.scene.tags[:3])
            for category in dict.fromkeys(c for c in categories if c):
                ET.SubElement(programme, "category", {"lang": "en"}).text = _text(
                    category
                )
            if program.scene.date:
                ET.SubElement(programme, "date").text = program.scene.date

    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def vod_scenes(config: Config, snapshot: CatalogSnapshot) -> list[Scene]:
    if config.max_vod_scenes <= 0:
        return []
    ordered = sorted(
        snapshot.scenes,
        key=lambda scene: (scene.created_at or scene.date or "", _scene_id(scene.id)),
        reverse=True,
    )
    return ordered[: config.max_vod_scenes]


def video_title(scene: Scene) -> str:
    """Readable VOD/series name: Studio - Title (release date)."""
    title = scene.title.strip()
    if title and scene.date:
        title = f"{title} ({scene.date})"
    elif not title and scene.date:
        title = scene.date
    if scene.studio_name and title:
        return f"{scene.studio_name} - {title}"
    return title or scene.studio_name or f"Scene {scene.id}"


def _vod_title(scene: Scene) -> str:
    return video_title(scene)


def _description(scene: Scene) -> str:
    parts: list[str] = []
    if scene.studio_name:
        parts.append(f"Studio: {scene.studio_name}")
    if scene.group_names:
        parts.append(f"Show: {', '.join(scene.group_names)}")
    if scene.date:
        parts.append(f"Date: {scene.date}")
    if scene.performers:
        parts.append(f"Featuring: {', '.join(scene.performers[:8])}")
    if scene.tags:
        parts.append(f"Tags: {', '.join(scene.tags[:10])}")
    if scene.details:
        parts.append(scene.details)
    text = "\n".join(parts)
    if len(text) > 1200:
        text = text[:1199].rstrip() + "…"
    return _text(text)


def _xmltv_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).strftime("%Y%m%d%H%M%S +0000")


def _text(value: str) -> str:
    return CONTROL_CHARS.sub("", str(value or "")).strip()


def _attr(value: str) -> str:
    return _text(value).replace('"', "'").replace("\n", " ").replace("\r", " ")


def _scene_id(value: str) -> tuple[int, str]:
    try:
        return int(value), value
    except (TypeError, ValueError):
        return 0, str(value)
