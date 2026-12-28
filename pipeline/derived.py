#!/usr/bin/env python3
"""The derived bucket: everything rebuilt from bronze, in the private R2 bucket ``randosense-derived``.

Layout:

    silver/<activity id>-<content hash>/<file>      a run directory, as under pipeline/output/
    network/<version>/network.sqlite                the road segmentation (pipeline.network)
    network/<version>/<extract>.osm.pbf             the OSM extract it was built from
    network/<version>/elevation.sqlite              road elevation profiles (pipeline.elevation), when built
    network/<version>/regions.json                  the Geofabrik regions it covers (pipeline.regions)
    network/CURRENT                                 the network and tileset every job uses, when more than
                                                    one is in the bucket ({"network", "tileset"})
    regions/                                        Geofabrik's region index and the regions rides need
    valhalla/<tileset>/<file>                       Valhalla's tiles and config; <tileset> is the
                                                    tile file's timestamp, which map matching records
    gold/                                           the private map, the public page, and the manifest
                                                    of what they were built from (pipeline.gold)

Silver depends on the exact Valhalla tileset and network version, so the cluster serves the very
tiles and uses the very network that local runs use: they are built once on a computer and pushed
here, never rebuilt in the cluster. Valhalla reports a tileset by its tile file's modification
time, so ``pull-valhalla`` restores that time after downloading.

Pushing and pulling compare content (MD5, the objects' ETag) and move only what differs.

    python -m pipeline.derived push-network pipeline/output/network/<version>/network.sqlite --extract <pbf>
    python -m pipeline.derived push-valhalla <directory with valhalla_tiles.tar>
    python -m pipeline.derived pull-silver                 # into pipeline/output/
    python -m pipeline.derived push-silver
    python -m pipeline.derived pull-gold                   # the private map into pipeline/output/gold/
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from pipeline.r2 import Bucket

DEFAULT_BUCKET = "randosense-derived"
DEFAULT_R2_ENV = Path("~/.config/randosense/r2-derived.env")
DEFAULT_OUTPUT = Path("pipeline/output")
SILVER = "silver/"
NETWORK = "network/"
ELEVATION_FILE = "elevation.sqlite"
VALHALLA = "valhalla/"
TILE_FILE = "valhalla_tiles.tar"
# What Valhalla needs to serve the tiles (the scripted image's /custom_files).
VALHALLA_FILES = (TILE_FILE, "valhalla.json", "admins.sqlite", "timezones.sqlite", "file_hashes.txt")
CONTENT_TYPES = {".json": "application/json", ".csv": "text/csv; charset=utf-8"}


class DerivedBucket(Protocol):
    def objects(self, prefix: str = "") -> list[dict]: ...
    def put(self, key: str, data: bytes, content_type: str = ...) -> None: ...
    def download(self, key: str, path: Path) -> bool: ...


def md5_file(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - matches R2's ETag, not used for security
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def push_files(bucket: DerivedBucket, files: Iterable[tuple[Path, str]],
               log: Callable[[str], None] = print) -> int:
    """Upload each (local path, key) whose content differs from the bucket's. Returns the count."""
    files = list(files)
    prefixes = {key.rsplit("/", 1)[0] + "/" for _, key in files}
    remote = {o["key"]: o["etag"] for prefix in prefixes for o in bucket.objects(prefix)}
    pushed = 0
    for path, key in files:
        if remote.get(key) == md5_file(path):
            continue
        bucket.put(key, path.read_bytes(), CONTENT_TYPES.get(path.suffix, "application/octet-stream"))
        pushed += 1
        log(f"pushed {key}")
    return pushed


