# Sensor firmware

This is an nRF Connect SDK / Zephyr BLE peripheral for the Seeed XIAO nRF52840 Sense (`xiao_ble/nrf52840`).

The first milestone sends synthetic vibration readings so the BLE link can be tested before using the board's LSM6DS3TR-C IMU. The Garmin Edge is the BLE central.

## GATT test protocol

- Device name: `randoSense`
- Service UUID: `9c4a1000-7b6d-4ec1-9e21-2fb762a80000`
- Vibration notification characteristic UUID: `9c4a1001-7b6d-4ec1-9e21-2fb762a80000`
- Notifications are sent at 10 Hz after a client enables notifications.
- Payload is four bytes, little-endian: `uint16 sequence` followed by `uint16 vibration_rms_mg`.
- The synthetic RMS value cycles from 50 to 275 mg. It is test data, not a sensor measurement.

The Garmin Connect IQ SDK's `samples/NordicThingy52` is a reference for the Edge-side central workflow (scan, pair, discover a GATT profile, subscribe to notifications). It targets Thingy:52 environmental characteristics; this firmware uses a separate vibration service.

## Build

This setup uses nRF Connect SDK v3.4.3. From the repository root, launch `west` from the SDK workspace (adjust `NCS_DIR` if the SDK is installed elsewhere):

```sh
NCS_DIR=/opt/nordic/ncs/v3.4.3
nrfutil toolchain-manager launch --ncs-version v3.4.3 \
  --chdir "$NCS_DIR" -- \
  west build -b xiao_ble/nrf52840 \
  -d "$PWD/firmware/build" "$PWD/firmware"
```

The firmware image is written to `firmware/build/firmware/zephyr/zephyr.hex`. Sensor-driver integration and flashing instructions will be added after the BLE test works on the board.
