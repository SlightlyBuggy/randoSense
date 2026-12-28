#!/usr/bin/env python3
"""Process FIT activities end to end: silver records, map matching, segment passes, and setup.

For each FIT file, runs ``process_activity`` → ``map_match`` → ``segments`` → ``ride_setup`` and
skips any step whose recorded inputs still match:

- silver records: a run directory for the same activity ID and content hash already exists, with
  the current manifest schema
- map matching: ``map_match.json`` has the current schema, the run's content hash, and the
  running Valhalla's tileset
- segment passes: ``segment_passes.json`` has the current schema, the network version, and the
  hash of the current ``matched_records.csv``
- setup: always resolved again when a database is configured (one query); ``ride_setup.json`` is
  rewritten only if the result changed, so edits to setup history reach the rides they affect.
  Without a database (no ``--database-url``, ``$RANDOSENSE_DATABASE_URL``, or ``PGHOST``) the
  step is skipped.

Code changes are not detected; pass ``--force`` to rerun every step. Each activity is processed
independently: a failure is reported and the remaining files are still processed.
"""

from __future__ import annotations

import argparse
import json
import os
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psycopg

from pipeline import map_match, ride_setup, segments
from pipeline.db import DATABASE_URL_ENV, connect
from pipeline.network import Network, sha256_file
from pipeline.process_activity import (
    MANIFEST_SCHEMA_VERSION,
    default_activity_id,
    process_activity,
    run_directory_path,
    source_hashes,
)

@dataclass
class IngestResult:
    fit_path: Path
    activity_id: str
    run_directory: Path | None = None
    steps: dict[str, str] = field(default_factory=dict)
    error: str | None = None


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def silver_is_current(run_directory: Path, content_hash: str) -> bool:
    manifest = read_json(run_directory / "manifest.json")
    return (
        manifest is not None
        and manifest.get("schema_version") == MANIFEST_SCHEMA_VERSION
        and manifest.get("content_sha256") == content_hash
        and (run_directory / "silver_records.csv").exists()
    )


def map_match_is_current(run_directory: Path, content_hash: str, tileset: Any) -> bool:
    summary = read_json(run_directory / "map_match.json")
    return (
        summary is not None
        and summary.get("schema_version") == map_match.SUMMARY_SCHEMA_VERSION
        and summary.get("content_sha256") == content_hash
        and summary.get("valhalla_tileset_last_modified") == tileset
        and (run_directory / "matched_records.csv").exists()
    )


def segments_are_current(run_directory: Path, network_version: str) -> bool:
    summary = read_json(run_directory / "segment_passes.json")
    records = run_directory / "matched_records.csv"
    return (
        summary is not None
        and summary.get("schema_version") == segments.SUMMARY_SCHEMA_VERSION
        and summary.get("network_version") == network_version
        and records.exists()
        and summary.get("matched_records_sha256") == sha256_file(records)
        and (run_directory / "segment_passes.csv").exists()
    )


def ingest_activity(
    fit_path: Path,
    *,
    output_root: Path,
    network: Network,
    valhalla_url: str,
    valhalla_status: dict[str, Any],
    activity_id: str | None = None,
    packet_csv: Path | None = None,
    force: bool = False,
    post_json: Callable[[str, dict[str, Any]], dict[str, Any]] = map_match.http_post_json,
    db: Any = None,
) -> IngestResult:
    result = IngestResult(fit_path, activity_id or default_activity_id(fit_path))
    try:
        _, _, content_hash = source_hashes(fit_path, packet_csv)
        run_directory = run_directory_path(output_root, result.activity_id, content_hash)
        result.run_directory = run_directory

        if not force and silver_is_current(run_directory, content_hash):
            result.steps["silver"] = "current"
        else:
            process_activity(fit_path, packet_csv, output_root, result.activity_id)
            result.steps["silver"] = "ran"

        tileset = valhalla_status.get("tileset_last_modified")
        if not force and map_match_is_current(run_directory, content_hash, tileset):
            result.steps["map_match"] = "current"
        else:
            map_match.map_match_run(run_directory, valhalla_url, post_json, valhalla_status)
            result.steps["map_match"] = "ran"

        if not force and segments_are_current(run_directory, network.version):
            result.steps["segments"] = "current"
        else:
            segments.segment_run(run_directory, network)
            result.steps["segments"] = "ran"

        if db is None:
            result.steps["setup"] = "skipped (no database)"
        else:
            gear = ride_setup.garmin_gear(ride_setup.description_path(fit_path, result.activity_id))
            resolved = ride_setup.resolve_ride(db, run_directory, gear=gear)
            changed = ride_setup.write_ride_setup(run_directory, resolved)
            if resolved["status"] == "held":
                result.steps["setup"] = f"HELD: {resolved['reason']}"
            else:
                result.steps["setup"] = "updated" if changed else "current"
    except Exception as error:  # noqa: BLE001 - report per activity and keep going
        result.error = f"{type(error).__name__}: {error}"
    return result


