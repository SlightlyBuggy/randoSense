# Pipeline prototype

This local prototype reads an original Garmin FIT activity, normalizes record fields, and optionally joins decoded Packet v1 samples from a CSV sidecar. It leaves the FIT file unchanged. The sidecar lets us test packet decoding and timestamp alignment before the XIAO and Edge are available; it is not the eventual sensor transport.

## Input packet CSV

Use the columns `timestamp,packet_hex`. Timestamps must be ISO-8601 with a timezone and must exactly match a FIT record timestamp. Packet hex is validated and decoded according to `docs/packet-spec.md`. Start from `test-vectors/packet-v1.csv`, replacing the example timestamps with timestamps from the activity; remove unused vector rows or add your own packets. Sensor rows without a matching FIT record are rejected rather than silently shifted.

If Garmin Connect IQ developer fields are already in the FIT, they are included in the output as named columns too.

## Run

Install the pipeline dependency and process one downloaded original FIT:

```sh
python3 -m venv .venv
source .venv/bin/activate
pip install -r pipeline/requirements.txt
python -m pipeline.process_activity ~/Downloads/<activity>.fit \
  --packets-csv path/to/packet_samples.csv \
  --activity-id <activity-id> \
  --output-dir pipeline/output
```

The output contains `silver_records.csv` (one row per FIT record) and `manifest.json` (source hashes and counts). The output directory is keyed by activity ID and content hash, so repeating the same input is safe and changed FIT or packet content gets a separate run. FIT files and packet CSV inputs remain untouched. `pipeline/output/` is generated data and should not be committed.

To parse an FIT without a packet sidecar, omit `--packets-csv`.

## Map matching and segment passes

Segments come from the map, not from rides, so every step below except the network build is per activity:

