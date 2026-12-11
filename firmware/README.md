# Sensor firmware

This is an nRF Connect SDK / Zephyr BLE peripheral for the Seeed XIAO nRF52840 Sense (`xiao_ble/nrf52840/sense`).

It samples the onboard LSM6DS3TR-C accelerometer and sends Packet v1 over BLE once a second. The Garmin Edge is the BLE central.

## GATT

The service, characteristic and the 12-byte packet are defined in [docs/packet-spec.md](../docs/packet-spec.md). The characteristic is readable (the latest packet) and notifies once a second after a client subscribes. The sequence advances every second whether or not anything is connected. After connecting, the firmware asks the central for a 400–500 ms connection interval to save power; the log shows what the central granted.

## Vibration measurement (provisional)

- Accelerometer at 833 Hz nominal, ±16 g. The IMU's own oscillator sets the real rate; one board measured 875 Hz, so windows are about 5% shorter than nominal.
- `src/imu.c` drives the IMU directly over I2C (Zephyr's `lsm6dsl` driver keeps the FIFO in bypass). Samples collect in the IMU's FIFO and INT1 fires every 83 samples (~100 ms); one I2C burst then reads the batch, so the CPU wakes about 10 times a second instead of once per sample. Reads check the FIFO's axis pattern so X/Y/Z stay aligned, and a 250 ms poll covers a missed interrupt.
- Startup waits for the IMU to answer on I2C: the board's power rail waits only 3 ms after switching it on, which is too short for the IMU to boot.
- Each axis runs two chains of second-order Butterworth filters: low band 2–25 Hz, high band 25–200 Hz. The band value is the RMS of the filtered acceleration vector over all three axes. Both bands remove gravity and tilt.
- A 1 s timer closes each window and sends the packet. Each packet also carries the largest single-axis reading in that second (gravity included) and a clipped flag when a reading came within 0.5% of the ±16 g limit. `imu_ok` is cleared when fewer than half the expected samples arrived.
- At rest both bands read the sensor noise floor, a few mg.
- Every 10 s the log reports the measured sample rate, IMU wake-ups per second, I2C read errors, FIFO overruns, the mean raw acceleration magnitude (about 1000 mg at rest in any orientation: a check of the scaling), the last second's bands and peak, and the largest of each over the 10 s.

The vertical weighting in `docs/DESIGN.md` is not implemented: the bands use all three axes.

The filters in `src/vibration.c` have no Zephyr dependencies and is tested on the host; the build command is at the top of `tests/test_vibration.c`.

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

Before involving the Edge, check the link with a BLE scanner such as nRF Connect or LightBlue: find `randoSense`, connect, subscribe to the `9c4a1002-…` characteristic and confirm 12-byte notifications arrive once a second, starting `01` with the second byte counting up. Disconnect and confirm the device shows up in the scan again.
