#!/usr/bin/env python3
"""Contributors' rides: original FIT files in the private R2 bucket ``randosense-contrib``.

Layout (filled by the contributor upload page):

    fit/<contributor id>/<ride id>/<sha256>.fit     the uploaded FIT file, unchanged
    maps/<contributor id>/index.html                their own map, privacy areas removed
                                                    (``pipeline.gold --contributor-maps``)

Unlike ``randosense-bronze`` the bucket has no lock, so a contributor's rides can be deleted when
they leave. Contributor 1 (the owner) never has files here: the owner's rides come from Garmin
through ``pipeline.garmin_sync`` into bronze.

A contributor ride's activity ID is ``c<contributor id>-<ride id>`` (``c2-20261221T150000Z``). The
owner's rides keep Garmin's numeric activity IDs. The prefix keeps two riders' rides from ever
sharing an activity ID, so run directories (``<activity id>-<content hash>``), segment passes and
gold all stay keyed by activity ID, and ``contributor_of`` reads the contributor back from it.

``pull`` mirrors the bucket into a local directory: each ride's newest file lands as
``<activity id>.fit``, and local files the bucket no longer has are removed; ``prune_silver``
(run by ``pipeline.update``) then deletes the silver of rides that are gone, so a ride a
contributor deletes leaves nothing processed behind. ``forget`` is offboarding: it deletes a contributor's files
from this bucket, their silver runs from ``randosense-derived``, and their local copies.

    python -m pipeline.contrib pull                     # into pipeline/output/contrib/
    python -m pipeline.contrib forget 2                 # lists what would be deleted
    python -m pipeline.contrib forget 2 --yes           # deletes it
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any, Protocol

from pipeline.r2 import Bucket

DEFAULT_BUCKET = "randosense-contrib"
DEFAULT_R2_ENV = Path("~/.config/randosense/r2-contrib.env")
DEFAULT_DESTINATION = Path("pipeline/output/contrib")
FIT_PREFIX = "fit/"
MAP_PREFIX = "maps/"
OWNER = 1
RIDE_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._]*")
ACTIVITY_ID_PATTERN = re.compile(r"c([1-9][0-9]*)-([A-Za-z0-9][A-Za-z0-9._]*)")
FIT_KEY_PATTERN = re.compile(r"fit/([1-9][0-9]*)/([A-Za-z0-9][A-Za-z0-9._]*)/([0-9a-f]{64})\.fit")


def fit_key(contributor: int, ride_id: str, sha256: str) -> str:
    if contributor == OWNER:
        raise ValueError("the owner's rides come from Garmin into bronze, not the contributor bucket")
    if not RIDE_ID_PATTERN.fullmatch(ride_id):
        raise ValueError(f"ride ID {ride_id!r} may contain only letters, digits, dot and underscore")
    return f"{FIT_PREFIX}{contributor}/{ride_id}/{sha256}.fit"


def map_key(contributor: int) -> str:
    return f"{MAP_PREFIX}{contributor}/index.html"


def parse_fit_key(key: str) -> tuple[int, str, str] | None:
    """(contributor, ride id, sha256) from ``fit/<contributor>/<ride id>/<sha256>.fit``, or None."""
    match = FIT_KEY_PATTERN.fullmatch(key)
    return (int(match.group(1)), match.group(2), match.group(3)) if match else None


def activity_id(contributor: int, ride_id: str) -> str:
    return f"c{contributor}-{ride_id}"


def contributor_of(activity_id: str) -> int:
    """The contributor who rode an activity: ``c<n>-…`` is contributor n, anything else the owner."""
    match = ACTIVITY_ID_PATTERN.fullmatch(activity_id)
    return int(match.group(1)) if match else OWNER


class ContribBucket(Protocol):
    def objects(self, prefix: str = "") -> list[dict]: ...
    def get(self, key: str) -> bytes | None: ...


def newest_files(bucket: ContribBucket, log: Callable[[str], None] = print) -> dict[str, dict]:
    """Each contributor ride's newest FIT object, by activity ID. Keys outside the layout, and any
    file for the owner, are reported and skipped."""
    newest: dict[str, dict] = {}
    for item in bucket.objects(FIT_PREFIX):
        parsed = parse_fit_key(item["key"])
        if parsed is None or parsed[0] == OWNER:
            log(f"skipped {item['key']}: not a contributor ride file")
            continue
        aid = activity_id(parsed[0], parsed[1])
        if aid not in newest or item["last_modified"] > newest[aid]["last_modified"]:
            newest[aid] = item
    return newest


def newest_hashes(bucket: ContribBucket, log: Callable[[str], None] = print) -> dict[str, str]:
    """Activity ID → sha256 of its newest file (what ``pipeline.gold`` keeps runs of)."""
    return {aid: parse_fit_key(item["key"])[2] for aid, item in newest_files(bucket, log).items()}


def pull(bucket: ContribBucket, destination: Path, log: Callable[[str], None] = print) -> dict[str, int]:
    destination.mkdir(parents=True, exist_ok=True)
    counts = {"activities": 0, "pulled": 0, "unchanged": 0, "removed": 0}
    newest = newest_files(bucket, log)
    for aid, item in sorted(newest.items()):
        counts["activities"] += 1
        sha256 = parse_fit_key(item["key"])[2]
        target = destination / f"{aid}.fit"
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() == sha256:
            counts["unchanged"] += 1
            continue
        data = bucket.get(item["key"])
        if data is None or hashlib.sha256(data).hexdigest() != sha256:
            raise ValueError(f"{item['key']} did not download intact")
        temporary = target.with_name(target.name + ".part")
        temporary.write_bytes(data)
        temporary.replace(target)
        counts["pulled"] += 1
        log(f"pulled {aid} ({len(data):,} bytes)")
    for path in sorted(destination.glob("*.fit")):
        if path.stem not in newest:
            path.unlink()
            counts["removed"] += 1
            log(f"removed {path.name}: no longer in the contributor bucket")
    return counts


def prune_silver(derived_bucket: Any | None, output_root: Path, current: set[str],
                 log: Callable[[str], None] = print) -> int:
    """Delete silver runs of contributor rides no longer in the contributor bucket (``current``:
    the activity IDs it holds), in the derived bucket if given and under ``output_root``, so a
    ride a contributor deletes leaves nothing processed behind. Owner runs are never touched.
    Returns how many runs went."""
    from pipeline import derived

    def gone(run_name: str) -> bool:
        activity = run_name.rpartition("-")[0]
        return contributor_of(activity) != OWNER and activity not in current

    pruned: set[str] = set()
    if derived_bucket is not None:
        for item in derived_bucket.objects(f"{derived.SILVER}c"):
            run_name = item["key"][len(derived.SILVER):].split("/", 1)[0]
            if gone(run_name):
                derived_bucket.delete(item["key"])
                pruned.add(run_name)
    for run in derived.run_directories(output_root):
        if gone(run.name):
            shutil.rmtree(run)
            pruned.add(run.name)
    for run_name in sorted(pruned):
        log(f"deleted silver {run_name}: its ride is no longer in the contributor bucket")
    return len(pruned)


# --- offboarding --------------------------------------------------------------------------------


def contributor_runs(names: Iterable[str], contributor: int) -> list[str]:
    """The names (run directories, or silver object keys' first part) that belong to a contributor."""
    prefix = f"c{contributor}-"
    return sorted(name for name in names if name.startswith(prefix))


def forget(
    contributor: int,
    contrib_bucket: Any,
    derived_bucket: Any,
    output_root: Path,
    delete: bool = False,
    log: Callable[[str], None] = print,
) -> dict[str, int]:
    """Everything stored for a contributor's rides: their uploaded files, their silver runs in the
    derived bucket, and local copies under ``output_root``. Deleted only with ``delete``; otherwise
    listed. The database rows, privacy area and Access allowlist entry are removed separately."""
    if contributor == OWNER:
        raise ValueError("contributor 1 is the owner and cannot be forgotten")
    from pipeline import derived

    uploads = [o["key"] for o in contrib_bucket.objects(f"{FIT_PREFIX}{contributor}/")]
    uploads += [o["key"] for o in contrib_bucket.objects(f"{MAP_PREFIX}{contributor}/")]
    silver = [o["key"] for o in derived_bucket.objects(f"{derived.SILVER}c{contributor}-")]
    local_fits = sorted((output_root / "contrib").glob(f"c{contributor}-*.fit"))
    local_runs = [output_root / name for name in contributor_runs(
        (p.name for p in output_root.iterdir() if p.is_dir()) if output_root.exists() else (), contributor)]
    counts = {"uploads": len(uploads), "silver_objects": len(silver),
              "local_files": len(local_fits), "local_runs": len(local_runs)}
    verb = "deleting" if delete else "would delete"
    log(f"{verb}: {counts['uploads']} uploaded file(s) and map(s) in {getattr(contrib_bucket, 'bucket', 'contrib')}, "
        f"{counts['silver_objects']} silver object(s) in {getattr(derived_bucket, 'bucket', 'derived')}, "
        f"{counts['local_files']} local file(s) and {counts['local_runs']} local run(s) under {output_root}")
    if not delete:
        return counts
    for key in uploads:
        contrib_bucket.delete(key)
    for key in silver:
        derived_bucket.delete(key)
    for path in local_fits:
        path.unlink()
    for path in local_runs:
        shutil.rmtree(path)
    return counts


# --- command line -------------------------------------------------------------------------------


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--bucket", default=DEFAULT_BUCKET)
    parser.add_argument("--r2-env", type=Path, default=DEFAULT_R2_ENV,
                        help="env file with the bucket's credentials, used for any not in the environment")
    commands = parser.add_subparsers(dest="command", required=True)
    pull_command = commands.add_parser("pull", help="mirror the contributor bucket into a local directory")
    pull_command.add_argument("destination", type=Path, nargs="?", default=DEFAULT_DESTINATION)
    forget_command = commands.add_parser("forget", help="delete everything stored for a contributor's rides")
    forget_command.add_argument("contributor", type=int)
    forget_command.add_argument("--output-dir", type=Path, default=Path("pipeline/output"))
    forget_command.add_argument("--yes", action="store_true", help="delete (without it, only list)")
    args = parser.parse_args(argv)

    bucket = Bucket.from_environment(args.bucket, args.r2_env)
    if args.command == "pull":
        counts = pull(bucket, args.destination)
        print(f"{counts['activities']} contributor rides in {args.bucket}: {counts['pulled']} pulled, "
              f"{counts['unchanged']} already in {args.destination}, {counts['removed']} removed")
    else:
        from pipeline import derived

        derived_bucket = Bucket.from_environment(derived.DEFAULT_BUCKET, derived.DEFAULT_R2_ENV)
        try:
            forget(args.contributor, bucket, derived_bucket, args.output_dir, delete=args.yes)
        except ValueError as error:
            parser.error(str(error))
        if not args.yes:
            print("nothing deleted; rerun with --yes to delete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
