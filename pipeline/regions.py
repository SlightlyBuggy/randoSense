#!/usr/bin/env python3
"""Which map regions rides reach, and rebuilding the map when they reach a new one.

The road network and Valhalla's tiles are built from Geofabrik extracts of whole regions (US
states). A ride that leaves them cannot be matched past the edge, so every run is checked:

- ``ride_regions``: the Geofabrik regions (for each point the smallest containing it: a US state)
  that a ride's GPS points fall in, from Geofabrik's region index (``index-v1.json``, public; outlines
  only, so no ride point is ever sent anywhere). Cached in the run directory as ``regions.json``.
- ``check`` (run by ``pipeline.update``): compares them with the regions the current network was
  built from (``regions.json`` beside ``network.sqlite``) and records the ones missing in
  ``regions/needed.json``, with the rides that need them. The rides stay on the map, matched as far
  as the map goes, and are matched again in full after the rebuild.

Rebuilding happens on a computer (the cluster never builds tiles):

    python -m pipeline.regions rebuild              # covered + needed regions, built and pushed
    python -m pipeline.regions rebuild --add us/missouri
    python -m pipeline.regions push <version>       # a build made with rebuild --no-push
    python -m pipeline.regions switch <version>     # the cluster then uses the new network
    python -m pipeline.regions install-tiles        # a computer serves the cluster's current tiles

``rebuild`` downloads each region's extract once (kept under ``pipeline/output/osm/``), merges them,
rebuilds the local Valhalla tiles from the merged file with the pinned image (``compose.yaml``),
builds the network and matches every local ride again (``pipeline.ingest``), builds elevation
profiles (``pipeline.elevation``), and pushes the network, its extract and profiles, the tiles,
and the region index to the derived bucket. Nothing changes for the cluster until ``switch``
writes ``network/CURRENT`` (``pipeline.derived``), which names the network and tileset every job
uses; restart the cluster's Valhalla after it (``deploy/README.md``). Extracts are downloaded only
when the set of regions changes: a newer Geofabrik extract alone would rematch every ride.

    python -m pipeline.regions check pipeline/output/<run>...   # what the local network lacks
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pipeline import derived

INDEX_URL = "https://download.geofabrik.de/index-v1.json"
USER_AGENT = "randoSense-pipeline"
INDEX_FILE = "geofabrik-index-v1.json"
INDEX_KEY = f"regions/{INDEX_FILE}"
NEEDED_FILE = "needed.json"
NEEDED_KEY = f"regions/{NEEDED_FILE}"
REGIONS_FILE = "regions.json"  # beside network.sqlite, and in each run directory
RUN_SCHEMA_VERSION = 2
SAMPLE_EVERY = 10  # GPS points: about every 10 s, plenty to see a ride cross into a region
DEFAULT_OUTPUT = Path("pipeline/output")


# --- the region index ---------------------------------------------------------------------------


class RegionIndex:
    """Geofabrik's regions with an extract, and their outlines. A point belongs to the smallest
    region containing it (a state, not the continent or a grouping such as "US Midwest")."""

    def __init__(self, data: bytes) -> None:
        self.sha256 = hashlib.sha256(data).hexdigest()
        features = json.loads(data)["features"]
        self.regions: dict[str, dict[str, Any]] = {}
        for feature in features:
            props = feature["properties"]
            if not feature.get("geometry") or not props.get("urls", {}).get("pbf"):
                continue
            polygons = polygons_of(feature["geometry"])
            self.regions[props["id"]] = {
                "name": props.get("name", props["id"]),
                "pbf": props.get("urls", {}).get("pbf"),
                "polygons": polygons,
                "bbox": bounding_box(polygons),
            }

    @classmethod
    def load(cls, path: Path) -> "RegionIndex":
        return cls(path.read_bytes())

    def region_at(self, lat: float, lon: float) -> str | None:
        best, best_area = None, float("inf")
        for region_id, region in self.regions.items():
            west, south, east, north = region["bbox"]
            area = (east - west) * (north - south)
            if (area < best_area and west <= lon <= east and south <= lat <= north
                    and in_polygons(lon, lat, region["polygons"])):
                best, best_area = region_id, area
        return best


def polygons_of(geometry: dict[str, Any]) -> list[list[list[tuple[float, float]]]]:
    """A (Multi)Polygon as a list of polygons, each a list of rings of (lon, lat)."""
    if geometry["type"] == "Polygon":
        raw = [geometry["coordinates"]]
    elif geometry["type"] == "MultiPolygon":
        raw = geometry["coordinates"]
    else:
        return []
    return [[[(float(x), float(y)) for x, y, *_ in ring] for ring in polygon] for polygon in raw]


def bounding_box(polygons: Sequence[Sequence[Sequence[tuple[float, float]]]]) -> tuple[float, float, float, float]:
    xs = [x for polygon in polygons for x, _ in polygon[0]] or [0.0]
    ys = [y for polygon in polygons for _, y in polygon[0]] or [0.0]
    return min(xs), min(ys), max(xs), max(ys)


def in_ring(x: float, y: float, ring: Sequence[tuple[float, float]]) -> bool:
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            inside = not inside
        j = i
    return inside


def in_polygons(x: float, y: float, polygons: Sequence[Sequence[Sequence[tuple[float, float]]]]) -> bool:
    """Inside any polygon's outer ring and none of its holes."""
    return any(in_ring(x, y, polygon[0]) and not any(in_ring(x, y, hole) for hole in polygon[1:])
               for polygon in polygons)


