---
applyTo: "pipeline/**"
---
# Pipeline guidance

- Use `docs/DESIGN.md` for the intended bronze → silver → gold processing stages and `docs/packet-spec.md` for the sensor data contract.
- Preserve downloaded original FIT files unchanged; store processed data separately.
- Make ingest and reprocessing idempotent using activity identity and content hash.
- Validate packet and FIT decoding against shared test vectors; reject unsupported packet versions and omit invalid optional measurements.
- Keep apparent wind distinct from true wind; derive true wind in the pipeline using GPS velocity.
- Preserve direction-aware map matching and segment-pass aggregation when implementing roughness products.
