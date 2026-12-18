# Deployment

## Public roughness map (`helm/randosense-map`)

Serves the public roughness map at `hunterandmarykate.org/randosense/` from the home k3s cluster, next to the portfolio at `/hunter`. The release is defined in the homelab repo's `helmfile.yaml` (`make sync-randosense` there).

```
pipeline.gold --publish ─► pipeline.publish ─► R2 bucket randosense-web (private)
                                                        │ rclone, read-only token, every 5 min
Cloudflare ─► home router ─► Traefik /randosense ─► nginx ◄─ shared volume
```

- The bucket is private. Each pod pulls it with an init container before nginx starts, then re-pulls every 5 minutes in a sidecar; if R2 is unreachable, the pod keeps serving its last copy.
- Only the `--public` page goes in the bucket: `pipeline.publish` refuses any page whose data is not marked public. The privacy rules and Cloudflare credentials live in `~/.config/randosense/`, outside the repo, and in cluster Secrets.

### One-time setup

1. In the Cloudflare dashboard, R2 → Manage API tokens → Create API token, applied to the bucket `randosense-web` only. Save its values in `~/.config/randosense/r2-read.env` (`chmod 600`), never in the repo:

   ```sh
   CLOUDFLARE_API_TOKEN=...            # not used by the cluster
   CLOUDFLARE_ACCESS_KEY_ID=...
   CLOUDFLARE_SECRET_ACCESS_KEY=...
   CLOUDFLARE_R2_ENDPOINT=https://<account id>.r2.cloudflarestorage.com
   ```

2. Create the Secret the chart reads (only the three S3 values go into the cluster):

   ```sh
   ( set -a; . ~/.config/randosense/r2-read.env; set +a
     kubectl create secret generic randosense-r2-read -n default \
       --from-literal=access_key_id="$CLOUDFLARE_ACCESS_KEY_ID" \
       --from-literal=secret_access_key="$CLOUDFLARE_SECRET_ACCESS_KEY" \
       --from-literal=endpoint="$CLOUDFLARE_R2_ENDPOINT" )
   ```

3. Deploy: `cd ../homelab && make sync-randosense`.

### Publishing a new map

The cluster's map job (`pipeline.gold --derived --publish`, below) publishes whenever its inputs change. To publish by hand, pause it first so the two do not overwrite each other:

```sh
make -C pipeline pause-map
python -m pipeline.gold                # or pipeline.heatmap ... --public
python -m pipeline.publish            # uploads pipeline/output/public/ to randosense-web (r2-web.env)
make -C pipeline resume-map           # the job republishes its own build once its inputs next change
```

The site updates within 5 minutes.

## Database (`helm/randosense-db`)

Postgres 17 with PostGIS for setup tracking (and later the heat map and gold model), run by the CloudNativePG operator already in the cluster. Separate from the rain barrel database. See "Setup tracking and device identity" in `docs/DESIGN.md`.

- 2 instances on different nodes; the primary is reachable on the LAN at `192.168.0.132:5432` (service `randosense-db-lan`). In-cluster clients use `randosense-db-rw`. The app user's credentials are in the operator-generated Secret `randosense-db-app`.
- Extensions `postgis` and `btree_gist` are created at bootstrap; the schema comes from migrations.
- Backups go to the private R2 bucket `randosense-db-backups`:
  - `barman/`: continuous WAL archiving plus a daily base backup at 03:00, kept 30 days (point-in-time restore).
  - `pg_dump/`: a nightly `pg_dump --format=custom` at 03:30, kept 60 days.
