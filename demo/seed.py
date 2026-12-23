#!/usr/bin/env python3
"""Seed a throwaway Stash instance with fake local clips for IP_SMASH.

Everything lives in this folder (./data, ./config). The script is idempotent:
it reuses clips, studios and shows that already exist, and it only rewrites
the demo metadata.

    cd demo
    ./seed.sh
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEMO = Path(__file__).resolve().parent
PROJECT = DEMO.parent
DATA = DEMO / "data"
CONFIG = DEMO / "config"
STASH_URL = "http://localhost:9976"
GRAPHQL = STASH_URL + "/graphql"
CONTAINER = "ip-smash-demo-stash"

CLIPS = [
    (
        "Alpha.Show.S01E01.mp4",
        [
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
            "-t", "60", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-shortest",
        ],
        {
            "title": "Alpha One",
            "details": "The first demo episode on Demo Studio Alpha.",
            "date": "2026-01-02",
            "studio": "Demo Studio Alpha",
            "group": ("Demo Show Alpha", 1),
        },
    ),
    (
        "Alpha.Show.S01E02.mkv",
        [
            "-f", "lavfi", "-i", "testsrc=size=854x480:rate=25",
            "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=44100",
            "-t", "45", "-c:v", "libx265", "-preset", "ultrafast",
            "-x265-params", "log-level=error", "-pix_fmt", "yuv420p",
            "-c:a", "libopus", "-b:a", "96k", "-shortest",
        ],
        {
            "title": "Alpha Two",
            "details": "A second demo episode, HEVC/Opus, to prove mixed-codec playback.",
            "date": "2026-01-09",
            "studio": "Demo Studio Alpha",
            "group": ("Demo Show Alpha", 2),
        },
    ),
    (
        "Beta.Show.S01E01.mp4",
        [
            "-f", "lavfi", "-i", "smptebars=size=640x360:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000",
            "-t", "75", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
            "-shortest",
        ],
        {
            "title": "Beta One",
            "details": "A demo episode on Demo Studio Beta.",
            "date": "2026-02-14",
            "studio": "Demo Studio Beta",
            "group": ("Demo Show Beta", 1),
        },
    ),
    (
        "Unsorted.Clip.mp4",
        [
            "-f", "lavfi", "-i", "testsrc2=size=960x540:rate=30",
            "-t", "30", "-c:v", "libx264", "-preset", "ultrafast",
            "-pix_fmt", "yuv420p", "-an",
        ],
        {
            "title": "Loose Demo Clip",
            "details": "A local scene without a studio or show, and without audio.",
            "date": "2026-03-01",
            "studio": None,
            "group": None,
        },
    ),
]


def run(command: list[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(command, check=True, **kwargs)


def docker(*args: str, **kwargs) -> subprocess.CompletedProcess:
    return run(["docker", *args], **kwargs)


def gql(query: str, variables: dict | None = None) -> dict:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    request = urllib.request.Request(
        GRAPHQL,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        data = json.loads(response.read().decode())
    if data.get("errors"):
        raise RuntimeError(data["errors"][0].get("message", data["errors"][0]))
    return data.get("data") or {}


def wait_for_stash(timeout: float = 120) -> None:
    deadline = time.time() + timeout
    last_error = ""
    while time.time() < deadline:
        try:
            gql("{ version { version } }")
            return
        except Exception as exc:
            last_error = str(exc)
            time.sleep(1)
    raise SystemExit(f"Stash did not become ready: {last_error}")


def wait_for_scan(min_scenes: int, timeout: float = 300) -> None:
    deadline = time.time() + timeout
    last = 0
    while time.time() < deadline:
        data = gql("{ jobQueue { id status progress } }")
        jobs = data.get("jobQueue") or []
        count = gql("{ findScenes(filter:{per_page:1}) { count } }")["findScenes"]["count"]
        last = count
        if not jobs and count >= min_scenes:
            return
        time.sleep(2)
    raise SystemExit(f"scan did not finish with enough scenes (last count {last})")


def find_studio(name: str) -> str | None:
    data = gql(
        "query($n:String!){ findStudios(studio_filter:{name:{value:$n, modifier:EQUALS}}) { studios { id name } } }",
        {"n": name},
    )
    studios = data["findStudios"]["studios"]
    return studios[0]["id"] if studios else None


def ensure_studio(name: str) -> str:
    existing = find_studio(name)
    if existing:
        return existing
    return gql(
        "mutation($n:String!){ studioCreate(input:{name:$n}) { id } }",
        {"n": name},
    )["studioCreate"]["id"]


def find_group(name: str) -> str | None:
    data = gql(
        "query($n:String!){ findGroups(group_filter:{name:{value:$n, modifier:EQUALS}}) { groups { id name } } }",
        {"n": name},
    )
    groups = data["findGroups"]["groups"]
    return groups[0]["id"] if groups else None


def ensure_group(name: str, studio_id: str) -> str:
    existing = find_group(name)
    if existing:
        return existing
    return gql(
        "mutation($n:String!,$s:ID){ groupCreate(input:{name:$n, studio_id:$s}) { id } }",
        {"n": name, "s": studio_id},
    )["groupCreate"]["id"]


def scene_by_filename(filename: str) -> str | None:
    data = gql(
        "query($q:String!){ findScenes(scene_filter:{path:{value:$q, modifier:INCLUDES}}, filter:{per_page:5}) { scenes { id } } }",
        {"q": "/" + filename},
    )
    scenes = data["findScenes"]["scenes"]
    return scenes[0]["id"] if scenes else None


def main() -> None:
    if shutil.which("docker") is None:
        raise SystemExit("docker is required")
    if not (PROJECT / "docker-compose.yml").exists():
        raise SystemExit("run this from the IP_SMASH project's demo folder")

    DATA.mkdir(parents=True, exist_ok=True)
    CONFIG.mkdir(parents=True, exist_ok=True)
    (CONFIG / "config.yml").write_text(
        "\n".join(
            [
                "host: 0.0.0.0",
                "port: 9999",
                "database: /root/.stash/stash-go.sqlite",
                "stash: /data",
                "generated: /generated",
                "metadata: /metadata",
                "cache: /cache",
                "blobs: /blobs",
                "",
            ]
        ),
        encoding="utf-8",
    )

    plugins = CONFIG / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    target_plugin = plugins / "ip_smash"
    if target_plugin.exists():
        shutil.rmtree(target_plugin)
    shutil.copytree(PROJECT / "stash-plugin", target_plugin)

    print("[1/5] starting demo Stash on http://localhost:9976")
    run(["docker", "compose", "up", "-d"], cwd=DEMO, stdout=subprocess.DEVNULL)
    wait_for_stash()

    print("[2/5] generating fake local clips")
    for filename, ffmpeg_args, _meta in CLIPS:
        exists = subprocess.run(
            ["docker", "exec", CONTAINER, "test", "-f", f"/data/{filename}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if exists.returncode == 0:
            print(f"      {filename} (already there)")
            continue
        print(f"      {filename}")
        docker(
            "exec", CONTAINER, "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-y", *ffmpeg_args, f"/data/{filename}",
            stdout=subprocess.DEVNULL,
        )

    print("[3/5] pointing Stash at /data and scanning")
    gql(
        'mutation { configureGeneral(input:{stashes:[{path:"/data", excludeVideo:false, excludeImage:false}]}) { stashes { path } } }'
    )
    gql("mutation { metadataScan(input:{rescan:true, scanGenerateCovers:true}) }")
    wait_for_scan(len(CLIPS))

    print("[4/5] adding demo studios, show grouping and titles")
    studios: dict[str, str] = {}
    groups: dict[str, str] = {}
    for _filename, _args, meta in CLIPS:
        studio = meta.get("studio")
        if studio and studio not in studios:
            studios[studio] = ensure_studio(studio)
        group = meta.get("group")
        if group and group[0] not in groups and studio:
            groups[group[0]] = ensure_group(group[0], studios[studio])

    update = (
        "mutation($input:SceneUpdateInput!){ sceneUpdate(input:$input) { id title } }"
    )
    updated = 0
    for filename, _args, meta in CLIPS:
        scene_id = scene_by_filename(filename)
        if not scene_id:
            print(f"      missing scene for {filename}")
            continue
        fields: dict = {
            "id": scene_id,
            "title": meta["title"],
            "details": meta["details"],
            "date": meta["date"],
        }
        if meta.get("studio"):
            fields["studio_id"] = studios[meta["studio"]]
        if meta.get("group"):
            group_name, index = meta["group"]
            fields["groups"] = [{"group_id": groups[group_name], "scene_index": index}]
        gql(update, {"input": fields})
        updated += 1
    print(f"      {updated} scenes updated")

    print("[5/5] reloading the IP_SMASH Stash plugin")
    gql("mutation { reloadPlugins }")
    print()
    print("Demo ready:")
    print("  Stash UI:   http://localhost:9976")
    print("  IP_SMASH:   http://localhost:8090")
    print("  Stash page: http://localhost:9976/ip-smash")
    print()
    print("IP_SMASH's .env points at this demo by default. To use a real")
    print("library, set STASH_URL in the project's .env and restart the app.")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as exc:
        print(f"\ncommand failed ({exc.returncode}): {' '.join(map(str, exc.cmd))}", file=sys.stderr)
        raise SystemExit(1)
    except urllib.error.URLError as exc:
        print(f"\nStash request failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
