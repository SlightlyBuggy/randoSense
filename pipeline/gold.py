#!/usr/bin/env python3
"""Build gold from silver: the private roughness map and the public page, and publish the latter.

    python -m pipeline.gold                         # on a computer: under pipeline/output/
    python -m pipeline.gold --derived --publish     # the cluster: keep gold in randosense-derived, publish

1. Each ride's current run: the run directory whose FIT file is the ride's newest in bronze, or
   in the contributor bucket for contributors' rides (a ride Garmin re-served, or a contributor
   uploaded again, keeps its old run directory, which must not count twice; a contributor's ride
   deleted from the bucket drops out). With ``--derived``, silver is pulled from the bucket first.
2. A fingerprint of everything the maps are built from: each current run's segment passes, setup
   and clipped-impact records, the network version and its elevation profiles, the model and page
   code, and the privacy rules. If gold was already built from exactly these, nothing is rebuilt (``--force`` to
   rebuild anyway), so the 155 MB network is only downloaded when something changed.
3. ``pipeline.heatmap``: the private map (``<output>/gold/heatmap.html``) and the public page
   (``<output>/public/index.html``, privacy rules required, as always); ``pipeline.model_page``:
   the fitted speed and temperature factors and the tire pressures collected
   (``<output>/public/model.html``, aggregates only, so one page serves both). When elevation
   profiles sit beside the network: ``pipeline.dips``, the private review map of elevation dips on
   the owner's routes (``<output>/gold/dips.html``), and ``pipeline.calibration``, which checks each
   of the owner's power rides for one that separates rolling resistance from drag
   (``<output>/gold/calibration.html``, private).
4. With ``--derived``: push them under ``gold/``, then ``gold/manifest.json`` with the fingerprint.
5. With ``--publish``: ``pipeline.publish`` the public pages (only those whose content changed). The
   manifest is pushed after publishing, so a failed publish is retried on the next run.

With more than one rider, the private map links to one private map per rider
(``<output>/gold/contributors/c<id>.html``), and each contributor other than the owner gets their
own map of their rides, built like the public page (every privacy area removed, aggregates only):
``<output>/contributor-maps/<id>/index.html``. Each per-rider map keeps the speed and
temperature fit from everyone's rides. With ``--contributor-maps`` (the cluster) those own maps
go to the contributor bucket as ``maps/<id>/index.html``, where the contributor page serves them;
maps of contributors with no rides left are deleted there.

Only one side should publish at a time: pause the cluster's job (``make -C pipeline pause-map``)
before publishing by hand.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pipeline import bronze, calibration, contrib, derived, dips, energy, heatmap, model_page, publish, roughness_model
from pipeline.ingest import find_network
from pipeline.r2 import Bucket, R2Error

GOLD = "gold/"
PRIVATE_MAP = "heatmap.html"
MANIFEST = "manifest.json"
# The files each run contributes to the maps (ride_setup.json may be missing without a database).
RUN_INPUTS = ("segment_passes.csv", "ride_setup.json", "matched_records.csv")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def current_runs(output_root: Path, newest: dict[str, str]) -> list[Path]:
    """Run directories built from each ride's newest bronze file (``newest``: activity → sha256)."""
    runs = []
    for run in derived.run_directories(output_root):
        manifest = json.loads((run / "manifest.json").read_text(encoding="utf-8"))
        if newest.get(manifest.get("activity_id")) == manifest.get("source_fit_sha256"):
            runs.append(run)
    return runs


def ride_count(runs: int, built: dict[str, Any]) -> str:
    """How many of the rides gold looked at made it onto the map, and why the others did not:
    held by the setup step, or resolved but with nothing to map (no Packet v1 readings, or no
    pass long enough to count)."""
    mapped, held = len(built["activity_ids"]), len(built["held_activity_ids"])
    reasons = [f"{held} held"] if held else []
    if runs - mapped - held > 0:
        reasons.append(f"{runs - mapped - held} with nothing to map")
    return f"{mapped} of {runs} rides" + (f" ({', '.join(reasons)})" if reasons else "")


def fingerprint(runs: Sequence[Path], network_version: str, privacy_path: Path,
                elevation: str | None = None, weather: dict[str, Any] | None = None) -> dict[str, Any]:
    code = [heatmap.__file__, model_page.__file__, roughness_model.__file__, dips.__file__, calibration.__file__, energy.__file__]
    inputs = {
        "runs": {
            run.name: {name: sha256_bytes((run / name).read_bytes())
                       for name in RUN_INPUTS if (run / name).exists()}
            for run in runs
        },
        "network_version": network_version,
        "elevation": elevation,
        "weather": weather or {},
        "code": sha256_bytes(b"".join(Path(path).read_bytes() for path in code)),
        "privacy": sha256_bytes(privacy_path.expanduser().read_bytes()),
    }
    return {"fingerprint": sha256_bytes(json.dumps(inputs, sort_keys=True).encode()), "inputs": inputs}


