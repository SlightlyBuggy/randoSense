---
applyTo: "ciq/**"
---
# Connect IQ guidance

- Target the Edge 1050 Data Field; BLE requires Connect IQ API 3.1 or later and the `BluetoothLowEnergy` permission.
- The Edge is the BLE central: discover the advertised service, pair, discover the registered characteristic/CCCD, then subscribe to notifications.
- Follow `docs/packet-spec.md` for decoding, validation, version handling, and unit conversion; do not duplicate the packet layout here.
- Keep BLE requests serialized and continue the workflow from their callbacks; resume scanning after disconnects.
- Record sensor values as FIT developer fields in real units. FIT recording cadence is slower than the sensor stream; do not imply every notification is stored.
- Validate BLE integration on the Edge hardware; the CIQ simulator is not the BLE acceptance test.
