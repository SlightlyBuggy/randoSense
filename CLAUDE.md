# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A DIY bicycle vibration (road roughness) sensor, with apparent wind to follow. A Seeed XIAO nRF52840 Sense (BLE peripheral) sends sensor packets to a Garmin Edge 1050 running a Connect IQ data field (BLE central). The field writes the values into the ride FIT file as developer fields. A Python pipeline then processes the FIT files (bronze → silver → gold) into per-segment roughness, a heat map, and energy-model inputs. **Garmin handles time alignment and persistence.** Sensor values land in the same FIT records as GPS, speed, and power, so there is no separate logger or clock sync.

There are three components: `firmware/` (Zephyr/NCS C), `ciq/<FieldName>/` (Monkey C; each data field gets its own project directory), and `pipeline/` (Python).

## Source-of-truth documents

- `docs/packet-spec.md` is the **only** definition of the BLE wire contract. Refer to it; do not copy packet layouts into code comments, instructions, or other docs.
- Firmware, CIQ field and pipeline all implement Packet v1 (12 bytes, versioned, 1 Hz, device `randoSense`, characteristic `9c4a1002-…`). Wind fields are defined but not yet produced. The CIQ field records it as the `randoSense_*` developer fields listed in the spec; rides from before v1 have only `randoSense_vibration_rms_mg`.
- When changing the protocol, update all three decoders/encoders and `test-vectors/packet-v1.csv` together. After v1 ships, an incompatible change requires bumping the version byte.
- `docs/DESIGN.md` describes the intended architecture. Check the current source and the component READMEs before changing toolchains or moving directories.

## Cross-cutting rules

- Synthetic readings must stay clearly marked as test data, separate from real IMU measurements. Earlier firmware sent synthetic values cycling 50–275 mg in the same `randoSense_vibration_rms_mg` field, so FIT files recorded with it look like real data; do not treat them as measurements.
- FIT developer fields use real units. They are recorded at FIT record cadence (about 1 s, or Smart Recording intervals), not at the sensor's notification rate. Never imply that every notification is stored.

## Firmware (`firmware/`)

- Target: `xiao_ble/nrf52840/sense` (the Sense variant brings up the LSM6DS3TR-C and its power regulator), nRF Connect SDK v3.4.3 / Zephyr. DESIGN.md lists Arduino + Bluefruit as the eventual target, but **do not switch toolchains** unless explicitly asked, and keep the docs in sync if you do.
- Build from the repo root:
  ```sh
  NCS_DIR=/opt/nordic/ncs/v3.4.3
  nrfutil toolchain-manager launch --ncs-version v3.4.3 --chdir "$NCS_DIR" -- \
    west build -b xiao_ble/nrf52840/sense -d "$PWD/firmware/build" "$PWD/firmware"
  ```
  Output: `firmware/build/firmware/zephyr/zephyr.hex`.
- The XIAO is the BLE peripheral. Do RMS and band processing on-device (`src/vibration.c`, plain C with host tests in `firmware/tests/`; the build command is in the test file header). Never stream raw IMU buffers. The IMU is the onboard LSM6DS3TR-C. Advertising must restart after a disconnect.

## Connect IQ (`ciq/BikeSensor/`)

- Edge 1050 data field. It needs API 3.1+ and the `BluetoothLowEnergy` permission. It is built through the VS Code Monkey C extension (`monkey.jungle` → `manifest.xml`). The developer key lives at `ciq/tools/developer_key` and is gitignored.
- `BikeSensorBleDelegate.mc` runs the central workflow: scan for the service UUID → connect/pair → discover the characteristic → write the CCCD → handle notifications in `onCharacteristicChanged`. BLE requests must be serialized: start each step from the previous step's callback, and resume scanning after a disconnect. `BikeSensorView.mc` reads the latest reading through the app and writes the Packet v1 FIT fields, or FIT invalid values when there is no current reading.
- Follow `docs/packet-spec.md` for decoding, validation, version handling, and unit conversion.
- The simulator is not a BLE acceptance test. BLE must be validated on the real Edge.
- To check a recorded activity: `pip install -r ciq/tools/requirements.txt && python ciq/tools/verify_fit.py <activity>.fit` (lists every developer field; `--field <name>` checks one)

## Pipeline (`pipeline/`)

- Setup: `python3 -m venv .venv && source .venv/bin/activate && pip install -r pipeline/requirements.txt` (dependency: `fitdecode`).
- Run (from the repo root; it is run as a module):
  ```sh
  python -m pipeline.process_activity <activity>.fit --packets-csv <samples.csv> --activity-id <id> --output-dir pipeline/output
  ```
  This writes `silver_records.csv` (one row per FIT record) and `manifest.json` to a directory keyed by activity ID and content hash. `pipeline/output/` is generated and must not be committed.