def build(
    output_root: Path,
    bronze_bucket: Any,
    derived_bucket: Any | None,
    privacy_path: Path,
    web_bucket: Any | None = None,
    force: bool = False,
    log: Callable[[str], None] = print,
    contrib_bucket: Any | None = None,
    contributor_maps: bool = False,
) -> dict[str, Any]:
    if contributor_maps and contrib_bucket is None:
        raise ValueError("contributor maps need the contributor bucket")
    newest = {aid: bronze.parse_fit_key(item["key"])[1] for aid, item in bronze.newest_files(bronze_bucket).items()}
    if contrib_bucket is not None:
        newest.update(contrib.newest_hashes(contrib_bucket, log))
    if derived_bucket is not None:
        log(f"silver: {derived.pull_silver(derived_bucket, output_root)} files pulled")
        version = derived.current_network(derived_bucket)
        elevation = next((o["etag"] for o in derived_bucket.objects(f"{derived.NETWORK}{version}/")
                          if o["key"].endswith("/" + derived.ELEVATION_FILE)), None)
    else:
        local_network = find_network(output_root / "network")
        version = local_network.parent.name
        local_elevation = local_network.parent / derived.ELEVATION_FILE
        elevation = sha256_bytes(local_elevation.read_bytes()) if local_elevation.exists() else None
    runs = current_runs(output_root, newest)
    # Garmin's weather reports arrive with or after their rides; a new one rebuilds the calibration page.
    weather = {o["key"]: o.get("etag", o.get("size")) for o in bronze_bucket.objects(bronze.WEATHER_PREFIX)}
    built = fingerprint(runs, version, privacy_path, elevation, weather)
    built["inputs"]["contributor_maps"] = contributor_maps
    built["fingerprint"] = sha256_bytes(json.dumps(built["inputs"], sort_keys=True).encode())
    gold_dir = output_root / "gold"
    if derived_bucket is not None:
        previous = derived_bucket.get(GOLD + MANIFEST)
    else:
        previous = (gold_dir / MANIFEST).read_bytes() if (gold_dir / MANIFEST).exists() else None
    if not force and previous is not None and json.loads(previous).get("fingerprint") == built["fingerprint"]:
        log(f"gold is current ({len(runs)} rides)")
        return {"built": False, "rides": len(runs)}

    network_path = (derived.pull_network(derived_bucket, output_root, version) if derived_bucket is not None
                    else find_network(output_root / "network"))
    elevation_path = network_path.parent / derived.ELEVATION_FILE
    # What roughness costs in power: a private view on the owner's map (pipeline.energy).
    power: dict[str, Any] | None = None
    if elevation_path.exists():
        power = energy.build(network_path, elevation_path, runs)
        gold_dir.mkdir(parents=True, exist_ok=True)
        (gold_dir / energy.RESULT_NAME).write_text(json.dumps(power, indent=1) + "\n", encoding="utf-8")
        chosen = energy.primary(power)
        log("energy: " + (f"{chosen[0]} Crr +{chosen[1]['slope_per_g']} per g of roughness from "
                          f"{chosen[1]['rides']} power rides" if chosen else "no bike with enough power rides"))
    private = heatmap.build_map(network_path, runs, gold_dir / PRIVATE_MAP, energy=power)
    privacy = heatmap.load_privacy_rules(privacy_path)
    public_page = output_root / "public" / "index.html"
    public = heatmap.build_map(network_path, runs, public_page, privacy=privacy)
    riders = private["riders"]
    rider_maps: list[tuple[Path, str]] = []
    own_maps: dict[int, Path] = {}
    if len(riders) > 1:
        links = []
        for rider in riders:
            path = gold_dir / "contributors" / f"c{rider}.html"
            heatmap.build_map(network_path, runs, path, contributor=rider, title=f"Rider {rider}")
            rider_maps.append((path, f"{GOLD}contributors/{path.name}"))
            links.append((f"rider {rider}", f"contributors/{path.name}"))
        private = heatmap.build_map(network_path, runs, gold_dir / PRIVATE_MAP, links=links, energy=power)
    for rider in riders:
        if rider != contrib.OWNER:
            own_maps[rider] = output_root / "contributor-maps" / str(rider) / "index.html"
            heatmap.build_map(network_path, runs, own_maps[rider], privacy=privacy, contributor=rider,
                              title="Your rides")
    log(f"gold: {private['segment_count']} segments from {ride_count(len(runs), private)} by {len(riders)} rider(s); "
        f"public page {public['segment_count']} segments ({public['withheld_segment_count']} withheld for privacy)")
    review: dict[str, int] | None = None
    calibrated: dict[str, Any] | None = None
    if elevation_path.exists():
        review = dips.build_page(network_path, elevation_path, runs, gold_dir / dips.PAGE_NAME)
        log(f"dips: {review['on_route']} on the owner's routes: {review['fix']} to fix in OSM "
            f"({review['fix_confident']} fairly confident), {review['unclear']} unclear, {review['real']} real")

        def weather_for(activity_id: str) -> dict[str, Any] | None:
            data = bronze_bucket.get(bronze.weather_key(activity_id))
            return json.loads(data) if data else None

        calibrated = calibration.build_page(network_path, elevation_path, runs, gold_dir / calibration.PAGE_NAME,
                                            weather_for)
        log(f"calibration: {calibrated['power_rides']} power ride(s); candidates: "
            f"{', '.join(calibrated['candidates']) or 'none'}"
            + (f" (ready: {', '.join(calibrated['ready'])})" if calibrated["ready"] else ""))
    model_path = public_page.parent / model_page.PAGE_NAME
    model = model_page.build_model_page(runs, version, model_path, network_path=network_path)
    log(f"model page: speed exponent {model['fit']['speed_exponent']}, "
        f"temperature {model['fit']['temperature_coef']} per °C, grade {model['fit']['grade_coef']}")
    manifest = {**built, "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "private": {k: private[k] for k in ("segment_count", "pass_count", "held_activity_ids",
                                                    "setup_count", "speed_exponent", "temperature_coef", "grade_coef")},
                "public_segment_count": public["segment_count"], "dips": review, "calibration": calibrated,
                "energy": {bike: {k: fit.get(k) for k in ("fitted", "rides", "stretches", "slope_per_g", "slope_90")}
                           for bike, fit in power["bikes"].items()} if power else None}
    if derived_bucket is not None:
        derived.push_files(derived_bucket, [(gold_dir / PRIVATE_MAP, GOLD + PRIVATE_MAP),
                                            (public_page, GOLD + "public/index.html"),
                                            (model_path, GOLD + "public/" + model_page.PAGE_NAME),
                                            *rider_maps,
                                            *([(gold_dir / dips.PAGE_NAME, GOLD + dips.PAGE_NAME),
                                               (gold_dir / calibration.PAGE_NAME, GOLD + calibration.PAGE_NAME)]
                                              if review else []),
                                            *([(gold_dir / energy.RESULT_NAME, GOLD + energy.RESULT_NAME)]
                                              if power is not None else [])],
                           log)
    if contributor_maps:
        push_contributor_maps(contrib_bucket, own_maps, log)
    if web_bucket is not None:
        published = publish.publish(web_bucket, public_page.parent, log)
        log(f"published {published} file(s)" if published else "public page already published")
    gold_dir.mkdir(parents=True, exist_ok=True)
    (gold_dir / MANIFEST).write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    if derived_bucket is not None:
        derived_bucket.put(GOLD + MANIFEST, (gold_dir / MANIFEST).read_bytes(), "application/json")
    return {"built": True, "rides": len(runs), **manifest["private"]}


