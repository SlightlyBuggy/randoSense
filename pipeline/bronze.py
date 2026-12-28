#!/usr/bin/env python3
"""The bronze layer: original ride files in the private R2 bucket ``randosense-bronze``.

Layout (filled by ``pipeline.garmin_sync``):

    fit/<activity id>/<sha256>.fit      the original FIT file, unchanged; permanent (bucket lock)
    activities/<activity id>.json       Garmin's activity summary and gear
    weather/<activity id>.json          Garmin's weather report for the activity (a nearby station's
                                        hourly observation: temperature, wind speed and direction)

``pull`` copies bronze to a local directory so the pipeline can run on a computer from exactly the
files the cluster sees, without signing in to Garmin (the cluster holds the only Garmin session).
Each activity's file lands as ``<activity id>_ACTIVITY.fit``, the name ``pipeline.ingest`` reads
the activity ID from, with its description next to it as ``<activity id>.json`` and its weather as
``<activity id>.weather.json`` (both fetched whenever the local copy differs: weather may arrive later, and
the description is rewritten when the ride's gear is corrected in Garmin Connect). When Garmin has
served more than one file for an activity, the newest is pulled. Files already present with the
same content are not downloaded again, and every download is checked against its hash.

    python -m pipeline.bronze pull                      # into pipeline/output/bronze/
    python -m pipeline.ingest pipeline/output/bronze/*_ACTIVITY.fit
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Protocol

from pipeline.r2 import Bucket

DEFAULT_BUCKET = "randosense-bronze"
DEFAULT_R2_ENV = Path("~/.config/randosense/r2-bronze.env")
DEFAULT_DESTINATION = Path("pipeline/output/bronze")
FIT_PREFIX = "fit/"
ACTIVITY_PREFIX = "activities/"
WEATHER_PREFIX = "weather/"


def fit_key(activity_id: str, sha256: str) -> str:
    return f"{FIT_PREFIX}{activity_id}/{sha256}.fit"


def activity_key(activity_id: str) -> str:
    return f"{ACTIVITY_PREFIX}{activity_id}.json"


def weather_key(activity_id: str) -> str:
    return f"{WEATHER_PREFIX}{activity_id}.json"


def parse_fit_key(key: str) -> tuple[str, str]:
    """(activity id, sha256) from ``fit/<activity id>/<sha256>.fit``."""
    activity_id, name = key[len(FIT_PREFIX):].split("/", 1)
    return activity_id, name.removesuffix(".fit")


class ReadableBucket(Protocol):
    def objects(self, prefix: str = "") -> list[dict]: ...
    def get(self, key: str) -> bytes | None: ...


def newest_files(bucket: ReadableBucket) -> dict[str, dict]:
    """Each activity's newest FIT object (key, size, last_modified)."""
    newest: dict[str, dict] = {}
    for item in bucket.objects(FIT_PREFIX):
        activity_id, _ = parse_fit_key(item["key"])
        if activity_id not in newest or item["last_modified"] > newest[activity_id]["last_modified"]:
            newest[activity_id] = item
    return newest


def _same(path: Path, listed: dict) -> bool:
    """Whether a local copy matches a listed object: by its ETag (the MD5 of a single-part
    upload) when the listing has one, else by size."""
    if not path.exists():
        return False
    data = path.read_bytes()
    if listed.get("etag"):
        return hashlib.md5(data).hexdigest() == listed["etag"]  # noqa: S324 - a content check, not security
    return len(data) == listed["size"]


def _write(path: Path, data: bytes) -> None:
    temporary = path.with_name(path.name + ".part")
    temporary.write_bytes(data)
    temporary.replace(path)


def pull(bucket: ReadableBucket, destination: Path, log: Callable[[str], None] = print) -> dict[str, int]:
    destination.mkdir(parents=True, exist_ok=True)
    counts = {"activities": 0, "pulled": 0, "unchanged": 0, "weather": 0, "described": 0}
    weather_sizes = {o["key"]: o["size"] for o in bucket.objects(WEATHER_PREFIX)}
    descriptions = {o["key"]: o for o in bucket.objects(ACTIVITY_PREFIX)}
    for activity_id in sorted(newest_files(bucket)):
        key = weather_key(activity_id)
        target = destination / f"{activity_id}.weather.json"
        if key in weather_sizes and not (target.exists() and target.stat().st_size == weather_sizes[key]):
            data = bucket.get(key)
            if data is not None:
                _write(target, data)
                counts["weather"] += 1
    for activity_id, item in sorted(newest_files(bucket).items()):
        counts["activities"] += 1
        _, sha256 = parse_fit_key(item["key"])
        target = destination / f"{activity_id}_ACTIVITY.fit"
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == sha256:
            counts["unchanged"] += 1
            description_target = destination / f"{activity_id}.json"
            listed = descriptions.get(activity_key(activity_id))
            if listed is not None and not _same(description_target, listed):
                description = bucket.get(listed["key"])
                if description is not None:
                    _write(description_target, description)
                    counts["described"] += 1
            continue
        data = bucket.get(item["key"])
        if data is None or hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(f"{item['key']} did not download intact")
        _write(target, data)
        description = bucket.get(activity_key(activity_id))
        if description is not None:
            _write(destination / f"{activity_id}.json", description)
        counts["pulled"] += 1
        log(f"pulled {activity_id} ({len(data):,} bytes)")
    return counts


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    pull_command = commands.add_parser("pull", help="copy bronze to a local directory")
    pull_command.add_argument("destination", type=Path, nargs="?", default=DEFAULT_DESTINATION)
    pull_command.add_argument("--bucket", default=DEFAULT_BUCKET)
    pull_command.add_argument("--r2-env", type=Path, default=DEFAULT_R2_ENV,
                              help="env file with the bucket's credentials, used for any not in the environment")
    args = parser.parse_args(argv)
    bucket = Bucket.from_environment(args.bucket, args.r2_env)
    counts = pull(bucket, args.destination)
    print(f"{counts['activities']} activities in {args.bucket}: {counts['pulled']} pulled, "
          f"{counts['unchanged']} already in {args.destination}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
