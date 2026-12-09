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

The build writes `firmware/build/firmware/zephyr/zephyr.hex` and `zephyr.uf2`.

## Flash

The XIAO ships with the Adafruit UF2 bootloader, so no debug probe is needed:

1. Connect the XIAO over USB-C and double-tap its reset button. The orange LED pulses and a `XIAO-SENSE` drive mounts.
2. Copy the image onto it: `cp firmware/build/firmware/zephyr/zephyr.uf2 /Volumes/XIAO-SENSE/`. The board reboots into the new firmware and the drive unmounts (macOS may warn that it was not ejected; that is expected).

## Logs

Logs go to a USB CDC serial port. On macOS: `screen /dev/cu.usbmodem* 115200` (exit with Ctrl-A, K). Messages printed before the port is opened are lost; reset the board with the port open to see startup.

## Check with a phone

Before involving the Edge, check the link with a BLE scanner such as nRF Connect or LightBlue: find `randoSense`, connect, subscribe to the `9c4a1001-…` characteristic and confirm 4-byte notifications arrive about 10 times a second with the sequence counting up. Disconnect and confirm the device shows up in the scan again.