def push_contributor_maps(bucket: Any, maps: dict[int, Path], log: Callable[[str], None] = print) -> int:
    """Each contributor's own map into the contributor bucket (only those that changed), and
    delete maps of contributors who no longer have rides. Returns how many were uploaded."""
    remote = {o["key"]: o["etag"] for o in bucket.objects(contrib.MAP_PREFIX)}
    pushed = 0
    for rider, path in sorted(maps.items()):
        key = contrib.map_key(rider)
        if remote.get(key) != derived.md5_file(path):
            bucket.put(key, path.read_bytes(), "text/html; charset=utf-8")
            pushed += 1
            log(f"contributor map for {rider} updated")
    keep = {contrib.map_key(rider) for rider in maps}
    for key in sorted(set(remote) - keep):
        bucket.delete(key)
        log(f"deleted {key}: no rides left")
    return pushed


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--output-dir", type=Path, default=Path("pipeline/output"))
    parser.add_argument("--derived", action="store_true",
                        help=f"use silver from {derived.DEFAULT_BUCKET} and keep gold there")
    parser.add_argument("--publish", action="store_true", help=f"publish the public page to {publish.DEFAULT_BUCKET}")
    parser.add_argument("--privacy", type=Path,
                        default=Path(os.environ.get("RANDOSENSE_PRIVACY", heatmap.DEFAULT_PRIVACY_PATH)))
    parser.add_argument("--force", action="store_true", help="rebuild even if the inputs are unchanged")
    parser.add_argument("--contributor-maps", action="store_true",
                        help=f"put each contributor's own map in {contrib.DEFAULT_BUCKET} for the contributor page")
    args = parser.parse_args(argv)
    try:
        result = build(
            args.output_dir,
            Bucket.from_environment(bronze.DEFAULT_BUCKET, bronze.DEFAULT_R2_ENV),
            Bucket.from_environment(derived.DEFAULT_BUCKET, derived.DEFAULT_R2_ENV) if args.derived else None,
            args.privacy,
            Bucket.from_environment(publish.DEFAULT_BUCKET, publish.DEFAULT_R2_ENV) if args.publish else None,
            force=args.force,
            contrib_bucket=Bucket.from_environment(contrib.DEFAULT_BUCKET, contrib.DEFAULT_R2_ENV),
            contributor_maps=args.contributor_maps,
        )
    except (OSError, ValueError, R2Error) as error:
        parser.error(str(error).strip())
    if result["built"] and result.get("held_activity_ids"):
        print(f"held (off the map): {', '.join(result['held_activity_ids'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
