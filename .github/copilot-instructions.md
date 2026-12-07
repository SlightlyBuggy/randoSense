# randoSense project instructions

- This project measures bicycle vibration with a Seeed XIAO nRF52840 Sense and records aligned measurements through a Garmin Edge 1050 FIT activity.
- `docs/DESIGN.md` describes the intended architecture; check the current source and component README before changing toolchains or moving directories.
- `docs/packet-spec.md` is the authoritative BLE contract. Refer to it instead of copying packet layouts into instructions or duplicating protocol definitions.
- The packet spec is the target contract; existing firmware and CIQ code may lag it. Reconcile all affected components and shared test vectors when implementing protocol changes.
- Keep synthetic readings clearly distinguished from measurements captured by the IMU.
- FIT developer fields use real units and are recorded at FIT record cadence, not necessarily at the sensor notification rate.