1. `pipeline/network.py` builds the segmentation once from the OSM extract: ways joined into strokes, each cut into ~75 m segments in both directions. It writes `pipeline/output/network/<version>/network.sqlite`; the version is a hash of the extract and parameters, and rebuilding the same inputs reuses it.
2. `pipeline/map_match.py` matches one processed run with Valhalla and writes `matched_records.csv` (each GPS record's matched edge, OSM way, and position, plus speed, vibration, Edge temperature, packet sequence number, peak acceleration, and clipped flag), `matched_edges.csv` (the ordered edge path), and `map_match.json` into the run directory.
3. `pipeline/segments.py` places one or more matched runs on the network and writes `segment_passes.csv` and `segment_passes.json` into each run directory. Each pass carries its mean temperature, the median log vibration RMS per band and for both bands combined (root sum of squares), the largest peak acceleration, and the number of clipped packets. A packet that the Edge recorded in two consecutive records (same sequence number) is counted once. Each pass also records the stretch of its segment it covered (`covered_from_m`, `covered_to_m`; an end reaches the segment boundary where the ride crossed it), which sets its coverage and what the map draws. Records are left unplaced when Valhalla matched them more than 15 m from their GPS position: that is a wrong road, typically a parallel one chosen because the path actually ridden is not connected in OSM where the rider joined it.

Valhalla runs locally from the repository root (`compose.yaml`, the image pinned to the cluster's). It downloads nothing: on a new computer, copy in the tiles the cluster serves, which is what keeps local and cluster silver identical; the network comes from the derived bucket the same way:

```sh
python -m pipeline.regions install-tiles          # the cluster's current tiles into the local Valhalla
curl http://localhost:8002/status                 # ready when this returns JSON
python -m pipeline.derived pull-network           # pipeline/output/network/<version>/
python -m pipeline.map_match pipeline/output/<activity-id>-<hash>
python -m pipeline.segments pipeline/output/network/<version>/network.sqlite pipeline/output/<activity-id>-<hash>
```

### Map regions

The network and tiles are built from Geofabrik extracts of whole regions (US states; currently Kansas and Missouri), merged into one file that both Valhalla and `pipeline.network` read. `pipeline/regions.py` checks every ride against Geofabrik's region outlines (its public `index-v1.json`; only outlines are downloaded, no ride point is sent), caching each run's regions in `regions.json`. `pipeline.update` then records any region a ride reaches that the network lacks in `regions/needed.json` in the derived bucket (`pipeline/output/regions/` locally) and logs it; such a ride stays on the map as far as the map goes. To cover the new region, on a computer:

```sh
python -m pipeline.regions rebuild           # covered + needed regions (or --regions us/kansas us/missouri, --add us/iowa)
python -m pipeline.regions switch <version>  # the cluster's jobs and Valhalla now use it
kubectl rollout restart deployment/randosense-pipeline-valhalla
```

`rebuild` downloads each region's extract once (`pipeline/output/osm/<region>.osm.pbf`, kept, so a newer Geofabrik extract alone never rematches every ride), merges them, rebuilds the local Valhalla's tiles from the merged file, builds the network (with `regions.json` beside it), matches every local ride again, builds the elevation profiles, writes `pipeline/output/network/CURRENT`, and pushes the network, extract, profiles, tiles and index to the derived bucket (`--no-push` to stop before; `push <version>` pushes such a build later). Pushing needs `network/CURRENT` in the bucket, so the cluster never sees two networks without being told which to use: before the first rebuild, point it at the network in use (`switch <version> --tileset <tileset>`). Pushing changes nothing for the cluster: every job uses the network and tileset `network/CURRENT` names, which `switch` writes. After the switch, the next `update` matches every ride again (the tileset changed) and gold rebuilds the map. Pause the update job across the switch and the Valhalla restart (`kubectl patch cronjob randosense-pipeline-update -p '{"spec":{"suspend":true}}'`, then `false`), so no ride is matched with the new network against the old tiles; any that were would be matched again anyway once Valhalla serves the new tiles.

Set `VALHALLA_URL` or pass `--valhalla-url` to use another Valhalla instance. Segment IDs are only comparable within one network version; see the map-matching notes in `docs/DESIGN.md`.

## Road elevation: USGS 3DEP profiles

`pipeline/elevation.py` gives each stroke of the network an elevation every ~5 m from the USGS 3DEP 1 m bare-earth DEM, for grades in power analysis (the Edge's barometer lags and drifts). Like the network, profiles belong to the map and are built once on a computer: `pipeline/output/network/<version>/elevation.sqlite`, with the tiles and parameters it used in its `meta` table.

- **Which roads.** The 10 km DEM tiles touched by any ridden stroke are downloaded whole into `pipeline/output/dem/` (about 300 MB each), so USGS sees only which squares were fetched, never which roads. Every stroke inside those tiles is profiled, ridden or not. Where several lidar projects cover a tile, the most recently published value wins.
- **Across the road.** Each sample is the median of five DEM points across the road (±1.5 m, ±3 m), so a road drawn a few metres off still reads the road, not the ditch beside it.
- **Bridges and tunnels.** Bare-earth DEMs remove bridge decks, so a creek crossing reads as a deep dip. Ways tagged `bridge` or `tunnel` in OSM (read from the extract the network was built from) are replaced by a straight line between the road 10 m beyond each end. Profiles are then smoothed over 25 m.
- **Review list.** Places where the road drops more than 2 m below the road on both sides within 40 m (before smoothing) are listed in the `dips` table, not changed: usually an untagged bridge in OSM, the fix for which is tagging it there. Gold turns the ones on the owner's routes into a review map (see "Dips review map" under Gold).

```sh
pip install -r pipeline/requirements-elevation.txt   # rasterio; not in the cluster image
python -m pipeline.elevation build pipeline/output/network/<version>/network.sqlite pipeline/output \
  --extract pipeline/output/network/<version>/kansas-missouri.osm.pbf
python -m pipeline.elevation compare pipeline/output/network/<version>/elevation.sqlite \
  pipeline/output/network/<version>/network.sqlite pipeline/output/<activity-id>-<hash>
```

The extract comes from the derived bucket (`network/<version>/<extract>.osm.pbf`). `compare` checks a ride's barometric altitude against the profiles: the offset, the residual, grade agreement over 50 m, total climb, and the error on bridges with and without the fix. It prints aggregates only. Rebuild profiles when rides reach new tiles.

## Bronze: Garmin Connect sync

`pipeline/garmin_sync.py` copies cycling activities from Garmin Connect, from Dec 10, 2026 (the first ride with the sensor mounted) on, into the private R2 bucket `randosense-bronze`, unchanged:

- `fit/<activity id>/<sha256>.fit`: the original FIT file, byte for byte. An R2 bucket lock makes everything under `fit/` permanent: it cannot be overwritten or deleted, even with the sync's own key. If Garmin ever serves a different file for an activity (found with `--recheck`), it is stored next to the first.
- `activities/<activity id>.json`: Garmin's activity summary and gear, rewritten when the file changes or, for rides from the last two weeks, when the gear is changed in Garmin Connect.
- `weather/<activity id>.json`: Garmin's weather report for the activity (from the station Garmin picks, with wind speed and direction), fetched once; an activity whose report is not ready yet is retried on the next run. `bronze pull` copies it to `<activity id>.weather.json`.

Bronze keeps every cycling activity as Garmin has it, bench tests included; telling measurements apart is the setup step's job (rides without an installed sensor are held). An activity already in bronze is not downloaded again.

In the cluster it runs every 30 minutes (`deploy/README.md`). Garmin Connect has no official API for individuals, so this uses the unofficial `garminconnect` library (pinned), signed in as the rider. Sign-in happens once on a computer: `login` asks for the password and any two-factor code, never stores them, and saves only a session token. The session's refresh token rotates, so each run saves the token it ends with; keep exactly one copy in use (in the cluster, the Secret), or the copies invalidate each other. R2 is reached through its S3-compatible API (`pipeline/r2.py`, standard library), since bucket-scoped tokens do not work with Cloudflare's REST API.

To run the pipeline locally from the same files, pull bronze (new or changed files only; each activity's newest file, as `<activity id>_ACTIVITY.fit` with its Garmin description next to it) and ingest from there:

```sh
python -m pipeline.bronze pull                       # into pipeline/output/bronze/
python -m pipeline.ingest pipeline/output/bronze/*_ACTIVITY.fit
make -C pipeline run-job JOB=garmin-sync             # fetch new rides in the cluster now
```

```sh
python -m pipeline.garmin_sync login                 # writes ~/.config/randosense/garmin/garmin_tokens.json
python -m pipeline.garmin_sync sync                  # R2 credentials from ~/.config/randosense/r2-bronze.env
python -m pipeline.garmin_sync sync --recheck        # download everything again and compare
```

## Silver: the derived bucket and `update`

`pipeline/update.py` brings silver up to date with bronze in one command: pull new ride files from bronze, ingest every ride (each step reruns only if its recorded inputs changed; setup is resolved again every time), and with `--derived` keep silver in the private R2 bucket `randosense-derived`. The cluster runs `update --derived` half-hourly (`deploy/README.md`); locally, plain `update` reads bronze and writes only under `pipeline/output/`.

```sh
python -m pipeline.update                    # local: bronze pull + ingest, local network and Valhalla
python -m pipeline.update --derived          # also pull silver first and push what changed (as the cluster does)
python -m pipeline.derived pull-silver       # copy the cluster's silver into pipeline/output/
```

`randosense-derived` holds everything rebuilt from bronze: `silver/<run>/` (run directories, as under `pipeline/output/`), `network/<version>/` (the segmentation, the OSM extract it was built from, its elevation profiles and the regions it covers), `network/CURRENT` (the network and tileset every job uses), `valhalla/<tileset>/` (Valhalla's tiles and config), and `regions/` (Geofabrik's region index and the regions rides need). Silver depends on the exact tileset and network, so both are built once on a computer and pushed (`pipeline.regions rebuild`, see "Map regions"); the cluster's Valhalla serves those very tiles with the same pinned image as `compose.yaml`, never rebuilding them. Valhalla identifies a tileset by its tile file's modification time, which `pull-valhalla` restores. Pushes and pulls move only files whose MD5 differs. In the cluster, the network is only downloaded when a ride needs new segment passes.

Silver is byte-identical locally and in the cluster (checked file by file, Dec 15). Log-scale values in `segment_passes.csv` are rounded to 9 decimals so the last-bit differences between macOS's and Linux's math libraries never reach the files.

## Contributor rides: `randosense-contrib`

Contributors' uploads live in their own private bucket, `randosense-contrib`, under `fit/<contributor id>/<ride id>/<sha256>.fit`, unchanged (the upload page writes them). It has no bucket lock, unlike bronze, so a contributor's rides can be deleted when they leave; the owner's rides never go there. A contributor ride's activity ID is `c<contributor id>-<ride id>` (`c2-20261221T150000Z`), so its run directory is `c2-20261221T150000Z-<content hash>` and no two riders' rides can share one; the owner's rides keep Garmin's numeric IDs, and their silver is unchanged. `pipeline.contrib.contributor_of` reads the contributor back from an activity ID, and `ride_setup` resolves each ride as that contributor (`randosense.contributor`), so it sees only their sensors and bikes.

```sh
python -m pipeline.contrib pull              # mirror the bucket into pipeline/output/contrib/ (removes rides it no longer has)
python -m pipeline.contrib forget 2          # offboarding: list everything stored for contributor 2's rides
python -m pipeline.contrib forget 2 --yes    # delete their uploads, their silver in randosense-derived, and local copies
```

`update` pulls the contributor bucket next to bronze and ingests both; `gold` keeps only runs of files still in their bucket, so a deleted ride leaves the maps on the next build even before its silver is gone. A contributor's ride is held until their privacy areas are marked ready, and without a database (no `ride_setup.json`) it is always held. After `forget`, remove the contributor with `setup.delete_contributor(id)`, take their area out of the privacy rules (and the cluster Secret), and take their email off the Access allowlist. Locally the bucket is read with `~/.config/randosense/r2-contrib.env` (Object Read & Write on `randosense-contrib` only, which `forget` needs); the cluster has a read-only token.

## Ingest (all steps)

`pipeline/ingest.py` runs silver → map matching → segment passes → ride setup for one or more FIT files, skipping steps whose recorded inputs still match (content hash, Valhalla tileset, network version, matched-records hash). The ride-setup step runs when a database is configured (`$RANDOSENSE_DATABASE_URL`, see Database) and is skipped otherwise. With Valhalla running and one network built:

```sh
python -m pipeline.ingest ciq/BikeSensor/fit/*.fit
```

Garmin's `<number>_ACTIVITY.fit` names give the activity ID `<number>`. The network defaults to the only one under `pipeline/output/network/` (or `--network` / `$RANDOSENSE_NETWORK`). Each activity is independent: failures are reported, the rest still run, and the exit code is 1 if any failed. Code changes are not detected; use `--force` to rerun every step. `--activity-id` and `--packets-csv` work with a single FIT file.

## Roughness map

`pipeline/heatmap.py` draws one HTML map from the segment passes of one or more runs (all on the same network version):

```sh
python -m pipeline.heatmap pipeline/output/<activity-id>-<hash> ... [--band total|low|high] -o pipeline/output/heatmap.html
```

Each segment is drawn per direction, offset to the right of travel, and coloured by Packet v1 vibration RMS scaled to the axle and normalized to 15 mph (24 km/h): both bands combined by default, or one band with `--band`. Rides recorded before Packet v1 add nothing to the map. Places where the IMU clipped at ±16 g are marked with dots, which the sidebar can hide. Each ride's values are first divided by its sensor's wheel motion ratio from `ride_setup.json` (a sensor 95 mm ahead of the axle on a 508 mm swing arm moves 0.813 of the axle's travel), so moving the mount along the arm does not change the map; rides without a known ratio are used as measured, and the page and command say how many. The model (`pipeline/roughness_model.py`, which states it as one equation) is a provisional stand-in for the gold model in `docs/DESIGN.md`, and the speed exponent is fitted from the given passes. Two terms cover the tires. Tire pressure on the sensor's axle (from `ride_setup.json`) joins the fit as `d · ln(psi / 60)` under the same rule the model page checks: at least 3 rides at each of 2 pressures, changed at least twice from one ride to the next (on the Dumont's rides through Dec 29, d = 0.27: about −5% at 50 psi and +4% at 70). And each *setup* (the hardware between road and sensor: the bike, the sensor's mount, and the wheel and tire on its axle, but not their pressure or the load) is fitted apart: passes are compared only with the same setup's passes over a segment, so a second bike riding the same roads faster and reading lower cannot pass for a speed effect, and each setup other than the one with the most passes gets a factor, the median difference between its passes and that setup's values over segments both have ridden in the same direction (at least 20). Values on the map are as the most-ridden setup reads them at 60 psi. A setup with fewer shared segments (a contributor riding elsewhere) has no factor yet and is used as measured, as every setup was before; a new bike of the owner's is better put on hold (`pipeline.setup hold`) until its rides share enough roads. One pressure coefficient is shared by every setup, though only setups ridden at several pressures inform it. It compares passes over the same segment in the same direction when at least 10 segments were ridden more than once that way, and otherwise uses a pooled fit. The two directions are kept apart: each is ridden on its own side of the road or trail, which can be rougher or smoother than the other (roots, potholes or broken edges on one side only), and on hills the climb reads higher than its speed explains, which pooling the directions would turn into a flatter speed exponent (0.74 instead of 0.94 on the rides through Dec 22). Temperature (the Edge's reading, averaged over each pass) joins the fit as a second term, normalized to 20 °C, once the passes come from at least 3 rides spanning 8 °C (with fewer, it is left out, since it would absorb any other difference between the days). The Edge starts each ride at the temperature it was kept at (a shed or a car can be several degrees off), so a ride's reading counts only once it has settled: from the first moment it stays within 1 °C for the next 15 minutes, and 30 minutes in at the latest (read from `silver_records.csv`). Passes before that stay on the map and are corrected with the settled reading, but are left out of the fit. A third term corrects for climbing effort: pedalling harder reads higher on the same road (on the power rides through Dec 22, about +15% per 100 W within a segment, likely chain tension through the drivetrain), and climbs take more power, so without it a climb reads rougher than its road. Each pass carries its segment's grade in the direction ridden, from `elevation.sqlite` beside the network (end to end over the segment). Grade is the same on every pass of a segment, so the coefficient comes from roads ridden both ways instead, once there are at least 50: the difference between the two directions against the difference in their grades, one line through the origin, after speed and temperature. Grades beyond 6% count as 6%. Without elevation profiles the term is left out. The effect depends on the bike's drivetrain, so a road's two directions are paired only within one setup, and each setup with 50 such roads of its own gets its own coefficient; the others use the shared one, fitted over every setup's roads (through Jan 1: the Dumont +3.9% per 1% of grade, the front-wheel-drive Cruz Q45 +2.5%, with its sensor on the undriven rear wheel). A segment's value is the median over its passes, each weighted by the share of the segment it covered, so a ride that turns off partway still counts, at reduced weight; the speed and temperature fit uses the same weights. Passes covering under 10% of a segment or with fewer than 3 moving points are left out. Segments that no pass covered at least half of are drawn dashed, since their value rests on short stretches. The colour classes are fixed in mg at the axle so maps stay comparable across rides. A toggle above the scale recolours the private map by passes per segment and direction instead (1, 2, 3–4, 5–9, 10–19, 20+, also fixed); roughness is the default, and the public page has only roughness, since it carries no pass counts. Each scale has a handle at either end that snaps to the class bounds; dragging them hides the segments outside the range (each view keeps its own range). Below, each class's share of all segments is drawn as a bar, muted when the class is filtered out; clicking a class shows only it. The page loads Leaflet and an Esri basemap from the web and embeds ride locations, so it stays under `pipeline/output/`.

### Public map

```sh
python -m pipeline.heatmap pipeline/output/<activity-id>-<hash> ... --public
```

writes `pipeline/output/public/index.html`, the only page meant for the web. Every segment that touches a privacy area or zone is left out before the page is built (not hidden in the browser), and the rest keep only their geometry, name, and normalized roughness: no timestamps, speeds, pass or ride counts, or impact markers. The rules come from `~/.config/randosense/privacy.json` (or `--privacy`, or `$RANDOSENSE_PRIVACY`), which stays outside the repo:

```json
{"areas": [{"south": 0.0, "west": 0.0, "north": 0.01, "east": 0.01}],
 "zones": [{"lat": 0.0, "lon": 0.0, "radius_m": 800}]}
```

`areas` are latitude/longitude rectangles; `zones` are circles. Prefer an area covering the whole neighbourhood, bounded by main roads: as rides accumulate, the gaps left by a circle outline it, and its centre gives the house away. The build refuses to run if the file is missing, malformed, or has neither.

Contributors' home areas go in the same file, each tagged with the contributor's id (never a name): `{"south": .., "west": .., "north": .., "east": .., "contributor": 2}`. Untagged rules are the owner's (contributor 1). Every area and zone applies to every rider's rides, so a friend riding past the owner's house never reveals it, and the other way round; the tag only says which rules to remove when a contributor leaves. Two checks keep a new contributor's home off the map: `pipeline.ride_setup` holds their rides until `setup.set_privacy_ready` marks their areas ready, and the public build refuses to run if a ride it would use belongs to a contributor with no area or zone of their own (the file, or the cluster Secret `randosense-privacy` made from it, lagging behind that mark). Update the file and the Secret first, then mark the contributor ready.

`python -m pipeline.publish` uploads `pipeline/output/public/` to the R2 bucket the site is served from, skipping files whose content is already there (an R2 token limited to `randosense-web`, from `~/.config/randosense/r2-web.env`; `--dry-run` to check). The cluster's map job publishes automatically (below); pause it first (`make -C pipeline pause-map`, then `resume-map`) when publishing by hand. It refuses any page not built with `--public`. Photos for the project page (JPEG) go in the same directory and are published the same way, never uploaded to the bucket by hand: phone photos record where they were taken, so publish strips all metadata (EXIF with GPS, XMP, appended previews) and refuses a photo if any remains. The map page also takes `?embed`, which hides the sidebar and zoom buttons for the preview on the portfolio's RandoSense page. Hosting is described in `deploy/README.md`.

## Gold: maps built from silver

`pipeline/gold.py` builds the private map, the public page, and the model page from each ride's current run (the run built from the ride's newest bronze file), and with `--publish` publishes the public pages. It fingerprints its inputs (segment passes, setups, clipped-impact records, network version, the model and page code, the privacy rules) and rebuilds only when one changed. The cluster runs `gold --derived --publish` half-hourly, ten minutes after `update`: gold is kept in `randosense-derived` under `gold/` (`heatmap.html`, `public/index.html`, `public/model.html`, `manifest.json`), and the manifest is written after publishing, so a failed publish is retried.

Per rider: once more than one rider has rides on the map, the private map links to a private map for each (`gold/contributors/c<id>.html`), and each contributor other than the owner gets their own map, built like the public page (every privacy area removed, whoever's it is; aggregates only): `pipeline/output/contributor-maps/<id>/index.html`. Every per-rider map keeps the speed and temperature fit from all riders' rides. With `--contributor-maps` (the cluster) the contributors' own maps go to `randosense-contrib` as `maps/<id>/index.html`, where the contributor page shows them; a contributor with no rides left loses theirs.

The model page (`pipeline/model_page.py`, served at `/randosense/model.html`) shows the data gathered (riders, as a count only; bikes and setups, also counts; rides on the map, miles ridden with sensor readings, miles of unique surface mapped, each segment counted once whichever way and however often it was ridden) and what the current fit says: the speed exponent b and temperature coefficient c, each with the range it moves over when any one ride is left out (passes from one ride share that day's conditions, so a per-pass standard error would overstate the certainty), the binned passes behind b, one point per hour of each ride behind c (temperature changes along a ride as well as between days, so a long ride counts several times, while the leave-one-out ranges still drop whole rides), and the rides and passes at each tire pressure on the sensor's axle. Temperature has three outcomes: a clear effect (leaving out any one ride keeps its sign, and it moves readings across the temperatures ridden by more than whole rides differ from the line), no meaningful effect (otherwise, when leaving out any one ride keeps it within ±3% per 10 °C, a threshold chosen before looking, over hourly points spanning at least 15 °C from at least 5 rides; conventional wisdom says colder tires ride harsher, so a tight bound near zero is worth reporting), or no clear effect yet. Pressure is tested once there are at least 3 rides at each of 2 pressures: the fit is redone with a pressure term (passes over segments ridden at more than one pressure), and the tile reports an effect only when the pressures alternated in time (at least 2 changes from one ride to the next among the pressures compared, so pressure is not simply before versus after), leaving out any one ride keeps its sign, the effect between the lowest and highest pressure is larger than the spread between rides left after the fit, and it still holds with a steady drift over time (days since the first ride) fitted alongside it: leaving out any one ride, the same sign and larger than that spread, so readings that sank while the later rides happened to be at the lower pressure don't pass for a pressure effect. Until then it says what is missing, with the best estimate so far. Findings come in two groups: those for every setup (speed, temperature, tire pressure) and those by setup, one tile each, the most-ridden first: its rides and pressures, its climbing term (its own, with a leave-one-out range, once it has 50 roads of its own ridden both ways, else the value over all setups) and how it reads against the most-ridden setup on the same roads. The owner's setups are named by bike; other riders' are not ("Another rider's bike"). It holds only aggregates (no locations, times, or activity IDs), so the same page serves both sides; `?embed` shows only the headline numbers, for the project page's preview.

### Dips review map

When elevation profiles sit beside the network (`elevation.sqlite`, pushed to the derived bucket with `push-network`), gold also builds `gold/dips.html` (`pipeline/dips.py`): a private map of the profile's dips that the owner's rides passed within 15 m, with those rides drawn over imagery. Contributors' rides are not used. Each crossing is checked against the barometer: the lowest reading within 15 m of the dip against the highest within 40 m on each side (at least two records each side).

- **Fix in OSM**: the barometer shows at most 30% of the DEM's dip, so the road stayed level where the DEM drops: OSM is likely missing a bridge, or a tagged bridge is drawn short (the popup says when one is within 30 m). *Fairly confident* with two or more crossings agreeing.
- **Real dip**: the barometer shows at least 60% of it.
- **Unclear**: in between, or no crossing with records on both sides.

Each popup charts the DEM, the profile the model uses, and the barometer on every crossing, with a link to the OSM way. The barometer lags, so check a fix on the imagery before editing OSM. A fix reaches the profiles when the network is rebuilt from a newer extract (a new network version, which rematches every ride), so collect fixes and rebuild rarely. When rides reach new DEM tiles, rebuild the profiles (`pipeline.elevation build`) and push them with the network.

### Calibration rides

`pipeline/calibration.py` writes the private `gold/calibration.html`: every owner ride with power, judged as a calibration ride for rolling resistance (Crr) and drag area (CdA). Each ride is cut into 60 s stretches without braking; on each, the energy put in (power at 97.5% drivetrain efficiency) equals rolling, drag, climbing (from the elevation profiles) and kinetic energy, and a least-squares fit over the stretches gives Crr and CdA, with a bootstrap range. The two are told apart only by speed: at one steady speed they trade off, so a ride is a candidate only if it has at least 15 stretches, a CdA range under 0.12 m², physical values, and wind ruled out: at least half its distance ridden both ways (which cancels a steady wind), or Garmin's report at most 3 m/s, about 7 mph (the report is in the account's units, mph). A ride that counts as calm only by the report must also fit CdA within 0.06 m² in still air, in the wind that best fits the ride and in the station's wind: ridden one way, a breeze the station calls calm can move CdA more than the fit's own range (the Jan 1 Cruz Q45 ride: 0.22–0.31 m² between them, with 22% of it both ways). The page shows CdA under each. A candidate becomes ready once the garage has a total mass for the ride. Air density comes from each record's road elevation (standard atmosphere, dry air) and the Edge's temperature, with the readings from before the Edge settled to the outside air replaced by its settled value (the roughness model's rule); the page shows each ride's mean density and temperature beside Garmin's station temperature. The Edge has read 2–5 °C warmer than the station, which would put CdA about 1.5% high.

`pipeline/energy.py` estimates what roughness costs in power. In the same stretch balance it lets rolling resistance grow with the mapped roughness under each stretch, `Crr = Crr_ride + s · R`, with one baseline per ride (which absorbs pressure and tire temperature) and `R` in g at the axle and reference conditions, taken from *other* rides' passes over the same segments (pedalling harder raises a ride's own readings, so its own passes would make the fit circular). Each ride's air speed uses the steady wind that best explains it; `s` barely depends on how Crr and CdA split. Costs are measured against a smooth reference road, the smoothest 10% of segments, not against zero: a segment's extra force is `m·g·s·(R − R_ref)` newtons, which is joules per metre at any speed. The fit is per bike (owner rides with power and a total mass; the bike with the most stretches is shown), with a 90% range from resampling whole rides. `gold` writes it to `gold/energy.json` and adds a **Power** view to the private map: each segment's extra watts at 12 mph, and each ride's extra kJ and its share of the work put in. The public page never carries it. Run on its own: `python -m pipeline.energy pipeline/output/<run dirs>` (or `python -m pipeline.heatmap ... --energy pipeline/output/gold/energy.json`).

The plan for one: a smooth flat stretch, out and back, laps at two clearly different steady speeds (as slow and as fast as can be held for a few minutes each), on a calm day.

```sh
python -m pipeline.gold                        # local: pipeline/output/gold/heatmap.html, public/index.html and model.html
python -m pipeline.derived pull-gold           # the cluster's private map, into pipeline/output/gold/
make -C pipeline run-job JOB=gold              # rebuild and publish in the cluster now
```

## Database

Setup tracking (bikes, wheels, tires, sensors, and how they were put together over time) lives in the `randosense-db` Postgres cluster (`deploy/README.md`). The schema is in `pipeline/db/migrations/`, numbered SQL files applied in order by:

```sh
export RANDOSENSE_DATABASE_URL="$(kubectl get secret -n default randosense-db-app -o jsonpath='{.data.uri}' \
  | base64 -d | sed -E 's#@randosense-db-rw[^:/]*:#@192.168.0.132:#')?sslmode=require"
python -m pipeline.db.migrate --status
python -m pipeline.db.migrate
```

Each migration is recorded with its checksum; an applied file is never edited, and the runner refuses to continue if one was. Run migrations as the app user (`randosense`), which owns every object, so the nightly `pg_dump` can read them all.

Change setups through the SQL functions in `setup` (`set_pressure`, `mount_tire`, `mount_wheel`, `install_sensor`, `set_firmware`, `set_suspension`, `set_load`, ...): each ends the current record and starts the next in one transaction, and they only append. The exception is `backfill_load`, for a total mass weighed later that also held earlier: it fills only the gap before the next recorded mass, and refuses a moment that already has one. `setup.resolve_setup(bike, at)` returns a bike's whole setup at a moment as JSON, and `setup.sensor_bike_at(sensor, at)` which bike a sensor was on.

`python -m pipeline.setup` is the command line for them (same connection settings; `--at` takes an ISO time, local if it has no zone, default now):

```sh
python -m pipeline.setup show dumont
python -m pipeline.setup pressure dumont 60                  # every tire on the bike
python -m pipeline.setup pressure dumont front=55 rear=60    # front covers both trike fronts
python -m pipeline.setup mount-wheel "aeolus rear" dumont rear --at 2026-12-20T08:00
python -m pipeline.setup install-sensor xiao-1 dumont --location "rear swing arm" --method "removable clamp" \
    --axle rear --axle-mm 95 --attached-to wheel-side
python -m pipeline.setup wheel-suspension dumont rear swing-arm --pivot-mm 380 --at 2026-12-10T00:00
python -m pipeline.setup backfill-load dumont 116.07 --at 2026-12-20T13:00   # a mass weighed later, for earlier rides
python -m pipeline.setup correct-placement xiao-1 --axle rear --axle-mm 51 --attached-to wheel-side --at 2026-12-10T14:00
```

Sensor placement is measured from one axle (`--axle`), horizontally, **positive toward the front of the bike**: a sensor on a rear swing arm ahead of the axle is positive, one on a front fork leg behind the front axle is negative. `--attached-to` says whether it moves with the wheel (`wheel-side`: swing arm, fork leg, dropout) or rides on the frame. Each wheel position records its suspension: `none`, `inline` (the shock is in line with the axle, so a wheel-side sensor moves with the wheel), or `swing-arm` with the pivot's horizontal offset from the axle in the same convention. `resolve_setup` derives `sprung` (frame-mounted on a suspended wheel) and `wheel_motion_ratio`, the share of the axle's vertical travel the sensor sees (1 for inline, `1 − offset / pivot` on a swing arm, unknown until the pivot is measured). `correct-placement` and `correct-suspension` fix the record in effect at `--at` without splitting its history, for measurements taken after the fact.

`pipeline/ride_setup.py` (also run by `ingest`) ties each ride to its setup and writes `ride_setup.json` into the run directory: the sensor (the only one in the database, or `--sensor`), the bike (`--bike`, else the bike linked to the activity's Garmin gear, read from the bronze description beside the FIT file, else where that sensor was installed at the ride's start), the resolved setup, and its SHA-256 fingerprint. With the gear, the sensor is taken to be on that bike at the mount last recorded there, so moving the one sensor between bikes needs no record; record `install-sensor` only for a new mount on a bike. Link a bike to its gear with `python -m pipeline.setup gear <bike> <uuid>`, or `--name "<Garmin gear name>"` to match rides by name until the UUID is known. Rides on identical setups share a fingerprint; correcting setup history changes the fingerprint of exactly the rides it affects. A ride is **held** when its gear is linked to no bike, the sensor has no mount recorded on its bike, the sensor was not installed at its start (rides without gear: bench and hand-carried tests), or `--bike` disagrees with the installation; the map leaves held rides out. `python -m pipeline.setup hold <bike> "<reason>"` holds every ride on a bike (a new bike, until its effect on the model is checked locally) while still recording its setup, so its rides stay in silver for analysis; `release <bike>` puts them back on the next update.

```sh
python -m pipeline.ride_setup pipeline/output/<activity-id>-<hash> ...
```

### Contributors

Friends who ride with a randoSense sensor are contributors (migration `0005_contributors`). Contributor 1 is the owner, who owns everything recorded before them. Every bike, wheel, tire and sensor belongs to one contributor, and names are unique per contributor, so two riders can both have a bike called `dumont`.

- Each session **acts for one contributor**: `SET randosense.contributor = '<id>'`. Without it a session acts for the owner, so the command line, the garage page and the pipeline work as before. The name-based functions (`set_pressure`, `resolve_setup`, `sensor_bike_at`, ...) find things among the acting contributor's only, so they can never connect one rider's tire to another rider's wheel.
- Row-level security limits every role but the owner (the app user) to the acting contributor's rows. The contributor page's role, `randosense_contributor`, must set the contributor before anything works; it sets it from the verified Access token, so the database trusts the page for who is signed in and limits it to that one rider. It reads its rows, adds bikes, wheels and tires (`add_bike`, `add_wheel`, `add_tire`), and calls the change functions, including suspension geometry and sensor placement; it never sees `setup.contributors`.
- The owner adds each sensor for its contributor (`SET randosense.contributor` then `INSERT INTO setup.sensors`), and onboards contributors through `setup.add_contributor(email)` and `setup.set_privacy_ready(id)` (the garage role may call both). Emails are stored lowercase and only in `setup.contributors`; the pipeline role can read `privacy_ready_at` but not the email. `setup.delete_contributor(id)` removes a contributor and their whole setup history (owner only, not contributor 1); their ride files are deleted from storage separately.

Onboarding and offboarding, step by step: `docs/contributors.md`.

`python -m pipeline.setup --help` lists every command (`add`, `mount-tire`, `remove-sensor`, `firmware`, `suspension`, `load`, ...).

### Garage page

`pipeline/garage/` is a phone-sized page at `hunterandmarykate.org/randosense/garage/` for the changes made at the bike: record tire pressures and the total mass as ridden (rider, bike and what is usually carried, in lb or kg; the power analysis uses it) in one step, from a form filled with the current values, so a check before a ride is one tap (they stay separate records with their own histories, saved together at one moment; a blank mass keeps the current one); remove the sensor and reinstall it with the same mount; and mount a spare tire or wheel. It shows each bike's current setup and the latest changes. Changes are recorded at the moment they are sent; backdate with the command line.

- Plain HTML forms, no JavaScript. FastAPI, with its own `pipeline/garage/requirements.txt`.
- Behind Cloudflare Access, and the app checks the Access token itself (signature, audience, issuer, expiry, allowed email): requests that reach the cluster without going through Access get 403. Form posts must come from the same origin.
- It connects as `randosense_garage`, which can read the setup tables and call the change functions, nothing else (migration `0002_garage_role`).

Run it locally against a test database, without the Access check (it then listens on 127.0.0.1 only):

```sh
pip install -r pipeline/garage/requirements.txt
RANDOSENSE_DATABASE_URL=... python -m pipeline.garage --dev-no-auth   # http://127.0.0.1:8080/randosense/garage/
```

Image and deployment: `make -C pipeline/garage release TAG=x.y.z`, then `deploy/README.md`.

### Contributor page

`pipeline/contribute/` is where contributors upload their rides, at `hunterandmarykate.org/randosense/contribute/`: drop the original FIT file (or the ZIP that Garmin Connect's "Export Original" downloads), see the rides uploaded, delete one. Uploads go to `randosense-contrib` ("Contributor rides" above); `update` picks them up on its next run, and a deleted ride's silver goes on the run after.

- Its own Cloudflare Access application, and the app checks the token itself (`pipeline/access.py`, shared with the garage; each application's audience tag means neither page accepts the other's token). Who may use it is `setup.contributors`: the verified email is looked up with `setup.contributor_for_email`, and an email with no row gets a "not set up yet" page. Logs and storage carry the contributor ID, never the email. The owner signs in to a page with nothing to upload (the owner's rides come from Garmin).
- A file is stored only if it is a whole, intact FIT activity (length and CRC checked) whose records carry `randoSense_*` developer fields; anything else is refused and never stored. Up to 10 files per upload, 50 MB each, 20 stored per contributor in any 24 hours. A ride's ID is its FIT creation time (`20261221T150000Z`), so the same ride uploaded again lands on the same ride and the newest file wins.
- **Map** (`/map/`): the contributor's own map from gold (above), framed by the page and served sandboxed (its scripts run in an opaque origin) with only the map's own sources allowed. Nothing until a ride of theirs has been processed.
- **Bike setup** (`/setup/`): a contributor adds their bike, its wheels (with bead seat diameter), tires (model, width, casing, pressure), how each wheel is suspended (none, swing arm with its pivot distance, or inline), and installs their sensor with its placement; then records pressures and removes or reinstalls the sensor. A checklist shows what is left. Additions take a "since" date (the start of that day, America/Chicago), so rides uploaded before the setup was entered resolve to it; pressure checks and removals are recorded at the moment they are sent. The owner still adds each contributor's sensor (`SET randosense.contributor`, then `INSERT INTO setup.sensors`).
- It connects as `randosense_contributor`, acting for the signed-in contributor (`randosense.contributor`, set from the verified token), so row-level security limits every read and change to their own rows; all changes go through the `setup.*` functions (`pipeline/setup_store.py`, shared with the garage). Plain HTML forms, no JavaScript; posts must come from the same origin.

Run it locally as a contributor, with no Access check (127.0.0.1 only) and uploads kept in a directory:

```sh
pip install -r pipeline/contribute/requirements.txt
python -m pipeline.contribute --dev-contributor 2 --dev-bucket /tmp/contrib   # http://127.0.0.1:8080/randosense/contribute/
```

Image and deployment: `make -C pipeline/contribute release TAG=x.y.z`, then `deploy/README.md`.

## Tests

```sh
python -m unittest discover -s pipeline/tests -v
```

The garage tests need `pipeline/garage/requirements.txt`. The database tests run only when `RANDOSENSE_TEST_DATABASE_URL` points at a throwaway server where they may create and drop databases:

```sh
docker run -d --name rs-testdb -p 55432:5432 -e POSTGRES_PASSWORD=test postgres:17-alpine
RANDOSENSE_TEST_DATABASE_URL=postgresql://postgres:test@localhost:55432/postgres \
  python -m unittest discover -s pipeline/tests -v
```

They create the `randosense_garage`, `randosense_pipeline` and `randosense_contributor` roles on that server if they are missing (in the cluster they are managed roles).

The shared machine-readable Packet v1 vectors are in `test-vectors/packet-v1.csv`.
