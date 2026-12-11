# BLE Packet Spec

**This file is the single source of truth for the protocol** shared by the XIAO firmware, the Connect IQ data field, and the Python pipeline. Any incompatible wire-format change requires bumping the version byte and updating all decoders and `test-vectors/` together.

## GATT

| Item | Value |
|---|---|
| Device name (scan response) | `randoSense` |
| Service UUID | `9c4a1000-7b6d-4ec1-9e21-2fb762a80000` (advertised) |
| Data characteristic UUID | `9c4a1002-7b6d-4ec1-9e21-2fb762a80000` |
| Properties | READ, NOTIFY |
| Notify rate | 1 Hz; each packet covers the second since the previous one |
| Max payload | 20 bytes (default ATT MTU; do not negotiate larger) |

The earlier smoke-test characteristic `9c4a1001-…` (4 bytes: `uint16` sequence + `uint16` single-band RMS in mg, at 10 Hz) is retired. Packet v1 uses a different characteristic so that an old data field finds no characteristic instead of misreading new packets.

## Packet v1 (12 bytes)

All multi-byte values are **unsigned, little-endian**.

| Offset | Size | Field | Units / scaling | Notes |
|---|---|---|---|---|
| 0 | 1 | `version` | — | `0x01` |
| 1 | 1 | `seq` | — | Increments once per second whether or not a central is connected, wraps 255 → 0; used to detect drops |
| 2 | 2 | `vib_rms_low` | milli-g | Low band, provisional 2–25 Hz; 0–65534 |
| 4 | 2 | `vib_rms_high` | milli-g | High band, provisional 25–200 Hz; 0–65534 |
| 6 | 2 | `wind_app_speed` | cm/s | Apparent wind speed; 0 if `flags.wind_valid` = 0 |
| 8 | 2 | `wind_app_dir` | 0.1° | Direction apparent wind comes **from**, relative to bike forward, clockwise, 0–3599; 0 if not valid |
| 10 | 1 | `flags` | bit field | See below |
| 11 | 1 | `peak_accel` | 0.1 g | Largest absolute single-axis reading in the second, gravity included; saturates at 255 |

### Vibration bands

Each band is the RMS over the second of the band-passed acceleration **vector** (all three axes summed in quadrature), from the onboard LSM6DS3TR-C at ±16 g and 833 Hz nominal. Each band is a second-order Butterworth high-pass followed by a second-order Butterworth low-pass, both applied per axis; the high-passes remove gravity and slow tilt. Band edges are provisional.

### Flags

| Bit | Name | Meaning |
|---|---|---|
| 0 | `wind_valid` | Wind fields contain a valid reading |
| 1 | `imu_ok` | The IMU delivered samples during this second; when 0, the vibration and peak fields are 0 and carry no reading |
| 2 | `imu_clipped` | At least one reading came within 0.5% of the IMU's ±16 g limit (about 15.9 g); the true peak, and the band RMS, may be higher than reported |
| 3–7 | reserved | Must be 0 |

## Decoding rules

- Reject packets whose `version` is unknown or whose reserved flag bits are set (log it, don't record)
- Convert to real units: g = milli-g / 1000, peak g = value / 10, m/s = cm/s / 100, degrees = value / 10
- Treat vibration and peak as missing when `imu_ok` = 0
- Wind fields are only recorded when `wind_valid` = 1
- True wind is **not** computed on the device or Edge; the pipeline derives it from apparent wind + GPS velocity

## FIT developer fields

The Connect IQ field records the latest packet in every FIT `record` message. Records are written about once a second (or at Smart Recording intervals), so they sample the packet stream rather than store every packet; `randoSense_packet_seq` shows which packet each record holds.

| Field | FIT type | Units | Source |
|---|---|---|---|
| `randoSense_vib_rms_low_mg` | uint16 | mg | `vib_rms_low` |
| `randoSense_vib_rms_high_mg` | uint16 | mg | `vib_rms_high` |
| `randoSense_peak_accel_mg` | uint16 | mg | `peak_accel` × 100 |
| `randoSense_imu_clipped` | uint8 | — | `flags.imu_clipped` (0 or 1) |
| `randoSense_packet_seq` | uint16 | — | `seq` (0–255) |

When there is no current packet (none within 3 s) or `imu_ok` = 0, the field writes the FIT invalid value (0xFFFF for uint16, 0xFF for uint8) to every field, so readers see a missing value rather than a stale one. Wind fields will be added when the hardware exists.

Rides recorded before Packet v1 have a single field `randoSense_vibration_rms_mg` (all axes, 2 Hz high-pass, no upper band edge). Earlier firmware also sent synthetic values in that field; see `CLAUDE.md`.

## Test vectors

The CSV file `test-vectors/packet-v1.csv` contains the same packets with expected decoded values for automated tests. Its timestamps are illustrative alignment keys for the pipeline sidecar; timestamps are not part of the BLE packet.

| Hex | version | seq | vib_low (g) | vib_high (g) | wind speed (m/s) | wind dir (°) | flags | peak (g) |
|---|---|---|---|---|---|---|---|---|
| `01 2A 2C 03 AA 05 00 00 00 00 02 23` | 1 | 42 | 0.812 | 1.450 | — | — | imu_ok | 3.5 |
| `01 FF 78 00 31 01 7B 02 AB 09 03 0A` | 1 | 255 | 0.120 | 0.305 | 6.35 | 247.5 | wind_valid, imu_ok | 1.0 |
| `01 07 D2 04 8A 0C 00 00 00 00 06 A0` | 1 | 7 | 1.234 | 3.210 | — | — | imu_ok, imu_clipped | 16.0 |
