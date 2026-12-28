#!/usr/bin/env python3
"""Bring silver up to date with bronze: pull new ride files, then ingest every ride.

    python -m pipeline.update                 # on a computer: everything under pipeline/output/
    python -m pipeline.update --derived       # also sync silver with randosense-derived (the cluster)

1. ``pipeline.bronze pull`` into ``<output>/bronze/`` (new or changed files only), and
   ``pipeline.contrib pull`` (contributors' uploads, ``randosense-contrib``) into
   ``<output>/contrib/``, which also removes rides the contributor bucket no longer has, and
   deletes their silver (locally, and with ``--derived`` in the bucket).
2. With ``--derived``: pull silver from the derived bucket, so steps that are already current are
   skipped, and use the bucket's network, downloaded only if a ride needs new segment passes.
   Without it: the local network under ``<output>/network/``.
3. ``pipeline.ingest`` on every pulled ride (silver records, map matching, segment passes, setup);
   each step reruns only if its recorded inputs changed. Setup is resolved again on every run when
   a database is configured, so edits to setup history reach the rides they affect.
4. With ``--derived``: push the run directories whose files changed.

Valhalla must be running (``$VALHALLA_URL``), serving the same tiles the bucket holds. A ride that
fails is reported and the rest still run; the exit code is then 1. Rides that succeeded are pushed
either way.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import psycopg

from pipeline import bronze, contrib, derived, ingest, map_match, regions
from pipeline.db import DATABASE_URL_ENV, connect
from pipeline.network import Network
from pipeline.r2 import Bucket


class LazyNetwork:
    """A network known by version, loaded (and downloaded) only when something reads it."""

    def __init__(self, version: str, fetch: Callable[[], Path]) -> None:
        self.version = version
        self._fetch = fetch
        self._network: Network | None = None

    def __getattr__(self, name: str) -> Any:
        if self._network is None:
            self._network = Network(self._fetch())
        return getattr(self._network, name)

    def close(self) -> None:
        if self._network is not None:
            self._network.close()


def update(
    output_root: Path,
    bronze_bucket: Any,
    derived_bucket: Any | None,
    valhalla_url: str,
    db: Any = None,
    log: Callable[[str], None] = print,
    contrib_bucket: Any | None = None,
    **ingest_options: Any,
) -> list[ingest.IngestResult]:
    bronze_dir = output_root / "bronze"
    counts = bronze.pull(bronze_bucket, bronze_dir, log)
    log(f"bronze: {counts['activities']} activities, {counts['pulled']} pulled")
    contrib_dir = output_root / "contrib"
    if contrib_bucket is not None:
        counts = contrib.pull(contrib_bucket, contrib_dir, log)
        log(f"contributors: {counts['activities']} rides, {counts['pulled']} pulled, {counts['removed']} removed")
        current = {path.stem for path in contrib_dir.glob("*.fit")}
        contrib.prune_silver(derived_bucket, output_root, current, log)
    if derived_bucket is not None:
        log(f"silver: {derived.pull_silver(derived_bucket, output_root)} files pulled")
        version = derived.current_network(derived_bucket)
        network: Any = LazyNetwork(version, lambda: derived.pull_network(derived_bucket, output_root, version))
        network_dir = None
    else:
        local_network = ingest.find_network(output_root / "network")
        network = Network(local_network)
        version, network_dir = network.version, local_network.parent
    try:
        fit_paths = sorted(bronze_dir.glob("*_ACTIVITY.fit"))
        if contrib_bucket is not None:
            fit_paths += sorted(contrib_dir.glob("*.fit"))
        results = ingest.ingest(fit_paths, output_root=output_root, network_path=None,
                                valhalla_url=valhalla_url, db=db, network=network, **ingest_options)
    finally:
        network.close()
    for result in results:
        if result.error:
            log(f"{result.activity_id}: FAILED {result.error}")
        else:
            log(f"{result.activity_id}: " + ", ".join(f"{step} {status}" for step, status in result.steps.items()))
    runs = [r.run_directory for r in results if r.run_directory is not None and r.run_directory.exists()
            and not r.error]
    try:
        regions.check_update(output_root, runs, version, network_dir, derived_bucket, log)
    except (OSError, ValueError) as error:  # the check must not stop silver from being pushed
        log(f"regions: check failed ({type(error).__name__}: {error})")
    if derived_bucket is not None:
        runs = [r.run_directory for r in results if r.run_directory is not None and r.run_directory.exists()]
        log(f"silver: {derived.push_silver(derived_bucket, output_root, runs, log)} files pushed")
    return results


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline/output"))
    parser.add_argument("--derived", action="store_true",
                        help=f"sync silver with the {derived.DEFAULT_BUCKET} bucket and use its network")
    parser.add_argument("--valhalla-url", default=os.environ.get("VALHALLA_URL", map_match.DEFAULT_VALHALLA_URL))
    parser.add_argument("--database-url", default=os.environ.get(DATABASE_URL_ENV),
                        help=f"setup database (default: ${DATABASE_URL_ENV}, or PGHOST and friends if set)")
    args = parser.parse_args(argv)

    db = None
    try:
        bronze_bucket = Bucket.from_environment(bronze.DEFAULT_BUCKET, bronze.DEFAULT_R2_ENV)
        contrib_bucket = Bucket.from_environment(contrib.DEFAULT_BUCKET, contrib.DEFAULT_R2_ENV)
        derived_bucket = (Bucket.from_environment(derived.DEFAULT_BUCKET, derived.DEFAULT_R2_ENV)
                          if args.derived else None)
        if args.database_url or os.environ.get("PGHOST"):
            db = connect(args.database_url)
            db.autocommit = True
        results = update(args.output_dir, bronze_bucket, derived_bucket, args.valhalla_url, db,
                         contrib_bucket=contrib_bucket)
    except (OSError, ValueError, map_match.ValhallaError, psycopg.Error) as error:
        parser.error(str(error).strip())
    finally:
        if db is not None:
            db.close()
    return 1 if any(r.error for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
