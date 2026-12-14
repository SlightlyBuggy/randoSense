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
