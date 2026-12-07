---
applyTo: "firmware/**"
---
# Firmware guidance

- Target the Seeed XIAO nRF52840 Sense and its onboard LSM6DS3TR-C IMU.
- Follow the active firmware build configuration and `firmware/README.md`; the current implementation uses Zephyr/NCS. Do not switch to the planned Arduino toolchain without an explicit request and synchronized docs.
- The XIAO is the BLE peripheral. Keep sensor acquisition and RMS processing on-device; do not stream raw IMU sample buffers.
- Treat `docs/packet-spec.md` as the wire-format source of truth; do not duplicate its packet layout here.
- Preserve reliable advertising/reconnection behavior and keep synthetic values explicitly marked as test data.