def find_network(network_root: Path) -> Path:
    """The network under ``network_root``: the one ``CURRENT`` names (``pipeline.regions rebuild``
    writes it), else the only one."""
    current = network_root / "CURRENT"
    if current.exists():
        path = network_root / json.loads(current.read_text(encoding="utf-8"))["network"] / "network.sqlite"
        if not path.exists():
            raise ValueError(f"{current} names a network that is not there: {path}")
        return path
    candidates = sorted(network_root.glob("*/network.sqlite"))
    if len(candidates) != 1:
        found = ", ".join(str(path) for path in candidates) or "none"
        raise ValueError(
            f"expected exactly one network under {network_root} (found: {found}); "
            "pass --network or set RANDOSENSE_NETWORK"
        )
    return candidates[0]


def ingest(
    fit_paths: Sequence[Path],
    *,
    output_root: Path,
    network_path: Path | None,
    valhalla_url: str,
    activity_id: str | None = None,
    packet_csv: Path | None = None,
    force: bool = False,
    post_json: Callable[[str, dict[str, Any]], dict[str, Any]] = map_match.http_post_json,
    valhalla_status: dict[str, Any] | None = None,
    db: Any = None,
    network: Any = None,
) -> list[IngestResult]:
    """Ingest each FIT file. ``network`` may be given instead of ``network_path``: anything with
    the ``Network`` interface, such as one that is only loaded once a ride needs new segment
    passes (``pipeline.update``); the caller then closes it."""
    if (activity_id is not None or packet_csv is not None) and len(fit_paths) != 1:
        raise ValueError("--activity-id and --packets-csv apply to a single FIT file")
    if valhalla_status is None:
        valhalla_status = map_match.valhalla_status(valhalla_url)
    owned = network is None
    if owned:
        network = Network(network_path)
    try:
        return [
            ingest_activity(
                fit_path,
                output_root=output_root,
                network=network,
                valhalla_url=valhalla_url,
                valhalla_status=valhalla_status,
                activity_id=activity_id,
                packet_csv=packet_csv,
                force=force,
                post_json=post_json,
                db=db,
            )
            for fit_path in fit_paths
        ]
    finally:
        if owned:
            network.close()


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("fit_files", type=Path, nargs="+", help="original Garmin FIT files")
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline/output"))
    parser.add_argument(
        "--network",
        type=Path,
        default=Path(os.environ["RANDOSENSE_NETWORK"]) if os.environ.get("RANDOSENSE_NETWORK") else None,
        help="network.sqlite (default: $RANDOSENSE_NETWORK, or the only one under "
        "<output-dir>/network)",
    )
    parser.add_argument(
        "--valhalla-url",
        default=os.environ.get("VALHALLA_URL", map_match.DEFAULT_VALHALLA_URL),
        help="Valhalla base URL (default: $VALHALLA_URL or %(default)s)",
    )
    parser.add_argument("--activity-id", help="activity ID for a single FIT file")
    parser.add_argument("--packets-csv", type=Path, help="Packet v1 sidecar for a single FIT file")
    parser.add_argument("--force", action="store_true", help="rerun every step")
    parser.add_argument(
        "--database-url",
        default=os.environ.get(DATABASE_URL_ENV),
        help=f"setup database (default: ${DATABASE_URL_ENV}, or PGHOST and friends if set)",
    )
    args = parser.parse_args(argv)

    db = None
    try:
        if args.database_url or os.environ.get("PGHOST"):
            db = connect(args.database_url)
            db.autocommit = True
        network_path = args.network or find_network(args.output_dir / "network")
        results = ingest(
            args.fit_files,
            output_root=args.output_dir,
            network_path=network_path,
            valhalla_url=args.valhalla_url,
            activity_id=args.activity_id,
            packet_csv=args.packets_csv,
            force=args.force,
            db=db,
        )
    except (OSError, ValueError, map_match.ValhallaError, psycopg.Error) as error:
        parser.error(str(error).strip())
    finally:
        if db is not None:
            db.close()

    for result in results:
        if result.error:
            print(f"{result.activity_id}: FAILED {result.error}")
        else:
            steps = ", ".join(f"{step} {status}" for step, status in result.steps.items())
            print(f"{result.activity_id}: {steps} -> {result.run_directory}")
    return 1 if any(result.error for result in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
