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

Map matching has two steps:

1. `pipeline/map_match.py` matches one processed run with Valhalla and writes `matched_records.csv` (each GPS record's matched edge, plus speed and vibration), `matched_edges.csv` (the ordered edge path), and `map_match.json` into the run directory.
2. `pipeline/segments.py` joins the edges seen across **all** matched runs into ~75 m segments shared by every ride and writes `segments.csv`, `segment_passes.csv`, and `segments.json` to `pipeline/output/segments/`. Re-run it after matching any new activity; segment definitions can change as rides are added.

Start Valhalla locally from the repository root; the first start downloads the Kansas OSM extract and builds routing tiles into a Docker volume, which takes several minutes:

```sh
docker compose up -d valhalla
curl http://localhost:8002/status   # ready when this returns JSON
python -m pipeline.map_match pipeline/output/<activity-id>-<hash>   # each activity
python -m pipeline.segments                                         # all activities
```

Set `VALHALLA_URL` or pass `--valhalla-url` to use another Valhalla instance. Segment IDs depend on the Valhalla tileset; see the map-matching notes in `docs/DESIGN.md`.

## Tests

```sh
python -m unittest discover -s pipeline/tests -v
```

The shared machine-readable Packet v1 vectors are in `test-vectors/packet-v1.csv`.
