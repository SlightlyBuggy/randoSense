# Onboarding and offboarding a contributor

A contributor is a friend riding with a randoSense sensor I built. They upload rides on the contributor page (`hunterandmarykate.org/randosense/contribute/`), enter their bike setup there, and see their own map. How it works: `pipeline/README.md` ("Contributors", "Contributor rides", "Contributor page"); deployment: `deploy/README.md`.

Rules that hold throughout:

- Their **street address is never recorded**: it is for the mailing label only.
- Their **email** lives only in `setup.contributors` and the Access allowlist, never in a repo, a commit or a log. Everywhere else they are their contributor ID.
- Their **privacy area** lives only in `~/.config/randosense/privacy.json` and the cluster Secret `randosense-privacy`, tagged with their ID (never a name). Never print it or commit it.
- **Mark privacy ready only after the area is in the cluster Secret.** Until then their rides are held off every map. If the order slips, gold refuses to build the public page rather than show their rides without an area.

## Database session

Every SQL step below runs as the app user over the LAN (the URL is built without echoing the password):

```sh
psql "$(kubectl get secret -n default randosense-db-app -o jsonpath='{.data.uri}' \
  | base64 -d | sed -E 's#@randosense-db-rw[^:/]*:#@192.168.0.132:#')?sslmode=require"
```

## Onboarding

1. **Agreement.** Send them the contributor agreement and get a yes before anything else: what is stored (each uploaded FIT file, with the full GPS track and any heart rate; their email; the bike and sensor details they enter), who can see it (the admin, currently only me; they see their own map with every privacy area hidden), what is public (road roughness combined by segment with every privacy area removed, and totals; never their files, tracks or heart rate), what is accepted (only rides recorded with the randoSense field), and how to leave (ask, and everything is deleted immediately).

2. **Contributor row.** In the database session:

   ```sql
   SELECT setup.add_contributor('<their email>');   -- returns their contributor ID; note it as <id>
   ```

   The email is the one they will sign in with (stored lowercase). Use `<id>` for every later step.

3. **Access.** Zero Trust dashboard → Access → Applications → the contributor page's application (path `randosense/contribute`, not the garage's) → its Allow policy → add their email. Without this they cannot reach the page; without step 2 they reach a "not set up yet" page.

4. **Sensor.** Build and flash it (`firmware/README.md`), check it advertises (blue flash every second), and register it for them:

   ```sql
   BEGIN;
   SELECT set_config('randosense.contributor', '<id>', true);
   INSERT INTO setup.sensors (name) VALUES ('xiao-<n>');      -- a name not used before
   SELECT setup.set_firmware('xiao-<n>', '<firmware version>');
   COMMIT;
   ```

5. **Privacy area.** On a map, draw a box around their neighbourhood, with the home well off-centre and big enough that several routes leave it (a home in the middle, or one exit road, points straight at the house). Add it to `~/.config/randosense/privacy.json` under `"areas"` as `{"south": …, "west": …, "north": …, "east": …, "contributor": <id>}`. Ask whether they regularly start rides anywhere else (work, family) and add an area for each. Then check the file and update the cluster, printing only counts:

   ```sh
   python -c 'from pathlib import Path; from pipeline.heatmap import load_privacy_rules as load
   r = load(Path("~/.config/randosense/privacy.json")); print(len(r.areas), "areas,", len(r.zones), "zones, contributors", sorted(r.contributors))'
   kubectl create secret generic randosense-privacy -n default \
     --from-file=privacy.json="$HOME/.config/randosense/privacy.json" --dry-run=client -o yaml | kubectl apply -f -
   ```

   The contributor list must include `<id>`.

6. **Privacy ready.** Only now, in the database session:

   ```sql
   SELECT setup.set_privacy_ready(<id>);
   ```

7. **Connect IQ field.** Send them `ciq/BikeSensor/bin/BikeSensor.prg` (Monkey C: Build for Device, Edge 1050) with instructions: plug the Edge into a computer, copy the file into `GARMIN/APPS` (on a Mac with OpenMTP), then add the BikeSensor data field to a data screen of their cycling activity profile.

8. **Mail the sensor**, with the mount and a note on placement: the wheel side (chainstay, swing arm or fork) is best, as close to the axle as the mount allows. Also tell them not to ride with another randoSense rider yet: the data field connects to whichever sensor it hears first, so on a shared ride either Edge can record the other bike's sensor, and the ride would look normal. Binding each Edge to its own sensor is planned (`docs/DESIGN.md`, "Riding together").

9. **They set up and ride.** They sign in to the page, enter their bike, wheels, tires, suspension and sensor placement on **Bike setup** (with "since" dates from when the sensor went on), and upload their first ride on **Rides**.

10. **Check the first ride before it shows publicly.** Run an update now and read the ride's line:

    ```sh
    make -C pipeline run-job JOB=update     # then: kubectl logs -n default job/<name it printed>
    ```

    `c<id>-<ride id>: … setup updated` means it resolved. `HELD: …` gives the reason (sensor not installed at the ride's start, or privacy not marked ready). Once it resolves, the next gold run reports "by 2 rider(s)". Pull gold and look at their private map before telling them it's live:

    ```sh
    python -m pipeline.derived pull-gold    # pipeline/output/gold/contributors/c<id>.html
    ```

    Their own map appears on their page's **Map** tab after that gold run.

## Offboarding (on request, immediately)

1. Delete their files, their silver and their map, after listing what will go:

   ```sh
   python -m pipeline.contrib forget <id>          # lists
   python -m pipeline.contrib forget <id> --yes    # deletes
   ```

2. Rebuild gold so their passes leave every map and the fit: `make -C pipeline run-job JOB=gold`. The log's rider count drops by one.
3. Delete their setup history and contributor row, in the database session: `SELECT setup.delete_contributor(<id>);`
4. Remove their areas from `~/.config/randosense/privacy.json` and update the Secret (step 5's commands; their ID must be gone from the contributor list).
5. Remove their email from the contributor page's Access policy.
6. Tell them it's done.
