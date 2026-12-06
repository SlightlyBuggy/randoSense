# randoSense

A Garmin Connect IQ **Data Field** for Edge bike computers that will read external BLE sensor data and record it into the ride's FIT file as developer fields.

This first milestone is a "hello world" field: show a value on the Edge, record it to the FIT file, and confirm it shows up after syncing. Sensor data will use the same pattern later.

## Repo layout

```
randoSense/
├── (Connect IQ project goes here: manifest.xml, monkey.jungle, source/, resources/)
└── tools/
    ├── verify_fit.py     # checks a FIT file for our developer field
    └── requirements.txt
```

## Setup checklist

- [ ] **Check your Edge.** Find your model in Garmin's [Connect IQ compatible devices](https://developer.garmin.com/connect-iq/compatible-devices/) list and confirm it supports **API level 3.1+** (needed for BLE). Update the Edge's firmware through Garmin Express or the Connect app.
- [ ] **Install the tools.** VS Code and a Java JDK (the Monkey C compiler needs Java). Then install the [Connect IQ SDK Manager](https://developer.garmin.com/connect-iq/sdk/) and use it to download the latest SDK and the device file for your Edge model.
- [ ] **Add the VS Code extension.** Install the *Monkey C* extension, then run **Monkey C: Verify Installation** from the command palette.
- [ ] **Generate a developer key.** Run **Monkey C: Generate a Developer Key**. Every build is signed with this key, so back it up somewhere safe. **Keep it out of this repo** (`.gitignore` already excludes `*.der` / `*.pem`).
- [ ] **Create the project.** Run **Monkey C: New Project** → *Data Field*, targeting this folder, and select your Edge model in the manifest.
- [ ] **Run it in the simulator.** Launch it to see the field on a simulated Edge. The simulator can play back a FIT file from a real ride so you can watch it react to real speed and heart rate data.
- [ ] **Add a recorded field.** Add the `FitContributor` permission to `manifest.xml` and create one developer field that writes a counter or speed × 2.
- [ ] **Sideload it to the Edge.** Run **Monkey C: Build for Device** to get a `.prg`, plug in the Edge, and copy it into `GARMIN/APPS`. On macOS, newer Edges mount as MTP devices, so use [OpenMTP](https://openmtp.ganeshrvel.com/) or Android File Transfer.
- [ ] **Add it to a data screen.** On the Edge: ride profile → Data Screens → pick a field slot → choose the field from the Connect IQ list.
- [ ] **Record and verify.** Record a short ride (five minutes in the driveway is fine) and sync it. Download the original FIT file from Garmin Connect and run:

  ```sh
  python3 -m venv .venv && source .venv/bin/activate
  pip install -r tools/requirements.txt
  python tools/verify_fit.py ~/Downloads/<activity>.fit
  ```

  An online FIT viewer also works.