def fetch_index(destination: Path) -> Path:
    """Download Geofabrik's region index (public; nothing about rides is sent)."""
    request = urllib.request.Request(INDEX_URL, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - fixed https URL
        data = response.read()
    RegionIndex(data)  # refuse anything that does not parse
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(data)
    return destination


# --- rides --------------------------------------------------------------------------------------


def ride_regions(run_directory: Path, index: RegionIndex) -> list[str]:
    """The regions a run's GPS points fall in, cached in ``<run>/regions.json`` (recomputed when the
    run's content or the index changes)."""
    manifest = json.loads((run_directory / "manifest.json").read_text(encoding="utf-8"))
    cache_path = run_directory / REGIONS_FILE
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        cached = None
    key = {"schema_version": RUN_SCHEMA_VERSION, "content_sha256": manifest.get("content_sha256"),
           "index_sha256": index.sha256}
    if cached is not None and all(cached.get(k) == v for k, v in key.items()):
        return cached["regions"]
    found: set[str] = set()
    with (run_directory / "silver_records.csv").open(newline="", encoding="utf-8") as handle:
        for number, row in enumerate(csv.DictReader(handle)):
            if number % SAMPLE_EVERY or not row.get("latitude_deg") or not row.get("longitude_deg"):
                continue
            region = index.region_at(float(row["latitude_deg"]), float(row["longitude_deg"]))
            if region is not None:
                found.add(region)
    regions = sorted(found)
    cache_path.write_text(json.dumps({**key, "regions": regions}, indent=2) + "\n", encoding="utf-8")
    return regions


def network_regions(network_dir: Path) -> list[str] | None:
    """The regions a network was built from, or None if it predates region tracking."""
    try:
        return json.loads((network_dir / REGIONS_FILE).read_text(encoding="utf-8"))["regions"]
    except (OSError, ValueError, KeyError):
        return None


def check(runs: Sequence[Path], index: RegionIndex, covered: Sequence[str],
          network_version: str) -> dict[str, Any]:
    """What the network lacks: ``{"network_version", "covered", "needed", "rides"}``, where
    ``rides`` maps each activity that reaches a missing region to those regions."""
    rides: dict[str, list[str]] = {}
    for run in runs:
        missing = sorted(set(ride_regions(run, index)) - set(covered))
        if missing:
            manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
            rides[manifest["activity_id"]] = missing
    return {"network_version": network_version, "covered": sorted(covered),
            "needed": sorted({r for missing in rides.values() for r in missing}), "rides": dict(sorted(rides.items()))}


def check_update(output_root: Path, runs: Sequence[Path], network_version: str, network_dir: Path | None,
                 derived_bucket: Any | None, log: Callable[[str], None] = print) -> dict[str, Any] | None:
    """``pipeline.update``'s step: check the runs and record what is needed, in the derived bucket
    (``--derived``) or under ``<output>/regions/``. Skipped, with a note, before the network has its
    regions or the index is available."""
    local = output_root / "regions"
    index_path = local / INDEX_FILE
    if derived_bucket is not None:
        derived.pull_prefix(derived_bucket, "regions/", local, only={INDEX_FILE})
        network_dir = local / "network" / network_version
        derived.pull_prefix(derived_bucket, f"{derived.NETWORK}{network_version}/", network_dir, only={REGIONS_FILE})
    covered = network_regions(network_dir) if network_dir is not None else None
    if covered is None or not index_path.exists():
        log("regions: not checked (the network has no regions.json or the region index is missing; "
            "python -m pipeline.regions rebuild adds both)")
        return None
    result = check(runs, RegionIndex.load(index_path), covered, network_version)
    for activity, missing in result["rides"].items():
        log(f"regions: {activity} reaches {', '.join(missing)}, not in the map ({', '.join(covered)}); "
            "python -m pipeline.regions rebuild")
    text = (json.dumps(result, indent=2) + "\n").encode()
    if derived_bucket is not None:
        if derived_bucket.get(NEEDED_KEY) != text:
            derived_bucket.put(NEEDED_KEY, text, "application/json")
    else:
        local.mkdir(parents=True, exist_ok=True)
        (local / NEEDED_FILE).write_bytes(text)
    return result


# --- building -----------------------------------------------------------------------------------


def download_extract(region_id: str, index: RegionIndex, osm_dir: Path, log: Callable[[str], None] = print) -> Path:
    """A region's extract, downloaded once: ``<osm dir>/<region>.osm.pbf`` is kept and reused."""
    target = osm_dir / f"{region_id.replace('/', '-')}.osm.pbf"
    if target.exists():
        return target
    url = index.regions[region_id]["pbf"]
    if not url:
        raise ValueError(f"Geofabrik has no extract for {region_id}")
    osm_dir.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    log(f"downloading {url}")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response, partial.open("wb") as out:  # noqa: S310
        while block := response.read(1 << 20):
            out.write(block)
    partial.replace(target)
    return target


def merge_extracts(extracts: Sequence[Path], output: Path) -> Path:
    """One extract from several (objects in both, along shared borders, kept once)."""
    import osmium

    if output.exists():
        output.unlink()
    if len(extracts) == 1:
        output.write_bytes(extracts[0].read_bytes())
        return output
    reader = osmium.MergeInputReader()
    for extract in extracts:
        reader.add_file(str(extract))
    writer = osmium.SimpleWriter(str(output))
    try:
        reader.apply(writer, simplify=True)
    finally:
        writer.close()
    return output


def merged_name(regions: Sequence[str]) -> str:
    return "-".join(r.rsplit("/", 1)[-1] for r in sorted(regions)) + ".osm.pbf"


def valhalla_status(url: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{url}/status", timeout=5) as response:  # noqa: S310 - local
            return json.loads(response.read())
    except (OSError, ValueError):
        return None


def compose(*args: str, env: dict[str, str] | None = None) -> None:
    subprocess.run(["docker", "compose", *args], check=True, env={**os.environ, **(env or {})})


def rebuild_valhalla(extract: Path, url: str, out_dir: Path, log: Callable[[str], None] = print,
                     timeout_s: float = 4 * 3600) -> int:
    """Rebuild the local Valhalla's tiles from ``extract`` (compose.yaml's pinned image), then copy
    the files the cluster serves into ``out_dir``. Returns the new tileset."""
    before = (valhalla_status(url) or {}).get("tileset_last_modified")
    compose("stop", "valhalla")
    # The admin areas come from the extract too, so they are rebuilt with the tiles.
    compose("run", "--rm", "--no-deps", "--entrypoint", "sh", "valhalla", "-c",
            "rm -f /custom_files/*.pbf /custom_files/admins.sqlite")
    compose("cp", str(extract), f"valhalla:/custom_files/{extract.name}")
    compose("up", "-d", "--force-recreate", "valhalla", env={"VALHALLA_FORCE_REBUILD": "True"})
    log("building Valhalla tiles (this takes a while)")
    deadline = time.monotonic() + timeout_s
    while True:
        status = valhalla_status(url)
        if status and status.get("tileset_last_modified") not in (None, before):
            break
        if time.monotonic() > deadline:
            raise TimeoutError("Valhalla did not come up with new tiles")
        time.sleep(30)
    tileset = int(status["tileset_last_modified"])
    # Serve without rebuilding from now on.
    compose("up", "-d", "--force-recreate", "valhalla")
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in derived.VALHALLA_FILES:
        compose("cp", f"valhalla:/custom_files/{name}", str(out_dir / name))
    os.utime(out_dir / derived.TILE_FILE, (tileset, tileset))
    while valhalla_status(url) is None:
        time.sleep(5)
    return tileset


def python_module(*args: str) -> None:
    subprocess.run([sys.executable, "-m", *args], check=True)


def rebuild(regions: Sequence[str], index_path: Path, output_root: Path, valhalla_url: str,
            derived_bucket: Any | None, log: Callable[[str], None] = print) -> dict[str, Any]:
    index = RegionIndex.load(index_path)
    unknown = [r for r in regions if r not in index.regions]
    if unknown:
        raise ValueError(f"not Geofabrik regions with an extract: {', '.join(unknown)}")
    osm_dir = output_root / "osm"
    extracts = [download_extract(r, index, osm_dir, log) for r in sorted(regions)]
    merged = merge_extracts(extracts, osm_dir / merged_name(regions))
    log(f"merged {len(extracts)} extract(s) into {merged.name} ({merged.stat().st_size:,} bytes)")

    tiles_dir = output_root / "valhalla" / merged.stem.removesuffix(".osm")
    tileset = rebuild_valhalla(merged, valhalla_url, tiles_dir, log)
    log(f"Valhalla tileset {tileset}")

    from pipeline.network import build_network

    network_path = build_network(merged, output_root / "network")
    network_dir = network_path.parent
    version = network_dir.name
    log(f"network {version}")
    (network_dir / merged.name).write_bytes(merged.read_bytes())
    (network_dir / REGIONS_FILE).write_text(json.dumps({
        "regions": sorted(regions),
        "extracts": {r: {"file": e.name, "sha256": hashlib.sha256(e.read_bytes()).hexdigest()}
                     for r, e in zip(sorted(regions), extracts)},
        "valhalla_tileset": tileset,
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }, indent=2) + "\n", encoding="utf-8")

    (output_root / "network" / "CURRENT").write_text(
        json.dumps({"network": version, "tileset": tileset}) + "\n", encoding="utf-8")
    fits = sorted(str(p) for p in (output_root / "bronze").glob("*_ACTIVITY.fit"))
    if fits:
        python_module("pipeline.ingest", *fits, "--output-dir", str(output_root), "--network", str(network_path),
                      "--valhalla-url", valhalla_url)
    python_module("pipeline.elevation", "build", str(network_path), str(output_root),
                  "--extract", str(network_dir / merged.name))

    if derived_bucket is not None:
        push(derived_bucket, output_root, version, log)
    return {"network_version": version, "tileset": tileset, "regions": sorted(regions)}


def push(bucket: Any, output_root: Path, version: str, log: Callable[[str], None] = print) -> dict[str, Any]:
    """Push a local build (``rebuild --no-push``) to the derived bucket: the network with its
    extract, profiles and regions, its tiles, and the region index. Changes nothing for the
    cluster until ``switch``."""
    network_dir = output_root / "network" / version
    built = json.loads((network_dir / REGIONS_FILE).read_text(encoding="utf-8"))
    extract = network_dir / merged_name(built["regions"])
    tiles_dir = output_root / "valhalla" / extract.name.removesuffix(".osm.pbf")
    if int((tiles_dir / derived.TILE_FILE).stat().st_mtime) != built["valhalla_tileset"]:
        raise ValueError(f"{tiles_dir} does not hold tileset {built['valhalla_tileset']}")
    if derived.read_current(bucket) is None:
        raise ValueError("the derived bucket has no network/CURRENT: point it at the network in use first "
                         "(switch <version> --tileset <tileset>), or the cluster would find two networks")
    derived.push_network(bucket, network_dir / "network.sqlite", extract, log)
    derived.push_files(bucket, [(network_dir / REGIONS_FILE, f"{derived.NETWORK}{version}/{REGIONS_FILE}"),
                                (output_root / "regions" / INDEX_FILE, INDEX_KEY)], log)
    derived.push_valhalla(bucket, tiles_dir, log)
    return built


def install_tiles(bucket: Any, url: str, work_dir: Path, log: Callable[[str], None] = print) -> int:
    """Put the cluster's current tiles into the local Valhalla (compose.yaml), so local matching
    uses the very tileset the cluster does. For a new computer, or after a switch made elsewhere."""
    tileset = derived.pull_valhalla(bucket, work_dir, derived.current_tileset(bucket), log)
    compose("stop", "valhalla")
    compose("run", "--rm", "--no-deps", "--entrypoint", "sh", "valhalla", "-c",
            "rm -rf /custom_files/*.pbf /custom_files/valhalla_tiles /custom_files/valhalla_tiles.tar")
    for name in derived.VALHALLA_FILES:
        compose("cp", "-a", str(work_dir / name), f"valhalla:/custom_files/{name}")
    compose("up", "-d", "--force-recreate", "valhalla")
    while (status := valhalla_status(url)) is None:
        time.sleep(5)
    if int(status.get("tileset_last_modified", 0)) != tileset:
        raise ValueError(f"local Valhalla serves tileset {status.get('tileset_last_modified')}, not {tileset}")
    return tileset


# --- command line -------------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--r2-env", type=Path, default=derived.DEFAULT_R2_ENV,
                        help="the derived bucket's credentials (rebuild and switch)")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("check", help="the regions runs reach that the local network lacks")
    command.add_argument("run_dirs", type=Path, nargs="+")
    command = commands.add_parser("rebuild", help="build and push a network and tiles covering more regions")
    command.add_argument("--regions", nargs="+", help="exactly these regions (default: covered + needed)")
    command.add_argument("--add", nargs="+", default=[], help="regions to add, e.g. us/missouri")
    command.add_argument("--valhalla-url", default="http://localhost:8002")
    command.add_argument("--no-push", action="store_true", help="build locally only")
    command = commands.add_parser("switch", help="make a pushed network and its tiles the ones the cluster uses")
    command.add_argument("version")
    command.add_argument("--tileset", type=int, help="default: the one recorded in the network's regions.json")
    command = commands.add_parser("push", help="push a local build (rebuild --no-push) to the derived bucket")
    command.add_argument("version")
    command = commands.add_parser("install-tiles", help="serve the cluster's current tiles from the local Valhalla")
    command.add_argument("--valhalla-url", default="http://localhost:8002")
    args = parser.parse_args(argv)

    index_path = args.output_dir / "regions" / INDEX_FILE
    try:
        if args.command == "check":
            from pipeline.ingest import find_network

            network_path = find_network(args.output_dir / "network")
            covered = network_regions(network_path.parent)
            if covered is None:
                parser.error(f"{network_path.parent} has no {REGIONS_FILE}")
            if not index_path.exists():
                fetch_index(index_path)
            result = check(args.run_dirs, RegionIndex.load(index_path), covered, network_path.parent.name)
            print(json.dumps(result, indent=2))
            return 0
        from pipeline.r2 import Bucket

        bucket = Bucket.from_environment(derived.DEFAULT_BUCKET, args.r2_env)
        if args.command == "switch":
            tileset = args.tileset
            if tileset is None:
                regions_file = bucket.get(f"{derived.NETWORK}{args.version}/{REGIONS_FILE}")
                if regions_file is None:
                    parser.error(f"network {args.version} has no {REGIONS_FILE}; pass --tileset")
                tileset = json.loads(regions_file)["valhalla_tileset"]
            print(json.dumps(derived.set_current(bucket, args.version, tileset)))
            return 0
        if args.command == "push":
            built = push(bucket, args.output_dir, args.version)
            print(f"pushed network {args.version} and tileset {built['valhalla_tileset']}; "
                  f"next: python -m pipeline.regions switch {args.version}")
            return 0
        if args.command == "install-tiles":
            tileset = install_tiles(bucket, args.valhalla_url, args.output_dir / "valhalla" / "current")
            print(f"local Valhalla serves tileset {tileset}")
            return 0
        if not index_path.exists():
            fetch_index(index_path)
        regions = args.regions
        if regions is None:
            version = derived.current_network(bucket)
            derived.pull_prefix(bucket, f"{derived.NETWORK}{version}/", args.output_dir / "network" / version,
                                only={REGIONS_FILE})
            covered = network_regions(args.output_dir / "network" / version)
            needed = json.loads(bucket.get(NEEDED_KEY) or b'{"needed": []}')["needed"]
            if covered is None:
                parser.error(f"network {version} has no {REGIONS_FILE}; pass --regions")
            regions = sorted(set(covered) | set(needed) | set(args.add))
        else:
            regions = sorted(set(regions) | set(args.add))
        result = rebuild(regions, index_path, args.output_dir, args.valhalla_url,
                         None if args.no_push else bucket)
    except (OSError, ValueError, subprocess.CalledProcessError, TimeoutError) as error:
        parser.error(str(error).strip())
    print(f"network {result['network_version']} and tileset {result['tileset']} for {', '.join(result['regions'])}")
    if not args.no_push:
        print(f"next: python -m pipeline.regions switch {result['network_version']}, then restart the cluster's Valhalla")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
