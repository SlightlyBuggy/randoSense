# BLE Packet Spec

**This file is the single source of truth for the target protocol** shared by the XIAO firmware, the Connect IQ data field, and the Python pipeline. The current hardware prototype still uses a different smoke-test protocol; its identifiers and differences are recorded below. Once Packet v1 is implemented, any incompatible wire-format change requires bumping the version byte and updating all decoders and `test-vectors/`.

## GATT

| Item | Value |
|---|---|
| Device name (scan response) | `RideSensor` |
| Service UUID | `TBD` (generate with `uuidgen`) |
| Data characteristic UUID | `TBD` (service UUID with one character changed) |
| Properties | READ, NOTIFY |
| Notify rate | 1 Hz |
| Max payload | 20 bytes (default ATT MTU; do not negotiate larger) |

## Current prototype identifiers and discrepancies

These are the identifiers currently compiled into `firmware/src/main.c` and `ciq/BikeSensor/source/BikeSensorBleDelegate.mc`. They identify the prototype only; they do not replace the target GATT values above.

| Item | Current prototype | Packet v1 target |
|---|---|---|
| Device name | `randoSense` | `RideSensor` |
| Service UUID | `9c4a1000-7b6d-4ec1-9e21-2fb762a80000` | TBD |
| Data characteristic UUID | `9c4a1001-7b6d-4ec1-9e21-2fb762a80000` | TBD |
| Properties | NOTIFY | READ, NOTIFY |
| Notify rate | 10 Hz | 1 Hz |
| Payload | 4 bytes: `uint16` sequence + `uint16` single-band RMS in mg | 11-byte versioned packet below |
| Measurement source | Single-band IMU vibration RMS (2 Hz high-pass, all axes, 1 s window) | IMU vibration bands; optional wind fields |

The current prototype sequence is 16-bit and wraps at 65535; Packet v1 uses an 8-bit sequence. The prototype has no version byte, band separation, wind fields, or flags.

## Packet v1 (11 bytes)

All multi-byte values are **unsigned, little-endian**.

| Offset | Size | Field | Units / scaling | Notes |
|---|---|---|---|---|
| 0 | 1 | `version` | — | `0x01` |
| 1 | 1 | `seq` | — | Increments each packet, wraps 255 → 0; used to detect drops |
| 2 | 2 | `vib_rms_low` | milli-g | Low band, provisional 2–25 Hz |
| 4 | 2 | `vib_rms_high` | milli-g | High band, provisional 25–200 Hz |
| 6 | 2 | `wind_app_speed` | cm/s | Apparent wind speed; 0 if `flags.wind_valid` = 0 |
| 8 | 2 | `wind_app_dir` | 0.1° | Direction apparent wind comes **from**, relative to bike forward, clockwise, 0–3599; 0 if not valid |
| 10 | 1 | `flags` | bit field | See below |

### Flags

| Bit | Name | Meaning |
|---|---|---|
| 0 | `wind_valid` | Wind fields contain a valid reading |
| 1 | `imu_ok` | IMU initialized and sampling |
| 2–7 | reserved | Must be 0 |

## Decoding rules

- Reject packets whose `version` is unknown (log it, don't record)
- Convert to real units before writing FIT fields: g = milli-g / 1000, m/s = cm/s / 100, degrees = value / 10
- Wind fields are only written to FIT when `wind_valid` = 1
- True wind is **not** computed on the device or Edge; the pipeline derives it from apparent wind + GPS velocity

## Test vectors

The CSV file `test-vectors/packet-v1.csv` contains the same packets with expected decoded values for automated tests. Its timestamps are illustrative alignment keys for the pipeline sidecar; timestamps are not part of the BLE packet.

| Hex | version | seq | vib_low (g) | vib_high (g) | wind speed (m/s) | wind dir (°) | flags |
|---|---|---|---|---|---|---|---|
| `01 2A 2C 03 AA 05 00 00 00 00 02` | 1 | 42 | 0.812 | 1.450 | — | — | imu_ok |
| `01 FF 78 00 31 01 7B 02 AB 09 03` | 1 | 255 | 0.120 | 0.305 | 6.35 | 247.5 | wind_valid, imu_ok |
