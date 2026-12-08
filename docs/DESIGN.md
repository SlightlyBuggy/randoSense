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

The repository currently contains a BLE smoke-test prototype, not the complete design above:

- The firmware uses Zephyr / nRF Connect SDK 3.4.3; Arduino with the Seeed nRF52 core and Adafruit Bluefruit remains the design target.
- The firmware advertises as `randoSense`, with service UUID `9c4a1000-7b6d-4ec1-9e21-2fb762a80000` and notify characteristic UUID `9c4a1001-7b6d-4ec1-9e21-2fb762a80000`. Packet v1's target name is `RideSensor`; its service and characteristic UUIDs remain TBD.
- The prototype sends one synthetic RMS value in a four-byte notification at 10 Hz. It does not sample the IMU and does not implement the versioned vibration-band / optional-wind packet. See `docs/packet-spec.md` for the exact prototype-to-target differences and target packet contract.
- The current CIQ field displays and records the synthetic RMS in mg. The target design records packet values in real units at FIT record cadence; sensor notifications are not all guaranteed to become FIT samples.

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
  - Advertise the 128-bit service UUID; put device name `RideSensor` in the scan response (both don't fit in the advertising packet)
  - Restart advertising on disconnect
- **Future (Phase 5):** also act as BLE **central** to a Calypso ultrasonic anemometer (dual-role) and relay wind values in the same packet
- **Alternative wind (Phase 4):** Sensirion SDP810/SDP31 differential-pressure sensor + pitot on I2C (D4 SDA / D5 SCL), headwind component only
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

## Component 3: Pipeline (`pipeline/`)

Runs on the home Kubernetes cluster. Orchestration via **Airflow 3 asset-aware scheduling** (or similar).

The local prototype in `pipeline/process_activity.py` reads an unchanged FIT file, optionally joins manually supplied Packet v1 samples from a timestamped CSV sidecar, and writes a normalized per-record CSV plus a manifest keyed by activity ID and source-content hash. The sidecar is a temporary way to exercise decoding and FIT timestamp alignment while hardware is unavailable; production ingestion will use the developer fields recorded in FIT.

### Stage 1 — Ingest + per-second processing (bronze → silver)

- Scheduled poll of Garmin Connect (`garminconnect` Python library) for new/changed activities
- Store raw FIT files **unchanged** in object storage (MinIO). Raw files are immutable.
- Parse with `fitdecode` into per-second tables
- **Idempotent:** keyed on activity ID + content hash; reprocessing is safe
- **Setup metadata:**
  - `setups` table, slowly changing (effective date ranges): bike, wheels, tire model, tire width, default pressures
  - Bike per activity from **Garmin Connect gear assignment**
  - **Per-ride overrides** parsed from the activity description, e.g. `psi 35/40`
- **Map matching:** Valhalla map matching to OpenStreetMap; split ways into fixed **50–100 m segments**, **direction-aware**
- Aggregate to **one row per segment per pass**: median log RMS, mean log speed, setup ID

### Stage 2 — Segment roughness model (gold)

Refit periodically / when new silver data arrives.

Model (per pass *i*, segment *s*, setup *b*):

```
ln RMS_i = r_s + k_b + α · ln v_i + e_i
```

- `r_s` segment roughness, `k_b` setup transmissibility, `α` speed exponent — solved jointly
- **Identifiability:** reference setup has `k = 0`; reference speed 15 mph
- **Normalized roughness** = `exp(r_s) · 15^α` (g RMS the reference setup would read at 15 mph)
- Later: `k_b = β0 + β1·ln(pressure) + β2·ln(tire width) + u_bike` to predict unseen setups
- Robustness: mixed model with `r_s` as random effects (partial pooling for sparsely ridden segments), Huber loss for spikes, check residuals vs speed (spline if α not constant)
- Output per segment: normalized roughness, standard error, pass count

### Stage 3 — Consumers

- **Heat map:** PostGIS → vector tiles (Martin or pg_tileserv) → MapLibre page; color = roughness, opacity = confidence
- **Energy model:** `Crr_eff = Crr_smooth + c · normalized_roughness`; calibrate `c` with virtual-elevation (Chung) estimates where power data exists
- **Wind direction optimizer:** Open-Meteo hourly forecast + power model, simulate both loop directions with time-dependent wind; calibrate forecast 10 m wind to measured riding-height wind

## Roadmap

| Phase | Goal | Status |
|---|---|---|
| 0 | Custom data field on Edge 1050 writes a FIT developer field | ✅ Done |
| 1 | XIAO sends a counter over BLE → appears in FIT | Hardware ordered |
| 2 | Vibration band RMS from onboard IMU, mounted on Dumont | |
| 3 | Pipeline: ingest, map matching, segment model, heat map | |
| 4 | Wind v1: SDP810 pitot (headwind component) | |
| 5 | Wind v2: Calypso ultrasonic via dual-role BLE | |
| 6 | Wind-aware loop direction optimizer | |

## Development workflow

- One GitHub issue per change, with acceptance criteria; agent works on a branch and opens a PR
- CI: pipeline unit tests; compile firmware and Connect IQ app
- **`test-vectors/`** are run against all three decoders (firmware encoder, Monkey C decoder, Python decoder)
- Firmware and data field PRs require manual hardware checks before merge (PR template checklist: tested on device; LightBlue shows expected values; FIT file contains fields)
- Loop: update firmware → update data field → verify with LightBlue on phone → verify on Edge → record (indoor activity OK for most tests) → script pulls and plots the FIT file

## Open questions

- Target Packet v1 service / characteristic UUIDs (generate with `uuidgen`); the current prototype UUIDs are documented in `docs/packet-spec.md`
- Final vibration band edges and sample rate (provisional values in packet spec)
- Whether Calypso documents its BLE protocol (check before buying)
- Power meter availability per bike (affects energy-model calibration)