- Map matching: `docker compose up -d valhalla` (repo-root `compose.yaml`; Kansas OSM tiles in a Docker volume, first build takes minutes), build the network once with `python -m pipeline.network <extract.osm.pbf>` (use the extract copied out of the Valhalla volume, so OSM way IDs agree), then per activity `python -m pipeline.map_match <run-dir>` and `python -m pipeline.segments <network.sqlite> <run-dir>`. `python -m pipeline.ingest <fit files...>` runs all per-activity steps and skips up-to-date ones (`--force` to rerun). `python -m pipeline.heatmap <run-dirs...>` draws the roughness map (provisional speed/temperature normalization, see `pipeline/README.md`); add `--public` for the page meant for the web (`pipeline.model_page` builds the public model page next to it, aggregates only), and `python -m pipeline.publish` uploads it to R2 for the cluster to serve (`deploy/README.md`). Full commands are in `pipeline/README.md`. HTTP uses only the standard library; tests stub Valhalla and build a tiny network from inline OSM XML.
- Segments are derived from the OSM map only (`network.py` strokes, ~75 m, ID `<stroke id>:<index>:<f|r>`), never from rides, so each activity is processed independently. Keep it that way: do not make segment definitions depend on other activities. Segment IDs are only comparable within one `network_version`; never combine passes from different versions.
- **Only the `--public` page may be published.** The private map shows ride timestamps, speeds, and the home area. The public page reads privacy areas and zones from `~/.config/randosense/privacy.json` (outside the repo, never committed; the repo is private today, but treat everything in it as if it could be made public) and refuses to build without them. Do not print or copy their coordinates, or name the streets around the home area, anywhere in the repo. Cloudflare credentials live in `~/.config/randosense/` (`cloudflare.env` is account-wide and stays on the computer; the cluster gets only bucket-scoped tokens); load them into commands without echoing them. In the cluster the privacy rules are the Secret `randosense-privacy`. Everything in the `randosense-web` bucket is served publicly within minutes: publish only through `pipeline.publish` (which `pipeline.gold --publish` uses; pause the cluster's map job with `make -C pipeline pause-map` before publishing by hand) (photos go in `pipeline/output/public/` and are stripped of their EXIF/GPS metadata on upload), never by uploading to the bucket directly.
- **Every job also runs locally, the same way.** Each cluster job is a `python -m pipeline.<step>` command in the pipeline image; the cluster adds only a schedule and credentials. Run on a computer, the same command reads bronze through `pipeline.bronze pull` (never Garmin directly: the cluster holds the only Garmin session) and writes under `pipeline/output/` unless told otherwise, so local work never overwrites what the cluster produced. Cloud outputs (silver, gold, the published map) are opt-in through options or environment variables that the cluster sets. Keep it that way when adding jobs.
- Bronze: `pipeline.garmin_sync` copies cycling activities since Dec 10, 2026 from Garmin Connect into the private R2 bucket `randosense-bronze` (FIT files unchanged under `fit/`, permanent through a bucket lock; summary and gear under `activities/`). Never make that bucket public or put ride files in `randosense-web`. Contributors' uploads go in their own private bucket `randosense-contrib` (no lock, so they can be deleted; never in bronze) with activity IDs `c<contributor id>-<ride id>`; `pipeline.contrib` pulls it and `forget` offboards a contributor. The Garmin session token lives only in the cluster Secret `randosense-garmin` (its refresh token rotates, so a second copy would break the job); never print it or keep a local copy after moving it there. Bucket-scoped R2 tokens work only through the S3 API (`pipeline/r2.py`). Silver lives in the private bucket `randosense-derived` (`pipeline.update --derived` in the cluster, `pipeline.derived` to push and pull), with the road network and the Valhalla tiles it is built from. Never rebuild tiles in the cluster or let its Valhalla image drift from `compose.yaml`'s pinned digest: a different tileset rematches every ride, and local and cluster silver must stay byte-identical. Pipeline jobs run from `pipeline/Dockerfile` and `deploy/helm/randosense-pipeline`; the root `.dockerignore` keeps ride data and credentials out of every image.
- Database: setup tracking lives in Postgres (`randosense-db`, see `deploy/README.md`); schema in `pipeline/db/migrations/`, applied with `python -m pipeline.db.migrate` as the app user. Never edit an applied migration; add a new one. Change setup history through the `setup.*` SQL functions, not direct table writes. `pipeline.ride_setup` (an `ingest` step when a database is configured) writes each run's `ride_setup.json` with its setup fingerprint, and holds rides whose sensor was not installed; held rides stay off the map. The garage page (`pipeline/garage`, phone form for setup changes, own requirements and image) must stay behind Cloudflare Access and keep verifying the Access token itself (the cluster is reachable around Access); it connects as `randosense_garage`, which only reads setup and calls the change functions. Grant new change functions to it in a migration. The contributor page (`pipeline/contribute`, own requirements, image and Access application) follows the same rules: it verifies the Access token itself (`pipeline/access.py`), lets in only emails in `setup.contributors`, connects as `randosense_contributor`, and stores only intact FIT files with `randoSense_*` fields in `randosense-contrib`. The cluster's pipeline jobs connect as `randosense_pipeline` (read-only: tables and `resolve_setup`/`sensor_bike_at`). Every thing in `setup` belongs to a contributor (contributor 1 is the owner); sessions act for one through `randosense.contributor` (default 1), and row-level security limits every non-owner role to that contributor's rows, so a new setup table needs a contributor-scoped policy and grants to `randosense_garage`, `randosense_pipeline` and `randosense_contributor` (the contributor page's role). Contributor emails live only in `setup.contributors`. Database tests skip unless `RANDOSENSE_TEST_DATABASE_URL` is set (commands in `pipeline/README.md`).
- The packet CSV sidecar (`timestamp,packet_hex`) is a stand-in for testing before the hardware exists; it is not the real transport. Its timestamps must exactly match FIT record timestamps, and unmatched rows are rejected rather than shifted.
- Tests:
  - All: `python -m unittest discover -s pipeline/tests -v`
  - Single test: `python -m unittest pipeline.tests.test_process_activity.PacketDecoderTests.test_decodes_shared_packet_vectors`
- The intended bronze → silver → gold stages are described in `docs/DESIGN.md`. Validate packet and FIT decoding against the shared test vectors.
- Invariants: never modify the original FIT inputs; keep ingest and reprocessing idempotent (activity identity + content hash); reject unsupported packet versions; omit invalid optional measurements; keep apparent wind separate from true wind (derive true wind using GPS velocity); keep map matching direction-aware and aggregate by segment pass.