def pull_prefix(bucket: DerivedBucket, prefix: str, destination: Path,
                log: Callable[[str], None] = lambda _: None, only: set[str] | None = None) -> int:
    """Download every object under ``prefix`` (or only those relative paths) whose content differs
    from the local copy, to the same relative path under ``destination``. Returns the count."""
    pulled = 0
    for item in bucket.objects(prefix):
        relative = item["key"][len(prefix):]
        if not relative or ".." in Path(relative).parts or (only is not None and relative not in only):
            continue
        target = destination / relative
        if target.exists() and md5_file(target) == item["etag"]:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        if not bucket.download(item["key"], target) or md5_file(target) != item["etag"]:
            raise ValueError(f"{item['key']} did not download intact")
        pulled += 1
        log(f"pulled {item['key']}")
    return pulled


# --- silver -------------------------------------------------------------------------------------


def run_directories(output_root: Path) -> list[Path]:
    """Run directories (``<activity id>-<64 hex>``) directly under the output root."""
    found = []
    for path in sorted(output_root.iterdir()) if output_root.exists() else []:
        name, _, content_hash = path.name.rpartition("-")
        if path.is_dir() and name and len(content_hash) == 64 and (path / "manifest.json").exists():
            found.append(path)
    return found


def push_silver(bucket: DerivedBucket, output_root: Path, runs: Sequence[Path] | None = None,
                log: Callable[[str], None] = print) -> int:
    runs = run_directories(output_root) if runs is None else runs
    files = [(f, f"{SILVER}{run.name}/{f.name}") for run in runs for f in sorted(run.iterdir())
             if f.is_file() and not f.name.endswith(".part")]
    return push_files(bucket, files, log)


def pull_silver(bucket: DerivedBucket, output_root: Path, log: Callable[[str], None] = lambda _: None) -> int:
    return pull_prefix(bucket, SILVER, output_root, log)


# --- network and Valhalla -----------------------------------------------------------------------


CURRENT_KEY = f"{NETWORK}CURRENT"


def network_versions(bucket: DerivedBucket) -> list[str]:
    return sorted({o["key"].split("/")[1] for o in bucket.objects(NETWORK) if o["key"].endswith("/network.sqlite")})


def read_current(bucket: Any) -> dict[str, Any] | None:
    data = bucket.get(CURRENT_KEY) if hasattr(bucket, "get") else None
    return json.loads(data) if data else None


def current_network(bucket: Any) -> str:
    """The network every job uses: ``network/CURRENT``'s, else the only one in the bucket."""
    current = read_current(bucket)
    if current is not None:
        return current["network"]
    versions = network_versions(bucket)
    if len(versions) != 1:
        raise ValueError(f"expected one network in the derived bucket, found {versions or 'none'}, "
                         "and no network/CURRENT")
    return versions[0]


def current_tileset(bucket: Any) -> int | None:
    """``network/CURRENT``'s tileset, or None (then the newest)."""
    current = read_current(bucket)
    return int(current["tileset"]) if current is not None else None


def set_current(bucket: Any, version: str, tileset: int) -> dict[str, Any]:
    """Point every job at a pushed network and tileset."""
    if version not in network_versions(bucket):
        raise ValueError(f"no network {version} in the bucket")
    if not any(o["key"] == f"{VALHALLA}{tileset}/{TILE_FILE}" for o in bucket.objects(f"{VALHALLA}{tileset}/")):
        raise ValueError(f"no Valhalla tileset {tileset} in the bucket")
    current = {"network": version, "tileset": tileset}
    bucket.put(CURRENT_KEY, (json.dumps(current) + "\n").encode(), "application/json")
    return current


def push_network(bucket: DerivedBucket, network_path: Path, extract: Path | None,
                 log: Callable[[str], None] = print) -> str:
    from pipeline.network import Network

    network = Network(network_path)
    try:
        version = network.version
    finally:
        network.close()
    files = [(network_path, f"{NETWORK}{version}/network.sqlite")]
    # Elevation profiles are built beside the network for the same version (pipeline.elevation).
    elevation = network_path.parent / ELEVATION_FILE
    if elevation.exists():
        files.append((elevation, f"{NETWORK}{version}/{ELEVATION_FILE}"))
    if extract is not None:
        files.append((extract, f"{NETWORK}{version}/{extract.name}"))
    push_files(bucket, files, log)
    return version


