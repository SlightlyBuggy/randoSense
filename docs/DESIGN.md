# Ride Sensor — Design Summary

## Purpose

A DIY sensor that measures **road vibration (roughness)** and, later, **apparent wind** while riding, records it into the Garmin FIT file alongside normal ride data, and feeds a pipeline that produces:

1. A **normalized, per-segment road roughness** dataset (independent of speed and bike setup)
2. A **roughness heat map**
3. Inputs for a **high-fidelity cycling energy/speed model**, including choosing which direction to ride a loop based on forecast wind

Personal hobby project; single developer. Hardware is tested manually by the developer.

## System overview

```
XIAO nRF52840 Sense ──BLE notify (target 1 Hz)──▶ Garmin Edge 1050 (Connect IQ data field)
  (IMU, later wind)                                 │ writes FIT developer fields
                                            ▼
                                  Garmin Connect (persistence, timestamps)
                                            │ polled
                                            ▼
                                  Pipeline on home Kubernetes cluster
                                  bronze → silver → gold → heat map / models
```

Key principle: **Garmin does time alignment and persistence.** Sensor values land in the same FIT records as GPS, speed, HR, power. No separate logger or clock sync.

### Current prototype vs intended design

The repository currently contains a working prototype that differs from the design above in these ways:

- The firmware uses Zephyr / nRF Connect SDK 3.4.3; Arduino with the Seeed nRF52 core and Adafruit Bluefruit remains the design target.
- The device is named `randoSense` (not `RideSensor`); identifiers are in `docs/packet-spec.md`.
- The firmware sends Packet v1 at 1 Hz with two vibration bands computed from all three axes, not vertically weighted; wind fields are always invalid.
- Rides recorded before Packet v1 carry a single `randoSense_vibration_rms_mg` field (FIT files from the earlier synthetic firmware are test data only).

## Repo layout

```
firmware/     XIAO nRF52840 firmware
ciq/          Connect IQ projects; one field project per subdirectory
pipeline/     Python ingest, processing, modeling
docs/
  DESIGN.md        this file
  packet-spec.md   BLE packet contract (single source of truth)
test-vectors/      shared example packets + expected decoded values
```

## Component 1: Firmware (`firmware/`)

