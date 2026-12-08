# randoSense

A bicycle vibration sensor project with two parts:

- `ciq/BikeSensor/` is the first Connect IQ Data Field for Edge bike computers. Each additional field should have its own project directory under `ciq/`. The field connects to the sensor over BLE and records measurements in the ride FIT file as developer fields.
- `firmware/` is for the sensor firmware, initially targeting an nRF52840 BLE peripheral.

The Connect IQ field scans for the XIAO's custom BLE service, subscribes to vibration notifications, and records the reported RMS acceleration in mg as a FIT developer field. The nRF52840 firmware currently sends synthetic vibration readings; sensor sampling and end-to-end hardware testing remain.

## Repository layout

```
randoSense/
├── ciq/
│   ├── BikeSensor/       # First Connect IQ field project
│   └── tools/            # FIT verification script and Python requirements
├── firmware/             # Sensor firmware
├── pipeline/             # Local FIT + sensor-packet processing prototype
└── test-vectors/         # Shared Packet v1 decoder vectors
```

## Connect IQ development

- [ ] **Check your Edge.** Find your model in Garmin's [Connect IQ compatible devices](https://developer.garmin.com/connect-iq/compatible-devices/) list and confirm it supports **API level 3.1+** (needed for BLE). Update the Edge's firmware through Garmin Express or the Connect app.
- [ ] **Install the tools.** Install VS Code and a Java JDK (the Monkey C compiler needs Java). Then install the [Connect IQ SDK Manager](https://developer.garmin.com/connect-iq/sdk/) and download an SDK and the device file for your Edge model.
- [ ] **Add the VS Code extension.** Install the *Monkey C* extension, then run **Monkey C: Verify Installation** from the command palette.
- [ ] **Generate a developer key.** Run **Monkey C: Generate a Developer Key** and back it up somewhere safe. Keep it out of Git; the local key at `ciq/tools/developer_key` is ignored.
- [ ] **Create the project.** Run **Monkey C: New Project** → *Data Field*, targeting `ciq/BikeSensor`, and select your Edge model in the manifest. Give each additional field its own directory under `ciq/`.
- [ ] **Run it in the simulator.** Launch it to see the field on a simulated Edge. The simulator can play back a FIT file from a real ride.
- [x] **Add a recorded field.** The app reads the XIAO notification payload (little-endian `uint16` sequence plus `uint16` vibration RMS in mg) and writes the `randoSense_vibration_rms_mg` FIT record field. End-to-end testing with the physical sensor is still pending. FIT record fields are saved about once per second or at Smart Recording intervals, not at the sensor's 10 Hz notification rate.
- [ ] **Sideload it to the Edge.** Run **Monkey C: Build for Device** to get a `.prg`, plug in the Edge, and copy it into `GARMIN/APPS`. On macOS, use [OpenMTP](https://openmtp.ganeshrvel.com/) to copy the file to the Edge.
- [ ] **Add it to a data screen.** On the Edge: ride profile → Data Screens → pick a field slot → choose the field from the Connect IQ list.
- [ ] **Record and verify.** Record a short activity and sync it. Download the original FIT file from Garmin Connect, then run:

  ```sh
  python3 -m venv .venv
  source .venv/bin/activate
  pip install -r ciq/tools/requirements.txt
  python ciq/tools/verify_fit.py ~/Downloads/<activity>.fit --field randoSense_vibration_rms_mg
  ```

  An online FIT viewer also works.

## Sensor firmware

The `firmware/` directory contains a Zephyr BLE peripheral for the Seeed XIAO nRF52840 Sense. Its first milestone advertises a custom vibration service and sends synthetic 10 Hz RMS readings; IMU sampling and end-to-end hardware testing remain. See [firmware/README.md](firmware/README.md) for the GATT protocol and build instructions.

## Pipeline prototype

The local pipeline reads an original FIT file and optionally joins manually supplied Packet v1 samples from a timestamped CSV sidecar, leaving both inputs unchanged. It writes one normalized row per FIT record plus a content-hashed manifest. See [pipeline/README.md](pipeline/README.md) for setup and usage.
