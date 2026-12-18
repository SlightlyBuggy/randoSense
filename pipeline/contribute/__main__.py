"""Serve the contributor page.

In the cluster (behind its own Cloudflare Access application):
    CF_ACCESS_TEAM_DOMAIN=<team>.cloudflareaccess.com CF_ACCESS_AUD=<aud tag> PGHOST=... \\
    R2_RANDOSENSE_CONTRIB_ENDPOINT=... (and its key ID and secret) python -m pipeline.contribute

Locally, acting as one contributor with no Access check (binds to 127.0.0.1 only), storing
uploads in a directory instead of the bucket:
    python -m pipeline.contribute --dev-contributor 2 --dev-bucket /tmp/contrib
"""

from __future__ import annotations

import argparse
import logging
import os
from collections.abc import Iterable
from pathlib import Path

import uvicorn

from pipeline import contrib
from pipeline.access import AccessConfig, AccessVerifier
from pipeline.contribute.app import Settings, create_app
from pipeline.contribute.uploads import LocalBucket
from pipeline.db import connect
from pipeline.r2 import Bucket


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--dev-contributor", type=int,
                        help="skip the Access check, act as this contributor, and listen on 127.0.0.1 only")
    parser.add_argument("--dev-bucket", type=Path, help="with --dev-contributor: keep uploads in this directory")
    args = parser.parse_args(list(argv) if argv is not None else None)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    if args.dev_bucket and args.dev_contributor is None:
        parser.error("--dev-bucket is only for local runs with --dev-contributor")

    settings = Settings(
        base_path=os.environ.get("CONTRIBUTE_BASE_PATH", Settings.base_path),
        timezone=os.environ.get("CONTRIBUTE_TIMEZONE", Settings.timezone),
    )
    if args.dev_contributor is not None:
        verifier, host = None, "127.0.0.1"
    else:
        verifier = AccessVerifier(AccessConfig(
            team_domain=os.environ.get("CF_ACCESS_TEAM_DOMAIN", ""),
            audience=os.environ.get("CF_ACCESS_AUD", ""),
            allowed_emails=None,  # setup.contributors decides
        ))
        host = args.host
    bucket = (LocalBucket(args.dev_bucket) if args.dev_bucket
              else Bucket.from_environment(contrib.DEFAULT_BUCKET, contrib.DEFAULT_R2_ENV))
    app = create_app(settings, verifier, connect, bucket, dev_contributor=args.dev_contributor)
    uvicorn.run(app, host=host, port=args.port, proxy_headers=False, access_log=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