- **Board:** Seeed Studio XIAO nRF52840 Sense
- **Design target toolchain:** Arduino IDE / arduino-cli, **Seeed nRF52 (non-mbed) core**, Adafruit **Bluefruit** BLE library. The current prototype uses Zephyr / nRF Connect SDK 3.4.3.
- **IMU:** onboard LSM6DS3TR-C, configured at **±16 g** (mounted near the axle, so hits are large)
- **Sampling:** several hundred Hz up to ~1 kHz; compute on-device, never stream raw samples over BLE
- **Per-second output:** RMS acceleration in frequency bands (see packet spec), vertical axis weighted most heavily (road input is mostly vertical; drivetrain noise is mostly lateral/fore-aft)
- **BLE role:** peripheral / GATT server
  - One custom service, one characteristic, properties READ + NOTIFY
  - Notify **one packed packet per second** (layout in `docs/packet-spec.md`)
  - Advertise the 128-bit service UUID; put the device name in the scan response (both don't fit in the advertising packet)
  - Restart advertising on disconnect
- **Future (Phase 7):** also act as BLE **central** to a Calypso ultrasonic anemometer (dual-role) and relay wind values in the same packet
- **Alternative wind (Phase 6):** Sensirion SDP810/SDP31 differential-pressure sensor + pitot on I2C (D4 SDA / D5 SCL), headwind component only
- **Power:**
  - 1S 3.7 V LiPo, 400–500 mAh, with protection circuit, JST-PH pigtail soldered to the BAT pads
  - Inline slide switch (SS12D00G3) on battery +; **switch must be ON to charge**
  - Charging via USB-C through the onboard BQ25101; set **100 mA** charge current in code (default 50 mA)
  - Read Seeed's "battery charging considerations" wiki before writing battery-voltage code (pin-handling hazard)
- **Constraints:** data is **little-endian**; no dynamic allocation in the sampling loop; Serial logging of connect/disconnect and each sent packet for debugging

## Component 2: Connect IQ data field (`ciq/`)

- **Target device:** Garmin **Edge 1050**; **minimum API level 3.1** (BLE)
- **App type:** Data Field (simple template now; complex template later if multiple live values are displayed)
- **Permissions:** `FitContributor`, `BluetoothLowEnergy`
- **BLE sequence (central):**
  1. `registerProfile()` with service UUID, characteristic UUID, CCCD
  2. `setDelegate()`, then `setScanState(SCAN_STATE_SCANNING)`
  3. `onScanResults()`: match on advertised service UUID → stop scan → `pairDevice()`
  4. `onConnectedStateChanged()`: get service → characteristic → CCCD → write `[0x01, 0x00]`
  5. `onCharacteristicChanged()`: decode packet, store latest values
  6. On disconnect: resume scanning automatically
- **Rule: only one BLE request in flight at a time.** Wait for the callback before issuing the next.
- **FIT output:**
  - Per-second `MESG_TYPE_RECORD` developer fields for every packet value (real units, converted from scaled integers)
  - `MESG_TYPE_LAP` and `MESG_TYPE_SESSION` fields for averages/max (appear in Garmin Connect summaries)
  - Averages accumulate **only while the timer is running** (`info.timerState`); lap accumulators reset in `onTimerLap()`
- **Display:** `compute()` returns one value for display (e.g., rolling 30 s vibration RMS); all fields are recorded regardless of what is shown
- **Memory is tight:** no large arrays, avoid string building in `compute()`; ring buffers only
- **Must be placed in one slot on any data screen** of the activity profile to run
- **Debug:** `System.println()` → `GARMIN/APPS/LOGS/<APPNAME>.TXT` (create the empty file first); crashes in `CIQ_LOG.YML`; show connection state on screen
- **Deploy:** "Monkey C: Build for Device" → copy `.prg` to `GARMIN/APPS` via OpenMTP (Mac). Fallback: private beta app via Connect IQ Store.
- Simulator BLE via nRF52840 dongle is **not used** (known simulator connection-callback bug); test BLE on the Edge directly.

## Mounting

- **First bike: Catrike Dumont trike** (ridden often → fast data collection)
- Dumont has front and rear suspension → sensor must be **unsprung**
- **Chosen location: rear swing arm near the axle.** Rigid printed ASA clamp (no zip ties/foam), sealed enclosure, strain relief on all leads, secured LiPo
- Expect drivetrain noise (chain slap, derailleur, freehub); validate with coasting vs pedaling runs
- Later: Cruzbike Q45. Roughness is **not comparable across bikes** without the setup factor (see model)
- Mount position matters even on one bike: moving the sensor from ~2 in to ~3.75 in forward of the rear axle (Dec 2026, new removable mount) lowered readings by roughly 5–15% at equal speed. Record every mount change as a new setup (see below).

## Setup tracking and device identity (planned)

The setup factor `k_b` in the gold model can only be estimated if every ride is tied to the setup it was ridden on and the sensor that measured it. None of this exists yet; today setups live in notes. Setups, wheels, and sensors move between bikes over time, so this is relational data with time ranges, kept in Postgres.

- **What to record.** Record more than the model uses; entries cost almost nothing.
  - Sensor installation (changes what the sensor reports): mount location and method, orientation, sensor hardware, and firmware version. The firmware version must change whenever processing changes (sample rate, band edges, filters).
  - Wheels and vehicle (change how much road vibration reaches the sensor): wheel size (ETRTO) and rim internal width per wheel; tire model, measured mounted width, and tubes/tubeless/inserts; tire pressure per tire; suspension settings; total mass and cargo.
  - Per ride, not in the setup: temperature (already recorded by the Edge), wet or dry (weather API), and pressure overrides parsed from the activity description, e.g. `psi 55/58`.
- **Database: its own CloudNativePG cluster, `randosense-db`,** separate from the rain barrel database so upgrades, restores and outages stay independent. PostGIS image (the heat map and gold model will need it), 2 instances on different nodes, reachable from the LAN through a MetalLB address while the pipeline runs on a laptop. Backups go to a private R2 bucket with its own read/write key: continuous WAL archiving plus scheduled base backups (point-in-time restore), and a nightly `pg_dump` that is easy to inspect. Setup history is the one piece of state that cannot be rebuilt from bronze, so a backup counts only once a test restore has succeeded.
- **Schema:**
  - Things: `bikes`, `wheels`, `tires`, `sensors` (hardware ID, firmware version).
  - Time-ranged records: `wheel_on_bike`, `tire_on_wheel`, `sensor_install` (sensor, bike, mount location and method, placement, orientation), `wheel_suspension` (per bike and wheel position: none, inline, or swing arm with its pivot offset), `tire_pressure`, `suspension_setting`. Each stores plain `valid_from` / `valid_to` (null = current) and a generated `tstzrange` column; exclusion constraints on the range (`btree_gist`) make impossible states unstorable, such as two tires on one wheel or one sensor on two bikes at the same time. Wheels and sensors move between bikes without copying details.
  - All changes go through SQL functions that close the current record and open the next in one transaction (`set_pressure`, `swap_wheel`, `move_sensor`, ...), so the CLI, the phone page, and any admin tool share one set of rules.
  - `resolve_setup(bike, at)` returns the complete setup at a moment as JSON, including the derived `sprung` and `wheel_motion_ratio` of each sensor.
  - Placement: the axle the sensor is measured from, its horizontal offset (positive toward the front of the bike), and whether it is attached on the wheel side or to the frame. The motion ratio scales readings between mount positions on a swing arm (the sensor sees `1 − offset / pivot` of the axle's travel), which is what the Dec 2026 mount move changed.
  - Migrations are numbered SQL files in git applied by a small runner. Exclusion constraints, range columns, and functions are raw SQL anyway, which Alembic's autogenerate does not understand.
- **Linking rides to setups:**
  - The bike comes from the activity's **Garmin Connect gear**, so Garmin peripherals and sensors can move between bikes freely. The Garmin Connect API is needed anyway to poll for new rides (Stage 1); it is unofficial and has broken before, so a ride whose gear cannot be fetched waits and is retried rather than guessed.
  - The sensor comes from the hardware ID in the FIT file (see device information below); until the firmware reports it, the pipeline assumes the one sensor that exists.
  - The installation is the sensor's latest `sensor_install` on the gear's bike at or before the ride's start (`resolve_ride_setup`): each bike keeps its own mount, and a sensor moved back and forth between bikes needs no record, since a ride with readings on a bike's gear had the sensor on that bike (decided Dec 2026, with one sensor shared by two bikes). Only a new mount on a bike is recorded. A ride is held when its gear is linked to no bike or the sensor has no mount on that bike yet. A wrong gear (Garmin applies a default gear per activity type) is fixed in Garmin Connect: the sync fetches gear again for two weeks after a ride. Bikes link to gear by UUID, or by its Garmin name until the UUID is known; rides without gear (contributors' uploads) use the install in effect at the start.
  - The setup is resolved once per ride, at its start. Its fingerprint (a hash of the resolved setup) is stored with the ride's processed data, so editing history after the fact ("I swapped tires last Tuesday") reprocesses exactly the rides it affects, through the same up-to-date checks `pipeline.ingest` already uses.
- **What the model uses:** the setup factor `k_b` keys on the hardware only (sensor installation, wheels and tires, suspension). Pressure and temperature are separate terms, so pumping to 58 instead of 60 psi does not create a new setup. With few setups, start with the per-setup factor; fit a pressure term once rides deliberately cover several pressures on the same route (e.g. 50, 55, and 60 psi).
- **Data entry, in order of need:**
  1. A CLI calling the SQL functions, e.g. `python -m pipeline.setup pressure dumont 60 60`.
  2. A small phone page (`pipeline/garage`, FastAPI with plain HTML forms) for frequent changes: a current-setup card per bike, and pressure check, remove and reinstall the sensor, and mount tire or wheel actions. Since pressure is reset to the same value before every ride, the form starts at the current values and "same as last time" is one tap. Deployed as one more pod at `/randosense/garage/`.
  3. A generic admin tool (Directus or NocoDB) only if rare edits outgrow the CLI. Both add their own tables to the database and another service to expose.
- **Access:** the phone page edits data, so it sits behind Cloudflare Access (the domain is already proxied through Cloudflare). The app also verifies the Access JWT (`Cf-Access-Jwt-Assertion`) itself: the router forwards 80/443 straight to Traefik, so a request to the home IP would otherwise bypass Access. Its database role (`randosense_garage`) may read the setup tables and call the change functions, which run as their owner; it cannot write tables directly.
- **Build order:** database cluster and backups with a test restore → schema and functions (tests against a throwaway Postgres in Docker) → CLI and backfill of the rides so far → setup resolution and fingerprints in the pipeline → phone page behind Access → firmware device information, so rides identify their sensor.
- **Firmware: self-reported installation direction.** At rest the accelerometer sees only gravity, so the sensor can work out which of its axes points down and report its mounting orientation. This lets the pipeline confirm the setup's recorded orientation, notice when a mount has rotated or slipped, and later weight the vertical axis (see Component 1) without a fixed assumption about how the board is mounted.
- **Firmware: device information.** Report the firmware version, the board's unique ID (the nRF52840's factory-programmed 64-bit device ID), and the battery state of charge. State of charge can only be estimated from the LiPo voltage (read through the XIAO's battery divider; see the pin-handling warning under Power), so report the voltage and treat the percentage as approximate; also report whether it is charging, if the charger status pin allows. Leaning toward the standard BLE Device Information (0x180A) and Battery (0x180F) services, read once at connect rather than added to the 1 Hz packet. The Connect IQ field writes them as session-level developer fields, so every FIT file records which sensor and firmware produced it. Document the transport in `docs/packet-spec.md`, which remains the only definition of the BLE contract.

## Component 3: Pipeline (`pipeline/`)

Runs on the home k3s cluster (3 nodes, managed in the `homelab` helmfile). Develop locally first against a Docker Compose stack that mirrors the cluster services.

### Deployment architecture

- **Every job also runs locally, the same way.** A cluster job is a `python -m pipeline.<step>` command in the pipeline image, with a schedule and credentials around it and no code of its own. Locally, the same command starts from bronze (`pipeline.bronze pull`; the Garmin session lives only in the cluster) and writes to `pipeline/output/` by default; writing silver, gold, or the published map to the cloud is opt-in and set by the cluster. Every step records the hashes of its inputs, so local and cluster outputs from the same rides can be compared directly, provided both use the same OSM extract and Valhalla tiles. Only one side publishes the public map at a time: pause the cluster's map job while publishing by hand. `make -C pipeline run-job JOB=<job>` starts a cluster job immediately.
- **Batch work runs as Kubernetes CronJobs/Jobs, not long-running services.** Ingest, map matching, and model refits are per-activity or periodic. Start with CronJobs, as in the rain barrel chart; adopt Airflow only if stage dependencies become hard to manage with CronJobs.
- **Long-running services** are only those that answer requests: Valhalla, and the public map page (`randosense-map`: nginx serving files pulled from the private R2 bucket `randosense-web`, see `deploy/README.md`); the tile server later.
- **Database:** CloudNativePG cluster with a PostGIS image, 2 instances with required pod anti-affinity, backed up to GCS with barman (same pattern as the rain barrel chart). Silver records, segment passes, setups, and model outputs live here. Replicas protect against node loss, not data loss, so scheduled backups must be verified working (the rain barrel chart's scheduled backups currently are not).
- **Persistence: Cloudflare R2** (S3-compatible, 10 GB free, no egress fees, Cloudflare already used for DNS). Database backups already go there.
- **Bronze (decided, Dec 2026):** the private bucket `randosense-bronze`, filled by `pipeline.garmin_sync` every 30 minutes: `fit/<activity id>/<sha256>.fit`, the original files, unchanged and made permanent by an R2 bucket lock; `activities/<activity id>.json`, Garmin's summary and gear. Raw ride files are irreplaceable and the nodes use node-local storage over Wi-Fi; Garmin Connect keeps a second copy. Each job's R2 token is scoped to its bucket.
- **Silver (decided, Dec 2026):** the private bucket `randosense-derived`, kept current by `pipeline.update --derived` (a CronJob a quarter hour after each sync): `silver/<run>/` mirrors the local run directories, next to the network and the Valhalla tiles silver is built with. Local and cluster silver are byte-identical.
- **Gold (decided, Dec 2026):** `gold/` in `randosense-derived`: the private map, the public page, and a manifest fingerprinting what they were built from. `pipeline.gold --derived --publish` rebuilds them a quarter hour after each update only when an input changed, and publishes the public page to `randosense-web`.
- **Database backups** must keep continuous WAL archiving enabled and set a `retentionPolicy`; do not copy the rain barrel chart's `skipWalArchiving` annotation. Verify backups with a test restore.
- **Valhalla:** stateless Deployment, 1 replica. Routing tiles are built once on a computer, pushed to `randosense-derived`, and pulled by each pod at startup (local-path volumes cannot be shared across nodes); never rebuilt in the cluster, so local and cluster map matching use the same tileset.
- **Configuration:** pipeline code reads the Valhalla URL, database DSN, and raw-file storage location from environment variables, so the same code runs under Docker Compose and as cluster Jobs.
- **Helm chart** lives in this repo under `helm/` (like `personalSite`) and is referenced from the `homelab` helmfile.
- **OSM extract:** Geofabrik Kansas and Missouri, merged (Dec 2026: a ride on the Blue River trail ran off the Kansas-only map about 2.5 km into Missouri). Whole states, not a metro box, so long brevets stay on the map. Every ride is checked against Geofabrik's region outlines; a ride reaching a region the map lacks is recorded in the derived bucket and logged, and `pipeline.regions rebuild` on a computer adds the region (tiles are never built in the cluster). The cluster switches only when `network/CURRENT` is pointed at the new network and tileset. Extracts are downloaded when the set of regions changes, not when Geofabrik updates them.

The local prototype in `pipeline/process_activity.py` reads an unchanged FIT file, optionally joins manually supplied Packet v1 samples from a timestamped CSV sidecar, and writes a normalized per-record CSV plus a manifest keyed by activity ID and source-content hash. The sidecar is a temporary way to exercise decoding and FIT timestamp alignment while hardware is unavailable; production ingestion will use the developer fields recorded in FIT.

### Stage 1 — Ingest + per-second processing (bronze → silver)

- Scheduled poll of Garmin Connect (`garminconnect` Python library) for new activities: `pipeline.garmin_sync`, a CronJob every 30 minutes
- Store raw FIT files **unchanged** in the R2 bronze bucket. Raw files are immutable (bucket lock).
- `pipeline/ingest.py` runs the per-activity chain (silver records → map matching → segment passes) and skips steps whose recorded inputs are unchanged; it is the entry point a cluster Job will run.
- Parse with `fitdecode` into per-second tables
- **Idempotent:** keyed on activity ID + content hash; reprocessing is safe
- **Setup metadata:**
  - Setup per activity from the setup database (see Setup tracking and device identity): effective-dated bike, wheel, tire, pressure, and sensor mount details
  - Bike per activity from **Garmin Connect gear assignment**; sensor from the hardware ID recorded in the FIT file
  - **Quick per-ride changes** (e.g. pressure right before a ride) from the phone app; until it exists, overrides parsed from the activity description, e.g. `psi 35/40`
- **Map matching:** Valhalla map matching to OpenStreetMap; split ways into fixed **50–100 m segments**, **direction-aware**
  - **Segments come from the map, never from rides.** `pipeline/network.py` builds a versioned segmentation from the same OSM extract Valhalla uses. It reads every routable `highway=*` way and joins ways end to end into *strokes*: at each node, way ends are paired by smallest deflection angle (≤ 45°), best pairs first, so short ways such as bridges and crossings join the trail or road they continue, while T-junction stems, sharp turns, and ways passing through a node do not. Each stroke is cut into `round(length / 75 m)` equal segments, and each segment exists in both directions of travel. Segment ID: `<stroke id>:<index>:<f|r>`, where the stroke ID is its lowest OSM way ID.
  - Why: Valhalla splits roads at every junction, so many edges are a few metres long, too short to hold enough 1 Hz samples (5–8 m apart at riding speed) for a stable per-pass median; on the test route 17 of 41 OSM ways are under 50 m, mostly bridges. An earlier prototype merged edges based on which ways rides had continued along. That coupled rides together (adding a ride could renumber segments far away) and degraded as rides accumulated, since every observed turn or mismatch split a chain. Map-derived segments make each location's segment a function of the map version alone.
  - **Network version** = hash of the OSM extract bytes and the segmentation parameters. Segment IDs are comparable only within one version; every `segment_passes.csv` row carries its `network_version`. Changing the extract or parameters is a deliberate, versioned rebuild that re-places every ride (re-matching too, if Valhalla's tiles were rebuilt). Kansas builds in ~30 s (708k ways, 523k strokes, 4.5M segments per direction, 155 MB SQLite). In the cluster this table moves to PostGIS with segment geometry for the heat map.
  - **Per activity**, `pipeline/map_match.py` matches the trace with Valhalla `trace_attributes` (bicycle costing) and records each GPS record's edge, OSM way ID, and matched position. `pipeline/segments.py` projects each matched position onto its OSM way to get a position along the stroke, takes the direction of travel from the movement along the stroke, and groups records into passes. Each ride is processed once and its output never changes when other rides are added.
  - Merging trades away detail below roughly one segment (e.g. a rough road crossing averaged into its 75 m segment). The 1 Hz RMS data cannot localize features that small reliably anyway; locating them is the job of spot detection (Stage 3).
  - Traces are split at time gaps > 30 s; a pass ends at a segment or direction change, an unplaced point, or such a gap. Points below 1 m/s are excluded from pass statistics and take their direction from neighbouring moving points.
- Aggregate to **one row per segment per pass**: median log RMS, mean log speed, setup ID

### Stage 2 — Segment roughness model (gold)

Refit periodically / when new silver data arrives.

Model (per pass *i*, segment *s*, setup *b*):

```
ln RMS_i = r_s + k_b + α · ln v_i + γ · (T_i − 20 °C) + e_i
```

- `r_s` segment roughness, `k_b` setup transmissibility, `α` speed exponent, `γ` temperature coefficient — solved jointly
- **Temperature** `T_i` is the mean of the Edge's temperature over the pass's moving records. It stands in for tyre rubber temperature: cold rubber is stiffer and may pass more vibration (first two v1 rides: about 7% higher at ~6 °C colder, same mount and pressure). It is only a proxy: the Edge reads warm for its first minutes outside and in direct sun. Pressure is not affected in this setup, since the trike is stored at near-ambient temperature and pumped to the same pressure before each ride.
- `γ` is fitted only once passes come from enough rides over a wide enough temperature range (prototype: 3 rides spanning 8 °C); with fewer, it would absorb every other day-to-day difference
- **Identifiability:** reference setup has `k = 0`; reference speed 15 mph; reference temperature 20 °C
- **Normalized roughness** = `exp(r_s) · 15^α` (g RMS the reference setup would read at 15 mph and 20 °C)
- Now (`pipeline/roughness_model.py`): `k_b = d·ln(pressure / 60 psi) + u_setup`, with `d` fitted within segments and setups and `u_setup` from segments shared with the most-ridden setup. The first Cruz Q45 ride read 0.69 of the Dumont on the same roads: 0.86 from its 35 psi rear by `d` and 0.79 from the rest of its hardware.
- The effort (grade) coefficient is fitted per setup too, once a setup has 50 roads of its own ridden both ways; until then it uses the shared value.
- Later: `k_b = β0 + β1·ln(pressure) + β2·ln(tire width) + u_bike` to predict unseen setups
- Robustness: mixed model with `r_s` as random effects (partial pooling for sparsely ridden segments), Huber loss for spikes, check residuals vs speed (spline if α not constant)
- Output per segment: normalized roughness, standard error, pass count

### Stage 3 — Consumers

- **Spot detection (later):** flag individual 1 Hz samples well above their segment's typical level (e.g. a robust z-score against the segment's normalized roughness at that speed), and place each at its matched point from `matched_records.csv` rather than at segment grain. Cluster flags that recur at the same place across rides to find persistent features such as rough road crossings, broken joints, or bridge decks; show them as point markers on the heat map.

- **Heat map:** PostGIS → vector tiles (Martin or pg_tileserv) → MapLibre page; color = roughness, opacity = confidence
  - **Public front end (Phase 5):** the heat map published as a read-only public web page. It shows only per-segment normalized roughness from the gold model, never ride traces, timestamps, speeds, or per-ride impact markers, which would reveal where and when the rider rides.
    - **Required: remove the home area.** Rides start and end at home, so every segment in the home neighbourhood (and any other private places) is left out of everything public. Use an area bounded by main roads rather than a circle around the house: as rides accumulate, a circle's gaps outline it and its centre gives the house away. Remove them on the server, before tiles or page data are built: hiding them in the browser would still send them. The area's bounds live in private configuration (a secret or a gitignored file), never in this repo: it is private today, but treat it as if it could be made public. The homelab repo, which deploys it, is public. Garmin's own privacy zones do not apply here, because the pipeline reads the full FIT file.
    - Prototype now: `python -m pipeline.heatmap --public` (see `pipeline/README.md`) builds this page with the home area removed and private details stripped; `python -m pipeline.publish` uploads it to the private R2 bucket `randosense-web`, and the `randosense-map` deployment in the home cluster pulls it and serves it at `hunterandmarykate.org/randosense/` (see `deploy/README.md`).
    - Still to decide: a minimum number of passes before a segment is shown, hosting (the cluster behind Cloudflare, or static tiles), and whether the setup editor stays private behind a login.
  - Prototype now: `pipeline/heatmap.py` writes a static Leaflet page from local segment passes, using the model in `pipeline/roughness_model.py`: a provisional normalization for speed and, once rides cover enough of a range, temperature, after scaling each ride to the axle by its mount's wheel motion ratio (no other setup term yet). It is the stand-in until the gold model and PostGIS exist.
- **Energy model:** `Crr_eff = Crr_smooth + c · normalized_roughness`; calibrate `c` with virtual-elevation (Chung) estimates where power data exists (first version: `pipeline.energy`, per bike, with per-ride baselines and roughness measured against the smoothest 10% of segments)
- **Wind direction optimizer:** Open-Meteo hourly forecast + power model, simulate both loop directions with time-dependent wind; calibrate forecast 10 m wind to measured riding-height wind

- **Riding together: each Edge binds to its own sensor (planned).** Today every sensor advertises the same name and service, and the data field pairs with the first one it hears, both at the start of a ride and when it reconnects after a dropout. With two riders' sensors in range, an Edge can record the other rider's sensor, or switch to it halfway through a ride, and nothing in the FIT file shows it: the pipeline would attach that vibration to the wrong bike's setup. The firmware accepts one connection and stops advertising while connected, so a connected sensor cannot be taken over, but that does not protect the start or a reconnect. The fix, built together:
  1. *Firmware:* advertise the board's unique ID, a short form in the device name (e.g. `randoSense-3F2A`, also written on the case) and the full 64-bit ID in manufacturer data. This is advertising, not the 1 Hz packet, so Packet v1 is unchanged; document it in `docs/packet-spec.md`.
  2. *Connect IQ field:* a **Sensor ID** setting (set once in the Connect IQ phone app). The field connects only to the matching sensor, at the start and on every reconnect. With the setting blank it binds to a sensor only if exactly one is in range, saves it, and otherwise shows "Set Sensor ID" rather than guessing. Connect IQ gives no radio address that can be saved between rides, so the ID has to come from the advertisement.
  3. *FIT file:* write the connected sensor's ID as a session-level developer field (with the device information above), so each file records which sensor measured it.
  4. *Pipeline:* store the hardware ID on `setup.sensors` (a new migration, plus a step in `docs/contributors.md`), and have `ride_setup` find the sensor by the ID in the FIT file instead of assuming the contributor's only sensor. A ride whose ID is not one of that contributor's sensors is held. Rides recorded before the field keep today's single-sensor rule.

  Steps 1–2 prevent a cross-connection; 3–4 catch one if it still happens. Validate on hardware with two sensors and two Edges (the simulator is not a BLE test). Until then, riders with sensors should not ride together (see `docs/contributors.md`).

## Roadmap

| Phase | Goal | Status |
|---|---|---|
| 0 | Custom data field on Edge 1050 writes a FIT developer field | ✅ Done (Dec 6, 2026) |
| 1 | XIAO sends values over BLE → appear in FIT | ✅ Done (Dec 6–9): synthetic values first; advertising restarts after a disconnect; missing values recorded as FIT invalid |
| 2 | Vibration band RMS from onboard IMU, mounted on Dumont | ✅ Done (Dec 9–11): IMU RMS, FIFO batching, status LED, then Packet v1 (low/high bands, peak, clipped flag, sequence number); mounted rides Dec 10 (strapped) and Dec 11 (removable mount) |
| 3 | Pipeline: ingest, map matching, segment model, heat map | 🟡 In progress: local ingest, Valhalla map matching, map-derived segments, and a prototype heat map (speed-only normalization, clipped-impact markers) work. The whole chain runs in the cluster (Dec 15): Garmin Connect sync into bronze, bronze → silver and silver → gold in `randosense-derived`, and publishing the public map. Still to do: the gold model with the setup term |
| 4 | Setup tracking and device identity: setup database, editing front end, phone app for quick changes, firmware reporting orientation, version, board ID, battery | 🟡 In progress: database with tested backups and restores, setup schema and change functions, CLI with the Dumont's history backfilled, per-ride setup resolution with fingerprints, rides without an installed sensor held; garage page built with its restricted database role (Dec 14), waiting on Cloudflare Access before it is deployed; bike from the Garmin gear (Dec 28) |
| 5 | Public front end: read-only roughness map on the web | 🟡 Prototype live (Dec 14) at hunterandmarykate.org/randosense/: static page with the home area removed, published to R2 and served from the home cluster. Still to do: vector tiles from the gold model, confidence shading, automatic publishing |
| 6 | Wind v1: SDP810 pitot (headwind component) | |
| 7 | Wind v2: Calypso ultrasonic via dual-role BLE | |
| 8 | Wind-aware loop direction optimizer | |

## Development workflow

- One GitHub issue per change, with acceptance criteria; agent works on a branch and opens a PR
- CI: pipeline unit tests; compile firmware and Connect IQ app
- **`test-vectors/`** are run against all three decoders (firmware encoder, Monkey C decoder, Python decoder)
- Firmware and data field PRs require manual hardware checks before merge (PR template checklist: tested on device; LightBlue shows expected values; FIT file contains fields)
- Loop: update firmware → update data field → verify with LightBlue on phone → verify on Edge → record (indoor activity OK for most tests) → script pulls and plots the FIT file

## Open questions

- Final vibration band edges and sample rate (provisional values in packet spec)
- Whether Calypso documents its BLE protocol (check before buying)
- Power meter availability per bike (affects energy-model calibration)
- Whether the XIAO's battery voltage reading is accurate enough for a useful state of charge