- A backup counts only after a test restore has worked (see below).
- Login roles besides the app owner are CNPG managed roles (`roles` in the values), each with a basic-auth Secret created out of band. Migrations grant them what they may do; create the role before running the migration that mentions it. Migration 0005 needs `randosense_contributor` (the contributor page's role): create the Secret `randosense-contributor-db` like the garage's below (username `randosense_contributor`), sync this chart, then migrate.

### One-time setup

1. In the Cloudflare dashboard, R2 → Manage API tokens → Create API token: **Object Read & Write**, applied to the bucket `randosense-db-backups` only. Save it in `~/.config/randosense/r2-db-backup.env` (`chmod 600`) with the same variable names as `r2-read.env`.
2. Create the Secret:

   ```sh
   ( set -a; . ~/.config/randosense/r2-db-backup.env; set +a
     kubectl create secret generic randosense-db-backup-r2 -n default \
       --from-literal=access_key_id="$CLOUDFLARE_ACCESS_KEY_ID" \
       --from-literal=secret_access_key="$CLOUDFLARE_SECRET_ACCESS_KEY" )
   ```

3. Deploy. The endpoint holds the account ID, so it comes from the environment rather than the public homelab repo:

   ```sh
   ( set -a; . ~/.config/randosense/r2-db-backup.env; set +a
     cd ../homelab && RANDOSENSE_R2_ENDPOINT="$CLOUDFLARE_R2_ENDPOINT" make sync-randosense-db )
   ```

### Test restores

Both backup paths were restored successfully on 2026-12-14. Repeat after any change to the backup settings, and now and then anyway.

- **Barman (point in time):** write a marker row, run `SELECT pg_switch_wal()`, then apply a one-instance `Cluster` named `randosense-db-restore-test` with `bootstrap.recovery.source` pointing at an `externalClusters` entry: the same `barmanObjectStore` settings as the real cluster, with `serverName: randosense-db`. Give the test cluster **no `backup` section**, so it never writes into the real backup path. Check that the marker row is there, then delete the test cluster. A marker written after the last base backup proves WAL replay works.
- **pg_dump:** `kubectl create job randosense-db-dump-test --from=cronjob/randosense-db-dump`, download the newest file from `pg_dump/`, and `pg_restore --no-owner` it into a scratch `ghcr.io/cloudnative-pg/postgis:17-3.5` container (`--platform linux/amd64` on Apple silicon).
- `pg_dump` runs as the app user, so every object must be owned by `randosense`. Migrations run as that user; anything created by hand as `postgres` makes the dump fail.
- Docker Desktop on the Mac needs its "allow LAN access" permission to reach `192.168.0.132`.

## Garage page (`helm/randosense-garage`)

The phone page for setup changes (`pipeline/README.md`, "Garage page"), at `hunterandmarykate.org/randosense/garage/`. One pod; the longer Ingress path wins over the map's `/randosense`.

It edits data, so it must only ever be reached through Cloudflare Access. The router forwards 80/443 straight to Traefik, which skips Cloudflare; the app therefore checks the Access token on every request and answers 403 without a valid one for an allowed email. Never deploy it without the Access Secret below: it refuses to start without one.

### One-time setup

1. Database role. Create its Secret (the password is generated and never shown), then deploy the database chart, which creates `randosense_garage`, and run the migrations (`pipeline/README.md`):

   ```sh
   kubectl create secret generic randosense-garage-db -n default --type=kubernetes.io/basic-auth \
     --from-literal=username=randosense_garage \
     --from-literal=password="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
   kubectl label secret randosense-garage-db -n default cnpg.io/reload=true
   ```

2. Cloudflare Access (Zero Trust dashboard): Access → Applications → Add → Self-hosted. Domain `hunterandmarykate.org`, path `randosense/garage`. Policy: Allow, include the rider's email (one-time PIN login is enough). Note the team domain (`<team>.cloudflareaccess.com`) and the application's Audience (AUD) tag.
3. Create the Access Secret (the email stays out of every repo):

   ```sh
   kubectl create secret generic randosense-garage-access -n default \
     --from-literal=team_domain=<team>.cloudflareaccess.com \
     --from-literal=aud=<AUD tag> \
     --from-literal=allowed_emails=<email>
   ```

4. Image and deploy: `make -C pipeline/garage release TAG=x.y.z`; in `../homelab/helmfile.yaml` change the release to `installed: true`, then `make sync-randosense-garage` there.
5. Check: `https://hunterandmarykate.org/randosense/garage/` asks for an Access login, then shows the page; the same path requested straight from the home IP with the site's Host header answers 403.

## Contributor page (`helm/randosense-contribute`)

The page where contributors upload rides (`pipeline/README.md`, "Contributor page"), at `hunterandmarykate.org/randosense/contribute/`. One pod. Like the garage it must only be reached through Cloudflare Access and checks the Access token on every request (403 without a valid one); it refuses to start without the Access Secret.

### One-time setup

1. Database role: `randosense_contributor`, from migration 0005 (its Secret `randosense-contributor-db` is described under "Database").
2. Cloudflare Access (Zero Trust dashboard): Access → Applications → Add → Self-hosted, a new application, not the garage's. Domain `hunterandmarykate.org`, path `randosense/contribute`. Policy: Allow, include each contributor's email (one-time PIN login). Note the application's Audience (AUD) tag.
3. Access Secret: the team domain (the garage's) and this application's AUD tag; no emails, since `setup.contributors` decides who gets in:

   ```sh
   kubectl create secret generic randosense-contribute-access -n default \
     --from-literal=team_domain=<team>.cloudflareaccess.com --from-literal=aud=<AUD tag>
   ```

4. R2 token: Object Read & Write on `randosense-contrib` only, its own token so it can be revoked alone. Create `randosense-contrib-upload-r2` from it like `randosense-bronze-r2` below. The `gold` job uses the same Secret, to write each contributor's own map (`maps/<id>/`).
5. Image and deploy: `make -C pipeline/contribute release TAG=x.y.z`, then `make sync-randosense-contribute` in `../homelab`.
6. Check: the page asks for an Access login, then shows the upload form for a contributor (or "not set up yet"); the same path requested straight from the home IP with the site's Host header answers 403.

## Pipeline jobs (`helm/randosense-pipeline`)

Jobs running the pipeline image (`pipeline/Dockerfile`, `myersc6535/randosense-pipeline`):

- `garmin-sync` (CronJob, :00 and :30): Garmin Connect into the private bronze bucket (`pipeline/README.md`, "Bronze").
- `update` (CronJob, :15 and :45): `pipeline.update --derived`, bronze → silver in `randosense-derived` (`pipeline/README.md`, "Silver"). It reads bronze with the read-only token, writes silver with the derived bucket's token, resolves setups as the read-only database role `randosense_pipeline`, and works in an emptyDir, so every run starts from the bucket.
- `gold` (CronJob, :25 and :55): `pipeline.gold --derived --publish`, silver → the private map and public page (gold in `randosense-derived`), published to `randosense-web`. It reads the privacy rules from the Secret `randosense-privacy` (key `privacy.json`) and publishes with a token limited to `randosense-web`. `make -C pipeline pause-map` / `resume-map` suspend it while publishing by hand.
- `valhalla` (Deployment and Service): map matching for `update`. An init container pulls the tiles from `randosense-derived` with the read-only token; the server (`valhalla_service`, the image pinned to the one in `compose.yaml`) runs non-root on a read-only mount. It is started directly: the image's own startup script would try to rebuild the tiles.

The garmin-sync job's details: It has its own service account, whose Role allows `get` and `patch` on the `randosense-garmin` Secret and nothing else, so it can save the rotated Garmin session and cannot read any other Secret. Runs never overlap (`concurrencyPolicy: Forbid`): two would race to rotate the same refresh token.

### One-time setup

1. Bucket: `randosense-bronze`, private (no public r2.dev access), with a bucket lock rule `fit-files-are-permanent`: prefix `fit/`, retention indefinite.
2. R2 token: R2 → Manage API tokens → Create, permission Object Read & Write, applied to `randosense-bronze` only. Keep it in `~/.config/randosense/r2-bronze.env` (`CLOUDFLARE_R2_ENDPOINT`, `CLOUDFLARE_ACCESS_KEY_ID`, `CLOUDFLARE_SECRET_ACCESS_KEY`) and create the Secret from it without echoing:

   ```sh
   set -a; . ~/.config/randosense/r2-bronze.env; set +a
   kubectl create secret generic randosense-bronze-r2 -n default \
     --from-literal=endpoint="$CLOUDFLARE_R2_ENDPOINT" \
     --from-literal=access_key_id="$CLOUDFLARE_ACCESS_KEY_ID" \
     --from-literal=secret_access_key="$CLOUDFLARE_SECRET_ACCESS_KEY"
   ```

3. Garmin session: `python -m pipeline.garmin_sync login` on a computer, then move the token into the cluster and delete the local copy, so the cluster holds the only one:

   ```sh
   kubectl create secret generic randosense-garmin -n default \
     --from-file=garmin_tokens.json="$HOME/.config/randosense/garmin/garmin_tokens.json"
   rm -r ~/.config/randosense/garmin
   ```

   If the session ever stops working (the job fails signing in), sign in again and replace the Secret the same way.
4. Image and deploy: `make -C pipeline release TAG=x.y.z`, then `make sync-randosense-pipeline` in `../homelab`.
5. Check: `make -C pipeline run-job JOB=garmin-sync` starts a run now; read its log with `kubectl logs -n default job/<name it printed>`.
6. For `update` and `valhalla`:
   - Bucket `randosense-derived`, private, holding the network and Valhalla tiles pushed from a computer (`pipeline/README.md`, "Silver").
   - Two R2 tokens: a reader (Object Read only on `randosense-bronze` and `randosense-derived`) in `~/.config/randosense/r2-reader.env`, and a writer (Object Read & Write on `randosense-derived` only) in `~/.config/randosense/r2-derived.env`. Create `randosense-reader-r2` and `randosense-derived-r2` from them the same way as `randosense-bronze-r2` above.
   - Database role: create `randosense-pipeline-db` like the garage's (username `randosense_pipeline`, generated password, label `cnpg.io/reload=true`), sync `randosense-db`, then migrate (0004 grants it read access).
   - Check: `make -C pipeline run-job JOB=update` and read its log.
7. For `gold`:
   - The privacy rules: `kubectl create secret generic randosense-privacy -n default --from-file=privacy.json="$HOME/.config/randosense/privacy.json"` (replace the Secret whenever the file changes; never print it).
   - An R2 token with Object Read & Write on `randosense-web` only, in `~/.config/randosense/r2-web.env` (also used by `pipeline.publish` locally); create `randosense-web-r2` from it like the others.
   - Check: `make -C pipeline run-job JOB=gold` and read its log.
8. For contributors' rides (`update` and `gold` read them):
   - Bucket `randosense-contrib`, private (no public r2.dev access) and with **no** bucket lock, so a contributor's rides can be deleted (`pipeline/README.md`, "Contributor rides").
   - Two R2 tokens: an admin token (Object Read & Write on `randosense-contrib` only) in `~/.config/randosense/r2-contrib.env`, for local pulls and `pipeline.contrib forget`, kept on the computer; and a reader (Object Read only on `randosense-contrib` only) for the cluster. Create `randosense-contrib-reader-r2` from the reader the same way as `randosense-bronze-r2` above, before deploying a chart that reads it.