def pull_network(bucket: DerivedBucket, output_root: Path, version: str | None = None) -> Path:
    """The network (the current one, or ``version``) under ``<output root>/network/<version>/``, with its
    elevation profiles if they were pushed."""
    if version is None:
        version = current_network(bucket)
    elif version not in network_versions(bucket):
        raise ValueError(f"no network {version} in the bucket")
    pull_prefix(bucket, f"{NETWORK}{version}/", output_root / "network" / version,
                only={"network.sqlite", ELEVATION_FILE})
    return output_root / "network" / version / "network.sqlite"


def push_valhalla(bucket: DerivedBucket, directory: Path, log: Callable[[str], None] = print) -> int:
    tileset = int((directory / TILE_FILE).stat().st_mtime)
    files = [(directory / name, f"{VALHALLA}{tileset}/{name}") for name in VALHALLA_FILES]
    missing = [str(path) for path, _ in files if not path.exists()]
    if missing:
        raise ValueError(f"missing Valhalla files: {', '.join(missing)}")
    push_files(bucket, files, log)
    return tileset


def pull_valhalla(bucket: DerivedBucket, directory: Path, tileset: int | None = None,
                  log: Callable[[str], None] = print) -> int:
    """Valhalla's files (``tileset``, else ``network/CURRENT``'s, else the newest) into ``directory``,
    with the tile file's timestamp restored."""
    tilesets = sorted({int(o["key"].split("/")[1]) for o in bucket.objects(VALHALLA)})
    if tileset is None:
        tileset = current_tileset(bucket)
    if tileset is None:
        if not tilesets:
            raise ValueError("no Valhalla tiles in the bucket")
        tileset = tilesets[-1]
    elif tileset not in tilesets:
        raise ValueError(f"no Valhalla tileset {tileset} in the bucket")
    directory.mkdir(parents=True, exist_ok=True)
    pull_prefix(bucket, f"{VALHALLA}{tileset}/", directory, log)
    os.utime(directory / TILE_FILE, (tileset, tileset))
    return tileset


# --- command line -------------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--r2-env", type=Path, default=DEFAULT_R2_ENV,
                        help="env file with the bucket's credentials, used for any not in the environment")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("push-silver", "pull-silver", "pull-gold"):
        command = commands.add_parser(name)
        command.add_argument("output_dir", type=Path, nargs="?", default=DEFAULT_OUTPUT)
    command = commands.add_parser("push-network")
    command.add_argument("network", type=Path, help="network.sqlite")
    command.add_argument("--extract", type=Path, help="the OSM extract it was built from")
    command = commands.add_parser("pull-network")
    command.add_argument("output_dir", type=Path, nargs="?", default=DEFAULT_OUTPUT)
    command.add_argument("--version")
    command = commands.add_parser("push-valhalla")
    command.add_argument("directory", type=Path)
    command = commands.add_parser("pull-valhalla")
    command.add_argument("directory", type=Path)
    command.add_argument("--tileset", type=int)
    args = parser.parse_args(argv)

    bucket = Bucket.from_environment(args.bucket, args.r2_env)
    if args.command == "push-silver":
        print(f"{push_silver(bucket, args.output_dir)} silver files pushed")
    elif args.command == "pull-silver":
        print(f"{pull_silver(bucket, args.output_dir, print)} silver files pulled")
    elif args.command == "pull-gold":
        print(f"{pull_prefix(bucket, 'gold/', args.output_dir / 'gold', print)} gold files pulled")
    elif args.command == "push-network":
        print(f"network {push_network(bucket, args.network, args.extract)} in {args.bucket}")
    elif args.command == "pull-network":
        print(pull_network(bucket, args.output_dir, args.version))
    elif args.command == "push-valhalla":
        print(f"Valhalla tileset {push_valhalla(bucket, args.directory)} in {args.bucket}")
    elif args.command == "pull-valhalla":
        print(f"Valhalla tileset {pull_valhalla(bucket, args.directory, args.tileset)} in {args.directory}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
