# Sensor firmware

This is an nRF Connect SDK / Zephyr BLE peripheral for the Seeed XIAO nRF52840 Sense (`xiao_ble/nrf52840/sense`).

It samples the onboard LSM6DS3TR-C accelerometer and sends vibration RMS over BLE using the prototype 4-byte format below (not yet Packet v1). The Garmin Edge is the BLE central.

## GATT test protocol

- Device name: `randoSense`
- Service UUID: `9c4a1000-7b6d-4ec1-9e21-2fb762a80000`
- Vibration notification characteristic UUID: `9c4a1001-7b6d-4ec1-9e21-2fb762a80000`
- Notifications are sent at 10 Hz after a client enables notifications.
- Payload is four bytes, little-endian: `uint16 sequence` followed by `uint16 vibration_rms_mg`.
- The value is measured, not synthetic (earlier firmware cycled synthetic 50–275 mg values; FIT files recorded with it are test data only).

## Vibration measurement (provisional)

- Accelerometer at 833 Hz nominal, ±16 g. The IMU's own oscillator sets the real rate; one board measured 875 Hz, so windows are about 5% shorter than nominal.
- `src/imu.c` drives the IMU directly over I2C (Zephyr's `lsm6dsl` driver keeps the FIFO in bypass). Samples collect in the IMU's FIFO and INT1 fires every 83 samples (~100 ms); one I2C burst then reads the batch, so the CPU wakes about 10 times a second instead of once per sample. Reads check the FIFO's axis pattern so X/Y/Z stay aligned, and a 250 ms poll covers a missed interrupt.
- Startup waits for the IMU to answer on I2C: the board's power rail waits only 3 ms after switching it on, which is too short for the IMU to boot.
- Each axis is high-passed at 2 Hz (first order) to remove gravity and tilt; the value is the RMS of the magnitude of the remaining acceleration, covering roughly 2–400 Hz on all axes.
- RMS covers a sliding 1 s window (10 × 83 samples) and a notification is sent each time it advances, about every 100 ms. The Edge keeps the latest value at each FIT record.
- At rest the reading is the sensor noise floor, a few mg.
- Every 10 s the log reports the measured sample rate, IMU wake-ups per second, I2C read errors, FIFO overruns, the mean raw acceleration magnitude (about 1000 mg at rest in any orientation: a check of the scaling) and the latest RMS.

Band splitting (`vib_rms_low` / `vib_rms_high`) and the vertical weighting in `docs/DESIGN.md` arrive with Packet v1.

The filter in `src/vibration.c` has no Zephyr dependencies and is tested on the host; the build command is at the top of `tests/test_vibration.c`.

The Garmin Connect IQ SDK's `samples/NordicThingy52` is a reference for the Edge-side central workflow (scan, pair, discover a GATT profile, subscribe to notifications). It targets Thingy:52 environmental characteristics; this firmware uses a separate vibration service.

## Build

This setup uses nRF Connect SDK v3.4.3. From the repository root, launch `west` from the SDK workspace (adjust `NCS_DIR` if the SDK is installed elsewhere):

```sh
NCS_DIR=/opt/nordic/ncs/v3.4.3
nrfutil toolchain-manager launch --ncs-version v3.4.3 \
  --chdir "$NCS_DIR" -- \
  west build -b xiao_ble/nrf52840/sense \
  -d "$PWD/firmware/build" "$PWD/firmware"
```

The build writes `firmware/build/firmware/zephyr/zephyr.hex` and `zephyr.uf2`.

## Flash

The XIAO ships with the Adafruit UF2 bootloader, so no debug probe is needed:

1. Connect the XIAO over USB-C and double-tap its reset button. The orange LED pulses and a `XIAO-SENSE` drive mounts.
2. Copy the image onto it: `cp firmware/build/firmware/zephyr/zephyr.uf2 /Volumes/XIAO-SENSE/`. The board reboots into the new firmware and the drive unmounts (macOS may warn that it was not ejected; that is expected).

## Status LED

| Pattern | Meaning |
|---|---|
| White for 0.3 s at power-on | Booting |
| Blue flash every 1 s | Advertising, waiting for the Edge (also while connected but not yet subscribed) |
| Green flash every 2 s | Connected and streaming |
| Red fast blink | Error: the IMU or Bluetooth failed to start, see the logs |

## Logs

Logs go to a USB CDC serial port. On macOS: `screen /dev/cu.usbmodem* 115200` (exit with Ctrl-A, K). Messages printed before the port is opened are lost; reset the board with the port open to see startup.

## Check with a phone

Before involving the Edge, check the link with a BLE scanner such as nRF Connect or LightBlue: find `randoSense`, connect, subscribe to the `9c4a1001-…` characteristic and confirm 4-byte notifications arrive about 10 times a second with the sequence counting up. Disconnect and confirm the device shows up in the scan again.
