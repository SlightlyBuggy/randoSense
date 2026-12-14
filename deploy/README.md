# Deployment

## Public roughness map (`helm/randosense-map`)

Serves the public roughness map at `hunterandmarykate.org/randosense/` from the home k3s cluster, next to the portfolio at `/hunter`. The release is defined in the homelab repo's `helmfile.yaml` (`make sync-randosense` there).

```
pipeline.heatmap --public ─► pipeline.publish ─► R2 bucket randosense-web (private)
                                                        │ rclone, read-only token, every 5 min
Cloudflare ─► home router ─► Traefik /randosense ─► nginx ◄─ shared volume
```

- The bucket is private. Each pod pulls it with an init container before nginx starts, then re-pulls every 5 minutes in a sidecar; if R2 is unreachable, the pod keeps serving its last copy.
- Only the `--public` page goes in the bucket: `pipeline.publish` refuses any page whose data is not marked public. The privacy rules and Cloudflare credentials live in `~/.config/randosense/`, outside the repo.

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

```sh
python -m pipeline.heatmap pipeline/output/<run dirs>... --public
python -m pipeline.publish            # uploads pipeline/output/public/ to randosense-web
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
- Docker Desktop on the Mac cannot reach LAN addresses such as `192.168.0.132`; connect from the Mac itself.
